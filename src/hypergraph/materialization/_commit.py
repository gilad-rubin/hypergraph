"""The store boundary for HyperTable write plans.

``WritePlanner`` documents itself as yielding only graph execution effects, but
it reached the store directly from five different responsibilities. Every
physical read and write a write plan makes now goes through ``TableCommitter``,
which owns one protocol end to end: a mutation writes rows at a write
generation strictly above every physical row it could collide with, then
deletes the generations it superseded (the tombstone half). The #204/#205-class
bugs all grew in that protocol, so it lives in one place with the invariant
stated once.

The committer also remembers what it DERIVED into child tables, which is part
of what lets a write plan tell ``SKIPPED`` from ``HEALED`` without re-reading
the store (#204, #314). It distinguishes the two kinds of child write on
purpose: an unchanged child row is left where it is (or only re-stamped, when
it predates the recipe stamp), and retiring a row whose item is gone is
bookkeeping; writing a row the plan actually derived is derivation the receipt
must report.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Any, cast

from hypergraph.exceptions import ChildItemsError
from hypergraph.materialization._fingerprint import recorded_values
from hypergraph.materialization._schema import PARENT_LINK_COLUMN, RECIPE_COLUMN, TableSpec, record_columns
from hypergraph.materialization._table_store import RowPredicate, TableStore, _physical_columns

if TYPE_CHECKING:
    from hypergraph.materialization._history import TableHistory

Predicate = tuple[tuple[str, str, Any], ...]
RowKey = tuple[str, ...]

_KEYS_PER_READ = 1_000


def _as_predicate(where: Sequence[tuple[str, str, Any]] | None) -> RowPredicate | None:
    """Hand a plan-built predicate to the store under the store's own alias.

    Plans spell their operators as plain strings from the store's vocabulary;
    this is the one place that says so, instead of every call site carrying a
    Literal annotation it cannot express inline.
    """
    return None if where is None else cast(RowPredicate, list(where))


def write_generation(row: Mapping[str, Any]) -> int:
    """A stored row's write generation; a missing, null, NaN or empty one is older than every allocated one."""
    value = row.get("_write_gen")
    return 0 if value is None or value == "" or value != value else int(value)


def _row_key(row: Mapping[str, Any], key: tuple[str, ...]) -> RowKey:
    return tuple(str(row.get(column, "")) for column in key)


def _newest_by_key(rows: Iterable[dict[str, Any]], key: tuple[str, ...]) -> dict[RowKey, dict[str, Any]]:
    newest: dict[RowKey, dict[str, Any]] = {}
    for row in rows:
        row_key = _row_key(row, key)
        existing = newest.get(row_key)
        if existing is None or write_generation(row) > write_generation(existing):
            newest[row_key] = row
    return newest


def dedup_rows(rows: list[dict[str, Any]], identity: str) -> list[dict[str, Any]]:
    """Keep only the highest write generation for each root identity; a tie keeps the first row."""
    return list(_newest_by_key(rows, (identity,)).values())


def dedup_child_rows(rows: list[dict[str, Any]], identity: str) -> list[dict[str, Any]]:
    """Keep only the highest write generation for each parent/child identity; a tie keeps the first row."""
    return list(_newest_by_key(rows, (PARENT_LINK_COLUMN, identity)).values())


def _key_lookups(rows: Iterable[Mapping[str, Any]], key: tuple[str, ...]) -> Iterator[list[tuple[str, str, Any]]]:
    """Predicates that find every stored generation of the keys of ``rows``: ``_KEYS_PER_READ`` keys at most, never an empty list."""
    keyed = list(rows)
    for start in range(0, len(keyed), _KEYS_PER_READ):
        chunk = keyed[start : start + _KEYS_PER_READ]
        lookup = [(column, "in", [value for value in dict.fromkeys(row.get(column) for row in chunk) if value is not None]) for column in key]
        if all(values for _column, _op, values in lookup):
            yield lookup


def read_newest_rows(
    store: TableStore,
    table: str,
    key: tuple[str, ...],
    where: Sequence[tuple[str, str, Any]] = (),
    *,
    limit: int | None = None,
    columns: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """One row per ``key`` whose newest generation matches ``where``, in scan order; ``limit`` counts those rows.

    A crash mid-update leaves an older generation that ``where`` may match, so each matched key is looked up again.
    """
    predicate = [(column, op, list(value) if op == "in" else value) for column, op, value in where]
    physical = store.column_names(table)
    filtered = [column for column, _op, _value in predicate if not physical or column in physical]
    every_generation_matches = set(filtered) <= set(key)
    metadata = list(dict.fromkeys([*key, "_write_gen", *filtered]))
    requested = None if columns is None else list(dict.fromkeys([*columns, *metadata]))

    def read(conditions: Sequence[tuple[str, str, Any]], names: list[str] | None, window: int | None = None) -> list[dict[str, Any]]:
        return store._read_projected(table, _as_predicate(conditions or None), limit=window, columns=names)

    def version(row: Mapping[str, Any]) -> tuple[int, str]:
        return write_generation(row), repr([row.get(column) for column in filtered])

    def without_superseded(matched: dict[RowKey, dict[str, Any]], names: list[str] | None) -> dict[RowKey, dict[str, Any]]:
        if every_generation_matches or not matched:
            return matched
        newest: dict[RowKey, dict[str, Any]] = {}
        for lookup in _key_lookups(matched.values(), key):
            newest.update(_newest_by_key(read(lookup, metadata), key))
        superseded = [row for row_key, row in matched.items() if row_key in newest and version(newest[row_key]) != version(row)]
        if not superseded:
            return matched
        current = dict(matched)
        for lookup in _key_lookups(superseded, key):
            current.update(_newest_by_key(read([*predicate, *lookup], names), key))
        return {k: current[k] for k in matched if k not in newest or version(newest[k]) == version(current[k])}

    if limit is None:
        return list(without_superseded(_newest_by_key(read(predicate, requested), key), requested).values())

    seen: set[RowKey] = set()
    selected: dict[RowKey, dict[str, Any]] = {}
    window = limit
    while True:
        page = read(predicate, metadata, window)
        unseen = {row_key: row for row_key, row in _newest_by_key(page, key).items() if row_key not in seen}
        seen.update(unseen)
        selected.update(without_superseded(unseen, metadata))
        if len(selected) >= limit or len(page) < window:
            break
        window *= 2
    chosen = dict(islice(selected.items(), limit))
    unlisted_columns = set(requested or ()) - set(physical)
    if not chosen and unlisted_columns:
        read(predicate, requested, 0)
    rows: dict[RowKey, dict[str, Any]] = {}
    for lookup in _key_lookups(chosen.values(), key):
        rows.update(_newest_by_key(read([*predicate, *lookup], requested), key))
    return [rows[row_key] for row_key in chosen if row_key in rows]


def drop_superseded_hits(store: TableStore, table: str, key: tuple[str, ...], hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``hits`` without the generations ``table`` still holds beside a newer one of the same key.

    A hit that carries no key or no ``_write_gen`` cannot be judged and stays.
    """
    judged = [hit for hit in hits if all(column in hit for column in (*key, "_write_gen"))]
    if not judged:
        return hits
    stored: dict[RowKey, set[int]] = {}
    for lookup in _key_lookups(judged, key):
        for row in store._read_projected(table, _as_predicate(lookup), columns=[*key, "_write_gen"]):
            stored.setdefault(_row_key(row, key), set()).add(write_generation(row))
    current: list[dict[str, Any]] = []
    for hit in hits:
        generations = stored.get(_row_key(hit, key), set())
        if "_write_gen" in hit and write_generation(hit) in generations and write_generation(hit) < max(generations):
            continue
        current.append(hit)
    return current


def normalize_to_dict(item: Any) -> dict[str, Any]:
    """A mapped child item as a plain dict; ``TypeError`` without named fields, where ``dict()`` takes ``""`` as empty and ``["ab"]`` as a pair."""
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="python")
    if hasattr(item, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(item)
    if not hasattr(item, "keys"):
        raise TypeError(f"{type(item).__name__} has no named fields")
    fields = item if isinstance(item, dict) else dict(item)
    if not all(isinstance(name, str) for name in fields):
        raise TypeError(f"{type(item).__name__} has a field whose name is not a str")
    return fields


def _stored_key_type(store: TableStore, table: str, column: str) -> str | None:
    """The Python type name a table declares for an identity column, ``None`` before it exists.
    A store that does not report column types is asked for a stored key instead."""
    import pyarrow as pa

    declared = store.column_type(table, column)
    if declared is not None:
        is_text = pa.types.is_string(declared) or pa.types.is_large_string(declared)
        return "str" if is_text else "int" if pa.types.is_integer(declared) else str(declared)
    stored = store._read_projected(table, limit=1, columns=[column])
    return type(stored[0][column]).__name__ if stored and stored[0][column] is not None else None


def require_stored_key_type(store: TableStore, table: str, child_spec: TableSpec, parent: object, checked: set[str]) -> None:
    """Refuse a fan-out whose keys have another type than ``table`` holds its identities in. Each table is asked until it is in ``checked``.

    SQLite matches the key ``1`` to a stored ``"1"`` and would keep the text, so the child graph would get a ``str`` where it asked for an ``int``.
    """
    if table in checked:
        return
    identity = child_spec.identity
    held, wanted = _stored_key_type(store, table, identity), child_spec.key_type.__name__
    if held is None:
        return
    if (held == "str") is not (wanted == "str"):
        other_name = "or give the child rows another identity name, which starts a new child table."
        if child_spec.from_source:
            problem = f"stores {identity} as {held}, and {child_spec.map_input!r} takes {wanted} keys"
            fix = f"pass {held} keys and declare {identity}: {held} in the child graph, {other_name}"
        else:
            problem = f"stores {identity} as {held}, and the step returns {wanted} keys"
            fix = f"return {held} keys (dict[{held}, Item]), {other_name}"
        raise ChildItemsError(table=child_spec.name, identity=identity, parent=str(parent), problem=problem, fix=fix)
    checked.add(table)


def fill_nulls(rows: list[dict[str, Any]], names: Collection[str]) -> list[dict[str, Any]]:
    """``rows`` with ``None`` under each of ``names`` a row does not hold."""
    return [{**row, **{name: None for name in names if name not in row}} for row in rows] if names else rows


class DeclaredColumns:
    """The columns and child tables a graph declares, over stored tables that may be older than the graph.

    A read leaves the store as it is and shows ``None`` for them; a write calls ``ensure`` first, which adds them.
    With ``history``, its ``open`` checks the tables and its commits add what they lack."""

    def __init__(self, store: TableStore, spec: TableSpec, history: TableHistory | None = None) -> None:
        self._store = store
        self._history = history
        self._root = spec
        self._declared = {table.name: dict(_physical_columns(table)) for table in (spec, *spec.children)}
        self._missing: dict[str, set[str]] = {}
        self._absent: dict[str, TableSpec] = {}
        self._ensured: set[str] = set()

    def open(self) -> None:
        """Open the stored tables. A child table that a stored root lacks is left for its first write to create."""
        if self._history is not None:
            self._history.open()
            self._missing = {table: set(declared).difference(self._store.column_names(table)) for table, declared in self._declared.items()}
            return
        children = self._root.children
        if children and self._store.column_names(self._root.name):
            self._absent = {child.name: child for child in children if not self._store.column_names(child.name)}
        opened = self._store.open(self._root, [child for child in children if child.name not in self._absent])
        for table, declared in self._declared.items():
            stored = self._store.column_names(table) or opened.get(table, [])
            self._missing[table] = set(declared).difference(stored)

    def declared_names(self, table: str) -> Collection[str]:
        """The physical columns the graph declares for ``table``."""
        return self._declared.get(table, {}).keys()

    def missing_names(self, table: str) -> list[str]:
        """The declared columns the stored table still lacks. Ask before the read that ``fill_nulls`` completes."""
        missing = self._missing.get(table)
        if not missing:
            return []
        stored = self._store.column_names(table)
        return [name for name in self._declared[table] if name in missing and name not in stored]

    def newest_rows(
        self,
        table: str,
        key: tuple[str, ...],
        where: Sequence[tuple[str, str, Any]] = (),
        *,
        limit: int | None = None,
        columns: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """``read_newest_rows``, with ``None`` in each column the stored table still lacks."""
        missing = self.missing_names(table)
        stored = None if columns is None else [name for name in columns if name not in missing]
        return fill_nulls(read_newest_rows(self._store, table, key, where, limit=limit, columns=stored), missing)

    def invalidate(self, table: str) -> None:
        """Make the next ``ensure`` look at the stored table again. Each mutation does this once per table."""
        self._ensured.discard(table)

    def ensure(self, table: str) -> None:
        """Create the child table, or add the columns, that the stored table lacks."""
        if table in self._ensured or table not in self._declared:
            return
        if table in self._absent:
            self._store.open(self._root, [self._absent[table]])
        stored = self._store.column_names(table)
        additions = {
            name: arrow_type
            for name, arrow_type in self._declared[table].items()
            if name in self._missing.get(table, ()) or (stored and name not in stored)
        }
        if additions:
            self._store.evolve_schema(table, additions)
        self._absent.pop(table, None)
        self._missing[table] = set()
        self._ensured.add(table)


@dataclass(frozen=True, slots=True)
class ChildWrites:
    """How many child rows a plan DERIVED, and how many of those errored.

    Snapshot it before a stretch of a write plan and subtract with ``since()``
    to learn what derivation that stretch did to child tables. Re-stamping an
    unchanged child row that predates the recipe stamp is deliberately not
    counted: it writes a row but derives nothing, so on its own it never turns
    a skip into a repair.
    """

    derived: int = 0
    errored: int = 0

    def since(self, before: ChildWrites) -> ChildWrites:
        return ChildWrites(self.derived - before.derived, self.errored - before.errored)


class ChildGenerations:
    """Per-mutation write generations for child tables.

    Child rows historically inherited the parent table's generation counter, but
    the two counters can diverge — a crash between the child write and the parent
    write leaves child rows one generation ahead, and ``ChildTable.set()`` bumps
    child generations independently. A child upsert that then reuses an existing
    physical generation survives cleanup (which deletes only OLDER generations)
    and the stale row can win the public dedup tie (#205).

    Every child-table mutation therefore allocates a generation strictly greater
    than every physical row currently in that table, never merely the parent's
    counter. Allocation is lazy (a mutation that never touches a child table
    never reads its max) and cached per table, so a mutation's writes and its
    cleanup agree on one generation.
    """

    def __init__(self, commit: TableCommitter, root_gen: int) -> None:
        self._commit = commit
        self._root_gen = root_gen
        self._allocated: dict[str, int] = {}
        self._kept: dict[str, set[str]] = {}

    def for_table(self, table_name: str) -> int:
        gen = self._allocated.get(table_name)
        if gen is None:
            gen = max(self._root_gen, self._commit.max_write_gen(table_name) + 1)
            self._allocated[table_name] = gen
        return gen

    def keep(self, table_name: str, identity: Any) -> None:
        """A child row this mutation left where it was: its inputs matched, so it is not written again."""
        self._kept.setdefault(table_name, set()).add(str(identity))

    def allocated(self) -> Mapping[str, int]:
        """The generation this mutation writes at in each child table it reached."""
        return self._allocated

    def kept(self, table_name: str) -> frozenset[str]:
        """The identities kept in ``table_name``, keyed as text like ``dedup_child_rows``."""
        return frozenset(self._kept.get(table_name, ()))


class TableCommitter:
    """Physical reads, writes, generations and tombstones for one HyperTable."""

    def __init__(self, store: TableStore, spec: TableSpec, identity: str, columns: DeclaredColumns) -> None:
        self._store = store
        self._columns = columns
        self._spec = spec
        self._identity = identity
        self._records = {table.name: record_columns(table) for table in (spec, *spec.children)}
        self._derived_child_writes = 0
        self._child_errors_written = 0

    @property
    def store(self) -> TableStore:
        """The raw store, for the reads that are not row reads."""
        return self._store

    # -- one root row's mutation -----------------------------------------------

    def start(self) -> None:
        """Called before a call's first read of a root row. Here every write lands at once, so there is nothing to note."""

    def publish(self) -> None:
        """Called once a root row and its child rows are written. Here every write has landed already."""

    # -- reads ---------------------------------------------------------------

    def read_one(self, table: str, identity_column: str, identity_value: Any) -> dict[str, Any] | None:
        missing = self._columns.missing_names(table)
        row = self._store.read_one(table, identity_column, identity_value)
        return None if row is None else fill_nulls([row], missing)[0]

    def read_rows(
        self,
        table: str,
        where: Predicate | None = None,
        *,
        limit: int | None = None,
        columns: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        if columns is not None:
            return self._store._read_projected(table, _as_predicate(where), limit=limit, columns=list(columns))
        missing = self._columns.missing_names(table)
        return fill_nulls(self._store.read_rows(table, _as_predicate(where), limit=limit), missing)

    def read_newest_roots(self, where: Predicate) -> list[dict[str, Any]]:
        """The root rows whose newest generation matches ``where``."""
        return read_newest_rows(self._store, self._spec.name, (self._identity,), where)

    def column_names(self, table: str) -> Sequence[str]:
        return self._store.column_names(table)

    def record_columns(self, table: str) -> Mapping[str, Any]:
        """The Arrow types of ``table``'s declared model and dataclass columns, by name."""
        return self._records.get(table, {})

    def max_write_gen(self, table: str) -> int:
        """The newest stored generation. A mutation reads it once per table, so its first write checks the columns again."""
        self._columns.invalidate(table)
        return self._store.max_write_gen(table)

    def next_write_gen(self, table: str | None = None) -> int:
        """The generation a mutation of ``table`` must write at."""
        return self.max_write_gen(table or self._spec.name) + 1

    def child_generations(self, root_gen: int) -> ChildGenerations:
        return ChildGenerations(self, root_gen)

    # -- writes --------------------------------------------------------------

    def evolve_schema(self, table: str, columns: Mapping[str, Any]) -> None:
        self._columns.ensure(table)
        self._store.evolve_schema(table, dict(columns))

    def write_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        self._columns.ensure(table)
        records = self.record_columns(table)
        self._store.write_rows(table, [recorded_values(row, records) for row in rows] if records else rows)

    def write_derived_child(self, table: str, row: dict[str, Any], *, errored: bool) -> None:
        """Write a child row this plan derived, and remember that it did.

        ``errored`` marks a child the plan tried and failed to derive: rows were
        written, but nothing was repaired, so the receipt must not claim a heal.
        """
        self.write_rows(table, [row])
        self._derived_child_writes += 1
        if errored:
            self._child_errors_written += 1

    def restamp_child(self, table: str, row: dict[str, Any]) -> None:
        """Re-write an unchanged child row at a newer generation."""
        self.write_rows(table, [row])

    def delete_rows(self, table: str, where: Sequence[tuple[str, str, Any]]) -> int:
        return self._store.delete_rows(table, cast(RowPredicate, list(where)))

    def delete_child_row(self, child_spec: TableSpec, identity_value: object, parent_id: object) -> bool:
        """Remove one child row, every generation of it; ``False`` when none was stored."""
        return self.delete_rows(child_spec.name, [(child_spec.identity, "eq", identity_value), (PARENT_LINK_COLUMN, "eq", parent_id)]) > 0

    # -- tombstones ----------------------------------------------------------

    def cleanup_parent(self, identity_value: Any, write_gen: int) -> None:
        self.delete_rows(
            self._spec.name,
            [(self._identity, "eq", identity_value), ("_write_gen", "lt", write_gen)],
        )

    def cleanup_children(self, identity_value: Any, child_gens: ChildGenerations, retained: Collection[str] = ()) -> None:
        """Delete the child rows this mutation replaced; ``retained`` names the ``map_over`` inputs whose child rows it left as they are."""
        for child_spec in self._spec.children:
            if child_spec.map_input in retained:
                continue
            older = [("_parent_id", "eq", identity_value), ("_write_gen", "lt", child_gens.for_table(child_spec.name))]
            kept = child_gens.kept(child_spec.name)
            if not kept:
                self.delete_rows(child_spec.name, older)
                continue
            # A kept row stays at its own generation, so only the other older
            # rows go: the ones this mutation superseded and the ones whose
            # items are gone.
            rows = self.read_rows(child_spec.name, tuple(older), columns=(child_spec.identity, "_parent_id", "_write_gen"))
            doomed = {str(row[child_spec.identity]): row[child_spec.identity] for row in rows if str(row[child_spec.identity]) not in kept}
            if doomed:
                self.delete_rows(child_spec.name, [*older, (child_spec.identity, "in", list(doomed.values()))])

    def discard_children(self, identity_value: Any, child_gens: ChildGenerations) -> None:
        """Delete the child rows a mutation wrote below one parent. Those they would replace are deleted only by its cleanup."""
        for table, write_gen in child_gens.allocated().items():
            self.delete_rows(table, [(PARENT_LINK_COLUMN, "eq", identity_value), ("_write_gen", "eq", write_gen)])

    def cleanup_child_row(self, child_spec: TableSpec, identity_value: Any, parent_id: Any, write_gen: int) -> None:
        self.delete_rows(
            child_spec.name,
            [
                (child_spec.identity, "eq", identity_value),
                ("_parent_id", "eq", parent_id),
                ("_write_gen", "lt", write_gen),
            ],
        )

    def refresh_missing_stamps(self, existing: dict[str, Any], rows: Any, provenance: Any) -> None:
        """Re-stamp a stored row (and its unchanged children) with the current recipe.

        Rows written before the table stamped recipes carry no stamp; giving
        them one must not disturb the public view, so every re-stamp goes
        through the same generation-then-tombstone protocol as a real write.
        A child row whose own fingerprint no longer matches is left alone — it
        is stale, and stamping it would claim a freshness it does not have.
        """
        identity_value = existing[self._identity]
        write_gen = self.next_write_gen()
        self.write_rows(self._spec.name, [rows.stamp_existing_row(self._spec.name, existing, write_gen)])
        self.cleanup_parent(identity_value, write_gen)
        for child_spec in self._spec.children:
            if child_spec.child_graph is None:
                continue
            child_gen = self.next_write_gen(child_spec.name)
            stored = self.read_rows(child_spec.name, (("_parent_id", "eq", identity_value),))
            for row in dedup_child_rows(stored, child_spec.identity):
                stamp = row.get(RECIPE_COLUMN)
                if isinstance(stamp, str) and stamp:
                    continue
                inputs = provenance.child_source_inputs(row, child_spec)
                if row.get("_row_fingerprint") != provenance.child_fingerprint(inputs, child_spec):
                    continue
                self.write_rows(child_spec.name, [rows.stamp_existing_row(child_spec.name, row, child_gen, child_spec)])
                self.cleanup_child_row(child_spec, row[child_spec.identity], identity_value, child_gen)

    def delete_row_and_children(self, identity_value: Any) -> None:
        """Remove one root row and every child row linked to it."""
        child_tables = {child_spec.name for child_spec in self._spec.children}
        if self._store.supports_manifests():
            from hypergraph.materialization._branch_registry import registered_child_tables

            child_tables.update(registered_child_tables(self._store, self._spec.name))
        for child_table in sorted(child_tables):
            self.delete_rows(child_table, [("_parent_id", "eq", identity_value)])
        self.delete_rows(self._spec.name, [(self._identity, "eq", identity_value)])

    # -- physical truth ------------------------------------------------------

    @property
    def child_writes(self) -> ChildWrites:
        """Running count of the child rows this committer has derived."""
        return ChildWrites(self._derived_child_writes, self._child_errors_written)
