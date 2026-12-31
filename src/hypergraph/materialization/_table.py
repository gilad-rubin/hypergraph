"""A durable typed table with no derivation graph."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from hypergraph.materialization._commit import _as_predicate, _key_lookups, read_newest_rows
from hypergraph.materialization._provenance import normalize_value
from hypergraph.materialization._schema import (
    ColumnSpec,
    TableSpec,
    check_public_columns,
    is_internal_column,
    python_type_to_arrow,
    require_public_changes,
    require_row_identity,
)
from hypergraph.materialization._table_store import TableStore
from hypergraph.materialization._types import RowReceipt, RowStatus, TableReceipt, WriteOutcome


def _predicate(where: Any) -> list[tuple[str, str, Any]]:
    if where is None:
        return []
    if isinstance(where, dict):
        return [(name, "eq", value) for name, value in where.items()]
    return list(where)


def _column_type(values: list[Any]) -> Any:
    """The Arrow type of a new column holding ``values``: its first value's, and for lists their first item's.

    Lists of numbers are lists of float when any of them holds one, else lists of int. All None is text.
    """
    first = next((value for value in values if value is not None), None)
    if not isinstance(first, list):
        return python_type_to_arrow(str if first is None else type(first))
    lists = [value for value in values if isinstance(value, list)]
    first_item = next((item for value in lists for item in value if item is not None), None)
    if isinstance(first_item, bool):
        return python_type_to_arrow(list[bool])
    if isinstance(first_item, (int, float)):
        has_float = any(isinstance(item, float) for value in lists for item in value)
        return python_type_to_arrow(list[float] if has_float else list[int])
    return python_type_to_arrow(list)


class Table:
    """A durable append-only fact table: identity, store, and schema evolution."""

    def __init__(self, *, identity: str, store: TableStore) -> None:
        if not isinstance(store, TableStore):
            raise TypeError(
                "Table store must implement TableStore.\n\n"
                f"Received: {type(store).__name__}\n\n"
                "How to fix: pass LanceDBStore(...), SqliteTableStore(...), or a validated TableStore subclass."
            )
        self._identity = identity
        self._store = store
        self._spec = TableSpec(
            name=identity.replace("_id", ""),
            identity=identity,
            columns=[
                ColumnSpec(identity, role="identity", arrow_type=python_type_to_arrow(str)),
                ColumnSpec("_row_fingerprint", role="internal", arrow_type=python_type_to_arrow(str)),
                ColumnSpec("_write_gen", role="internal", arrow_type=python_type_to_arrow(int)),
                ColumnSpec("_status", role="internal", arrow_type=python_type_to_arrow(str)),
                ColumnSpec("_error", role="internal", arrow_type=python_type_to_arrow(str)),
                ColumnSpec("_question", role="internal", arrow_type=python_type_to_arrow(str)),
            ],
        )
        self._store.open(self._spec, [])

    @property
    def identity(self) -> str:
        return self._identity

    @property
    def table_name(self) -> str:
        return self._spec.name

    @staticmethod
    def _items(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], bool]:
        if args and isinstance(args[0], list):
            return args[0], False
        if kwargs:
            return [kwargs], True
        raise ValueError(
            "Table.append() requires one keyword row or a list of row dictionaries.\n\n"
            "Received no row values.\n\n"
            "How to fix: call append(item_id='i-1', ...) or append([{'item_id': 'i-1', ...}])."
        )

    def _evolve(self, items: list[dict[str, Any]]) -> None:
        additions = self._new_columns(items)
        if additions:
            self._store.evolve_schema(self.table_name, additions)

    def _new_columns(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """The type of each column in ``items`` that the table lacks."""
        known = {self._identity, *self._store.column_names(self.table_name)}
        values: dict[str, list[Any]] = {}
        for item in items:
            for name, value in item.items():
                if name not in known:
                    values.setdefault(name, []).append(value)
        return {name: _column_type(column) for name, column in values.items()}

    def append(self, *args: Any, **kwargs: Any) -> RowReceipt | TableReceipt:
        """Append in one write the rows whose identities are absent; one already stored, or earlier in the list, is skipped."""
        items, single = self._items(*args, **kwargs)
        items = require_row_identity("Table.append()", self._identity, items)
        present = {
            row[self._identity]
            for lookup in _key_lookups(items, (self._identity,))
            for row in self._store._read_projected(self.table_name, _as_predicate(lookup), columns=[self._identity])
        }
        accepted: list[dict[str, Any]] = []
        receipts: list[RowReceipt] = []
        for item in items:
            identity_value = item[self._identity]
            outcome = WriteOutcome.SKIPPED if identity_value in present else WriteOutcome.INSERTED
            receipts.append(RowReceipt(str(identity_value), outcome, RowStatus.COMPLETE))
            if outcome is WriteOutcome.INSERTED:
                present.add(identity_value)
                accepted.append(item)
        if accepted:
            write_gen = self._store.max_write_gen(self.table_name) + 1
            rows = []
            for item in accepted:
                payload = json.dumps(item, sort_keys=True, default=repr).encode()
                internal = {
                    "_row_fingerprint": hashlib.sha256(payload).hexdigest(),
                    "_write_gen": write_gen,
                    "_status": "complete",
                    "_error": None,
                    "_question": None,
                }
                rows.append({**item, **internal})
            self._evolve(accepted)
            self._store.write_rows(self.table_name, rows)
        return receipts[0] if single else TableReceipt(tuple(receipts))

    def update(self, identity_value: str, **changes: Any) -> RowReceipt:
        """Change the named columns of one stored row; ``KeyError`` when it is not stored."""
        return self.update_many({identity_value: changes}).receipts[0]

    def update_many(self, changes: Mapping[str, Mapping[str, Any]]) -> TableReceipt:
        """Change stored rows in one write: ``changes`` maps each identity to that row's new column values.

        A column left out of a row's changes keeps its value, and an explicit ``None`` clears it. When any identity
        is not stored, one ``KeyError`` names them all and nothing is written.
        """
        require_public_changes("A Table update", self._identity, {name for row in changes.values() for name in row})
        if not changes:
            return TableReceipt(())
        normalized = {identity: {name: normalize_value(value) for name, value in row.items()} for identity, row in changes.items()}
        new_columns = self._new_columns(list(normalized.values()))
        missing = self._store.update_matched(self.table_name, self._identity, normalized, new_columns)
        if missing:
            raise KeyError(
                "Table row does not exist.\n\n"
                f"Identity: {', '.join(repr(identity) for identity in missing)}\n\n"
                "Nothing from this call was written.\n\n"
                "How to fix: append the row before updating it, or use an existing identity."
            )
        return TableReceipt(tuple(RowReceipt(str(identity), WriteOutcome.UPDATED, RowStatus.COMPLETE) for identity in changes))

    def compare_and_set(self, identity_value: str, expected: dict[str, Any] | None = None, **changes: Any) -> bool:
        """Atomically apply ``changes`` when the row matches ``expected``.

        The store, rather than this wrapper, owns the compare-and-write critical
        section. Unsupported stores therefore fail loudly instead of silently
        degrading to a racy read followed by a write.
        """
        require_public_changes("Table.compare_and_set()", self._identity, changes)
        normalized_changes = {name: normalize_value(value) for name, value in changes.items()}
        new_columns = self._new_columns([normalized_changes])
        return self._store.compare_and_set(
            self.table_name,
            self._identity,
            identity_value,
            expected or {},
            normalized_changes,
            new_columns,
        )

    def delete(self, identity_value: str) -> None:
        self._store.delete_rows(self.table_name, [(self._identity, "eq", identity_value)])

    def get(self, identity_value: str) -> dict[str, Any] | None:
        row = self._store.read_one(self.table_name, self._identity, identity_value)
        if row is None:
            return None
        return {name: normalize_value(value) for name, value in row.items() if not is_internal_column(name)}

    def rows(self, where: Any = None, *, limit: int | None = None, columns: list[str] | None = None) -> list[dict[str, Any]]:
        """Stored rows matching ``where``; ``columns`` reads and returns only those columns."""
        columns = check_public_columns(columns)
        rows = read_newest_rows(self._store, self.table_name, (self._identity,), _predicate(where), limit=limit, columns=columns)
        public = [{name: normalize_value(value) for name, value in row.items() if not is_internal_column(name)} for row in rows]
        return self._store._project_rows(public, columns)

    def count(self) -> int:
        return len(self.rows(columns=[self._identity]))
