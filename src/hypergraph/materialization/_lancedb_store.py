"""LanceDB-backed TableStore implementation."""

from __future__ import annotations

import json
import os
import random
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, TypeGuard, cast

import lancedb
import pyarrow as pa
import pyarrow.compute as pc

from hypergraph.materialization._commit import _key_lookups, dedup_rows
from hypergraph.materialization._provenance import normalize_value
from hypergraph.materialization._schema import TableSpec
from hypergraph.materialization._table_store import RowPredicate, TableStore, _cas_next_row, _physical_columns, _plain, _short

try:
    import fcntl
except ImportError:  # pragma: no cover - LanceDB local storage is POSIX in CI
    fcntl = None  # type: ignore[assignment]

_REMOTE_SCHEMES = ("s3://", "gs://", "az://")

_SCHEMA_COMMIT_ATTEMPTS = 8
_TABLE_CREATION_S = 2.0

_CAS_LOCKS: dict[str, threading.Lock] = {}
_CAS_LOCKS_GUARD = threading.Lock()

_PC_OPS = {
    "eq": pc.equal,
    "ne": pc.not_equal,
    "lt": pc.less,
    "lte": pc.less_equal,
    "gt": pc.greater,
    "gte": pc.greater_equal,
}


def _apply_arrow_predicate(table: pa.Table, where: RowPredicate, table_name: str) -> pa.Table:
    """Filter a PyArrow Table by a RowPredicate."""
    col_names = set(table.column_names)
    for col, op, val in where:
        if col not in col_names:
            return table.slice(0, 0)
        column = pc.fill_null(table.column(col), 0) if col == "_write_gen" else table.column(col)
        try:
            members = pa.array(val, type=None if len(val) else column.type) if op == "in" else None
            mask = pc.is_in(column, value_set=members) if op == "in" else _PC_OPS[op](column, val)
        except (pa.ArrowException, TypeError, OverflowError) as error:
            raise TypeError(
                f"LanceDBStore cannot filter column {col!r} of table {table_name!r} with {op!r} on {type(val).__name__} {_short(val)}.\n\n"
                f"The column is declared {column.type}.\n\n"
                "How to fix: filter with a value of the column's type."
            ) from error
        table = table.filter(mask)
    return table


def _arrow_table_to_dicts(table: pa.Table) -> list[dict[str, Any]]:
    """Convert a PyArrow Table to a list of row dicts."""
    if len(table) == 0:
        return []
    pydict = table.to_pydict()
    cols = list(pydict.keys())
    return [{c: pydict[c][i] for c in cols} for i in range(len(table))]


def _sql_literal(val: Any) -> str:
    """Render a predicate value as a LanceDB SQL literal, escaping quotes in strings."""
    if isinstance(val, str):
        return "'" + val.replace("'", "''") + "'"
    return str(val)


def build_lance_filter(where: RowPredicate) -> str:
    """Convert RowPredicate to a LanceDB SQL-like filter string; a null ``_write_gen`` compares as 0."""
    op_map = {"eq": "=", "ne": "!=", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
    clauses = []
    for col, op, val in where:
        operand = "coalesce(`_write_gen`, 0)" if col == "_write_gen" else f"`{col}`"
        if op == "in":
            items = ", ".join(_sql_literal(v) for v in val)
            clauses.append(f"{operand} IN ({items})" if items else "false")
        else:
            clauses.append(f"{operand} {op_map[op]} {_sql_literal(val)}")
    return " AND ".join(clauses)


def _undeclared_fields(value: Any, arrow_type: pa.DataType, path: str) -> list[str]:
    """The paths of record fields in ``value`` that a struct column has no place for."""
    if pa.types.is_struct(arrow_type) and isinstance(value, dict):
        held = {field.name: field.type for field in arrow_type}
        return [
            lost
            for name, item in value.items()
            for lost in (_undeclared_fields(item, held[name], f"{path}.{name}") if name in held else [f"{path}.{name}"])
        ]
    if pa.types.is_list(arrow_type) and pa.types.is_nested(arrow_type.value_type) and isinstance(value, list):
        return list(dict.fromkeys(lost for item in value for lost in _undeclared_fields(item, arrow_type.value_type, f"{path}[]")))
    return []


def _fractions_in_integers(value: Any, arrow_type: pa.DataType, path: str) -> Iterator[tuple[str, float]]:
    """Each float in ``value`` that an integer type would cut to a whole number, with its path."""
    if pa.types.is_integer(arrow_type):
        number = normalize_value(value)
        if isinstance(number, float) and not number.is_integer():
            yield path, number
    elif pa.types.is_struct(arrow_type) and isinstance(value, dict):
        for field in arrow_type:
            yield from _fractions_in_integers(value.get(field.name), field.type, f"{path}.{field.name}")
    elif pa.types.is_list(arrow_type) and (pa.types.is_integer(arrow_type.value_type) or pa.types.is_nested(arrow_type.value_type)):
        items = normalize_value(value)
        for item in items if isinstance(items, (list, tuple)) else ():
            yield from _fractions_in_integers(item, arrow_type.value_type, f"{path}[]")


def _is_any_list(arrow_type: pa.DataType) -> bool:
    return pa.types.is_list(arrow_type) or pa.types.is_fixed_size_list(arrow_type)


def _reinterpreted_types(arrow_type: pa.DataType) -> tuple[type, ...]:
    """The Python types Arrow stores in this type as something else, without an error: text as a list of its characters,
    bytes as text, text as bytes, a bool as a number."""
    if _is_any_list(arrow_type):
        return (str, bytes)
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return (bytes,)
    if pa.types.is_binary(arrow_type) or pa.types.is_large_binary(arrow_type):
        return (str,)
    return (bool,) if pa.types.is_floating(arrow_type) else ()


def _is_reinterpreted(value: object, arrow_type: pa.DataType) -> bool:
    """Whether Arrow would store ``value``, or a value inside it, as something else."""
    if isinstance(value, _reinterpreted_types(arrow_type)):
        return True
    if pa.types.is_struct(arrow_type) and isinstance(value, dict):
        return any(_is_reinterpreted(value.get(field.name), field.type) for field in arrow_type)
    if not _is_any_list(arrow_type) or not isinstance(value, (list, tuple)):
        return False
    if pa.types.is_nested(arrow_type.value_type):
        return any(_is_reinterpreted(item, arrow_type.value_type) for item in value)
    item_types = _reinterpreted_types(arrow_type.value_type)
    return any(isinstance(item, item_types) for item in value)


def _wrong_type(table_name: str, column: pa.Field, value: object) -> TypeError:
    return TypeError(
        f"LanceDBStore cannot store {type(value).__name__} {_short(value)} in column {column.name!r} of table {table_name!r}.\n\n"
        f"The column is declared {column.type}; nothing from this call was written.\n\n"
        f"How to fix: write a {column.type} value to {column.name!r}, or put this value under a new column name."
    )


def _cell(table_name: str, column: pa.Field, value: Any) -> pa.Array:
    """``value`` as a one-item array of the column's type. Refused: a value of another type, a vector with a NaN, and a
    value that would lose a field or a fraction."""
    if lost := _undeclared_fields(value, column.type, column.name):
        raise ValueError(
            f"LanceDBStore cannot store {', '.join(lost)} in table {table_name!r}.\n\n"
            f"Column {column.name!r} was created before the model gained them, and it keeps only the fields it had; "
            "nothing from this call was written.\n\n"
            "How to fix: return the new fields from a column of their own, or build the table again under another name=."
        )
    if cut := next(_fractions_in_integers(value, column.type, column.name), None):
        raise TypeError(
            f"LanceDBStore cannot store float {cut[1]!r} in column {cut[0]!r} of table {table_name!r}.\n\n"
            "The column holds whole numbers, so the fraction would be lost; nothing from this call was written.\n\n"
            "How to fix: store whole numbers there, or put the values under a new column name, with a float in its first write."
        )
    if value is None:
        return pa.array([None], type=column.type)
    if _is_reinterpreted(_plain(value), column.type):
        raise _wrong_type(table_name, column, value)
    try:
        if pa.types.is_list(column.type) and not pa.types.is_nested(column.type.value_type) and isinstance(value, list):
            cell = pa.array([pa.array(value, type=column.type.value_type)], type=column.type)
        else:
            cell = pa.array([value], type=column.type)
    except (pa.ArrowException, TypeError, OverflowError) as error:
        raise _wrong_type(table_name, column, value) from error
    if pa.types.is_fixed_size_list(column.type) and any(item != item for item in value):
        raise ValueError(
            f"LanceDBStore cannot store a vector with a NaN in column {column.name!r} of table {table_name!r}.\n\n"
            "A vector search cannot measure a distance to it; nothing from this call was written.\n\n"
            "How to fix: store numbers only, or None for a row without a vector."
        )
    return cell


def _is_vector(value: Any) -> TypeGuard[list[float]]:
    return isinstance(value, list) and len(value) > 0 and isinstance(value[0], (int, float)) and not isinstance(value[0], bool)


def _can_become_vector(arrow_type: pa.DataType) -> bool:
    return pa.types.is_list(arrow_type) and not (pa.types.is_integer(arrow_type.value_type) or pa.types.is_boolean(arrow_type.value_type))


def _first_vectors(rows: list[dict[str, Any]]) -> dict[str, list[float]]:
    """Each column's first vector across ``rows``, whichever row holds it."""
    vectors: dict[str, list[float]] = {}
    for row in rows:
        for name, value in row.items():
            if name not in vectors and _is_vector(value):
                vectors[name] = value
    return vectors


class LanceDBStore(TableStore):
    """LanceDB-backed TableStore on a local directory or an object store.

    ``path`` is a directory, or an ``s3://``, ``gs://`` or ``az://`` URI that
    LanceDB opens with ``storage_options`` (credentials, region, endpoint).

    On a local path, row CAS is serialized across threads and processes by a
    process mutex plus POSIX ``flock``. The guarantee applies to contenders
    using ``compare_and_set`` and relies on the shared filesystem honoring
    advisory locks; ordinary writes do not join it.

    On an object store there is no such lock, so a table takes one serialized
    writer: ``compare_and_set`` raises ``NotImplementedError``, and manifests
    (named indexes and branches) are not supported. Readers may be many.
    """

    def __init__(self, path: str | Path, *, storage_options: dict[str, str] | None = None):
        # Construction is zero-I/O: only the path is recorded. ``lancedb.connect``
        # creates the directory eagerly, so it is deferred to the first
        # store-method use — config functions construct stores without side
        # effects, and empty-store reads (no cached table handle) never connect.
        self._path = Path(path)
        self._remote = str(path).startswith(_REMOTE_SCHEMES)
        self._uri = str(path) if self._remote else str(self._path)
        self._storage_options = storage_options
        self._db_handle: Any | None = None
        self._tables: dict[str, Any] = {}
        self._schemas: dict[str, pa.Schema] = {}
        self._vector_dims: dict[str, dict[str, int]] = {}
        self._added_vectors: dict[str, set[str]] = {}

    @property
    def _db(self) -> Any:
        if self._db_handle is None:
            self._db_handle = lancedb.connect(self._uri, storage_options=self._storage_options)
        return self._db_handle

    def open(self, spec: TableSpec, children: list[TableSpec]) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        self._ensure_table(spec)
        result[spec.name] = [f.name for f in self._tables[spec.name].schema]
        for child in children:
            self._ensure_table(child)
            result[child.name] = [f.name for f in self._tables[child.name].schema]
        return result

    def _readable(self, table_name: str) -> Any | None:
        """The cached Table handle advanced to the latest committed version.

        LanceDB pins an opened ``Table`` to the dataset version it was opened at,
        so a commit made by ANOTHER connection on the same folder is invisible to
        this handle until it is advanced. Every read goes through here so a store's
        reads always reflect committed data — the KB gate flow relies on it (an
        operator's KB handle must see a resolver handle's version bump).

        A table this handle never opened may still exist in the store (a fresh
        handle over an existing one). A table that does not exist means "no rows
        have ever been written" — a documented empty ``None`` — while an existing
        one is opened read-only here (opening an existing table creates nothing);
        one that fails to open is corrupt, unreadable or denied and must surface.
        LanceDB's open error can't tell these apart (it raises the same "Table
        '<name>' was not found" for a corrupt table), so existence is asked first.
        """
        tbl = self._tables.get(table_name)
        if tbl is None:
            if not self._table_exists(table_name):
                return None
            tbl = self._open_table(table_name)
            self._tables[table_name] = tbl
        tbl.checkout_latest()
        return tbl

    def count(self, table_name: str) -> int:
        tbl = self._readable(table_name)
        if tbl is None:
            return 0
        return tbl.count_rows()

    def read_rows(
        self, table_name: str, where: RowPredicate | None = None, *, limit: int | None = None, columns: list[str] | None = None
    ) -> list[dict[str, Any]]:
        tbl = self._readable(table_name)
        if tbl is None:
            return []
        physical = {field.name for field in tbl.schema}
        at = self._read_arrow(tbl, columns, extra=[name for name in self._predicate_columns(where) if name in physical])
        if where:
            at = _apply_arrow_predicate(at, where, table_name)
        if limit is not None:
            at = at.slice(0, limit)
        if columns is not None:
            at = at.select([c for c in columns if c in at.column_names])
        return _arrow_table_to_dicts(at)

    def read_one(self, table_name: str, identity_column: str, identity_value: Any, *, columns: list[str] | None = None) -> dict[str, Any] | None:
        tbl = self._readable(table_name)
        if tbl is None:
            return None
        # Identity + _write_gen are always fetched: identity to match, _write_gen
        # to pick the newest generation on crash-leftover duplicates. Both are
        # dropped from the returned row if the caller did not ask for them.
        at = self._read_arrow(tbl, columns, extra=[identity_column, "_write_gen"])
        at = _apply_arrow_predicate(at, [(identity_column, "eq", identity_value)], table_name)
        if len(at) == 0:
            return None
        generations = pc.fill_null(at.column("_write_gen"), 0)
        at = at.slice(pc.index(generations, pc.max(generations)).as_py(), 1)
        if columns is not None:
            at = at.select([c for c in columns if c in at.column_names])
        rows = _arrow_table_to_dicts(at)
        return rows[0]

    @staticmethod
    def _predicate_columns(where: RowPredicate | None) -> list[str]:
        """Columns a predicate reads — must survive the projection so the filter can run."""
        return [col for col, _op, _val in where] if where else []

    def _read_arrow(self, tbl: Any, columns: list[str] | None, *, extra: list[str]) -> pa.Table:
        """Read an Arrow table, pushing a column projection into LanceDB when asked.

        A projected read never materializes unrequested columns (the point:
        keep ``large_binary`` blobs on disk for a metadata-only read). ``extra``
        names columns the caller needs internally (predicate columns, identity,
        ``_write_gen``) that must be present even if the caller did not list
        them; they are trimmed from the returned rows afterward. An unknown
        requested column fails loudly, naming the column and the real schema.
        """
        if columns is None:
            return tbl.to_arrow()
        available = {f.name for f in tbl.schema}
        requested = list(dict.fromkeys([*columns, *extra]))
        unknown = [c for c in requested if c not in available]
        if unknown:
            raise KeyError(f"read requested unknown column(s) {unknown} on table {tbl.name!r}; available columns: {sorted(available)}")
        projected = [c for c in requested if c in available]
        return tbl.to_lance().to_table(columns=projected)

    def write_rows(self, table_name: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        tbl = self._tables[table_name]
        schema = tbl.schema

        added = self._added_vectors.get(table_name)
        arrived = {name: vector for name, vector in _first_vectors(rows).items() if name in added} if added else {}
        if table_name not in self._vector_dims:
            self._detect_and_fix_vectors(table_name, self._vector_sample(table_name, rows))
            tbl = self._tables[table_name]
            schema = tbl.schema
        elif arrived:
            self._detect_and_fix_vectors(table_name, self._vector_sample(table_name, [{}, arrived]))
            schema = tbl.schema
        if added:
            added.difference_update(arrived)

        record_batches: list[pa.RecordBatch] = []
        for row in rows:
            for field_obj in schema:
                if field_obj.name not in row:
                    row[field_obj.name] = None

            arrays = [_cell(table_name, field_obj, row.get(field_obj.name)) for field_obj in schema]
            record_batches.append(pa.record_batch(arrays, schema=schema))

        tbl.add(pa.Table.from_batches(record_batches, schema=schema))

    def update_matched(
        self,
        table_name: str,
        identity_column: str,
        changes: Mapping[Any, Mapping[str, Any]],
        new_columns: Mapping[str, pa.DataType],
    ) -> list[Any]:
        """Update the named cells with one ``merge_insert``; a column no row names is never read here.

        Every value is converted before the first write, so a refused one leaves the table as it was. A subclass that
        overrides ``write_rows`` or ``delete_rows`` gets the default, which writes through them.
        """
        if type(self).write_rows is not LanceDBStore.write_rows or type(self).delete_rows is not LanceDBStore.delete_rows:
            return super().update_matched(table_name, identity_column, changes, new_columns)
        if not changes:
            return []
        tbl = self._readable(table_name)
        if tbl is None:
            return list(changes)

        types = {field.name: field.type for field in tbl.schema}
        additions = {name: arrow_type for name, arrow_type in new_columns.items() if name not in types}
        named = list(dict.fromkeys(name for row_changes in changes.values() for name in row_changes if name in types or name in additions))
        gap_columns = [name for name in named if name in types and any(name not in row_changes for row_changes in changes.values())]

        dataset = tbl.to_lance()
        stored: list[dict[str, Any]] = []
        for lookup in _key_lookups([{identity_column: identity} for identity in changes], (identity_column,)):
            matches = build_lance_filter(cast(RowPredicate, lookup))
            stored += dataset.to_table(columns=[identity_column, "_write_gen", *gap_columns], filter=matches, with_row_id=True).to_pylist()
        newest = {str(row[identity_column]): row for row in dedup_rows(stored, identity_column)}
        missing = [identity for identity in changes if str(identity) not in newest]
        if missing:
            return missing

        rows = []
        for identity, row_changes in changes.items():
            existing = newest[str(identity)]
            rows.append({identity_column: existing[identity_column], **{name: row_changes.get(name, existing.get(name)) for name in named}})
        vectors = _first_vectors(rows)
        unspecialized = self._vector_sample(table_name, [{}, *rows]) if vectors and table_name not in self._vector_dims else {}
        for name, vector in vectors.items():
            if name in additions and _can_become_vector(additions[name]):
                additions[name] = pa.list_(pa.float32(), len(vector))
            elif name in unspecialized:
                types[name] = pa.list_(pa.float32(), len(vector))
        types.update(additions)
        schema = pa.schema([pa.field(name, types[name]) for name in (identity_column, *named)])
        source = pa.Table.from_batches(
            [pa.record_batch([_cell(table_name, column, row[column.name]) for column in schema], schema=schema) for row in rows], schema=schema
        )

        superseded = [str(row["_rowid"]) for row in stored if newest[str(row[identity_column])] is not row]
        if superseded:
            tbl.delete(f"_rowid IN ({', '.join(superseded)})")
        if additions:
            self.evolve_schema(table_name, additions)
        if unspecialized:
            self._detect_and_fix_vectors(table_name, unspecialized)
            del self._vector_dims[table_name]
        if named:
            tbl.merge_insert(identity_column).when_matched_update_all().execute(source)
        return []

    def delete_rows(self, table_name: str, where: RowPredicate) -> int:
        tbl = self._readable(table_name)
        if tbl is None:
            return 0
        predicate_columns = list(dict.fromkeys(self._predicate_columns(where)))
        available = {field.name for field in tbl.schema}
        if any(column not in available for column in predicate_columns):
            return 0
        at = self._read_arrow(tbl, predicate_columns, extra=[])
        matching = len(_apply_arrow_predicate(at, where, table_name))
        if matching == 0:
            return 0
        filter_expr = build_lance_filter(where)
        tbl.delete(filter_expr)
        return matching

    def max_write_gen(self, table_name: str) -> int:
        tbl = self._readable(table_name)
        if tbl is None:
            return 0
        at = self._read_arrow(tbl, ["_write_gen"], extra=[])
        if len(at) == 0:
            return 0
        return pc.max(at.column("_write_gen")).as_py() or 0

    def compare_and_set(
        self,
        table_name: str,
        identity_column: str,
        identity_value: Any,
        expected: dict[str, Any],
        changes: dict[str, Any],
        new_columns: dict[str, pa.DataType],
    ) -> bool:
        """Perform a process-safe CAS using the store location's advisory lock; a local path only."""
        if self._remote:
            raise NotImplementedError(
                f"LanceDBStore cannot compare_and_set on {self._uri!r}.\n\n"
                "An object store has no lock that spans the read, the schema change and the write, so two writers could both win.\n\n"
                "How to fix: give the table one writer and use update(), or keep this table in SqliteTableStore or a local LanceDBStore."
            )
        if fcntl is None:
            raise NotImplementedError("LanceDBStore compare_and_set requires POSIX flock")
        lock_path = str(self._path.resolve() / f".{table_name}.cas.lock")
        with _CAS_LOCKS_GUARD:
            process_lock = _CAS_LOCKS.setdefault(lock_path, threading.Lock())
        with process_lock:
            Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                existing = self.read_one(table_name, identity_column, identity_value)
                write_gen = self.max_write_gen(table_name) + 1
                row = _cas_next_row(existing, expected, changes, write_gen)
                if row is None:
                    return False
                if new_columns:
                    self.evolve_schema(table_name, new_columns)
                self.write_rows(table_name, [row])
                self.delete_rows(table_name, [(identity_column, "eq", identity_value), ("_write_gen", "lt", write_gen)])
                return True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def search(
        self,
        table_name: str,
        *,
        query: str | None = None,
        query_vector: list[float] | None = None,
        vector_column: str | None = None,
        where: RowPredicate | None = None,
        limit: int | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if query_vector is None:
            raise ValueError("LanceDBStore.search requires query_vector (text-only search is not supported in v1)")
        tbl = self._readable(table_name)
        if tbl is None:
            return []
        q = tbl.search(list(query_vector), vector_column_name=vector_column)
        if where:
            q = q.where(build_lance_filter(where), prefilter=True)
        if limit is not None:
            q = q.limit(limit)
        return q.to_list()

    def supports_manifests(self) -> bool:
        """Manifests are files beside the tables, written without a lock, so only a local path keeps them."""
        return not self._remote and super().supports_manifests()

    def save_manifest(self, table_name: str, manifest: dict[str, Any]) -> None:
        if self._remote:
            raise NotImplementedError(
                f"LanceDBStore cannot save the manifest of table {table_name!r} on {self._uri!r}.\n\n"
                "Named indexes and branches are recorded in a manifest file, which only a local path keeps.\n\n"
                "How to fix: use LanceDBStore with a local path for a table that needs them."
            )
        path = self._manifest_path(table_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(manifest, indent=2, sort_keys=True))

    def load_manifest(self, table_name: str) -> dict[str, Any] | None:
        if self._remote:
            return None
        path = self._manifest_path(table_name)
        if not path.exists():
            return None
        return json.loads(path.read_text())

    def column_names(self, table_name: str) -> list[str]:
        # Advance to the latest committed version so a schema evolved by another
        # connection on the same folder is visible (mirrors the read path).
        tbl = self._readable(table_name)
        if tbl is None:
            return []
        return [f.name for f in tbl.schema]

    def column_type(self, table_name: str, column: str) -> pa.DataType | None:
        tbl = self._readable(table_name)
        return None if tbl is None else next((field.type for field in tbl.schema if field.name == column), None)

    def evolve_schema(self, table_name: str, new_columns: dict[str, pa.DataType]) -> list[str]:
        # Advance to the latest committed version first: another connection on the
        # same folder may have added a column since this handle was opened. Reading
        # the stale cached schema would keep that column in ``new_columns`` and the
        # rewrite would build a duplicate field — the exact case the idempotence
        # guarantee exists to prevent (mirrors ``column_names`` / the read path).
        tbl = self._readable(table_name)
        if tbl is None:
            raise KeyError(f"table {table_name!r} is not open; call open() before evolve_schema()")

        # Idempotent: skip any column the physical schema already holds. HyperTable
        # can ask to add a column that exists (it re-infers the "new" set from an
        # emptied table); appending it would build a schema with a duplicate field
        # and LanceDB rejects that on the next write.
        def add_missing(latest: Any) -> None:
            held = {field.name for field in latest.schema}
            fields = [pa.field(name, arrow_type, nullable=True) for name, arrow_type in new_columns.items() if name not in held]
            if fields:
                latest.add_columns(pa.schema(fields))

        if not new_columns.keys() <= {field.name for field in tbl.schema}:
            self._commit_schema_change(tbl, add_missing)
            # A later schema evolution can add another vector column after this
            # table's first write. Re-run vector specialization on the next row so
            # the new list<float> column becomes queryable as a fixed-size vector.
            self._vector_dims.pop(table_name, None)
        lists = {field.name for field in tbl.schema if _can_become_vector(field.type)}
        self._added_vectors.setdefault(table_name, set()).update(lists.intersection(new_columns))
        return [f.name for f in tbl.schema]

    # --- Internal ---

    @staticmethod
    def _commit_schema_change(tbl: Any, change: Callable[[Any], None]) -> None:
        """Run ``change`` on the newest version of ``tbl``, and again when another connection committed meanwhile.

        ``change`` does only what that version still lacks. An error while the version stood still is no lost race."""
        for attempt in range(1, _SCHEMA_COMMIT_ATTEMPTS + 1):
            tbl.checkout_latest()
            version = tbl.version
            try:
                change(tbl)
                break
            except Exception:
                tbl.checkout_latest()
                if tbl.version == version or attempt == _SCHEMA_COMMIT_ATTEMPTS:
                    raise
                time.sleep(random.uniform(0, 0.02 * 2**attempt))
        tbl.checkout_latest()

    def _manifest_path(self, table_name: str) -> Path:
        return self._path / f"{table_name}__manifest.json"

    def _table_exists(self, table_name: str) -> bool:
        """Whether LanceDB has ever created this table.

        A local table is its ``<name>.lance`` directory, seen without connecting.
        On an object store a listing that fails raises: it is not an absence.
        """
        if self._remote:
            return table_name in self._db
        return (self._path / f"{table_name}.lance").exists()

    def _open_table(self, table_name: str) -> Any:
        """Open a stored table. One another process is creating has a folder before it has a version, so that is waited for."""
        versions = self._path / f"{table_name}.lance" / "_versions"
        deadline = time.monotonic() + _TABLE_CREATION_S
        while True:
            committed = self._remote or any(versions.glob("*.manifest"))
            try:
                return self._db.open_table(table_name)
            except Exception:
                if committed or time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def _ensure_table(self, spec: TableSpec) -> None:
        if self._table_exists(spec.name):
            self._tables[spec.name] = self._open_table(spec.name)
        else:
            try:
                self._tables[spec.name] = self._db.create_table(spec.name, schema=self._build_schema(spec))
            except Exception:
                if not self._table_exists(spec.name):
                    raise
                self._tables[spec.name] = self._open_table(spec.name)

    def _build_schema(self, spec: TableSpec) -> pa.Schema:
        return pa.schema([pa.field(name, arrow_type) for name, arrow_type in _physical_columns(spec)])

    def _vector_sample(self, table_name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """``rows[0]``, with each vector it lacks taken from the first later row that has one.

        A later vector is left out when the column stores a list of another length, which could not be cast to it, and
        any vector when the column stores lists of text.
        """
        tbl = self._tables[table_name]
        tbl.checkout_latest()
        types = {field.name: field.type for field in tbl.schema}
        sample = dict(rows[0])
        for name, vector in _first_vectors(rows).items():
            if name not in types or not _can_become_vector(types[name]):
                continue
            is_text, is_first = pa.types.is_string(types[name].value_type), _is_vector(rows[0].get(name))
            if is_first and not is_text:
                continue
            lengths = [pc.list_value_length(batch.column(name)) for batch in tbl.to_lance().to_batches(columns=[name])]
            if is_text and any(pc.any(pc.greater(length, 0)).as_py() for length in lengths):
                sample.pop(name, None)
            elif not is_first and all(pc.all(pc.equal(length, len(vector))).as_py() is not False for length in lengths):
                sample[name] = vector
        return sample

    def _detect_and_fix_vectors(self, table_name: str, row: dict[str, Any]) -> None:
        upgrades: dict[str, int] = {}

        # Specialize IN PLACE via LanceDB's native column cast. Lance stages
        # the rewritten column as new data files and publishes them with a
        # single atomic manifest commit (a new dataset version) — there is
        # no drop/recreate window. A failure at ANY point before that commit
        # leaves the previous version live, so every committed row stays
        # readable (mirrors the drop-free additive path in ``evolve_schema``).
        # Preservation is at the TABLE level: the directory may retain
        # unreachable staged data files from an aborted rewrite, invisible
        # to readers because no manifest references them.
        def specialize(latest: Any) -> None:
            upgrades.clear()
            for field_obj in latest.schema:
                if _can_become_vector(field_obj.type):
                    val = row.get(field_obj.name)
                    if _is_vector(val):
                        upgrades[field_obj.name] = len(val)
            if upgrades:
                latest.alter_columns(*({"path": name, "data_type": pa.list_(pa.float32(), dim)} for name, dim in sorted(upgrades.items())))

        try:
            self._commit_schema_change(self._tables[table_name], specialize)
        except Exception as exc:
            raise RuntimeError(
                f"vector-schema specialization of table {table_name!r} failed while casting "
                f"column(s) {sorted(upgrades)} to fixed_size_list<float32> with dims {upgrades}; "
                f"the table is preserved unchanged at its last committed version and every "
                f"committed row remains readable"
            ) from exc

        self._vector_dims[table_name] = upgrades
