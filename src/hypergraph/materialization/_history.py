"""Every version of every row, for a HyperTable with ``keep_history=True``.

Two numbers count a root table's commits, its child tables' included.
``revision`` moves on every commit and lands in ``_write_gen``: a write compares
it to learn whether the row it read is still the newest. ``version`` moves only
when a reader would see a difference, in a public value or a ``RowStatus``, and
lands in ``_history_version``: ``as_of=`` and ``versions()`` are spelled in it.

A write plan reads as it always does, and ``HistoryCommitter`` holds back what
it writes. One commit then publishes a root row with all its child rows, or
nothing at all. ``TableHistory`` is the store's half: it applies a
``StagedChange`` in one transaction and answers the two history reads.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from hypergraph.materialization._commit import ChildGenerations, DeclaredColumns, RowKey, TableCommitter
from hypergraph.materialization._fingerprint import recorded_values
from hypergraph.materialization._schema import (
    HISTORY_VERSION_COLUMN,
    PARENT_LINK_COLUMN,
    TableSpec,
    gate_output_names,
    is_internal_column,
    is_reserved_name,
)
from hypergraph.materialization._table_store import RowPredicate, TableStore
from hypergraph.materialization._types import RowStatus

if TYPE_CHECKING:
    import pyarrow as pa


@dataclass(frozen=True, slots=True)
class Head:
    """Where a root table's two counters stand; both start at 0."""

    revision: int
    version: int


@dataclass(frozen=True, slots=True)
class RowChange:
    """One row as a commit leaves it: ``row`` under ``key``, or ``None`` to remove it.

    ``key`` follows ``key_columns``: the identity, after the parent's identity for a child row.
    """

    table: TableSpec
    key: tuple[object, ...]
    row: Mapping[str, object] | None


@dataclass(frozen=True, slots=True)
class StagedChange:
    """What one commit publishes. ``seen`` is the revision before the plan's first read of these rows.

    ``new_columns`` holds the columns to add by table name, beyond those the graph declares.
    """

    seen: int
    rows: tuple[RowChange, ...]
    new_columns: Mapping[str, Mapping[str, pa.DataType]]

    @property
    def parents(self) -> tuple[object, ...]:
        """The root identities this change touches, in its rows or in their child rows."""
        return tuple(dict.fromkeys(change.key[0] for change in self.rows))


class RowEffect(Enum):
    """What a commit does to one stored row."""

    NONE = "none"
    STAMP = "stamp"
    """Only columns HyperTable keeps for itself differ: the revision moves and no version is made."""
    VERSION = "version"


class TableHistory(ABC):
    """One root table's history in a store, with its child tables'. ``TableStore.history`` returns it."""

    @abstractmethod
    def open(self) -> None:
        """Create the tables and their history when the root table is new; otherwise only check them.

        Refused with ``ValueError``, before anything is written: a table that holds rows without history, one that
        belongs to another root table, one whose stored ``key_columns`` differ from the declared ones, and a stored
        column whose type differs from the declared one.
        A child table or a column that an existing store lacks is left for the first commit to add.
        """

    @abstractmethod
    def head(self) -> Head:
        """The newest committed revision and version."""

    @abstractmethod
    def reading(self) -> AbstractContextManager[None]:
        """Every read inside sees one committed state. Nested, it is the outer one's state."""

    @abstractmethod
    def commit(self, change: StagedChange) -> Head:
        """Apply ``change`` in one transaction and return the new head.

        Raises ``StaleRowError``, writing nothing, when a commit after ``change.seen`` touched one of
        ``change.parents``: its row or any child row, in any table of this root, added, changed or removed.
        ``row_effect`` says what each row change is. A removed root row takes the child rows below it along, in every
        table registered to this root. When no row changes, the head stays where it is.
        """

    @abstractmethod
    def rows(
        self, table: TableSpec, as_of: int, where: RowPredicate, *, limit: int | None = None, columns: list[str] | None = None
    ) -> list[dict[str, object]]:
        """The stored rows of ``table`` as version ``as_of`` left them, in key order. ``limit`` counts rows."""

    @abstractmethod
    def versions(
        self, table: TableSpec, where: RowPredicate, *, since: int = 0, limit: int | None = None, columns: list[str] | None = None
    ) -> list[dict[str, object]]:
        """The matching row versions after ``since``, in (version, key) order, removals included.

        ``limit`` counts distinct versions, and each comes whole. A removal holds only its key;
        ``_history_version`` and ``_history_removed`` are in every row, whatever ``columns`` names.
        """


def key_columns(table: TableSpec) -> tuple[str, ...]:
    """The columns that name one row of ``table``: a child row is named below its parent."""
    return (table.identity,) if table.parent_link is None else (table.parent_link, table.identity)


def row_effect(table: TableSpec | None, before: Mapping[str, object] | None, after: Mapping[str, object] | None) -> RowEffect:
    """What replacing ``before`` with ``after`` is. Both hold the values as the store keeps them, so equal ones compare equal."""
    if before is None or after is None:
        return RowEffect.NONE if before is after else RowEffect.VERSION
    changed = {
        name for name in before.keys() | after.keys() if name not in ("_write_gen", HISTORY_VERSION_COLUMN) and before.get(name) != after.get(name)
    }
    if not changed:
        return RowEffect.NONE
    unread = gate_output_names(table) if table is not None else frozenset()
    if RowStatus.of_stored(before) is not RowStatus.of_stored(after) or any(not is_internal_column(name) and name not in unread for name in changed):
        return RowEffect.VERSION
    return RowEffect.STAMP


class HistoryCommitter(TableCommitter):
    """The store boundary of one call on a table with history: it stages what ``TableCommitter`` writes at once.

    One instance serves one call, so calls that overlap never see each other's staged rows. ``start`` notes the
    revision before the call's first read of a root row, and ``publish`` commits what was staged for it. An
    exception between the two leaves the store as it was.
    """

    def __init__(self, store: TableStore, spec: TableSpec, identity: str, columns: DeclaredColumns, history: TableHistory) -> None:
        super().__init__(store, spec, identity, columns)
        self._history = history
        self._tables = {table.name: table for table in (spec, *spec.children)}
        self._seen = 0
        self._published: dict[str, int] = {}
        self._staged: dict[tuple[str, RowKey], RowChange] = {}
        self._new_columns: dict[str, dict[str, pa.DataType]] = {}
        self._rewritten: set[tuple[str, RowKey]] = set()

    # -- one commit ----------------------------------------------------------

    def start(self) -> None:
        self._seen = self._history.head().revision
        self._published.clear()

    def publish(self) -> None:
        """Commit the staged rows. A root row this call committed before is compared with that commit, not with the start."""
        if self._staged:
            rows = tuple(self._staged.values())
            seen = min(self._published.get(str(change.key[0]), self._seen) for change in rows)
            change = StagedChange(seen, rows, self._new_columns)
            revision = self._history.commit(change).revision
            self._published.update({str(parent): revision for parent in change.parents})
        self._discard()

    def _discard(self) -> None:
        self._staged = {}
        self._new_columns = {}

    def _stage(self, table: TableSpec, key: tuple[object, ...], row: Mapping[str, object] | None) -> tuple[str, RowKey]:
        staged_key = (table.name, tuple(str(part) for part in key))
        self._staged[staged_key] = RowChange(table, key, row)
        return staged_key

    # -- reads ---------------------------------------------------------------

    def column_names(self, table: str) -> Sequence[str]:
        return [*super().column_names(table), *self._new_columns.get(table, ())]

    def max_write_gen(self, table: str) -> int:
        """The commit gives a row its generation, so no table is read for the newest one."""
        return self._seen

    def child_generations(self, root_gen: int) -> ChildGenerations:
        self._rewritten = set()
        return super().child_generations(root_gen)

    # -- writes --------------------------------------------------------------

    def evolve_schema(self, table: str, columns: Mapping[str, pa.DataType]) -> None:
        """Stage the columns the graph does not declare; the commit itself adds the declared ones, with their declared types."""
        added = {name: arrow_type for name, arrow_type in columns.items() if name not in self._columns.declared_names(table)}
        reserved = sorted(name for name in added if is_reserved_name(name))
        if reserved:
            raise ValueError(
                f"HyperTable cannot add columns it keeps for itself to table {table!r}.\n\n"
                f"Columns: {', '.join(reserved)}\n\n"
                "How to fix: give them other names."
            )
        self._new_columns.setdefault(table, {}).update(added)

    def write_rows(self, table: str, rows: list[dict[str, object]]) -> None:
        spec, records = self._tables[table], self.record_columns(table)
        for row in rows:
            stored = recorded_values(row, records) if records else row
            self._rewritten.add(self._stage(spec, tuple(row[column] for column in key_columns(spec)), stored))

    def delete_child_row(self, child_spec: TableSpec, identity_value: object, parent_id: object) -> bool:
        self._stage(child_spec, (parent_id, identity_value), None)
        return True

    def delete_row_and_children(self, identity_value: object) -> None:
        """Stage the root row's removal; the commit removes its child rows, in tables the graph no longer declares too."""
        self._stage(self._spec, (identity_value,), None)

    # -- what the next generation replaces -------------------------------------

    def cleanup_parent(self, identity_value: object, write_gen: int) -> None:
        """Nothing to delete: a commit replaces the row under its key."""

    def cleanup_child_row(self, child_spec: TableSpec, identity_value: object, parent_id: object, write_gen: int) -> None:
        """Nothing to delete: a commit replaces the row under its key."""

    def cleanup_children(self, identity_value: object, child_gens: ChildGenerations, retained: Collection[str] = ()) -> None:
        """Stage the removal of each child row this mutation neither wrote nor kept."""
        for child_spec in self._spec.children:
            if child_spec.map_input in retained:
                continue
            kept = child_gens.kept(child_spec.name)
            for row in self.read_rows(child_spec.name, ((PARENT_LINK_COLUMN, "eq", identity_value),), columns=(child_spec.identity,)):
                child_id = row[child_spec.identity]
                if str(child_id) not in kept and (child_spec.name, (str(identity_value), str(child_id))) not in self._rewritten:
                    self._stage(child_spec, (identity_value, child_id), None)

    def discard_children(self, identity_value: object, child_gens: ChildGenerations) -> None:
        self._discard()
