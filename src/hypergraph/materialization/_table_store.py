"""Storage interface for HyperTable — decouples table logic from any database."""

from __future__ import annotations

import hashlib
import json
import sys
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

if TYPE_CHECKING:
    import pyarrow as pa

    from hypergraph.materialization._history import TableHistory
    from hypergraph.materialization._schema import TableSpec

RowOperator = Literal["eq", "ne", "lt", "lte", "gt", "gte", "in"]
RowPredicate = Sequence[tuple[str, RowOperator, Any]]

_PHYSICAL_ROLES = ("identity", "parent_link", "source", "derived", "internal")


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


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _physical_columns(spec: Any) -> list[tuple[str, pa.DataType]]:
    """The columns ``open()`` creates for a new table, with their Arrow types.

    Every shipped store builds a new table from this one list, so no two stores
    disagree about which columns exist before the first write. ``answer``
    columns are left out: schema evolution adds them when the first answer
    arrives, and so are the columns no row holds. A column with no declared type
    is ``int64`` for ``_write_gen`` and ``utf8`` otherwise.
    """
    import pyarrow as pa

    columns: list[tuple[str, pa.DataType]] = []
    for col in spec.columns:
        if col.role not in _PHYSICAL_ROLES or not col.stored:
            continue
        default = pa.int64() if col.role == "internal" and col.name == "_write_gen" else pa.utf8()
        columns.append((col.name, col.arrow_type or default))
    return columns


def _cas_next_row(existing: dict[str, Any] | None, expected: dict[str, Any], changes: dict[str, Any], write_gen: int) -> dict[str, Any] | None:
    """The row a compare-and-set writes, or ``None`` when the comparison fails.

    ``existing`` is the newest stored row for the identity. Every ``expected``
    name must be a column of it holding an equal normalized value. The new row
    is the existing row with ``changes`` applied, every value normalized, a
    fresh ``_row_fingerprint`` over the public columns, and ``write_gen`` as its
    generation. A store calls this inside its own serialized section, so the
    comparison and the write stay one operation.
    """
    from hypergraph.materialization._provenance import normalize_value
    from hypergraph.materialization._schema import is_internal_column

    if existing is None or any(name not in existing or normalize_value(existing[name]) != normalize_value(value) for name, value in expected.items()):
        return None
    row = {name: normalize_value(value) for name, value in existing.items()}
    row.update({name: normalize_value(value) for name, value in changes.items()})
    public_row = {name: value for name, value in row.items() if not is_internal_column(name)}
    payload = json.dumps(public_row, sort_keys=True, default=repr).encode()
    row["_row_fingerprint"] = hashlib.sha256(payload).hexdigest()
    row["_write_gen"] = write_gen
    return row


class TableStore(ABC):
    """Abstract storage backend for HyperTable."""

    thread_safe: ClassVar[bool] = False
    """May this store's methods be called from arbitrary threads?

    ``False`` (the default): the store may keep thread-affine state — a
    sqlite3 connection, an unsynchronized cache — and HyperTable performs all
    store IO inline on the calling thread, exactly as before this flag existed.

    ``True``: the store guarantees its methods are safe to invoke from
    changing worker threads. One write operation still issues its store calls
    one at a time, but separate concurrent operations may overlap, and
    ``open()`` may run on a different thread than later calls. An
    async-runner HyperTable uses the guarantee to run write-plan store IO off
    the event loop, so a slow synchronous store client (boto3, a REST SDK)
    cannot stall every other coroutine in the process.
    """

    @abstractmethod
    def open(self, spec: Any, children: list[Any]) -> dict[str, list[str]]:
        """Ensure physical tables exist. Returns {table_name: [column_names]}."""

    @abstractmethod
    def count(self, table_name: str) -> int:
        """Return physical row count for a table."""

    @abstractmethod
    def read_rows(
        self,
        table_name: str,
        where: RowPredicate | None = None,
        *,
        limit: int | None = None,
        columns: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read rows, optionally filtered by a row predicate.

        ``columns`` projects the result to just those column names — a metadata
        read never has to drag a ``large_binary`` blob column off disk. ``None``
        (the default) returns every column, so existing callers are unaffected.

        A subclass gets projection FOR FREE: it may fetch full rows and hand
        them to ``TableStore._project_rows(rows, columns)``, which drops the
        unwanted keys. A store that can push projection down to its backend
        (e.g. LanceDB) overrides this for the real on-disk I/O saving. Either
        way the observable contract is identical, and the conformance harness
        checks it against both.
        """

    @abstractmethod
    def read_one(
        self,
        table_name: str,
        identity_column: str,
        identity_value: Any,
        *,
        columns: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Read one row by identity, returning the newest generation when duplicated.

        ``columns`` projects the result exactly as in ``read_rows``. The identity
        column is always retrievable regardless of the projection list (the
        dedup-by-generation logic and the caller both rely on it).
        """

    @abstractmethod
    def write_rows(self, table_name: str, rows: list[dict[str, Any]]) -> None:
        """Append or upsert rows into the physical table."""

    @abstractmethod
    def delete_rows(self, table_name: str, where: RowPredicate) -> int:
        """Delete rows matching a predicate and return the physical count deleted."""

    @abstractmethod
    def max_write_gen(self, table_name: str) -> int:
        """Return the highest write generation currently persisted."""

    def compare_and_set(
        self,
        table_name: str,
        identity_column: str,
        identity_value: Any,
        expected: dict[str, Any],
        changes: dict[str, Any],
        new_columns: dict[str, pa.DataType],
    ) -> bool:
        """Atomically update one row when all expected values match.

        The comparison and mutation must be one backend-serialized operation,
        including schema evolution and allocation of a unique ``_write_gen``.
        Implementations that cannot provide that guarantee must leave this
        method unsupported; a check-then-write fallback would violate the
        contract.
        """
        raise NotImplementedError(f"{type(self).__name__} does not support atomic compare_and_set")

    def update_matched(
        self,
        table_name: str,
        identity_column: str,
        changes: Mapping[Any, Mapping[str, Any]],
        new_columns: Mapping[str, pa.DataType],
    ) -> list[Any]:
        """Return identities with no stored row. If any, nothing was written.

        ``changes`` maps each identity to the new values of that row's named columns, never its identity or an internal
        column. ``new_columns`` gives the Arrow type of each named column the table lacks. An implementation:

        - never inserts, and returns the identities without a stored row in input order. If there is one, neither a
          value nor the schema changed;
        - keeps the value of a column a row does not name, ``_row_fingerprint`` included; an explicit ``None`` clears it;
        - starts from each row's newest generation, and every newest-generation read shows the change. It may keep
          ``_write_gen`` or raise it.

        This default reads the whole stored rows, writes them again at a new generation through ``write_rows`` and
        deletes the older ones through ``delete_rows``, so it works on any store. Override it when the backend can
        update cells in place.
        """
        from hypergraph.materialization._commit import _key_lookups, dedup_rows
        from hypergraph.materialization._provenance import normalize_value

        lookups = list(_key_lookups([{identity_column: identity} for identity in changes], (identity_column,)))
        stored = [row for lookup in lookups for row in self.read_rows(table_name, cast(RowPredicate, lookup))]
        newest = {str(row[identity_column]): row for row in dedup_rows(stored, identity_column)}
        missing = [identity for identity in changes if str(identity) not in newest]
        if missing or not changes:
            return missing
        if new_columns:
            self.evolve_schema(table_name, dict(new_columns))
        write_gen = self.max_write_gen(table_name) + 1
        updated = []
        for identity, row_changes in changes.items():
            row = {name: normalize_value(value) for name, value in newest[str(identity)].items()}
            updated.append({**row, **row_changes, "_write_gen": write_gen})
        self.write_rows(table_name, updated)
        for lookup in lookups:
            self.delete_rows(table_name, cast(RowPredicate, [*lookup, ("_write_gen", "lt", write_gen)]))
        return []

    @abstractmethod
    def evolve_schema(self, table_name: str, new_columns: dict[str, pa.DataType]) -> list[str]:
        """Add columns and return the table's column names.

        ``new_columns`` maps column name to a pyarrow ``DataType``. Arrow is the
        intermediate type system: stores map Arrow to their native format (or
        ignore types when schemaless). No store performs Python-to-Arrow
        conversion — the HyperTable layer does it once before calling here.

        Evolving a column the physical schema ALREADY holds must be a no-op for
        that column, not an error. HyperTable decides a metadata column is "new"
        without always knowing the physical schema (e.g. it re-derives that set
        from an empty table after every row is deleted), so it can ask to add a
        column that already exists. A conforming store skips such columns and
        returns the current column names; it never appends a duplicate field.
        The conformance harness asserts this idempotence.
        """

    def column_names(self, table_name: str) -> list[str]:
        """The physical column names of a table, ``[]`` when it does not exist yet.

        This is the schema-consultation seam: HyperTable's metadata evolution asks
        the store what columns physically exist rather than inferring the set by
        sampling a row — a sample is empty exactly when the table has been emptied,
        which is when inference goes wrong. A store that cannot introspect its
        schema may leave this default (``[]``); it is then protected by
        ``evolve_schema`` idempotence instead. Stores that track a schema override
        this to return it.
        """
        return []

    def column_type(self, table_name: str, column: str) -> pa.DataType | None:
        """The Arrow type a stored column is declared with, rows or none. ``None``: no such table or column, or, as this
        default says, the store does not know. HyperTable asks it how a child table keeps its identities."""
        return None

    def history(self, root: TableSpec) -> TableHistory | None:
        """Where this store keeps every version of ``root``'s rows and its child tables' rows.

        ``None``, as this default says, when the store keeps no history: ``as_table(..., keep_history=True)`` is then
        refused. A store that returns one must also refuse its own row and schema writes to a table with history.
        """
        return None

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
        """Search is optional because not every TableStore is a retrieval adapter.

        Implementations run a vector search on ``vector_column`` with ``where``
        applied as a pre-filter, and include a ``_distance`` field per hit.
        """
        raise NotImplementedError("This store does not support search")

    def save_manifest(self, table_name: str, manifest: dict[str, Any]) -> None:
        """Persist table metadata when the backend supports manifests.

        Manifests are OPTIONAL: a store that never uses named indexes never
        touches them and can leave this base no-op in place. The loud failure
        for a store that *does* get asked to persist an index lives at the call
        site (``HyperTable.create_index`` checks ``supports_manifests`` and
        raises, naming the store and this method) so it fires exactly when the
        capability is used — not silently at ``list_indexes``-returns-nothing.
        """
        return None

    def load_manifest(self, table_name: str) -> dict[str, Any] | None:
        """Load table metadata when the backend supports manifests."""
        return None

    def supports_manifests(self) -> bool:
        """True when the store overrides the manifest hooks (index persistence).

        A store must implement both ``save_manifest`` and ``load_manifest`` to
        support named indexes; the base no-ops do not count.
        """
        return type(self).save_manifest is not TableStore.save_manifest and type(self).load_manifest is not TableStore.load_manifest

    def supports_column_projection(self) -> bool:
        """Whether ``read_rows``/``read_one`` accept the ``columns=`` kwarg.

        A store advertises support only when BOTH read methods carry a
        ``columns`` parameter. This lets a caller (HyperTable's metadata-only
        reads) push a projection down to conforming stores while staying
        compatible with older external stores whose ``read_rows`` predates the
        kwarg — they are simply never handed ``columns``. Checked by signature,
        so a store implements projection just by accepting the parameter; no
        registration step.
        """
        import inspect

        for name in ("read_rows", "read_one"):
            try:
                params = inspect.signature(getattr(self, name)).parameters
            except (TypeError, ValueError):
                return False
            if "columns" not in params:
                return False
        return True

    def _read_projected(
        self,
        table_name: str,
        where: RowPredicate | None = None,
        *,
        limit: int | None = None,
        columns: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """``read_rows`` with a projection on any store: one that predates ``columns=`` is never handed it."""
        if columns is None or not self.supports_column_projection():
            return self._project_rows(self.read_rows(table_name, where, limit=limit), columns)
        return self.read_rows(table_name, where, limit=limit, columns=columns)

    @staticmethod
    def _project_rows(rows: list[dict[str, Any]], columns: list[str] | None) -> list[dict[str, Any]]:
        """Post-filter full rows to ``columns`` (the base-class projection default).

        A store that cannot push projection into its backend fetches full rows
        and calls this — the observable result matches a native projection. When
        ``columns`` is ``None`` the rows pass through untouched. Keys requested
        but absent from a row are silently omitted (mirrors a native projection
        of a null-valued column), so callers must not treat a missing key as an
        error here; the loud "unknown column" check belongs at the backend that
        actually knows its schema.
        """
        if columns is None:
            return rows
        wanted = set(columns)
        return [{k: v for k, v in row.items() if k in wanted} for row in rows]


def validate_store(store: Any) -> TableStore:
    """Validate that an external store satisfies the concrete HyperTable seam."""

    if not isinstance(store, TableStore):
        raise TypeError(f"store must subclass TableStore, got {type(store).__name__}")

    from hypergraph.materialization._schema import ColumnSpec, TableSpec

    spec = TableSpec(
        name="__validate_store",
        identity="id",
        columns=[ColumnSpec("id", role="identity"), ColumnSpec("_write_gen", role="internal")],
    )
    store.open(spec, [])
    return store
