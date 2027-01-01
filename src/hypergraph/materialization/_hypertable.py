"""HyperTable: a Hypergraph graph where each node output is a stored column."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from hypergraph import Graph
from hypergraph._thread_settle import to_thread_settled
from hypergraph.graph import GraphConfigError
from hypergraph.materialization._commit import DeclaredColumns, _as_predicate, fill_nulls
from hypergraph.materialization._commit import (
    dedup_child_rows as _dedup_child_rows,
)
from hypergraph.materialization._commit import (
    dedup_rows as _dedup_rows,
)
from hypergraph.materialization._exclude import ephemeral_columns, exclude_names, require_stored, resolve_exclusions, stored_spec
from hypergraph.materialization._fingerprint import compute_node_definition_hash, warn_on_unreported_settings
from hypergraph.materialization._history import TableHistory
from hypergraph.materialization._hypertable_viz import render_hypertable
from hypergraph.materialization._indexes import IndexPolicy
from hypergraph.materialization._provenance import Provenance
from hypergraph.materialization._provenance import normalize_value as _normalize_value
from hypergraph.materialization._schema import (
    CHANGES_COLUMN,
    HISTORY_REMOVED_COLUMN,
    HISTORY_VERSION_COLUMN,
    PARENT_LINK_COLUMN,
    QUESTION_COLUMN,
    RECIPE_COLUMN,
    STATUS_COLUMNS,
    TableSpec,
    analyze_table,
    check_public_columns,
    dead_bound_names,
    gate_output_names,
    is_internal_column,
    python_type_to_arrow,
    refuse_computed_columns,
    require_public_changes,
    require_row_identity,
    table_fan_outs,
)
from hypergraph.materialization._types import (
    ErroredRow,
    PartialRow,
    RecipeDrift,
    RowReceipt,
    RowStatus,
    RowVersion,
    TableReceipt,
    TableStatus,
    WaitingRow,
    deserialize_changes,
    deserialize_question,
)
from hypergraph.materialization._write_actions import RunGraph, RunOperations, WriteOperation
from hypergraph.materialization._writes import WritePlanner

if TYPE_CHECKING:
    from hypergraph.checkpointers.base import Checkpointer
    from hypergraph.materialization._branches import MaterializationBranch
    from hypergraph.materialization._table_store import TableStore
    from hypergraph.nodes import HyperNode
    from hypergraph.runners import BaseRunner

RowFilter = Mapping[str, object] | Sequence[tuple[str, str, object]]


# The durable store the enclosing Run is recording to, or None outside one.
#
# A derivation recipe is a nested run in everything but delegation: the table
# drives it with its OWN runner, so the enclosing runner's checkpointer —
# which a GraphNode child inherits for free — never reaches it, and the
# widest, most expensive part of an ingestion left no durable cost behind.
# The host worker publishes its Run Home here for the length of one
# submission and the drive below reads it, so a table nested at any depth
# inherits it exactly as a graph-scope provider budget crosses the same
# boundary (``runners/_shared/provider_limits.py``). A ContextVar rather
# than a constructor argument because the table is built once, by product
# code, and the Run Home is whichever worker happens to be executing it.
_HOST_RECORDER: ContextVar[Checkpointer | None] = ContextVar("hypergraph_host_run_recorder", default=None)


def host_recorder() -> Checkpointer | None:
    """The Run Home the enclosing durable Run records to, if any."""
    return _HOST_RECORDER.get()


def push_host_recorder(recorder: Checkpointer | None) -> Token[Checkpointer | None]:
    """Make ``recorder`` the store recipe runs inherit for this context."""
    return _HOST_RECORDER.set(recorder)


def pop_host_recorder(token: Token[Checkpointer | None]) -> None:
    """Restore the recorder in force before the matching ``push_host_recorder``."""
    _HOST_RECORDER.reset(token)


def _public_row(
    row: dict[str, Any], spec: TableSpec | None = None, dead_bound: frozenset[str] | None = None, excluded: frozenset[str] | None = None
) -> dict[str, Any]:
    gate_outputs = gate_output_names(spec) if spec is not None else frozenset()
    # A name the child graph binds is recipe, not data. Fresh stores no longer
    # build a column for it; a store written before that fix still holds the
    # dead column, so hide it here rather than migrate it off disk. Only the
    # residue hides: a declared column is not in ``dead_bound`` at all, and a
    # user annotation that survived the graph growing the binding holds a
    # value, while a dead column is NULL by construction. Root specs carry
    # ``child_graph=None``, so root reads are untouched either way.
    dead = dead_bound if dead_bound is not None else (dead_bound_names(spec) if spec is not None else frozenset())
    result = {}
    hidden = excluded if excluded is not None else (spec.excluded if spec is not None else frozenset())
    for k, v in row.items():
        if is_internal_column(k) or k in gate_outputs or k in hidden:
            continue
        if k in dead and v is None:
            continue
        result[k] = _normalize_value(v)
    return result


def _where_predicate(where: Any) -> list[tuple[str, str, Any]]:
    if where is None:
        return []
    if isinstance(where, dict):
        return [(key, "eq", value) for key, value in where.items()]
    return list(where)


def _filtered_columns(where: RowFilter | None) -> list[str]:
    return [predicate[0] for predicate in _where_predicate(where)]


def _run_write_step(step: Callable[[], Any]) -> tuple[bool, Any]:
    """Run one write-plan step, catching StopIteration on this side of any
    thread boundary: raised through a future into the awaiting coroutine it
    would surface as "RuntimeError: coroutine raised StopIteration" instead
    of completion. Returns (done, value): the plan's return value when the
    generator finished, else the value the step produced."""
    try:
        return False, step()
    except StopIteration as complete:
        return True, complete.value


class ChildTable:
    """Read and annotate one named child grain."""

    def __init__(self, parent: HyperTable, spec: TableSpec) -> None:
        self._parent = parent
        self._spec = spec
        # Constant for the spec; a read loops ``_public_row`` over every row.
        self._dead_bound = dead_bound_names(spec)

    def _public_row(self, row: dict[str, Any]) -> dict[str, Any]:
        public = _public_row(row, self._spec, self._dead_bound)
        public[self._parent._identity] = _normalize_value(row[PARENT_LINK_COLUMN])
        return public

    def _matching_rows(
        self,
        where: Any = None,
        *,
        parent: str | None = None,
        limit: int | None = None,
        columns: list[str] | None = None,
        as_of: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._parent._one_state():
            return self._select_rows(where, parent, limit, columns, as_of)

    def _select_rows(
        self, where: RowFilter | None, parent: str | None, limit: int | None, columns: list[str] | None, as_of: int | None
    ) -> list[dict[str, Any]]:
        predicates = _where_predicate(where)
        self._require_stored(f"HyperTable.child({self._spec.name!r})", _filtered_columns(where))
        child_columns = {*self._parent._store.column_names(self._spec.name), *self._parent._declared_columns.missing_names(self._spec.name)}
        parent_columns = set(self._parent._store.column_names(self._parent._spec.name))
        child_predicates: list[tuple[str, str, Any]] = []
        parent_predicates: list[tuple[str, str, Any]] = []
        for predicate in predicates:
            column = predicate[0]
            if column in child_columns:
                child_predicates.append(predicate)
            elif column in parent_columns:
                parent_predicates.append(predicate)
            else:
                child_predicates.append(predicate)
        if parent is not None:
            child_predicates.append((PARENT_LINK_COLUMN, "eq", parent))
        if parent_predicates:
            if as_of is None:
                parents = self._parent._newest_rows(parent_predicates, columns=[self._parent._identity])
            else:
                parents = self._parent._rows_as_of(self._parent._spec, as_of, parent_predicates, columns=[self._parent._identity])
            parent_ids = [row[self._parent._identity] for row in parents]
            if not parent_ids:
                return []
            child_predicates.append((PARENT_LINK_COLUMN, "in", parent_ids))
        if as_of is not None:
            return self._parent._rows_as_of(self._spec, as_of, child_predicates, limit=limit, columns=columns)
        key = (PARENT_LINK_COLUMN, self._spec.identity)
        return self._parent._declared_columns.newest_rows(self._spec.name, key, child_predicates, limit=limit, columns=columns)

    def _require_stored(self, verb: str, names: Collection[str]) -> None:
        """Refuse an excluded column: of this table, or of the root table for a name that only the root has."""
        require_stored(verb, self._spec, names)
        inherited = self._parent._spec.excluded.intersection(names) - {column.name for column in self._spec.columns}
        if inherited:
            require_stored(verb, self._parent._spec, inherited - set(self._parent._store.column_names(self._spec.name)))

    def get(self, parent_id: str, child_id: str | int, *, as_of: int | None = None) -> dict[str, Any] | None:
        """One public child row, or ``None``; ``as_of`` reads it as that version left it."""
        rows = self._matching_rows([(PARENT_LINK_COLUMN, "eq", parent_id), (self._spec.identity, "eq", child_id)], as_of=as_of)
        return self._public_row(rows[0]) if rows else None

    def rows(
        self,
        where: Any = None,
        *,
        parent: str | None = None,
        limit: int | None = None,
        columns: list[str] | None = None,
        as_of: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return public child rows matching ``where``; ``columns`` reads and returns only those columns.

        ``as_of`` reads the rows as that version left them, in key order; a filter on a parent column reads the parent
        at the same version.
        """
        columns = check_public_columns(columns)
        self._require_stored("ChildTable.rows()", columns or ())
        physical = None
        if columns is not None:
            held = [name for name in columns if name != self._parent._identity]
            physical = list(dict.fromkeys([self._spec.identity, PARENT_LINK_COLUMN, "_write_gen", *held]))
        rows = self._matching_rows(where, parent=parent, limit=limit, columns=physical, as_of=as_of)
        return self._parent._store._project_rows([self._public_row(row) for row in rows], columns)

    def versions(
        self,
        parent_id: str | None = None,
        child_id: str | int | None = None,
        *,
        since: int = 0,
        limit: int | None = None,
        columns: list[str] | None = None,
    ) -> list[RowVersion]:
        """Every version of the child rows after ``since``, oldest first; narrowed to one parent, one child identity or one row.

        Versions are the table's: one number covers a root row and its child rows. ``limit`` counts versions as
        ``HyperTable.versions`` does, over the child rows that match.
        """
        columns = check_public_columns(columns)
        self._require_stored("ChildTable.versions()", columns or ())
        where = [(name, "eq", value) for name, value in ((PARENT_LINK_COLUMN, parent_id), (self._spec.identity, child_id)) if value is not None]
        held = None if columns is None else [name for name in columns if name != self._parent._identity]
        return self._parent._row_versions(self._spec, where, self._public_row, since=since, limit=limit, columns=columns, held=held)

    def waiting(self) -> tuple[WaitingRow, ...]:
        result: list[WaitingRow] = []
        for row in self._matching_rows([(STATUS_COLUMNS[0], "eq", RowStatus.WAITING.value)]):
            pause, provenance = deserialize_question(row[QUESTION_COLUMN])
            result.append(WaitingRow(str(row[self._spec.identity]), pause, self._public_row(row), provenance))
        return tuple(result)

    def errors(self) -> tuple[ErroredRow, ...]:
        return tuple(
            ErroredRow(str(row[self._spec.identity]), str(row.get("_error") or ""), self._public_row(row))
            for row in self._matching_rows([(STATUS_COLUMNS[0], "eq", RowStatus.ERROR.value)])
        )

    def set(self, where: Any, **fields: Any) -> int:
        self._parent._require_writable("ChildTable.set()")
        self._require_stored("ChildTable.set()", fields.keys())
        # A bound name the spec declares no column for would otherwise evolve a
        # brand-new physical column nothing can read back as data. A name the
        # spec DOES declare meets the content-key and computed-column refusals
        # below instead.
        bound = sorted(self._dead_bound & set(fields))
        if bound:
            raise ValueError(
                "ChildTable.set() cannot set a value that is bound on the child graph.\n\n"
                f"Fields: {', '.join(bound)}\n\n"
                "How to fix: a bound name is recipe, not data — it is not a stored column. "
                "Change it with bind() on the child graph and re-derive."
            )
        blocked = sorted(column.name for column in self._spec.columns if column.content_key and column.name in fields)
        if blocked:
            raise ValueError(
                "ChildTable.set() cannot update content-key fields.\n\n"
                f"Fields: {', '.join(blocked)}\n\n"
                "How to fix: update annotation metadata only; converge content changes through the parent graph."
            )
        require_public_changes("ChildTable.set()", self._spec.identity, fields)
        refuse_computed_columns("ChildTable.set()", self._spec, fields)
        commit = self._parent._write_planner.commit
        commit.start()
        rows = self._matching_rows(where)
        if not rows:
            return 0
        write_gen = commit.next_write_gen(self._spec.name)
        commit.evolve_schema(
            self._spec.name,
            {name: python_type_to_arrow(type(value) if value is not None else str) for name, value in fields.items()},
        )
        for existing in rows:
            row = {key: _normalize_value(value) for key, value in existing.items()}
            row.update(fields)
            row["_write_gen"] = write_gen
            commit.write_rows(self._spec.name, [row])
            commit.cleanup_child_row(self._spec, existing[self._spec.identity], existing[PARENT_LINK_COLUMN], write_gen)
        commit.publish()
        return len(rows)

    def delete(self, where: Any) -> int:
        self._parent._require_writable("ChildTable.delete()")
        commit = self._parent._write_planner.commit
        commit.start()
        rows = self._matching_rows(where)
        deleted = sum(commit.delete_child_row(self._spec, row[self._spec.identity], row[PARENT_LINK_COLUMN]) for row in rows)
        commit.publish()
        return deleted

    def count(self) -> int:
        return len(self._matching_rows())


class HyperTable:
    """A Hypergraph graph where each node output is a stored column."""

    def __init__(
        self,
        graph: Graph,
        *,
        identity: str,
        store: TableStore,
        runner: BaseRunner | None = None,
        page_max_concurrency: int = 16,
        on_error: Literal["raise", "store"] = "raise",
        name: str | None = None,
        keep_history: bool = False,
        exclude: Collection[str] = (),
    ) -> None:
        if runner is None:
            # Default constructed here (eagerly, at construction time) so the
            # graph facade never depends on runners; materialization owns it.
            from hypergraph.runners import SyncRunner

            runner = SyncRunner()
        if on_error not in ("raise", "store"):
            raise GraphConfigError(
                "HyperTable on_error must be 'raise' or 'store'.\n\n"
                f"Received: {on_error!r}\n\n"
                "How to fix: pass on_error='raise' for immediate failures or "
                "on_error='store' for typed errored rows."
            )
        if keep_history and on_error == "store":
            raise GraphConfigError(
                "HyperTable cannot keep history with on_error='store'.\n\n"
                "on_error='store' stores rows whose steps failed, and each would become a version that readers see.\n\n"
                "How to fix: leave on_error='raise', which keeps the last good version when a step fails, or drop keep_history=True."
            )
        if isinstance(page_max_concurrency, bool) or not isinstance(page_max_concurrency, int) or page_max_concurrency < 1:
            raise GraphConfigError(
                f"HyperTable page_max_concurrency must be an int >= 1; got {page_max_concurrency!r}.\n\n"
                "How to fix: pass page_max_concurrency=16 (the default), or another positive child-page window."
            )
        if not isinstance(graph, Graph):
            raise TypeError(
                "HyperTable requires a Graph, not a node list.\n\n"
                f"Received: {type(graph).__name__}\n\n"
                "How to fix: construct Graph([...]) and call graph.as_table(...)."
            )
        self._source_graph = graph
        self._identity = identity
        self._store = store
        self._on_error = on_error
        self._name = name
        self._keep_history = keep_history
        self._history: TableHistory | None = None
        self._runner = runner
        self._inherited_runner: tuple[Checkpointer, BaseRunner] | None = None
        self._page_max_concurrency = page_max_concurrency
        self._components = dict(graph._bound)
        graph_nodes = list(graph.nodes.values()) if isinstance(graph.nodes, dict) else []
        if not graph_nodes:
            raise GraphConfigError(
                "Graph.as_table() requires at least one derivation node.\n\n"
                f"Graph: {graph.name or 'unnamed'}\n\n"
                "How to fix: add a derivation node, or use hypergraph.materialization.Table "
                "for a durable table without derivation."
            )
        self._map_over_nodes = table_fan_outs(graph, identity)
        if self._map_over_nodes:
            plain_nodes = [node for node in graph_nodes if node not in self._map_over_nodes]
            self._graph = Graph(plain_nodes, name=graph.name)
            root_bindings = {key: value for key, value in self._components.items() if key in set(self._graph.inputs.all)}
            if root_bindings:
                self._graph = self._graph.bind(root_bindings)
        else:
            self._graph = graph
        self._excluded = resolve_exclusions(
            self._graph, self._map_over_nodes, identity=identity, name=name, exclude=exclude_names(exclude), bound=self._components
        )
        self._spec: TableSpec | None = None
        self._analyzed = False
        self._column_graphs: dict[int, Any] = {}
        self._provenance_obj: Provenance | None = None
        self._declared_columns_obj: DeclaredColumns | None = None
        self._indexes_obj: IndexPolicy | None = None
        self._write_planner_obj: WritePlanner | None = None
        self._branches_obj: Any | None = None
        warn_on_unreported_settings(graph, stacklevel=3)

    def _ensure_analyzed(self):
        if self._analyzed:
            return
        self._analyze_graph()
        self._declared_columns.open()
        self._analyzed = True

    def _analyze_graph(self):
        self._spec = analyze_table(
            self._graph,
            self._identity,
            self._components,
            self._map_over_nodes,
            name=self._name,
            excluded=self._excluded,
        )
        physical = stored_spec(self._spec)
        self._provenance_obj = Provenance(
            self._graph,
            self._spec,
            self._components,
            self._column_graphs,
        )
        self._resolve_store(physical)
        self._declared_columns_obj = DeclaredColumns(self._store, physical, self._history)
        self._indexes_obj = IndexPolicy(self._store, self._spec, self._provenance_obj, self._declared_columns_obj)
        self._write_planner_obj = WritePlanner(
            self._graph,
            self._store,
            self._spec,
            self._identity,
            self._components,
            self._on_error,
            self._provenance_obj,
            self._declared_columns_obj,
            page_max_concurrency=self._page_max_concurrency,
            history=self._history,
        )

    @property
    def _provenance_policy(self) -> Provenance:
        if self._provenance_obj is None:
            raise RuntimeError("HyperTable provenance requested before graph analysis")
        return self._provenance_obj

    @property
    def _declared_columns(self) -> DeclaredColumns:
        if self._declared_columns_obj is None:
            raise RuntimeError("HyperTable columns requested before graph analysis")
        return self._declared_columns_obj

    @property
    def _indexes(self) -> IndexPolicy:
        if self._indexes_obj is None:
            raise RuntimeError("HyperTable indexes requested before graph analysis")
        return self._indexes_obj

    @property
    def _write_planner(self) -> WritePlanner:
        if self._write_planner_obj is None:
            raise RuntimeError("HyperTable write planner requested before graph analysis")
        return self._write_planner_obj.for_call()

    def _require_writable(self, verb: str, names: Collection[str] = ()) -> None:
        """Before a write plans anything: refuse a value for an excluded column, and a write that would empty a column in use."""
        self._ensure_analyzed()
        require_stored(verb, self._spec, names)
        self._indexes.require_stored_columns(verb)

    def _resolve_store(self, spec: TableSpec) -> None:
        from hypergraph.materialization._table_store import TableStore

        if not isinstance(self._store, TableStore):
            raise TypeError(
                "HyperTable store must implement TableStore.\n\n"
                f"Received: {type(self._store).__name__}\n\n"
                "How to fix: pass LanceDBStore(...), SqliteTableStore(...), or a validated TableStore subclass."
            )
        if not self._keep_history:
            return
        self._history = self._store.history(spec)
        if self._history is None:
            raise GraphConfigError(
                f"{type(self._store).__name__} cannot keep the history of table {spec.name!r}.\n\n"
                "keep_history=True needs a store that publishes a row, its child rows and their earlier versions in one commit, "
                "and this one does not.\n\n"
                "How to fix: pass store=SqliteTableStore(path), or drop keep_history=True."
            )

    def _is_async_runner(self) -> bool:
        from hypergraph.runners import AsyncRunner

        return isinstance(self._runner, AsyncRunner)

    def _recipe_runner(self, parent_run_id: str | None) -> BaseRunner:
        """The runner this table's recipe runs execute under.

        The table's own runner wins whenever it already holds a
        checkpointer: the product said where its recipe runs belong, and a
        host must not redirect them. It also wins outside a durable Run
        (``parent_run_id is None``) — a notebook deriving a table by hand is
        not durable work and must not start committing runs because a host
        exists somewhere in the process.

        Inside a durable Run whose table runner records nowhere, the recipe
        inherits the Run Home the outer graph is recording to, so the
        fan-out's per-node cost lands under the Host Run that drove it
        (``RunHomeReadModel.node_timings`` walks ``runs.parent_run_id``).
        The clone is cached per Run Home — one table is served by one Home
        in practice, and a fan-out asks for this once per page.

        A runner with no checkpointer seam at all (``DaftRunner``) cannot
        record and drives the recipe exactly as it did before.
        """
        if parent_run_id is None:
            return self._runner
        recorder = host_recorder()
        if recorder is None or getattr(self._runner, "_checkpointer", None) is not None:
            return self._runner
        inherited = self._inherited_runner
        if inherited is not None and inherited[0] is recorder:
            return inherited[1]
        try:
            bound = self._runner.with_checkpointer(recorder)
        except TypeError:
            # The one documented raise: this runner class has no
            # checkpointer seam, so there is nothing to inherit into.
            bound = self._runner
        self._inherited_runner = (recorder, bound)
        return bound

    # --- Shared helpers ---

    def _drive_sync(
        self,
        operation: WriteOperation,
        *,
        event_processors: list[Any] | None = None,
        parent_span_id: str | None = None,
        parent_run_id: str | None = None,
    ) -> Any:
        """Execute one shared write plan with a synchronous runner."""
        try:
            action = next(operation)
        except StopIteration as complete:
            return complete.value
        while True:
            if isinstance(action, RunGraph):
                try:
                    nested_options: dict[str, Any] = {"event_processors": event_processors}
                    if parent_span_id is not None:
                        nested_options["_parent_span_id"] = parent_span_id
                        nested_options["_parent_run_id"] = parent_run_id
                    if action.degrade:
                        nested_options["error_handling"] = "continue"
                    response = self._recipe_runner(parent_run_id).run(
                        action.graph,
                        **nested_options,
                        **action.input_values(),
                    )
                except Exception as error:
                    try:
                        action = operation.throw(error)
                    except StopIteration as complete:
                        return complete.value
                    continue
            elif isinstance(action, RunOperations):
                response = [
                    self._drive_sync(
                        child,
                        event_processors=event_processors,
                        parent_span_id=parent_span_id,
                        parent_run_id=parent_run_id,
                    )
                    for child in action.operations
                ]
            else:
                raise TypeError(f"unsupported write effect: {type(action).__name__}")
            try:
                action = operation.send(response)
            except StopIteration as complete:
                return complete.value

    async def _run_write_step_async(self, step: Callable[[], Any]) -> tuple[bool, Any]:
        """One write-plan step under the store's execution policy.

        ``thread_safe`` stores run the step on a worker thread so their
        synchronous IO cannot stall the event loop; other stores run it
        inline, preserving thread affinity. An off-loop step always SETTLES
        before control returns (see ``to_thread_settled``) — a worker thread
        cannot be interrupted, so on cancellation we wait for it rather than
        let the caller observe cancellation while the store is still
        mutating."""
        if not self._store.thread_safe:
            return _run_write_step(step)
        return await to_thread_settled(_run_write_step, step)

    async def _drive_async(
        self,
        operation: WriteOperation,
        *,
        event_processors: list[Any] | None = None,
        parent_span_id: str | None = None,
        parent_run_id: str | None = None,
    ) -> Any:
        """Execute the same write plan; runner actions are awaited and the
        segments between yields — where all the plan's store IO happens —
        run under the store's execution policy (see _run_write_step_async)."""
        done, action = await self._run_write_step_async(partial(next, operation))
        if done:
            return action
        while True:
            if isinstance(action, RunGraph):
                try:
                    nested_options: dict[str, Any] = {"event_processors": event_processors}
                    if parent_span_id is not None:
                        nested_options["_parent_span_id"] = parent_span_id
                        nested_options["_parent_run_id"] = parent_run_id
                    if action.degrade:
                        nested_options["error_handling"] = "continue"
                    response = await self._recipe_runner(parent_run_id).run(
                        action.graph,
                        **nested_options,
                        **action.input_values(),
                    )
                except Exception as error:
                    done, action = await self._run_write_step_async(partial(operation.throw, error))
                    if done:
                        return action
                    continue
            elif isinstance(action, RunOperations):
                semaphore = asyncio.Semaphore(action.max_concurrency)

                async def drive_child(child: WriteOperation, semaphore: asyncio.Semaphore = semaphore) -> Any:
                    async with semaphore:
                        return await self._drive_async(
                            child,
                            event_processors=event_processors,
                            parent_span_id=parent_span_id,
                            parent_run_id=parent_run_id,
                        )

                tasks = [asyncio.create_task(drive_child(child)) for child in action.operations]
                try:
                    response = await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    drain = asyncio.ensure_future(asyncio.gather(*tasks, return_exceptions=True))
                    while not drain.done():
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.shield(drain)
                    drain.result()
                    raise
            else:
                raise TypeError(f"unsupported write effect: {type(action).__name__}")
            done, action = await self._run_write_step_async(partial(operation.send, response))
            if done:
                return action

    def recipe_fingerprint(self) -> str:
        """Return the current recipe-only fingerprint for this table.

        The fingerprint includes node definitions, component configurations,
        and bound plain values, but never source-row input values.
        """
        self._ensure_analyzed()
        return self._provenance_policy.current_recipe_fingerprint()

    def recipe_drift(self) -> RecipeDrift:
        """Which stored rows were derived under something other than today's recipe.

        A pure stored-column comparison: each row's ``_recipe_fingerprint``
        stamp against the current recipe-only fingerprint (node code +
        component configs + bound plain values — never input values). Reads
        project ONLY identity/reserved columns, so content bytes never leave
        the disk regardless of table size. Rows with no stamp (written before
        stamping existed) count as UNKNOWN — honestly stale, never current.
        """
        self._ensure_analyzed()
        root = self._table_recipe_drift(
            self._spec.name,
            self._identity,
            self._provenance_policy.current_recipe_fingerprint(),
            child=False,
        )
        children = tuple(
            self._table_recipe_drift(
                child_spec.name,
                child_spec.identity,
                self._provenance_policy.current_child_recipe_fingerprint(child_spec),
                child=True,
            )
            for child_spec in self._spec.children
        )
        return replace(root, children=children)

    def _table_recipe_drift(self, table_name: str, identity: str, current_fingerprint: str, *, child: bool) -> RecipeDrift:
        columns = [identity, "_write_gen"]
        if child:
            columns.append(PARENT_LINK_COLUMN)
        # A store that raises on unknown projected columns (LanceDB) reports
        # its physical schema; only ask for the stamp when it exists there. A
        # store that cannot introspect (``column_names() == []``) either
        # returns full rows or silently omits missing projected keys — both
        # read the stamp when present and as None when not.
        physical = self._store.column_names(table_name)
        if not physical or RECIPE_COLUMN in physical:
            columns.append(RECIPE_COLUMN)
        rows = self._store._read_projected(table_name, columns=columns)
        rows = _dedup_child_rows(rows, identity) if child else _dedup_rows(rows, identity)
        current = unknown = 0
        drifted: list[str | tuple[str, str]] = []
        for row in rows:
            stamp = row.get(RECIPE_COLUMN)
            if not isinstance(stamp, str) or not stamp:
                unknown += 1
            elif stamp == current_fingerprint:
                current += 1
            else:
                row_id = str(row[identity])
                drifted.append((str(row[PARENT_LINK_COLUMN]), row_id) if child else row_id)
        return RecipeDrift(table=table_name, total=len(rows), current=current, drifted=len(drifted), unknown=unknown, rows=tuple(drifted))

    # --- Public API ---

    @property
    def table_name(self) -> str:
        """The root table's physical name (e.g. for an index ``on=`` target)."""
        self._ensure_analyzed()
        return self._spec.name

    @property
    def graph(self) -> Graph:
        """The graph artifact this table persists."""
        return self._source_graph

    @property
    def store(self) -> TableStore:
        """The table's analyzed public storage boundary."""
        self._ensure_analyzed()
        return self._store

    @property
    def child_table_names(self) -> tuple[str, ...]:
        """The child (mapped) tables' physical names, in declaration order.

        The public accessor for the name an application passes to
        ``create_index(on=...)`` for a 1:many derivation step — so callers never
        reach into ``_spec.children`` to find it.
        """
        self._ensure_analyzed()
        return tuple(child.name for child in self._spec.children)

    def visualize(self, *, include_children: bool = True, **kwargs) -> Any:
        self._ensure_analyzed()
        return render_hypertable(
            self._graph,
            self._spec,
            self._map_over_nodes,
            self._components,
            include_children=include_children,
            options=kwargs,
        )

    def count(self) -> int:
        self._ensure_analyzed()
        rows = self._store._read_projected(self._spec.name, columns=[self._identity, "_write_gen"])
        return len(_dedup_rows(rows, self._identity))

    def status(self) -> TableStatus:
        """Report which stored rows would re-derive if sync ran now, without deriving anything.

        Read-only and runner-free: recomputes each row's fingerprint from its
        stored source values plus the *current* node code and component configs,
        and compares it with the fingerprint stored when the row was written.
        Child tables are checked with their scoped child fingerprints.
        """
        self._ensure_analyzed()
        rows = _dedup_rows(self._store.read_rows(self._spec.name), self._identity)
        stale_column_counts: dict[str, int] = {}
        root = self._classify_rows(
            rows,
            identity=self._identity,
            fingerprint_of=lambda row: self._provenance_policy.root_fingerprint(self._provenance_policy.source_inputs(row)),
            on_stale=lambda row: self._count_stale_columns(row, stale_column_counts),
        )
        children = tuple(self._child_status(child_spec) for child_spec in self._spec.children)
        return TableStatus(
            table=self._spec.name,
            children=children,
            stale_columns=tuple(sorted(stale_column_counts.items())),
            **root,
        )

    def _count_stale_columns(self, row: dict[str, Any], counts: dict[str, int], spec: TableSpec | None = None) -> None:
        """Attribute a stale row to the specific columns whose provenance no longer matches."""
        row = self._provenance_policy.restated(row, spec)
        values = self._provenance_policy.stored_values(row, spec)
        stale: set[str] = set()
        for node in self._provenance_policy.nodes_in_dependency_order(spec):
            prov = self._provenance_policy.node_provenance(node, values, spec)
            for c in self._provenance_policy.node_columns(node, spec):
                if prov is None or not self._provenance_policy.column_is_fresh(c, prov, values, row, spec):
                    stale.add(c.name)
        for name in stale:
            counts[name] = counts.get(name, 0) + 1

    def _child_status(self, child_spec: TableSpec) -> TableStatus:
        rows = _dedup_child_rows(self._store.read_rows(child_spec.name), child_spec.identity)
        stale_column_counts: dict[str, int] = {}
        recipe = self._provenance_policy.current_child_recipe_fingerprint(child_spec)

        def current_fingerprint(row: Mapping[str, object]) -> object:
            if row.get(RECIPE_COLUMN) == recipe:
                return row.get("_row_fingerprint")
            return self._provenance_policy.child_fingerprint(self._provenance_policy.child_source_inputs(row, child_spec), child_spec)

        counts = self._classify_rows(
            rows,
            identity=child_spec.identity,
            fingerprint_of=current_fingerprint,
            on_stale=lambda row: self._count_stale_columns(row, stale_column_counts, spec=child_spec),
        )
        return TableStatus(table=child_spec.name, stale_columns=tuple(sorted(stale_column_counts.items())), **counts)

    def _classify_rows(self, rows: list[dict[str, Any]], *, identity: str, fingerprint_of: Any, on_stale: Any = None) -> dict[str, Any]:
        """Split stored rows into fresh / stale / errored for a status report."""
        fresh = stale = errored = 0
        stale_ids: list[str] = []
        errored_ids: list[str] = []
        for row in rows:
            id_val = str(row.get(identity, ""))
            stored = RowStatus.of_stored(row)
            if stored is RowStatus.ERROR:
                errored += 1
                errored_ids.append(id_val)
            elif stored is RowStatus.PARTIAL:
                # Its sources still fingerprint clean, but columns are missing:
                # report the work sync() would redo, never "fresh".
                stale += 1
                stale_ids.append(id_val)
                if on_stale is not None:
                    on_stale(row)
            elif row.get("_row_fingerprint") == fingerprint_of(row):
                fresh += 1
            else:
                stale += 1
                stale_ids.append(id_val)
                if on_stale is not None:
                    on_stale(row)
        return {
            "total": len(rows),
            "fresh": fresh,
            "stale": stale,
            "errored": errored,
            "stale_ids": tuple(sorted(stale_ids)),
            "errored_ids": tuple(sorted(errored_ids)),
        }

    def get(self, identity_value: str, *, as_of: int | None = None) -> dict[str, Any] | None:
        """One public row, or ``None``; ``as_of`` reads it as that version left it (needs ``keep_history=True``)."""
        self._ensure_analyzed()
        if as_of is not None:
            rows = self._rows_as_of(self._spec, as_of, [(self._identity, "eq", identity_value)])
            return _public_row(rows[0], self._spec) if rows else None
        missing = self._declared_columns.missing_names(self._spec.name)
        row = self._store.read_one(self._spec.name, self._identity, identity_value)
        if row is None:
            return None
        return _public_row(fill_nulls([row], missing)[0], self._spec)

    def explain(self, identity_value: str) -> dict[str, dict[str, Any]]:
        """Resolve a row's per-column recipe to the readable source of THIS table's nodes.

        For each derived column with one producer returns ``{"provenance":
        <node definition hash>, "source": <node source verbatim>}``, pulled
        from the store's recipe journal (commits or not). The ``provenance``
        key is the node's DEFINITION hash (stable across rows, the journal
        key), NOT the row's value-chained ``_provenance_*`` stamp — the
        journal deliberately holds recipe meaning, one payload per recipe,
        never one per row.

        A routed union column has SEVERAL producers, and which one derived
        THIS row is not durably recorded — attributing it to any single node
        would fabricate provenance. Such a column instead returns
        ``{"producers": {<node name>: {"provenance": ..., "source": ...}}}``
        with every producer's recipe labeled by node name. Row-actual
        attribution would require a durable producer identifier on the row
        and is out of scope here.

        The source reported is that of the node objects bound to THIS table
        instance — i.e. the recipe the row would derive under now. On a fresh or
        just-synced row that IS the recipe the row was derived under. To resolve
        an OLD stamp captured before a recipe change (the durable "what was it
        derived under, no git" guarantee), keep the stamp and call
        ``resolve_provenance`` — a direct journal lookup that never depends on the
        current table's nodes. A column whose recipe was never journaled resolves
        to ``source=None`` rather than raising, so explain over a
        partially-journaled legacy row degrades instead of blowing up.
        """
        self._ensure_analyzed()
        row = self._store.read_one(self._spec.name, self._identity, identity_value)
        if row is None:
            raise KeyError(identity_value)

        def entry(producer: Any) -> dict[str, str | None]:
            def_hash = compute_node_definition_hash(producer)
            return {"provenance": def_hash, "source": self._write_planner.journal.resolve(def_hash)}

        explained: dict[str, dict[str, Any]] = {}
        for c in self._provenance_policy.derived_columns():
            if c.produced_by is None:
                continue
            producers = self._provenance_policy.column_producers(c)
            if len(producers) == 1:
                explained[c.name] = entry(producers[0])
            else:
                explained[c.name] = {"producers": {getattr(producer, "name", repr(producer)): entry(producer) for producer in producers}}
        return explained

    def resolve_provenance(self, stamp: str) -> str | None:
        """The recipe text a provenance/definition hash was journaled under, or None.

        The public single-verb resolver behind ``explain``: hand it any stamp
        (a column's ``_provenance_*`` value, a bare node definition hash, a
        config/bound-value payload hash) and get the readable payload back.
        """
        self._ensure_analyzed()
        return self._write_planner.journal.resolve(stamp)

    def journal_rows(self) -> list[dict[str, Any]]:
        """Every journaled ``(hash, kind, payload, first_seen_at)`` row — the raw recipe journal."""
        self._ensure_analyzed()
        return self._write_planner.journal.rows()

    def rows(
        self, where: RowFilter | None = None, *, limit: int | None = None, columns: list[str] | None = None, as_of: int | None = None
    ) -> list[dict[str, Any]]:
        """Return public rows matching a store predicate; ``columns`` reads and returns only those columns.

        ``as_of`` reads the rows as that version left them, in key order (needs ``keep_history=True``).
        """
        columns = check_public_columns(columns)
        self._ensure_analyzed()
        require_stored("HyperTable.rows()", self._spec, [*(columns or ()), *_filtered_columns(where)])
        predicate = _where_predicate(where)
        if as_of is None:
            rows = self._newest_rows(predicate, limit=limit, columns=columns)
        else:
            rows = self._rows_as_of(self._spec, as_of, predicate, limit=limit, columns=columns)
        return self._store._project_rows([_public_row(row, self._spec) for row in rows], columns)

    def _newest_rows(self, where: list[tuple[str, str, Any]], *, limit: int | None = None, columns: list[str] | None = None) -> list[dict[str, Any]]:
        """The stored root rows whose newest generation matches ``where``."""
        with self._one_state():
            return self._declared_columns.newest_rows(self._spec.name, (self._identity,), where, limit=limit, columns=columns)

    # --- History (keep_history=True) ---

    @property
    def last_version(self) -> int:
        """The newest version of this table, child rows included; 0 before the first write. Needs ``keep_history=True``."""
        return self._require_history("last_version").head().version

    def versions(
        self, identity_value: str | None = None, *, since: int = 0, limit: int | None = None, columns: list[str] | None = None
    ) -> list[RowVersion]:
        """Every version of the root rows after ``since``, oldest first, deletions included; of one row when it is named.

        To follow the table, pass the last ``version`` you read as the next ``since``. ``limit`` counts versions, and
        all the matching rows of a version come together, so that cursor never skips one. Child rows have their own
        feed, ``child(...).versions()``, with a cursor of its own. Needs ``keep_history=True``.
        """
        columns = check_public_columns(columns)
        self._ensure_analyzed()
        require_stored("HyperTable.versions()", self._spec, columns or ())
        where = [] if identity_value is None else [(self._identity, "eq", identity_value)]
        public_row = partial(_public_row, spec=self._spec)
        return self._row_versions(self._spec, where, public_row, since=since, limit=limit, columns=columns, held=columns)

    def _one_state(self) -> contextlib.AbstractContextManager[None]:
        """Reads inside see one committed state when this table keeps history."""
        return contextlib.nullcontext() if self._history is None else self._history.reading()

    def _require_history(self, asked: str) -> TableHistory:
        self._ensure_analyzed()
        if self._history is None:
            raise ValueError(
                f"HyperTable {self._spec.name!r} keeps no history, and {asked} needs it.\n\n"
                "A table keeps the versions of its rows only when it was created with keep_history=True.\n\n"
                "How to fix: open a new store with as_table(..., keep_history=True), or read the rows as they are now."
            )
        return self._history

    def _rows_as_of(
        self, spec: TableSpec, as_of: int, where: list[tuple[str, str, Any]], *, limit: int | None = None, columns: list[str] | None = None
    ) -> list[dict[str, Any]]:
        """The stored rows of ``spec`` as version ``as_of`` left them, with ``None`` in each column the stored table still lacks."""
        history = self._require_history("as_of=")
        with history.reading():
            last = history.head().version
            if isinstance(as_of, bool) or not isinstance(as_of, int) or not 0 <= as_of <= last:
                raise ValueError(
                    f"HyperTable {self._spec.name!r} has no version {as_of!r}.\n\n"
                    f"as_of takes a whole number from 0, before the first write, to last_version, now {last}.\n\n"
                    "How to fix: pass a version that versions() or last_version returned."
                )
            missing = self._declared_columns.missing_names(spec.name)
            stored = None if columns is None else [name for name in columns if name not in missing]
            return fill_nulls(history.rows(spec, as_of, _as_predicate(where) or [], limit=limit, columns=stored), missing)

    def _row_versions(
        self,
        spec: TableSpec,
        where: list[tuple[str, str, Any]],
        public_row: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        since: int,
        limit: int | None,
        columns: list[str] | None,
        held: list[str] | None,
    ) -> list[RowVersion]:
        """The versions of the rows of ``spec`` that match. ``held`` names the stored columns behind the public ``columns``."""
        history = self._require_history("versions()")
        for name, value, lowest in (("since", since, 0), ("limit", 1 if limit is None else limit, 1)):
            if isinstance(value, bool) or not isinstance(value, int) or value < lowest:
                raise ValueError(
                    f"versions() cannot take {name}={value!r}.\n\n"
                    "since is the last version you have read, 0 for none, and limit is how many versions to return, 1 or more.\n\n"
                    f"How to fix: pass {name} as a whole number, {lowest} or more."
                )
        with history.reading():
            missing = self._declared_columns.missing_names(spec.name)
            stored = None if held is None else [STATUS_COLUMNS[0], *(name for name in held if name not in missing)]
            found = history.versions(spec, _as_predicate(where) or [], since=since, limit=limit, columns=stored)
        versions: list[RowVersion] = []
        for row in fill_nulls(found, missing):
            removed = bool(row[HISTORY_REMOVED_COLUMN])
            versions.append(
                RowVersion(
                    id=_normalize_value(row[spec.identity]),
                    parent_id=None if spec.parent_link is None else _normalize_value(row[spec.parent_link]),
                    version=int(row[HISTORY_VERSION_COLUMN]),
                    status=None if removed else RowStatus.of_stored(row),
                    row=None if removed else self._store._project_rows([public_row(row)], columns)[0],
                )
            )
        return versions

    def waiting(self) -> tuple[WaitingRow, ...]:
        """Return the typed inbox of rows blocked on a human answer."""
        self._ensure_analyzed()
        rows = self._newest_rows([("_status", "eq", RowStatus.WAITING.stored_value)])
        waiting: list[WaitingRow] = []
        for row in rows:
            pause, provenance = deserialize_question(row[QUESTION_COLUMN])
            waiting.append(WaitingRow(str(row[self._identity]), pause, _public_row(row, self._spec), provenance))
        return tuple(waiting)

    def errors(self) -> tuple[ErroredRow, ...]:
        """Return rows whose stored derivation failed."""
        self._ensure_analyzed()
        rows = self._newest_rows([("_status", "eq", RowStatus.ERROR.stored_value)])
        return tuple(ErroredRow(str(row[self._identity]), str(row.get("_error") or ""), _public_row(row, self._spec)) for row in rows)

    def partial(self) -> tuple[PartialRow, ...]:
        """Return rows that kept some derived columns and nulled the rest.

        Written under ``on_error="store"``, after a failure or when a run was
        stopped before the row was finished. Each row carries one
        ``ColumnChange`` per nulled column naming the column, the node, and
        why it holds no value — plus one per fan-out whose boundary raised or
        that a stop cut short, naming its ``map_over`` input, which is not a key of ``row``.
        ``status()`` counts these rows as needing heal and the next ``sync()``
        re-derives exactly the nulled columns and re-runs any failed boundary.
        """
        self._ensure_analyzed()
        rows = self._newest_rows([("_status", "eq", RowStatus.PARTIAL.stored_value)])
        return tuple(PartialRow(str(row[self._identity]), deserialize_changes(row.get(CHANGES_COLUMN)), _public_row(row, self._spec)) for row in rows)

    def child(self, name: str) -> ChildTable:
        """Return the handle for one child grain by physical name or identity."""
        self._ensure_analyzed()
        for child_spec in self._spec.children:
            if name in (child_spec.name, child_spec.identity):
                return ChildTable(self, child_spec)
        available = ", ".join(child.name for child in self._spec.children) or "none"
        raise KeyError(
            "unknown child table requested from HyperTable.\n\n"
            f"Requested: {name!r}\nAvailable: {available}\n\n"
            "How to fix: pass one of child_table_names to child()."
        )

    def attach(
        self,
        name: str,
        *,
        graph: Graph,
        outputs: Mapping[str, str],
    ) -> MaterializationBranch:
        """Persist or reopen a Materialization Branch rooted in this table.

        ``attach`` records the branch and its lineage plan without deriving.
        Call ``branch.sync()`` to converge its artifacts from current root rows.
        """

        self._ensure_analyzed()
        if self._history is not None:
            raise GraphConfigError(
                f"HyperTable {self._spec.name!r} keeps history, so it takes no Materialization Branch.\n\n"
                "A branch writes its columns into the table's own rows, outside the commits that make versions.\n\n"
                "How to fix: attach the branch to a table without keep_history=True, or derive the values in this table's graph."
            )
        for place, hidden in (
            (f"table {self._spec.name!r}", {column for columns in self._excluded.values() for column in columns}),
            ("the branch graph", ephemeral_columns(graph) if isinstance(graph, Graph) else set()),
        ):
            if hidden:
                raise GraphConfigError(
                    f"HyperTable.attach() cannot use {place}, which leaves out {', '.join(map(repr, sorted(hidden)))}.\n\n"
                    "A branch derives from the stored columns of the table's rows, and no row holds an excluded value.\n\n"
                    "How to fix: store those columns in both graphs, or derive the branch's values in this table's own graph."
                )
        if self._branches_obj is None:
            from hypergraph.materialization._branches import BranchPolicy

            self._branches_obj = BranchPolicy(self)
        branch = self._branches_obj.attach(name, graph, outputs)
        warn_on_unreported_settings(graph, stacklevel=2)
        return branch

    # --- Named indexes (persisted query specs) ---
    #
    # An index is a projection, not a table: a named, persisted query spec over
    # a vector column that already lives in the (root or child) table. The
    # LanceDB store ANN-searches that column directly — no separate artifact.
    # Materializing into external backends (Chroma, Azure Search) is an
    # application-layer concern, out of scope here.

    def create_index(
        self,
        name: str,
        *,
        on: str | None = None,
        rows: Any = None,
        text: str | None = None,
        vector: str | None = None,
    ) -> dict[str, Any]:
        """Record a named query spec: which table, which vector column, which row slice."""
        self._ensure_analyzed()
        return self._indexes.create(name, on=on, rows=rows, text=text, vector=vector)

    def list_indexes(self) -> list[dict[str, Any]]:
        """The persisted index specs, each with ``current``: does its recorded recipe match the recipe now?"""
        self._ensure_analyzed()
        return self._indexes.list()

    def drop_index(self, name: str) -> None:
        self._ensure_analyzed()
        self._indexes.drop(name)

    def search(
        self,
        query_vector: list[float],
        *,
        index: str,
        limit: int = 10,
        where: Any = None,
    ) -> list[dict[str, Any]]:
        """Vector search through a named index: public rows plus a ``_distance`` field.

        ``where`` is an optional query-time pre-filter (dict or predicate
        tuples) that stacks on top of the index's own recorded ``rows`` slice:
        both are applied, so a caller can narrow one search (e.g. by
        ``station``) without minting a separate index.
        """
        self._ensure_analyzed()
        table, hits = self._indexes.search(query_vector, index=index, limit=limit, where=where)
        excluded = frozenset() if table is None else table.excluded
        results = []
        for row in hits:
            distance = row.pop("_distance", None)
            public = _public_row(row, self._spec, excluded=excluded)
            if PARENT_LINK_COLUMN in row:
                public[self._identity] = _normalize_value(row[PARENT_LINK_COLUMN])
            public["_distance"] = _normalize_value(distance)
            results.append(public)
        return results

    def set(self, where: Any, **fields: Any) -> int | Awaitable[int]:
        """Bulk metadata update for all rows matching a predicate."""
        self._require_writable("HyperTable.set()", [*fields, *_filtered_columns(where)])
        if self._is_async_runner():
            return self._set_async(where, fields)
        return self._write_planner.set_rows(tuple(_where_predicate(where)), fields)

    async def _set_async(self, where: Any, fields: dict[str, Any]) -> int:
        _done, value = await self._run_write_step_async(partial(self._write_planner.set_rows, tuple(_where_predicate(where)), fields))
        return value

    @staticmethod
    def _insert_items(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        if args and isinstance(args[0], list):
            return args[0]
        if kwargs:
            return [kwargs]
        raise ValueError(
            "HyperTable.insert() requires one keyword row or a list of row dictionaries.\n\n"
            "Received no row values.\n\n"
            "How to fix: call insert(item_id='i-1', ...) or insert([{'item_id': 'i-1', ...}])."
        )

    def insert(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> RowReceipt | TableReceipt | Awaitable[RowReceipt | TableReceipt]:
        items = self._insert_items(*args, **kwargs)
        single = not (args and isinstance(args[0], list))
        operation = self._plan_insert(items)
        if self._is_async_runner():
            return self._insert_async(operation, single=single)
        receipt = self._drive_sync(operation)
        return receipt.receipts[0] if single else receipt

    def _plan_insert(self, items: list[dict[str, object]]) -> WriteOperation:
        self._ensure_analyzed()
        items = require_row_identity("HyperTable.insert()", self._identity, items)
        self._require_writable("HyperTable.insert()", {name for item in items for name in item})
        return self._write_planner.insert(items)

    def as_node(
        self,
        *,
        name: str | None = None,
        output_name: str = "receipt",
    ) -> HyperNode:
        """Return a node that inserts and derives one identity-bearing source row."""
        from hypergraph.materialization._node import MaterializationNode

        return MaterializationNode(self, name=name, output_name=output_name)

    async def _insert_async(self, operation: WriteOperation, *, single: bool) -> RowReceipt | TableReceipt:
        receipt = await self._drive_async(operation)
        return receipt.receipts[0] if single else receipt

    def update(self, identity_value: str, **changes: Any) -> RowReceipt | Awaitable[RowReceipt]:
        """Update a row's sources, answers or metadata; a changed source re-derives what depends on it.

        A dict the row brings for ``map_over`` adds, changes and retires child rows by key; left out, they stay.
        A column a node computes is refused with ``ValueError``.
        """
        self._require_writable("HyperTable.update()", changes)
        require_public_changes("HyperTable.update()", self._spec.identity, changes)
        refuse_computed_columns("HyperTable.update()", self._spec, changes)
        operation = self._write_planner.update(identity_value, changes)
        if self._is_async_runner():
            return self._drive_async(operation)
        return self._drive_sync(operation)

    def rederive_row(self, identity_value: str, **sources: Any) -> RowReceipt | Awaitable[RowReceipt]:
        """Re-derive one row and its child rows, running every step again; ``KeyError`` when it is not stored.

        The row's stored sources and answers are its inputs, and nothing stored is reused: no step is skipped
        because its inputs match. Values set on its child rows after their birth are kept. A cache inside a
        component still answers unless the caller turns it off. ``sources`` replaces the stored values it names,
        and a name that is not a source is a ``ValueError``.
        """
        self._require_writable("HyperTable.rederive_row()")
        operation = self._write_planner.rederive_row(identity_value, sources)
        if self._is_async_runner():
            return self._drive_async(operation)
        return self._drive_sync(operation)

    def delete(self, identity_value: str) -> None | Awaitable[None]:
        """Delete a row and cascade-delete its children."""
        self._require_writable("HyperTable.delete()")
        if self._is_async_runner():
            return self._delete_async(identity_value)
        return self._write_planner.delete(identity_value)

    async def _delete_async(self, identity_value: str) -> None:
        # The cascade delete is one store-IO step; same execution policy.
        await self._run_write_step_async(partial(self._write_planner.delete, identity_value))

    def sync(self, items: Iterable[Mapping[str, object]]) -> TableReceipt | Awaitable[TableReceipt]:
        """Reconcile: insert new, update changed, delete missing, skip unchanged. ``items`` is read once, so it may be an iterator.

        Unchanged parents self-repair child damage (#204, #314): sync()
        inspects each child table once per unchanged parent row — recorded
        fan-out count and stored ``_status`` vs physically present
        deduplicated child rows — and runs the child graph only for the
        children that are missing or stored as an error row
        (``on_error="store"``). When the fan-out boundary also produces a
        stored parent column, the repair runs the parent's nodes once as well
        (the child graph stays scoped), and the parent row is rewritten only
        when one of its recorded stamps moved or is missing (#468). The
        repair reports ``HEALED`` when everything it derived landed healthy,
        and ``UPDATED`` when a retry failed again and left the child in error.
        When the recorded count matches the child rows present and every one
        is complete, the row is a zero-execution ``SKIPPED``: the probe itself
        never writes, and a repair pass that only re-stamps unchanged rows
        derives nothing and stays ``SKIPPED`` too.
        """
        self._ensure_analyzed()
        items = require_row_identity("HyperTable.sync()", self._identity, items)
        self._require_writable("HyperTable.sync()", {name for item in items for name in item})
        operation = self._write_planner.sync(items)
        if self._is_async_runner():
            return self._drive_async(operation)
        return self._drive_sync(operation)

    def rederive(
        self,
        column: str,
        *,
        missing_only: bool = False,
    ) -> TableReceipt | Awaitable[TableReceipt]:
        """Re-derive one column, optionally only where its value is missing.

        A column the table does not store is missing in every row, so ``missing_only`` is a ``ValueError`` for it."""
        self._require_writable("HyperTable.rederive()", [column] if missing_only else ())
        operation = self._write_planner.derive_column(column, backfill=missing_only)
        if self._is_async_runner():
            return self._drive_async(operation)
        return self._drive_sync(operation)
