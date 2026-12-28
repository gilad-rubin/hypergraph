"""SQLite-backed TableStore: ``Table`` and ``HyperTable`` on stdlib ``sqlite3``, no lancedb."""

from __future__ import annotations

import contextlib
import json
import math
import os
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hypergraph.checkpointers.sqlite import SQLITE_BUSY_TIMEOUT_MS, _ensure_wal
from hypergraph.materialization._table_store import RowPredicate, TableStore, _cas_next_row, _physical_columns

if TYPE_CHECKING:
    import pyarrow as pa

_MEMORY = ":memory:"

# A column's kind is spelled as its declared SQLite type, so any process reads it
# back from PRAGMA table_info. Each spelling keeps the affinity the kind needs:
# JSON_TEXT contains TEXT (a plain "JSON" would get NUMERIC affinity and turn the
# text "123" into 123), and BOOLEAN's NUMERIC affinity keeps the stored 0/1.
_DECLARED = {"text": "TEXT", "int": "INTEGER", "real": "REAL", "bool": "BOOLEAN", "blob": "BLOB", "json": "JSON_TEXT"}
_KIND_OF_DECLARED = {declared: kind for kind, declared in _DECLARED.items()}
_KIND_LABEL = {
    "text": "utf8 (str)",
    "int": "int64 (int)",
    "real": "float64 (float or int)",
    "bool": "bool",
    "blob": "large_binary (bytes)",
}
_ACCEPTS: dict[str, Callable[[Any], bool]] = {
    "text": lambda value: isinstance(value, str),
    "int": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "real": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "bool": lambda value: isinstance(value, bool),
    "blob": lambda value: isinstance(value, bytes),
    "any": lambda value: True,  # a column this store did not declare: stored as given
}
_COMPARISONS = {"eq": "=", "ne": "!=", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
_OPERATORS = (*_COMPARISONS, "in")
_WRITE_GENERATION = """COALESCE(NULLIF("_write_gen", ''), 0)"""
# SQLite reaches a row's insertion order through any of these names, unless a
# user column of that name (in any letter case) hides it.
_ROWID_ALIASES = ("rowid", "_rowid_", "oid")
_INT64_MIN, _INT64_MAX = -(2**63), 2**63 - 1
_INT64_WHY = "SQLite integers are 64 bits wide, from -2**63 to 2**63 - 1."


def _q(identifier: str) -> str:
    """A quoted SQL identifier; values never go through here, they are bound."""
    return '"' + identifier.replace('"', '""') + '"'


def _kind(arrow_type: pa.DataType) -> str:
    import pyarrow as pa

    if pa.types.is_boolean(arrow_type):
        return "bool"
    if pa.types.is_integer(arrow_type):
        return "int"
    if pa.types.is_floating(arrow_type):
        return "real"
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return "text"
    if pa.types.is_binary(arrow_type) or pa.types.is_large_binary(arrow_type):
        return "blob"
    return "json"


def _plain(value: Any) -> Any:
    """numpy scalars and arrays as plain Python, without importing numpy."""
    # A numpy value cannot exist unless numpy was imported. The import statement
    # (not the sys.modules entry) waits out another thread's import in progress.
    if sys.modules.get("numpy") is not None:
        import numpy as np

        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, np.generic):
            return value.item()
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return value


def _wide_int(value: Any) -> bool:
    """An int SQLite cannot bind: outside the signed 64-bit range."""
    return isinstance(value, int) and not isinstance(value, bool) and not _INT64_MIN <= value <= _INT64_MAX


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _cell(table: str, column: str, kind: str, value: Any) -> Any:
    """The SQLite value stored for one cell; a value of the wrong type is refused."""
    value = _plain(value)
    if value is None:
        return None
    if kind == "json":
        try:
            return json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"SqliteTableStore cannot store {type(value).__name__} {_short(value)} in column {column!r} of table {table!r}.\n\n"
                f"The column is declared JSON, and the value is not JSON-serializable ({exc}); nothing from this call was written.\n\n"
                f"How to fix: store lists, dicts, str, int, float, bool or None in {column!r}."
            ) from None
    if not _ACCEPTS[kind](value):
        raise TypeError(
            f"SqliteTableStore cannot store {type(value).__name__} {_short(value)} in column {column!r} of table {table!r}.\n\n"
            f"The column is declared {_KIND_LABEL[kind]}; nothing from this call was written.\n\n"
            f"How to fix: write a {_KIND_LABEL[kind]} value to {column!r}, or put this value under a new column name."
        )
    if _wide_int(value):
        raise TypeError(
            f"SqliteTableStore cannot store int {_short(value)} in column {column!r} of table {table!r}.\n\n"
            f"{_INT64_WHY} Nothing from this call was written.\n\n"
            "How to fix: keep the number within the 64-bit range, or store it as a str."
        )
    return value


def _unfilterable(table: str, column: str, op: str, value: Any, why: str, fix: str = "filter with a value of the column's type.") -> TypeError:
    return TypeError(
        f"SqliteTableStore cannot filter column {column!r} of table {table!r} with {op!r} on {type(value).__name__} {_short(value)}.\n\n"
        f"{why}\n\n"
        f"How to fix: {fix}"
    )


def _operand(table: str, column: str, op: str, kind: str, value: Any) -> Any:
    """A predicate value as SQLite compares it to a stored cell."""
    value = _plain(value)
    if kind != "json" and _wide_int(value):
        raise _unfilterable(table, column, op, value, _INT64_WHY, "keep the value within the 64-bit range, or store and filter the number as a str.")
    if value is None or kind != "json":
        return value
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        raise _unfilterable(table, column, op, value, "The column holds JSON, and this value is not JSON-serializable.") from None


def _decode(kind: str, value: Any) -> Any:
    if value is None:
        return None
    if kind == "json":
        return json.loads(value)
    if kind == "bool":
        return bool(value)
    return value


def _check_operators(where: RowPredicate | None) -> None:
    for column, op, _value in where or ():
        if op not in _OPERATORS:
            raise ValueError(
                f"SqliteTableStore cannot filter column {column!r} with operator {op!r}.\n\n"
                f"A row predicate uses one of: {', '.join(_OPERATORS)}.\n\n"
                f"How to fix: express the filter with one of those operators."
            )


def _json_member(value: Any) -> str:
    """One ``in`` list member as strict JSON, so no SQLite build needs JSON5 to read it.

    A NaN is null (a bound NaN is NULL too, so both match nothing), and an
    infinity is 9e999, which SQLite's JSON reader turns back into infinity.
    """
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "null"
        return "9e999" if value > 0 else "-9e999"
    return json.dumps(value)


def _where(table: str, kinds: dict[str, str], where: RowPredicate | None) -> tuple[str, list[Any]] | None:
    """The WHERE clause and its parameters, or None when no row can match.

    A predicate on a column the table does not have matches nothing, as on
    LanceDBStore: HyperTable sends child-table predicates here without knowing
    every child column. A null or empty ``_write_gen`` compares as 0.
    """
    clauses: list[str] = []
    params: list[Any] = []
    for column, op, value in where or ():
        if column not in kinds:
            return None
        kind = kinds[column]
        operand = _WRITE_GENERATION if column == "_write_gen" else _q(column)
        if op != "in":
            clauses.append(f"{operand} {_COMPARISONS[op]} ?")
            params.append(_operand(table, column, op, kind, value))
            continue
        values = [_operand(table, column, op, kind, item) for item in value]
        if not values:
            return None
        if kind == "blob":  # JSON cannot carry bytes
            clauses.append(f"{_q(column)} IN ({', '.join(['?'] * len(values))})")
            params.extend(values)
            continue
        # One parameter however long the list, never SQLite's variable limit.
        for item in values:
            if item is not None and not isinstance(item, (str, int, float)):
                why = "An 'in' list on this column is sent to SQLite as JSON, which carries only str, int, float, bool and None."
                raise _unfilterable(table, column, op, item, why)
        # json_each values carry no text affinity, so a text column gets them as
        # text explicitly: ("txt", "in", [123]) then matches like ("txt", "eq", 123).
        member = "CAST(value AS TEXT)" if kind in ("text", "json") else "value"
        clauses.append(f"{operand} IN (SELECT {member} FROM json_each(?))")
        params.append("[" + ",".join(_json_member(item) for item in values) + "]")
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def _refuse_case_clash(name: str, existing: Any, what: str, table: str | None = None) -> None:
    """Refuse ``name`` when ``existing`` already holds it, exactly or apart from letter case."""
    clash = next((other for other in existing if other.lower() == name.lower()), None)
    if clash is None:
        return
    place = f" in table {table!r}" if table is not None else ""
    if clash == name:
        raise ValueError(
            f"SqliteTableStore cannot create {what} {name!r}{place}: the spec names {what} {name!r} twice.\n\n"
            f"Each {what} needs its own name.\n\n"
            f"How to fix: remove the duplicate {what}, or rename one of them."
        )
    raise ValueError(
        f"SqliteTableStore cannot create {what} {name!r}{place}: {clash!r} already exists.\n\n"
        f"SQLite table and column names ignore letter case, so the two would be one {what}.\n\n"
        f"How to fix: rename one of them so the names differ by more than letter case."
    )


def _rowid_alias(table: str, columns: Any, change: str | None = None) -> str:
    """The name that reaches this table's insertion order: a rowid alias no user column hides.

    ``change`` names the schema change being refused (creating the table, adding
    a column); without it the table already holds all three names.
    """
    taken = {name.lower() for name in columns}
    for alias in _ROWID_ALIASES:
        if alias not in taken:
            return alias
    problem = f"cannot {change}: its columns would include" if change else f"cannot read table {table!r}: its columns include"
    raise ValueError(
        f"SqliteTableStore {problem} rowid, _rowid_ and oid.\n\n"
        "SQLite reaches a row's insertion order through one of those names, and a column of the same name hides it, "
        "so with all three taken the store cannot return rows in the order they were written.\n\n"
        "How to fix: rename one of the three columns."
    )


class SqliteTableStore(TableStore):
    """Tables in one SQLite file (or ``":memory:"``, one database per instance).

    Each Arrow type maps to a SQLite column: bool, integer, floating, string and
    binary types to their native columns; any other type (lists, structs) is
    stored as JSON text and decoded on read. A value of the wrong type for its
    column raises ``TypeError`` and nothing from that call is written. A key that
    is not a column is ignored, as on ``LanceDBStore``. A NaN float reads back as
    ``None``, because SQLite stores NaN as NULL.

    Every write method is one transaction, and ``compare_and_set`` is atomic
    across threads and processes. ``Table.append`` is still a read followed by a write
    inside ``Table``, so it is not atomic here either. Threads share one
    connection behind a lock, so a read waits while this store is writing; a file
    store in WAL mode waits up to 30 s for another process's write.

    No search and no manifests (named indexes and branches fail loudly when used).
    Needs pyarrow, as ``Table`` and ``HyperTable`` already do; never imports lancedb.
    Construction does no I/O; ``open()`` creates the file and its parent directory.
    Call ``close()`` when done.
    """

    thread_safe = True

    def __init__(self, path: str | os.PathLike[str] = _MEMORY) -> None:
        self._path = os.fspath(path)
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self._lock = threading.RLock()

    def close(self) -> None:
        """Close the connection. Idempotent; the store cannot be used afterwards."""
        with self._lock:
            self._closed = True
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # --- connection and transactions ---

    def _connection(self, *, create: bool) -> sqlite3.Connection | None:
        """The store's one connection, or None for a read of a file not created yet."""
        if self._closed:
            raise RuntimeError(
                f"SqliteTableStore({self._path!r}) is closed.\n\n"
                "close() released its connection, so it cannot read or write any more.\n\n"
                "How to fix: create a new SqliteTableStore for the same path."
            )
        if self._conn is None:
            on_disk = self._path != _MEMORY
            if on_disk and not create and not os.path.exists(self._path):
                return None
            if on_disk:
                Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
            try:
                conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
                if on_disk:
                    _ensure_wal(conn)
            except BaseException:
                conn.close()
                raise
            self._conn = conn
        return self._conn

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection | None]:
        with self._lock:
            yield self._connection(create=False)

    @contextlib.contextmanager
    def _writing(self, *, create: bool = False) -> Iterator[sqlite3.Connection | None]:
        """One write transaction: the store lock, BEGIN IMMEDIATE before any read
        that decides the write, COMMIT on normal exit, ROLLBACK on any exception."""
        with self._lock:
            db = self._connection(create=create)
            if db is None:
                yield None
                return
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        db.execute("ROLLBACK")
                raise

    # --- schema ---

    @staticmethod
    def _columns(db: sqlite3.Connection | None, table: str) -> dict[str, str] | None:
        """Column name -> kind for a table with exactly this name, or None."""
        if db is None or db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
            return None
        return {row[1]: _KIND_OF_DECLARED.get(row[2], "any") for row in db.execute(f"PRAGMA table_info({_q(table)})")}

    def open(self, spec: Any, children: list[Any]) -> dict[str, list[str]]:
        opened: dict[str, list[str]] = {}
        with self._writing(create=True) as db:
            assert db is not None  # create=True always connects
            for table in (spec, *children):
                kinds = self._columns(db, table.name)
                if kinds is None:
                    kinds = self._create(db, table)
                opened[table.name] = list(kinds)
        return opened

    def _create(self, db: sqlite3.Connection, spec: Any) -> dict[str, str]:
        if spec.name.lower().startswith("sqlite_"):
            raise ValueError(
                f"SqliteTableStore cannot create table {spec.name!r}.\n\n"
                "SQLite reserves every table name that starts with 'sqlite_' for itself.\n\n"
                "How to fix: give the table a name that does not start with 'sqlite_' "
                "(a Table is named after its identity column without '_id')."
            )
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        _refuse_case_clash(spec.name, tables, "table")
        kinds: dict[str, str] = {}
        for name, arrow_type in _physical_columns(spec):
            _refuse_case_clash(name, kinds, "column", spec.name)
            kinds[name] = _kind(arrow_type)
        _rowid_alias(spec.name, kinds, f"create table {spec.name!r}")
        declared = ", ".join(f"{_q(name)} {_DECLARED[kind]}" for name, kind in kinds.items())
        db.execute(f"CREATE TABLE {_q(spec.name)} ({declared})")
        return kinds

    def column_names(self, table_name: str) -> list[str]:
        with self._reading() as db:
            return list(self._columns(db, table_name) or ())

    def evolve_schema(self, table_name: str, new_columns: dict[str, pa.DataType]) -> list[str]:
        with self._writing() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                raise KeyError(f"table {table_name!r} is not open; call open() before evolve_schema()")
            return list(self._add_columns(db, table_name, kinds, new_columns))

    def _add_columns(self, db: sqlite3.Connection, table: str, kinds: dict[str, str], new_columns: dict[str, pa.DataType]) -> dict[str, str]:
        """Add the columns the table lacks; one it already holds is skipped."""
        kinds = dict(kinds)
        for name, arrow_type in new_columns.items():
            if name in kinds:
                continue
            _refuse_case_clash(name, kinds, "column", table)
            _rowid_alias(table, [*kinds, name], f"add column {name!r} to table {table!r}")
            kinds[name] = _kind(arrow_type)
            db.execute(f"ALTER TABLE {_q(table)} ADD COLUMN {_q(name)} {_DECLARED[kinds[name]]}")
        return kinds

    # --- reads ---

    def count(self, table_name: str) -> int:
        with self._reading() as db:
            if db is None or self._columns(db, table_name) is None:
                return 0
            return int(db.execute(f"SELECT COUNT(*) FROM {_q(table_name)}").fetchone()[0])

    def read_rows(
        self, table_name: str, where: RowPredicate | None = None, *, limit: int | None = None, columns: list[str] | None = None
    ) -> list[dict[str, Any]]:
        _check_operators(where)
        with self._reading() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                return []
            fetch = self._projection(table_name, kinds, columns)
            clause = _where(table_name, kinds, where)
            if clause is None:
                return []
            sql_where, params = clause
            sql = f"SELECT {self._select_list(fetch)} FROM {_q(table_name)}{sql_where} ORDER BY {_rowid_alias(table_name, kinds)}"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            return [self._row(fetch, kinds, values) for values in db.execute(sql, params)]

    def read_one(self, table_name: str, identity_column: str, identity_value: Any, *, columns: list[str] | None = None) -> dict[str, Any] | None:
        with self._reading() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                return None
            return self._newest(db, table_name, kinds, identity_column, identity_value, columns)

    def _newest(
        self, db: sqlite3.Connection, table: str, kinds: dict[str, str], identity_column: str, identity_value: Any, columns: list[str] | None
    ) -> dict[str, Any] | None:
        """The highest-generation row for an identity; a tie goes to the first written, as on LanceDBStore."""
        fetch = self._projection(table, kinds, columns)
        clause = _where(table, kinds, [(identity_column, "eq", identity_value)])
        if clause is None:
            return None
        sql_where, params = clause
        rowid = _rowid_alias(table, kinds)
        order = f" ORDER BY {_WRITE_GENERATION} DESC, {rowid}" if "_write_gen" in kinds else f" ORDER BY {rowid}"
        found = db.execute(f"SELECT {self._select_list(fetch)} FROM {_q(table)}{sql_where}{order} LIMIT 1", params).fetchone()
        return None if found is None else self._row(fetch, kinds, found)

    def max_write_gen(self, table_name: str) -> int:
        with self._reading() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                return 0
            return self._max_write_gen(db, table_name, kinds)

    @staticmethod
    def _max_write_gen(db: sqlite3.Connection, table: str, kinds: dict[str, str]) -> int:
        if "_write_gen" not in kinds:
            return 0
        return int(db.execute(f"SELECT COALESCE(MAX({_WRITE_GENERATION}), 0) FROM {_q(table)}").fetchone()[0])

    @staticmethod
    def _projection(table: str, kinds: dict[str, str], columns: list[str] | None) -> list[str]:
        if columns is None:
            return list(kinds)
        unknown = [name for name in columns if name not in kinds]
        if unknown:
            raise KeyError(f"read requested unknown column(s) {unknown} on table {table!r}; available columns: {sorted(kinds)}")
        return list(dict.fromkeys(columns))

    @staticmethod
    def _select_list(fetch: list[str]) -> str:
        return ", ".join(_q(name) for name in fetch) or "1"

    @staticmethod
    def _row(fetch: list[str], kinds: dict[str, str], values: Any) -> dict[str, Any]:
        if not fetch:  # an empty projection selected the constant 1
            return {}
        return {name: _decode(kinds[name], value) for name, value in zip(fetch, values, strict=True)}

    # --- writes ---

    def write_rows(self, table_name: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        with self._writing() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                raise KeyError(f"table {table_name!r} is not open; call open() before write_rows()")
            self._insert(db, table_name, kinds, rows)

    @staticmethod
    def _insert(db: sqlite3.Connection, table: str, kinds: dict[str, str], rows: list[dict[str, Any]]) -> None:
        """Insert every row with every column; a missing key is NULL, a non-column key is ignored."""
        names = list(kinds)
        params = [tuple(_cell(table, name, kinds[name], row.get(name)) for name in names) for row in rows]
        db.executemany(
            f"INSERT INTO {_q(table)} ({', '.join(_q(name) for name in names)}) VALUES ({', '.join(['?'] * len(names))})",
            params,
        )

    def delete_rows(self, table_name: str, where: RowPredicate) -> int:
        _check_operators(where)
        with self._writing() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                return 0
            clause = _where(table_name, kinds, where)
            if clause is None:
                return 0
            sql_where, params = clause
            return int(db.execute(f"DELETE FROM {_q(table_name)}{sql_where}", params).rowcount)

    def compare_and_set(
        self,
        table_name: str,
        identity_column: str,
        identity_value: Any,
        expected: dict[str, Any],
        changes: dict[str, Any],
        new_columns: dict[str, pa.DataType],
    ) -> bool:
        """Compare, evolve, write and drop older generations in one transaction."""
        with self._writing() as db:
            kinds = self._columns(db, table_name)
            if db is None or kinds is None:
                return False
            existing = self._newest(db, table_name, kinds, identity_column, identity_value, None)
            write_gen = self._max_write_gen(db, table_name, kinds) + 1
            row = _cas_next_row(existing, expected, changes, write_gen)
            if row is None:
                return False
            if new_columns:
                kinds = self._add_columns(db, table_name, kinds, new_columns)
            self._insert(db, table_name, kinds, [row])
            clause = _where(table_name, kinds, [(identity_column, "eq", identity_value), ("_write_gen", "lt", write_gen)])
            if clause is not None:
                db.execute(f"DELETE FROM {_q(table_name)}{clause[0]}", clause[1])
            return True

    def update_matched(
        self,
        table_name: str,
        identity_column: str,
        changes: Mapping[Any, Mapping[str, Any]],
        new_columns: Mapping[str, pa.DataType],
    ) -> list[Any]:
        """Look up, evolve and update cells in place in one transaction, so a refused value undoes the whole call.

        A subclass that overrides ``write_rows`` or ``delete_rows`` gets the default, which writes through them.
        """
        if type(self).write_rows is not SqliteTableStore.write_rows or type(self).delete_rows is not SqliteTableStore.delete_rows:
            return super().update_matched(table_name, identity_column, changes, new_columns)
        if not changes:
            return []
        with self._writing() as db:
            kinds = self._columns(db, table_name)
            clause = None if kinds is None else _where(table_name, kinds, [(identity_column, "in", list(changes))])
            if db is None or kinds is None or clause is None:
                return list(changes)
            sql_where, params = clause
            rowid = _rowid_alias(table_name, kinds)
            newest_first = f"{_WRITE_GENERATION} DESC, {rowid}" if "_write_gen" in kinds else rowid
            newest: dict[str, int] = {}
            superseded: list[tuple[int]] = []
            for identity, row_id in db.execute(
                f"SELECT {_q(identity_column)}, {rowid} FROM {_q(table_name)}{sql_where} ORDER BY {newest_first}", params
            ):
                if newest.setdefault(str(identity), row_id) != row_id:
                    superseded.append((row_id,))
            missing = [identity for identity in changes if str(identity) not in newest]
            if missing:
                return missing
            kinds = self._add_columns(db, table_name, kinds, dict(new_columns))
            rowid = _rowid_alias(table_name, kinds)
            for identity, row_changes in changes.items():
                names = [name for name in row_changes if name in kinds]
                if names:
                    assignments = ", ".join(f"{_q(name)} = ?" for name in names)
                    cells = [_cell(table_name, name, kinds[name], row_changes[name]) for name in names]
                    db.execute(f"UPDATE {_q(table_name)} SET {assignments} WHERE {rowid} = ?", [*cells, newest[str(identity)]])
            db.executemany(f"DELETE FROM {_q(table_name)} WHERE {rowid} = ?", superseded)
            return []
