"""What a HyperTable write derives, and what its receipt may claim.

This module plans writes; it does not shape rows (``_row_builder``) and does
not touch the store (``_commit``). What is left is the decision sequence: read
the stored row, classify what this write has to do to it, drive the runner for
exactly the nodes that cannot be reused, and report the physical truth of what
happened.

Two rules hold everywhere below:

- a write plan yields graph execution effects and nothing else, so a runner
  (sync, async, or a test double) can drive it;
- ``WriteOutcome`` is a claim about derivation, so ``SKIPPED`` is only ever
  reported by a path that derived no row and did not re-run a fan-out boundary
  to repair one. An unchanged child row stays where it is, at its own
  generation; re-stamping one that predates the recipe stamp, and retiring a
  row whose item is gone, is bookkeeping: it writes, but it derives
  nothing, and a plan that does only that still reports ``SKIPPED`` — even
  when reaching that conclusion required running the graph, as it does for a
  boundary that also produces a stored parent column.
"""

from __future__ import annotations

import contextlib
import copy
import math
from collections.abc import Collection, Generator, Mapping
from dataclasses import dataclass, replace
from typing import Any

import networkx as nx

from hypergraph import Graph
from hypergraph.exceptions import ChildItemsError, ReplayMismatchError, StaleRowError
from hypergraph.materialization._commit import (
    ChildGenerations,
    ChildWrites,
    DeclaredColumns,
    TableCommitter,
    dedup_child_rows,
    dedup_rows,
    require_stored_key_type,
    write_generation,
)
from hypergraph.materialization._exclude import DigestedValue
from hypergraph.materialization._fingerprint import as_stored
from hypergraph.materialization._history import HistoryCommitter, TableHistory
from hypergraph.materialization._provenance import (
    DerivedChildren,
    FanOutSource,
    GivenChildren,
    Provenance,
    RebuildChildren,
    ReconcileComplete,
    ReconcileResult,
    ReconcileUnavailable,
    RunNode,
    RunRoutedGraph,
    normalize_value,
    split_boundary_provenance,
    stale_stamp,
)
from hypergraph.materialization._recipe_journal import RecipeJournal
from hypergraph.materialization._row_builder import RowBuilder
from hypergraph.materialization._schema import (
    PROVENANCE_PREFIX,
    RECIPE_COLUMN,
    TableSpec,
    is_internal_column,
    refuse_computed_columns,
    require_public_changes,
)
from hypergraph.materialization._types import (
    ChangeReason,
    ColumnChange,
    RowReceipt,
    RowStatus,
    TableReceipt,
    WriteOutcome,
    deserialize_question,
)
from hypergraph.materialization._write_actions import RunGraph, RunOperations, WriteOperation, _Predicate
from hypergraph.nodes.base import HyperNode
from hypergraph.runners import PauseInfo, RunStatus

__all__ = [
    "WritePlanner",
]


# ---------------------------------------------------------------------------
# What one write has to do to one stored row
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SkipWrite:
    """The stored row already answers this write; derive nothing.

    ``refresh_stamps`` marks the one write this arm may still make: a row
    stored before the table stamped recipes needs its stamp, which changes no
    value the reader can see.
    """

    row: dict[str, Any]
    refresh_stamps: bool = False


@dataclass(frozen=True, slots=True)
class ResumeAnswers:
    """Only answers arrived: run the interrupt slice, reusing stored columns."""

    row: dict[str, Any]
    answers: frozenset[str]


@dataclass(frozen=True, slots=True)
class ReconcileColumns:
    """A stored row can be converged column by column, reusing what is fresh.

    Reconciliation can still turn out to be impossible once the planner walks
    the columns (a stored value the value chain cannot account for), in which
    case this arm falls through to ``FullDerive``.
    """

    row: dict[str, Any]
    parent_skipped: bool


@dataclass(frozen=True, slots=True)
class FullDerive:
    """Run the whole graph: there is no stored row worth reusing."""

    row: dict[str, Any] | None
    parent_skipped: bool


WriteClass = SkipWrite | ResumeAnswers | ReconcileColumns | FullDerive


@dataclass(frozen=True)
class _PausedConvergence:
    pause: PauseInfo
    outputs: dict[str, Any]
    provenances: dict[str, str]
    provenance: str


class RunStopped(Exception):
    """A run was stopped before it had derived everything a row needs."""

    def __init__(self) -> None:
        super().__init__("the run was stopped before this row was finished; the next write finishes it")


@dataclass(frozen=True)
class _Degradation:
    """What a degradable run that failed, or a run that was stopped, left behind.

    ``values`` are the outputs the other nodes still produced; ``failures``
    maps each node the runner could blame to its error text. An empty
    ``failures`` means the run failed with nothing to attribute (a plan-level
    error), and the caller must fall back to a total-loss error row — unless it
    was ``stopped``, which blames no node. ``needs_whole_run`` marks a stop that
    left out a step owning no column, which no column-scoped heal would run."""

    values: dict[str, Any]
    failures: dict[str, str]
    error: BaseException | None
    stopped: bool = False
    needs_whole_run: bool = False


@dataclass(frozen=True)
class _DegradedConvergence:
    """Column reconciliation ended at a node that failed or that a stop left unfinished.

    ``degradation.values`` and ``provenances`` cover every column reconciliation
    settled BEFORE that node — reused-fresh ones included. Columns after it were
    never reached, so the caller keeps whatever the stored row already had
    for them. ``derived`` says whether any node ran to its end first."""

    degradation: _Degradation
    provenances: dict[str, str]
    derived: bool


_ConvergenceResult = ReconcileResult | _PausedConvergence | _DegradedConvergence | ReconcileUnavailable


def _run_values(result: Any) -> dict[str, Any]:
    if hasattr(result, "values") and isinstance(result.values, dict):
        return result.values
    if isinstance(result, dict):
        return result
    return {}


def _run_pause(result: Any) -> PauseInfo | None:
    if getattr(result, "paused", False):
        return getattr(result, "pause", None)
    return None


def read_stop(graph: Any, result: Any) -> _Degradation | None:
    """What a stopped run of ``graph`` finished, or ``None`` when no step was left.

    A step the stop overlapped that could see it (a mounted graph, a ``NodeContext``), or a loop, may hold a cut value: not finished.
    """
    if getattr(result, "status", None) is not RunStatus.STOPPED:
        return None
    nodes = graph.nodes
    steps = [step for step in getattr(getattr(result, "log", None), "steps", ()) if step.node_name in nodes]
    last_superstep = max((step.superstep for step in steps), default=0)
    overlapped = [nodes[step.node_name] for step in steps if step.superstep == last_superstep]
    cut = {node.name for node in overlapped if node.nested_graph is not None or getattr(node, "_context_param", None) is not None}
    for group in nx.strongly_connected_components(graph.nx_graph):
        if len(group) > 1 or any(graph.nx_graph.has_edge(name, name) for name in group):
            cut |= group
    finished = {step.node_name for step in steps} - cut
    cut_outputs = {output for name in cut for output in nodes[name].outputs}
    values = {name: value for name, value in _run_values(result).items() if name not in cut_outputs}
    unfinished = [
        node
        for node in nodes.values()
        if node.name not in finished and not node.is_gate and not (node.data_outputs and values.keys() >= set(node.data_outputs))
    ]
    if not unfinished:
        return None
    needs_whole_run = any(not node.data_outputs for node in unfinished)
    return _Degradation(values, {}, RunStopped(), stopped=True, needs_whole_run=needs_whole_run)


def stopped_receipt(identity_value: Any, outcome: WriteOutcome) -> RowReceipt:
    """The receipt of a row a stop left unfinished. ``SKIPPED`` says nothing of it was stored."""
    error = RunStopped()
    return RowReceipt(str(identity_value), outcome, RowStatus.PARTIAL, error=f"{type(error).__name__}: {error}")


def _same_value(left: Any, right: Any) -> bool:
    """Value equality as a reader sees it: NaN is the same value as NaN, element-wise through lists and dicts."""
    if isinstance(left, float) and isinstance(right, float) and math.isnan(left) and math.isnan(right):
        return True
    if isinstance(left, (list, tuple)) and type(left) is type(right):
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_value(left[key], right[key]) for key in left)
    return bool(left == right)


def _pause_provenance(provenances: Mapping[str, str], pause: PauseInfo, *, routed: bool = False) -> str:
    """The provenance stamp an interrupt answer will be stored under.

    A waiting row is only re-openable if the answer carries the provenance of
    the inputs the question was asked from, so a missing stamp is a structural
    error, not a value this plan may invent.
    """
    provenance = provenances.get(pause.response_key) if pause.response_key is not None else None
    if provenance is None:
        raise RuntimeError(
            f"HyperTable could not compute provenance for {'a routed' if routed else 'an'} interrupt answer.\n\n"
            f"Answer column: {pause.response_key!r}\n\n"
            "How to fix: ensure every required interrupt input is a stored source or derived column."
        )
    return provenance


class WritePlanner:
    """Own physical row convergence and yield only graph execution effects."""

    def __init__(
        self,
        graph: Any,
        store: Any,
        spec: TableSpec,
        identity: str,
        components: Mapping[str, Any],
        on_error: str,
        provenance: Provenance,
        columns: DeclaredColumns,
        *,
        page_max_concurrency: int = 16,
        history: TableHistory | None = None,
    ):
        self._graph = graph
        self._store = store
        self._spec = spec
        self._identity = identity
        self._components = dict(components)
        self._on_error = on_error
        self._provenance = provenance
        self._page_max_concurrency = page_max_concurrency
        self._columns = columns
        self._history = history
        self._commit = self._committer()
        self._rows = RowBuilder(self._commit, spec, identity, provenance)
        self._key_types_checked: set[str] = set()

    def _committer(self) -> TableCommitter:
        if self._history is None:
            return TableCommitter(self._store, self._spec, self._identity, self._columns)
        return HistoryCommitter(self._store, self._spec, self._identity, self._columns, self._history)

    def for_call(self) -> WritePlanner:
        """The planner of one call: this one, or with history a copy that stages the call's rows apart from every other call's."""
        if self._history is None:
            return self
        planner = copy.copy(self)
        planner._commit = self._committer()
        planner._rows = RowBuilder(planner._commit, self._spec, self._identity, self._provenance, self.journal)
        return planner

    @property
    def commit(self) -> TableCommitter:
        """This call's store boundary, for a write that plans no graph run."""
        return self._commit

    @property
    def journal(self) -> RecipeJournal:
        return self._rows.journal

    # -- inputs --------------------------------------------------------------

    def _graph_inputs(self, item: Mapping[str, Any], provided: set[str] | None = None) -> dict[str, Any]:
        answers = {column.name for column in self._spec.columns if column.role == "answer"}
        accepted_answers = answers if provided is None else answers & provided
        accepted = self._provenance.run_input_names(self._graph) | accepted_answers
        return {key: value for key, value in item.items() if key in accepted}

    def _whole_run(
        self, item: Mapping[str, object], provided: set[str], existing: Mapping[str, object] | None
    ) -> tuple[Graph, dict[str, object], dict[str, object]]:
        """The graph that derives a whole row, its inputs, and what the row keeps beside its outputs:
        the answers it takes and the steps it leaves out."""
        if existing is None:
            return self._graph, self._graph_inputs(item, provided), {}
        values = {**self._provenance.stored_values(existing), **item}
        graph, stored_outputs = self._provenance.remaining_graph(values, existing)
        answers = self._provenance.reusable_answers(graph, values, existing, provided)
        accepted = self._provenance.run_input_names(graph)
        inputs = {name: value for name, value in item.items() if name in accepted}
        inputs.update({name: value for name, value in stored_outputs.items() if name in graph.inputs.all})
        return graph, {**inputs, **answers}, {**stored_outputs, **answers}

    def _answer_inputs(
        self,
        graph: Graph,
        item: Mapping[str, Any],
        existing: Mapping[str, Any],
        answer_names: set[str],
    ) -> dict[str, Any]:
        values = self._provenance.stored_values(existing)
        values.update(item)
        accepted = self._provenance.run_input_names(graph) | answer_names
        made = {column.name for column in self._provenance.derived_columns() if not self._provenance.column_is_null(values.get(column.name))}
        return {name: values[name] for name in accepted | (made & set(graph.inputs.optional)) if name in values}

    def _source_inputs(self, item: Mapping[str, Any]) -> dict[str, Any]:
        sources = {column.name for column in self._spec.columns if column.role == "source"}
        fan_outs = {name: source.fingerprint for name in self._spec.source_fan_outs if isinstance(source := item.get(name), FanOutSource)}
        return {**{key: value for key, value in item.items() if key in sources}, **fan_outs}

    def run_inputs(self, graph: Graph, inputs: Mapping[str, object], parent_id: object) -> dict[str, object]:
        """``inputs`` of a run of ``graph``, with the dict itself for each ``map_over`` input the row brings, and the value itself
        for each that the plan knows by its digest."""

        def resolve_input(name: str, value: object) -> object:
            if isinstance(value, FanOutSource):
                return self._rows.fan_out_value(name, value, graph, parent_id)
            return value.read() if isinstance(value, DigestedValue) else value

        return {name: resolve_input(name, value) for name, value in inputs.items()}

    @staticmethod
    def _executed_nodes(result: Any) -> set[str]:
        log = getattr(result, "log", None)
        return {step.node_name for step in getattr(log, "steps", ())}

    # -- classification ------------------------------------------------------

    def classify_write(self, item: Mapping[str, object], provided_names: set[str], existing: dict[str, object] | None) -> WriteClass:
        """Decide what this write must do to ``existing``, the stored row it is about to touch.

        Pure: it names one of four arms, so the write plan is a dispatch
        instead of a ladder of overlapping booleans.
        """
        fingerprint = self._provenance.root_fingerprint(self._source_inputs(item))
        answer_names = {column.name for column in self._spec.columns if column.role == "answer"}
        provided_answers = answer_names & provided_names
        source_names = {column.name for column in self._spec.columns if column.role == "source"}.union(self._spec.source_fan_outs)
        source_provided = bool(source_names & provided_names)
        if existing is None:
            return FullDerive(None, parent_skipped=False)

        status = RowStatus.of_stored(existing)
        unchanged = existing.get("_row_fingerprint") == fingerprint
        if unchanged and status is RowStatus.WAITING and not provided_answers:
            return SkipWrite(existing)
        # An unchanged, complete parent is not re-derived. It is still not a
        # skip when it has children: they may be damaged, and only the reconcile
        # arm can tell (#204, #314).
        parent_skipped = unchanged and status is RowStatus.COMPLETE and not provided_answers
        if parent_skipped and not self._spec.children:
            return SkipWrite(existing, refresh_stamps=self._provenance.row_missing_stamp(existing, RECIPE_COLUMN))
        if provided_answers and not source_provided and status in (RowStatus.COMPLETE, RowStatus.WAITING):
            return ResumeAnswers(existing, frozenset(provided_answers))
        if status is not RowStatus.ERROR:
            return ReconcileColumns(existing, parent_skipped)
        return FullDerive(existing, parent_skipped)

    # -- receipts ------------------------------------------------------------

    @staticmethod
    def _receipt_for_row(identity_value: Any, outcome: WriteOutcome, row: Mapping[str, Any]) -> RowReceipt:
        status = RowStatus.of_stored(row)
        if status is RowStatus.WAITING:
            pause, _provenance = deserialize_question(row["_question"])
            return RowReceipt(str(identity_value), outcome, status, pause=pause)
        if status in (RowStatus.ERROR, RowStatus.PARTIAL):
            return RowReceipt(str(identity_value), outcome, status, error=str(row.get("_error") or ""))
        return RowReceipt(str(identity_value), outcome, status)

    def _unchanged_parent_receipt(self, identity_value: Any, before: ChildWrites, *, rebuilt: bool = False) -> RowReceipt:
        """The receipt for a row whose parent this plan did not re-derive.

        ``SKIPPED`` claims this pass derived nothing that survived: no row was
        derived. Leaving the unchanged child rows where they are, re-stamping
        one that predates the recipe stamp, and retiring a row whose item is
        gone, is bookkeeping and keeps the skip —
        and so does running the graph only to arrive there, which is what a
        boundary that also produces a stored parent column forces.

        Repair work is the other case — either the fan-out boundary re-ran to
        return the child items again (``rebuilt``), or a child row was derived.
        A repair is ``HEALED`` when everything it derived landed healthy, and
        plain ``UPDATED`` when a child is still stored in error: a heal that
        did not heal is not a heal (#204, #314).
        """
        repair = self._commit.child_writes.since(before)
        if not repair.derived and not rebuilt:
            return RowReceipt(str(identity_value), WriteOutcome.SKIPPED, RowStatus.COMPLETE)
        outcome = WriteOutcome.UPDATED if repair.errored else WriteOutcome.HEALED
        return RowReceipt(str(identity_value), outcome, RowStatus.COMPLETE)

    # -- column reconciliation -----------------------------------------------

    def _reconcile(
        self,
        item: dict[str, Any],
        existing: dict[str, Any],
        spec: TableSpec | None = None,
        provided: set[str] | None = None,
        *,
        is_final: bool = False,
    ) -> Generator[RunGraph, Any, _ConvergenceResult]:
        target = spec or self._spec
        target_graph = target.child_graph if spec is not None else self._graph
        if target_graph is None:
            return ReconcileUnavailable()
        # Only the parent table stores partial rows; a child row is whole or errored (#314).
        degrade = self._degrade() and spec is None
        child_rows: dict[str, list[dict[str, object]]] = {}
        for child_spec in target.children:
            if child_spec.from_source:
                continue
            rows = self._commit.read_rows(
                child_spec.name,
                (("_parent_id", "eq", item[target.identity]),),
            )
            child_rows[child_spec.name] = dedup_child_rows(rows, child_spec.identity)
        boundary_counts = {table: len(rows) for table, rows in child_rows.items()}
        incoming = {key: value for key, value in item.items() if provided is None or key in provided}
        state = self._provenance.start_reconcile(
            target, existing, incoming, boundary_counts, graph=target_graph, is_final=is_final, child_rows=child_rows
        )
        derived = False
        while True:
            state, step = self._provenance.next_reconcile_step(state)
            if isinstance(step, ReconcileUnavailable):
                return step
            if isinstance(step, ReconcileComplete):
                return step.result

            if isinstance(step, RunRoutedGraph):
                result = yield RunGraph(step.graph, self.run_inputs(step.graph, step.input_values(), item[target.identity]))
                executed = self._executed_nodes(result)
                stop = read_stop(step.graph, result)
                if stop is not None:
                    stop = replace(stop, values=self._provenance.digest_outputs(stop.values, dict(state.values), target))
                    stamps = self._rows.provenances_for_values({**dict(state.values), **stop.values}, None, executed, target)
                    return _DegradedConvergence(
                        degradation=replace(stop, values={**dict(state.outputs), **stop.values}),
                        provenances={**dict(state.provenances), **{name: stamp for name, stamp in stamps.items() if name in stop.values}},
                        derived=derived or bool(stop.values),
                    )
                run_outputs = self._provenance.digest_outputs(_run_values(result), dict(state.values), target)
                pause = _run_pause(result)
                if pause is not None:
                    provenances = dict(state.provenances)
                    provenances.update(self._rows.provenances_for_values({**dict(state.values), **run_outputs}, pause, executed, target))
                    paused = _PausedConvergence(
                        pause=pause,
                        outputs={name: value for name, value in {**dict(state.outputs), **run_outputs}.items() if name != pause.response_key},
                        provenances=provenances,
                        provenance=_pause_provenance(provenances, pause, routed=True),
                    )
                    earlier = self._provenance.postponed_question(state)
                    return paused if earlier is None else (yield from self._ask_earlier(earlier, paused, item[target.identity]))
                state = self._provenance.apply_routed_result(state, step, run_outputs, executed)
                derived = True
                continue

            graph = self._provenance.column_graph(step.node)
            result = yield RunGraph(graph, self.run_inputs(graph, step.input_values(), item[target.identity]), degrade=degrade)
            degradation = self._run_degradation(graph, result)
            if degradation is not None:
                if step.child_spec is not None and step.kind == "replay" and not degradation.stopped:
                    error = degradation.error or RuntimeError(f"step {step.node.name!r} failed when it ran again for its child rows")
                    state = self._provenance.fail_replay(state, step.child_spec, error)
                    continue
                if step.kind == "replay" and step.needed_by is not None:
                    degradation = replace(degradation, failures=self._attribute_replay_failure(step.node, step.needed_by, degradation.failures))
                return _DegradedConvergence(
                    degradation=replace(degradation, values=dict(state.outputs)),
                    provenances=dict(state.provenances),
                    derived=derived,
                )
            pause = _run_pause(result)
            if pause is not None:
                provenances = dict(state.provenances)
                provenances[pause.response_key] = step.provenance
                return _PausedConvergence(
                    pause=pause,
                    outputs=dict(state.outputs),
                    provenances=provenances,
                    provenance=step.provenance,
                )
            if step.kind == "replay":
                state = self._provenance.apply_replay(state, step, _run_values(result))
                continue
            outputs = self._provenance.digest_outputs(_run_values(result), dict(state.values), target)
            state = self._provenance.apply_reconcile_result(state, step, outputs)
            derived = True

    @staticmethod
    def _attribute_replay_failure(maker: HyperNode, reader: HyperNode, failures: Mapping[str, str]) -> dict[str, str]:
        """A failed replay of ``maker`` as the failure of the step it ran for: what the row records of ``maker`` still stands."""
        error = next(iter(failures.values()), None)
        return {} if error is None else {reader.name: f"{error} (in step {maker.name!r}, which ran again for {reader.name!r})"}

    # -- children ------------------------------------------------------------

    def _ask_earlier(self, question: RunNode, paused: _PausedConvergence, parent_id: object) -> Generator[RunGraph, object, _PausedConvergence]:
        """``paused`` at ``question``, which comes before the one that a gate's run just asked."""
        graph = self._provenance.column_graph(question.node)
        pause = _run_pause((yield RunGraph(graph, self.run_inputs(graph, question.input_values(), parent_id))))
        if pause is None:
            return paused
        provenances = {**paused.provenances, pause.response_key: question.provenance}
        return replace(paused, pause=pause, provenances=provenances, provenance=question.provenance)

    @staticmethod
    def _child_annotations(existing: Mapping[str, Any] | None, spec: TableSpec) -> dict[str, Any]:
        """What a child row holds besides its content: every column that is not a source, a derived value or internal.

        A mapped item supplies these at the row's birth; afterwards they are
        the caller's (``ChildTable.set`` changes exactly these). A row that
        re-derives keeps the ones it holds a value for, as ``update()`` keeps
        a root row's metadata: its content changed, not what was said about
        it. One it holds no value for takes the item's.
        """
        if existing is None:
            return {}
        columns = {column.name for column in spec.columns}
        return {
            key: normalize_value(value)
            for key, value in existing.items()
            if key not in columns and not is_internal_column(key) and not Provenance.column_is_null(value)
        }

    def _lineage_donor(self, child_item: Mapping[str, Any], child_spec: TableSpec) -> dict[str, Any] | None:
        """The newest complete row a NEW child item continues: one holding its values in the spec's lineage fields.

        A new parent row (a new version of a document) makes all-new child
        rows. Reconciling each against the row it continues reuses every node
        whose inputs did not change; a node's provenance is its code, its
        bound values and its direct inputs, so any complete row holding the
        same provenance holds the value that node would produce. A store that
        keeps no column for a lineage field has nothing to match on.
        """
        if not child_spec.lineage or any(field not in child_item for field in child_spec.lineage):
            return None
        if not set(child_spec.lineage) <= set(self._commit.column_names(child_spec.name)):
            return None
        rows = self._commit.read_rows(child_spec.name, tuple((field, "eq", child_item[field]) for field in child_spec.lineage))
        complete = [row for row in rows if RowStatus.of_stored(row) is RowStatus.COMPLETE]
        return self._provenance.restated(max(complete, key=write_generation), child_spec) if complete else None

    def _insert_child_item(
        self,
        parent_id: Any,
        child_item: dict[str, object],
        child_spec: TableSpec,
        bound_graph: Graph,
        child_gens: ChildGenerations,
        fresh: bool = False,
        refused: BaseException | None = None,
    ) -> Generator[RunGraph, Any, bool]:
        """Write one mapped item's row; ``False`` when a stop left it unfinished. ``refused``: why no step of it may run."""
        write_gen = child_gens.for_table(child_spec.name)
        child_identity = child_item[child_spec.identity]
        existing_rows = self._commit.read_rows(
            child_spec.name,
            (
                ("_parent_id", "eq", parent_id),
                (child_spec.identity, "eq", child_identity),
            ),
        )
        existing = max(existing_rows, key=write_generation) if existing_rows else None
        stored = existing
        existing = None if stored is None else self._provenance.restated(stored, child_spec)
        donor = self._lineage_donor(child_item, child_spec) if existing is None and not fresh else None
        recorded = donor if existing is None else existing
        child_item = self._provenance.digest_item(child_item, recorded, child_spec)
        item_stamps = self._provenance.item_stamps(child_item, recorded, child_spec)
        child_inputs = {column.name: child_item[column.name] for column in self._provenance.item_columns(child_spec) if column.name in child_item}
        fingerprint = self._provenance.child_fingerprint(child_inputs, child_spec)
        stored_status = RowStatus.of_stored(existing)
        unchanged = existing is not None and existing.get("_row_fingerprint") == fingerprint
        if stored is not None and unchanged and stored_status is RowStatus.COMPLETE and not fresh:
            if self._provenance.row_missing_stamp(stored, RECIPE_COLUMN):
                stamped = self._rows.stamp_existing_row(child_spec.name, stored, write_gen, child_spec, normalize_values=False)
                self._commit.restamp_child(child_spec.name, stamped)
            else:
                # Its inputs matched, so the row is current where it is:
                # writing it again would only move it to a new generation.
                child_gens.keep(child_spec.name, child_identity)
            return True

        def error_row(error: BaseException, annotations: Mapping[str, Any] | None = None) -> dict[str, Any]:
            return self._rows.child_row(
                child_spec,
                child_item,
                child_identity,
                parent_id,
                fingerprint,
                write_gen,
                status=RowStatus.ERROR,
                error=f"{type(error).__name__}: {error}",
                provenances=item_stamps,
                annotations=annotations,
            )

        if refused is not None:
            self._commit.write_derived_child(child_spec.name, error_row(refused), errored=True)
            return True

        def leave_unfinished() -> None:
            if not self._degrade():
                return
            if unchanged:
                child_gens.keep(child_spec.name, child_identity)
                return
            row = error_row(RunStopped(), self._child_annotations(existing, child_spec))
            self._commit.write_derived_child(child_spec.name, row, errored=True)

        # A row reconciles against its own last derivation; a new row against
        # the row it continues. Either way only the nodes whose inputs changed run.
        # A forced re-derive (`fresh`) reconciles against nothing: every step runs.
        current = existing is not None and stored_status is RowStatus.COMPLETE
        basis = None if fresh else existing if current else donor
        row: dict[str, Any] | None = None
        if basis is not None:
            try:
                reconciled = yield from self._reconcile(child_item, basis, child_spec)
            except Exception as error:
                if self._on_error == "raise":
                    raise
                self._commit.write_derived_child(child_spec.name, error_row(error), errored=True)
                return True
            if isinstance(reconciled, _DegradedConvergence):
                leave_unfinished()
                return False
            if isinstance(reconciled, ReconcileResult):
                row = self._rows.child_row(
                    child_spec,
                    child_item,
                    child_identity,
                    parent_id,
                    fingerprint,
                    write_gen,
                    status=RowStatus.COMPLETE,
                    error=None,
                    outputs=reconciled.output_values(),
                    provenances={**item_stamps, **reconciled.provenance_values()},
                    annotations=self._child_annotations(existing, child_spec),
                )

        if row is None:
            try:
                accepted = child_inputs.keys() | self._provenance.run_input_names(bound_graph, child_spec)
                inputs = {name: value for name, value in child_item.items() if name in accepted}
                result = yield RunGraph(bound_graph, self.run_inputs(bound_graph, inputs, parent_id))
            except Exception as error:
                if self._on_error == "raise":
                    raise
                self._commit.write_derived_child(child_spec.name, error_row(error), errored=True)
                return True
            if read_stop(bound_graph, result) is not None:
                leave_unfinished()
                return False
            child_outputs = self._provenance.digest_outputs(_run_values(result), spec=child_spec)
            row = self._rows.child_row(
                child_spec,
                child_item,
                child_identity,
                parent_id,
                fingerprint,
                write_gen,
                status=RowStatus.COMPLETE,
                error=None,
                outputs=child_outputs,
                provenances={**item_stamps, **self._rows.child_provenances(child_spec, {**child_item, **child_outputs})},
                annotations=self._child_annotations(existing, child_spec),
            )
        self._commit.write_derived_child(child_spec.name, row, errored=False)
        return True

    def _insert_children_items(
        self,
        parent_id: Any,
        child_items: Collection[dict[str, object]],
        child_spec: TableSpec,
        child_gens: ChildGenerations,
        fresh: bool = False,
        refused: Mapping[object, BaseException] | None = None,
    ) -> WriteOperation:
        """Write one child table's rows; ``False`` when a stop left any of them unfinished. The ``refused`` ones, by identity,
        become error rows."""
        if child_spec.child_graph is None:
            return True
        # Allocated before any write in this batch: strictly greater than every
        # physical row currently in the child table, so cleanup (which deletes
        # older generations, except the rows this batch kept) removes every
        # stale row and no tie can survive.
        child_gens.for_table(child_spec.name)
        bound_graph = self._provenance.bind_child_components(child_spec.child_graph)
        errors = refused or {}
        operations = tuple(
            self._insert_child_item(parent_id, item, child_spec, bound_graph, child_gens, fresh, errors.get(item[child_spec.identity]))
            for item in child_items
        )
        return all((yield RunOperations(operations, self._page_max_concurrency))) if operations else True

    def _require_stored_key_types(self, parent_id: object) -> None:
        """Refuse a key type the child tables do not store, before any of them is written."""
        for child_spec in self._spec.children:
            require_stored_key_type(self._commit.store, child_spec.name, child_spec, parent_id, self._key_types_checked)

    def _insert_children(
        self,
        item: Mapping[str, object],
        outputs: Mapping[str, Any],
        child_specs: Collection[TableSpec],
        child_gens: ChildGenerations,
        fresh: bool = False,
    ) -> Generator[RunGraph, Any, list[TableSpec]]:
        """Write the rows of ``child_specs`` from the items one parent run produced, or that the row brings.

        Every fan-out's items are normalized before the first child write, so
        a refusal in any child table leaves all of them untouched (#499).
        Returns the child tables a stop left with unfinished rows.
        """
        parent_id = item[self._identity]
        selected: list[tuple[TableSpec, Collection[dict[str, object]]]] = []
        for child_spec in child_specs:
            source = item[child_spec.map_input] if child_spec.from_source else None
            if source is None or source.value is not None or fresh:
                selected.append((child_spec, self._rows.fan_out_items(item, outputs, child_spec, parent_id)))
            else:
                stale_rows = self._keep_current_children(parent_id, child_spec, child_gens)
                selected.append((child_spec, self._rows.rebuild_child_items(stale_rows, child_spec, source)))
        self._require_stored_key_types(parent_id)
        unfinished: list[TableSpec] = []
        for child_spec, child_items in selected:
            if not (yield from self._insert_children_items(parent_id, child_items, child_spec, child_gens, fresh)):
                unfinished.append(child_spec)
        return unfinished

    def _store_brought_children(
        self, item: Mapping[str, object], child_gens: ChildGenerations, fresh: bool = False
    ) -> Generator[RunGraph, object, list[TableSpec]]:
        """Derive the child rows of the dicts this write brought though the parent row stays unfinished: nothing else keeps
        them for a next write that leaves them out, such as an answer. Returns the child tables a stop cut short."""
        brought = [
            spec
            for spec in self._spec.children
            if isinstance(source := item.get(spec.map_input), FanOutSource) and (fresh or source.value is not None)
        ]
        if not brought:
            return []
        unfinished = yield from self._insert_children(item, {}, brought, child_gens, fresh)
        if unfinished and not self._degrade():
            raise RunStopped()
        left_alone = {spec.map_input for spec in self._spec.children} - {spec.map_input for spec in brought}
        self._commit.cleanup_children(item[self._identity], child_gens, left_alone)
        return unfinished

    def _fan_outs_not_run(self, child_specs: Collection[TableSpec]) -> tuple[ColumnChange, ...]:
        """One ``NOT_RUN`` entry per ``map_over`` input whose child rows a stop left unfinished."""
        named = {spec.map_input: getattr(self._provenance.boundary_node(spec), "name", spec.mapped_by) for spec in child_specs if spec.map_input}
        return tuple(ColumnChange(name, ChangeReason.NOT_RUN, node) for name, node in named.items() if node is not None)

    def _settled_parent(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        outputs: Mapping[str, Any],
        write_gen: int,
        unfinished: Collection[TableSpec],
        provenances: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """The parent row after its fan-outs: ``COMPLETE``, or ``PARTIAL`` when a stop left one of them unfinished."""
        if unfinished and not self._degrade():
            raise RunStopped()
        self._rows.evolve_for_metadata(item)
        row = self._rows.parent_row(item, source_inputs, outputs, write_gen, RowStatus.COMPLETE, provenances=provenances)
        return self._rows.unfinished_fan_out(row, RunStopped(), self._fan_outs_not_run(unfinished)) if unfinished else row

    def _keep_current_children(self, parent_id: object, child_spec: TableSpec, child_gens: ChildGenerations) -> list[dict[str, object]]:
        """Leave the complete child rows derived under today's recipe where they are, and return the others. A fingerprint
        of the stored values can differ from the one they were given, when the store keeps a vector in fewer digits."""
        rows = dedup_child_rows(self._commit.read_rows(child_spec.name, (("_parent_id", "eq", parent_id),)), child_spec.identity)
        current, others = self._provenance.split_current_children(rows, child_spec)
        for row in current:
            child_gens.keep(child_spec.name, row[child_spec.identity])
        return others

    def _fill_items(
        self, items: Collection[dict[str, object]], children: RebuildChildren, parent_id: object
    ) -> tuple[list[dict[str, object]], dict[object, BaseException]]:
        """``items`` with the fields that the dict made again gives them, and, by child identity, why one of them cannot have its
        fields. Under ``on_error="raise"`` the first such reason is raised, before any child runs."""
        filled: list[dict[str, object]] = []
        refused: dict[object, BaseException] = {}
        for item in items:
            try:
                filled.append(self._provenance.fill_item(item, children, parent_id))
            except Exception as error:
                if self._on_error == "raise":
                    raise
                refused[item[children.spec.identity]] = error
                filled.append(item)
        return filled, refused

    def _parent_stamps_stale(self, existing: Mapping[str, Any], provenances: Mapping[str, str | None]) -> bool:
        """Whether an unchanged parent must be rewritten to carry this pass's stamps.

        True when a provenance stamp moved — a column's, or a fan-out
        boundary's ``<provenance>#<count>`` — or when the stored row predates
        the recipe stamp. Both repair paths for an unchanged parent (the
        column-scoped reconcile and the whole-graph derive) ask this one
        question, so a stale recorded count is corrected by whichever runs.
        """
        provenance_changed = any(existing.get(f"{PROVENANCE_PREFIX}{name}") != provenance for name, provenance in provenances.items())
        return provenance_changed or self._provenance.row_missing_stamp(existing, RECIPE_COLUMN)

    def _parent_rewrite_derives(self, existing: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
        """Whether rewriting an unchanged parent as ``row`` changes what a reader sees (R13).

        It does when a fan-out boundary's stamp moved — the run derived a
        different set of items than the one recorded — or when a derived column's
        value differs from the stored one, as a node whose output varies
        between runs can make it. Either is a rebuild, reported the way the
        plain shape reports one. A rewrite that only moves recipe or column
        stamps over identical values is bookkeeping and keeps the skip.
        """
        boundary_moved = any(
            existing.get(f"{PROVENANCE_PREFIX}{spec.map_input}") != row.get(f"{PROVENANCE_PREFIX}{spec.map_input}")
            for spec in self._spec.children
            if spec.map_input
        )
        return boundary_moved or any(
            not _same_value(as_stored(existing.get(column.name), column.arrow_type), as_stored(row.get(column.name), column.arrow_type))
            for column in self._provenance.derived_columns()
            if column.stored
        )

    def _apply_reconciled(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        existing: dict[str, Any],
        reconciled: ReconcileResult,
        parent_skipped: bool,
        write_gen: int,
        child_gens: ChildGenerations,
    ) -> Generator[RunGraph, Any, bool]:
        """Store what reconciliation settled; ``False`` when a stop left a child row unfinished."""
        outputs = reconciled.output_values()
        provenances = reconciled.provenance_values()
        identity_value = item[self._identity]
        self._require_stored_key_types(identity_value)
        unfinished: list[TableSpec] = []
        selected: list[tuple[TableSpec, Collection[dict[str, object]], dict[object, BaseException]]] = []
        for selection in reconciled.children:
            if isinstance(selection, RebuildChildren):
                stale_rows = self._keep_current_children(identity_value, selection.spec, child_gens)
                source = item[selection.spec.map_input] if selection.spec.from_source else None
                rebuilt = self._rows.rebuild_child_items(stale_rows, selection.spec, source)
                selected.append((selection.spec, *self._fill_items(rebuilt, selection, identity_value)))
            elif isinstance(selection, (DerivedChildren, GivenChildren)):
                selected.append((selection.spec, selection.items, {}))
            else:
                raise TypeError(f"unsupported child selection: {type(selection).__name__}")
        for child_spec, child_items, refused in selected:
            if not (yield from self._insert_children_items(identity_value, child_items, child_spec, child_gens, refused=refused)):
                unfinished.append(child_spec)
        if unfinished or not parent_skipped or self._parent_stamps_stale(existing, provenances):
            row = self._settled_parent(item, source_inputs, outputs, write_gen, unfinished, provenances)
            self._commit.write_rows(self._spec.name, [row])
            self._commit.cleanup_parent(identity_value, write_gen)
        self._commit.cleanup_children(identity_value, child_gens)
        return not unfinished

    # -- parent rows ---------------------------------------------------------

    def _write_waiting_parent(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        outputs: Mapping[str, Any],
        provenances: Mapping[str, str],
        pause: PauseInfo,
        pause_provenance: str,
        write_gen: int,
        child_gens: ChildGenerations,
        existing: dict[str, Any] | None,
        outcome: WriteOutcome,
        *,
        fresh: bool = False,
    ) -> Generator[RunGraph, object, RowReceipt]:
        identity_value = item[self._identity]
        yield from self._store_brought_children(item, child_gens, fresh)
        self._rows.evolve_for_metadata(item)
        row = self._rows.parent_row(
            item,
            source_inputs,
            outputs,
            write_gen,
            RowStatus.WAITING,
            provenances=provenances,
            pause=pause,
            pause_provenance=pause_provenance,
        )
        self._commit.write_rows(self._spec.name, [row])
        if existing is not None:
            self._commit.cleanup_parent(identity_value, write_gen)
            self._commit.cleanup_children(identity_value, child_gens, self._spec.source_fan_outs)
        return RowReceipt(str(identity_value), outcome, RowStatus.WAITING, pause=pause)

    def _degrade(self) -> bool:
        """Whether a row that a failure or a stop left unfinished is stored with the columns that succeeded."""
        return self._on_error == "store"

    @staticmethod
    def _run_degradation(graph: Any, result: Any) -> _Degradation | None:
        """Read a run's outcome; ``None`` when it neither failed nor was stopped with steps left."""
        if getattr(result, "status", None) is not RunStatus.FAILED:
            return read_stop(graph, result)
        failures: dict[str, str] = {}
        first: BaseException | None = None
        for failure in getattr(result, "node_failures", ()):
            failures.setdefault(failure.node_name, f"{type(failure.error).__name__}: {failure.error}")
            first = first if first is not None else failure.error
        return _Degradation(
            values=_run_values(result),
            failures=failures,
            error=first if first is not None else getattr(result, "error", None),
        )

    @staticmethod
    def _blamed(producer: Any, failures: Mapping[str, str]) -> str | None:
        """The failure key blaming this producer, if one does.

        A failure raised inside a mounted graph is reported under the path of
        the node that owns it (``embed_stage/embed``), so a GraphNode column
        producer is blamed by its own prefix too."""
        name = getattr(producer, "name", None)
        if name is None:
            return None
        for failed_name in failures:
            if failed_name == name or failed_name.startswith(f"{name}/"):
                return failed_name
        return None

    def _downstream_of(self, failures: Mapping[str, str]) -> set[str]:
        """Node names the failed nodes can reach — the ones whose inputs the
        failure genuinely destroyed.

        A failure inside a mounted graph is reported under its path
        (``embed_stage/embed``); the graph knows only the node that owns it."""
        roots = {name.split("/", 1)[0] for name in failures} & set(self._graph.nodes)
        return self._provenance.node_names_downstream(roots) if roots else set()

    def _partial_columns(
        self,
        values: Mapping[str, Any],
        failures: Mapping[str, str],
        kept: Mapping[str, Any],
        downstream: set[str],
    ) -> tuple[dict[str, Any], tuple[ColumnChange, ...]]:
        """Split this table's derived columns into what survives a failed run and
        what it nulls, with one change entry per nulled column and the true
        reason it holds no value.

        A column the run produced is kept as it came — a node that ran and
        returned ``None`` returned a value, not a failure, so it gets no entry.
        A column the run never reached — its node comes after the failure and is
        not the one that failed — keeps whatever ``kept`` already stored for it,
        so a second failure never costs a column the first one saved.

        A failed fan-out boundary has no stored parent column to null — the
        parent keeps only its stamp — so it gets one ``NODE_ERROR`` entry naming
        the ``map_over`` input its child table could not be rebuilt from, however
        many child tables map over that input. After a stop, which blames no node,
        ``_degraded_parent`` adds a ``NOT_RUN`` entry for each fan-out instead."""
        outputs: dict[str, Any] = {}
        changes: list[ColumnChange] = []
        for column in self._provenance.derived_columns():
            producers = self._provenance.column_producers(column)
            blamed = next((name for name in (self._blamed(producer, failures) for producer in producers) if name is not None), None)
            if column.name in values:
                outputs[column.name] = values[column.name]
            elif blamed is not None:
                changes.append(ColumnChange(column.name, ChangeReason.NODE_ERROR, blamed, failures[blamed]))
            elif not self._provenance.column_is_null(kept.get(column.name)):
                outputs[column.name] = kept[column.name]
            else:
                node = getattr(producers[0], "name", column.name)
                reason = (
                    ChangeReason.UPSTREAM_ERROR
                    if any(getattr(producer, "name", None) in downstream for producer in producers)
                    else ChangeReason.NOT_RUN
                )
                changes.append(ColumnChange(column.name, reason, node))
        named_fan_outs: set[str] = set()
        for child_spec in self._spec.children:
            blamed = self._blamed(self._provenance.boundary_node(child_spec), failures)
            if blamed is not None and child_spec.map_input and child_spec.map_input not in named_fan_outs:
                named_fan_outs.add(child_spec.map_input)
                changes.append(ColumnChange(child_spec.map_input, ChangeReason.NODE_ERROR, blamed, failures[blamed]))
        return outputs, tuple(changes)

    def _degraded_parent(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        write_gen: int,
        child_gens: ChildGenerations,
        existing: dict[str, Any] | None,
        outcome: WriteOutcome,
        degradation: _Degradation,
        *,
        provenances: Mapping[str, str] | None = None,
        kept: Mapping[str, Any] | None = None,
        fresh: bool = False,
    ) -> Generator[RunGraph, object, RowReceipt]:
        """Store what a failed or stopped run still derived, as one PARTIAL row.

        A partial row names every node of this graph that failed with a
        ``NODE_ERROR`` entry: its column-scoped heal re-runs the nodes behind its
        entries, so a failure no entry names would never be retried. It falls
        back to the total-loss error row whenever that claim cannot hold: a
        failure the runner could not attribute to a node, one that left no
        derived column standing, or a failed top-level node of this graph that
        owns no stored column and is not a fan-out boundary — no entry can name
        it, and a column-scoped heal would never run it again. (A failure inside
        a mounted graph is covered by that graph's own entries: the heal re-runs
        it whole.) A failed fan-out boundary
        is named by its ``map_over`` input, so it stays PARTIAL. A stop blames no
        node: it falls back when no derived column stands, or when it left out a
        step that owns no column. Under ``on_error="raise"`` a stop stores nothing."""
        if degradation.stopped and not self._degrade():
            raise RunStopped()
        unfinished = yield from self._store_brought_children(item, child_gens, fresh)
        kept_values = self._provenance.stored_values(kept) if kept is not None else {}
        outputs, changes = self._partial_columns(
            degradation.values,
            degradation.failures,
            kept_values,
            self._downstream_of(degradation.failures),
        )
        error = next(iter(degradation.failures.values()), None) or f"{type(degradation.error).__name__}: {degradation.error}"
        # Compared by the node that owns each failure in this graph: a mounted
        # graph whose inner nodes both raised is named once (``stage/a``) and
        # re-runs whole, so ``stage/b`` is covered too.
        failed = {name.split("/", 1)[0] for name in degradation.failures}
        named = {change.node.split("/", 1)[0] for change in changes if change.reason is ChangeReason.NODE_ERROR}
        if degradation.stopped:
            unfinished = [spec for spec in self._spec.children if not spec.from_source or spec in unfinished]
        changes = (*changes, *self._fan_outs_not_run(unfinished))
        healable = not degradation.needs_whole_run if degradation.stopped else bool(failed) and failed <= named
        if not outputs or not healable:
            failure = degradation.error if degradation.error is not None else RuntimeError(error)
            self._error_parent(item, source_inputs, write_gen, failure, existing)
            return RowReceipt(str(item[self._identity]), outcome, RowStatus.ERROR, error=error)
        computed = {name: value for name, value in outputs.items() if name in degradation.values}
        derived = provenances if provenances is not None else self._rows.provenances_for_values({**item, **computed})
        recorded = kept if kept is not None else {}
        stamps = {name: derived.get(name) if name in computed else recorded.get(f"{PROVENANCE_PREFIX}{name}") for name in outputs}
        self._rows.evolve_for_metadata(item)
        row = self._rows.parent_row(
            item,
            source_inputs,
            outputs,
            write_gen,
            RowStatus.PARTIAL,
            provenances={name: stamp for name, stamp in stamps.items() if stamp is not None},
            error=error,
            changes=changes,
        )
        self._commit.write_rows(self._spec.name, [row])
        if existing is not None:
            self._commit.cleanup_parent(item[self._identity], write_gen)
        return RowReceipt(str(item[self._identity]), outcome, RowStatus.PARTIAL, error=error)

    def _error_parent(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        write_gen: int,
        error: BaseException,
        existing: dict[str, Any] | None,
    ) -> None:
        self._rows.evolve_for_metadata(item)
        row = self._rows.parent_row(
            item,
            source_inputs,
            {},
            write_gen,
            RowStatus.ERROR,
            error=f"{type(error).__name__}: {error}",
        )
        self._commit.write_rows(self._spec.name, [row])
        if existing is not None:
            self._commit.cleanup_parent(item[self._identity], write_gen)

    def _resume_answer(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        existing: dict[str, Any],
        answer_names: set[str],
        write_gen: int,
        child_gens: ChildGenerations,
        refused: Collection[str] = (),
    ) -> Generator[RunGraph, Any, RowReceipt]:
        identity_value = item[self._identity]
        cleared: set[str] = set()
        if refused:
            graph, cleared = self._provenance.refusal_graph(answer_names, refused, existing)
        else:
            graph = self._provenance.answer_graph(answer_names)
        taken = self._answer_inputs(graph, item, existing, answer_names)
        inputs = self.run_inputs(graph, {name: value for name, value in taken.items() if name not in cleared}, identity_value)
        try:
            result = (yield RunGraph(graph, inputs)) if graph.nodes else {}
        except Exception as error:
            if self._on_error == "raise":
                raise
            self._error_parent(item, source_inputs, write_gen, error, existing)
            return RowReceipt(
                str(identity_value),
                WriteOutcome.UPDATED,
                RowStatus.ERROR,
                error=f"{type(error).__name__}: {error}",
            )

        rerun = {output for node in graph.nodes.values() for output in node.data_outputs} | cleared
        stored = self._provenance.stored_values(existing)
        outputs = {
            column.name: stored[column.name]
            for column in self._provenance.derived_columns()
            if column.name not in rerun and not self._provenance.column_is_null(stored.get(column.name))
        }
        stop = read_stop(graph, result)
        if stop is not None:
            finished = {**{name: item[name] for name in answer_names}, **self._provenance.digest_outputs(stop.values, stored)}
            stamps = self._rows.provenances_for_values({**item, **outputs, **finished})
            return (
                yield from self._degraded_parent(
                    item,
                    source_inputs,
                    write_gen,
                    child_gens,
                    existing,
                    WriteOutcome.UPDATED,
                    replace(stop, values=finished),
                    provenances={name: stamp for name, stamp in stamps.items() if name in finished},
                    kept=existing,
                )
            )
        recorded = {name: existing.get(f"{PROVENANCE_PREFIX}{name}") for name in outputs}
        fan_outs = self._rows.recorded_fan_out_stamps(existing)
        outputs.update(self._provenance.digest_outputs(_run_values(result), stored))
        pause = _run_pause(result)
        if pause is None and refused and RowStatus.of_stored(existing) is RowStatus.WAITING:
            waiting_for, _ = deserialize_question(existing["_question"])
            pause = None if waiting_for.response_key in answer_names else waiting_for
        computed = self._rows.provenances_for_values({**item, **outputs}, pause)
        provenances = {name: stamp for name, stamp in {**computed, **recorded}.items() if stamp is not None}
        if pause is not None:
            return (
                yield from self._write_waiting_parent(
                    item,
                    source_inputs,
                    outputs,
                    {**provenances, **{name: stamp for name, stamp in fan_outs.items() if name not in rerun}},
                    pause,
                    _pause_provenance(provenances, pause),
                    write_gen,
                    child_gens,
                    existing,
                    WriteOutcome.UPDATED,
                )
            )

        retained = {name: stamp for name, stamp in fan_outs.items() if name not in rerun}
        child_specs = [spec for spec in self._spec.children if spec.map_input not in retained]
        unfinished = yield from self._insert_children(item, outputs, child_specs, child_gens)
        derived = self._rows.fan_out_stamps({**item, **outputs}, outputs)
        provenances = {**provenances, **{name: stamp for name, stamp in derived.items() if name in rerun}, **retained}
        row = self._settled_parent(item, source_inputs, outputs, write_gen, unfinished, provenances)
        self._commit.write_rows(self._spec.name, [row])
        self._commit.cleanup_parent(identity_value, write_gen)
        self._commit.cleanup_children(identity_value, child_gens, retained)
        return self._receipt_for_row(identity_value, WriteOutcome.UPDATED, row)

    # -- the four arms -------------------------------------------------------

    def _insert_one(
        self,
        item: dict[str, Any],
        write_gen: int,
        provided: set[str] | None = None,
        *,
        fresh: bool = False,
    ) -> Generator[RunGraph, Any, RowReceipt]:
        identity_value = item[self._identity]
        child_gens = self._commit.child_generations(write_gen)
        provided_names = provided if provided is not None else set(item) - {self._identity}
        stored = self._commit.read_one(self._spec.name, self._identity, identity_value)
        existing = None if stored is None else self._provenance.restated(stored)
        outcome = WriteOutcome.UPDATED if existing is not None else WriteOutcome.INSERTED
        try:
            item = {**item, **self._provenance.fan_out_sources(item, existing, parent=identity_value)}
        except ChildItemsError as error:
            return self._refused_items(item, write_gen, error, existing, outcome)
        refused = set() if existing is None else self._provenance.turned_off_answers(item, existing, fresh) & provided_names
        item = {name: value for name, value in item.items() if name not in refused} | ({} if fresh else dict.fromkeys(refused))
        source_inputs = self._source_inputs(item)
        plan = self.classify_write(item, provided_names, existing)
        taken_names = provided_names - refused
        taken_answers = set(plan.answers) - refused if refused and isinstance(plan, ResumeAnswers) else None
        if taken_answers is not None:
            plan = ReconcileColumns(plan.row, parent_skipped=False)
        if fresh:
            # A forced re-derive reuses nothing stored: the whole graph runs.
            plan = FullDerive(plan.row, parent_skipped=False)
        before = self._commit.child_writes

        if isinstance(plan, SkipWrite):
            if plan.refresh_stamps and stored is not None:
                self._commit.refresh_missing_stamps(stored, self._rows, self._provenance)
            return self._receipt_for_row(identity_value, WriteOutcome.SKIPPED, plan.row)

        try:
            if isinstance(plan, ResumeAnswers):
                return (
                    yield from self._resume_answer(
                        item,
                        source_inputs,
                        plan.row,
                        set(plan.answers),
                        write_gen,
                        child_gens,
                    )
                )

            if isinstance(plan, ReconcileColumns):
                receipt = yield from self._reconciled_parent(item, source_inputs, provided_names, plan, outcome, write_gen, child_gens, before)
                if receipt is None and taken_answers is not None:
                    receipt = yield from self._resume_answer(item, source_inputs, plan.row, taken_answers, write_gen, child_gens, refused)
                if receipt is not None:
                    return receipt

            return (
                yield from self._derived_parent(
                    item,
                    source_inputs,
                    taken_names,
                    plan.row,
                    plan.parent_skipped,
                    outcome,
                    write_gen,
                    child_gens,
                    before,
                    fresh=fresh,
                )
            )
        except RunStopped:
            self._commit.discard_children(identity_value, child_gens)
            return stopped_receipt(identity_value, WriteOutcome.SKIPPED)
        except ChildItemsError as error:
            return self._refused_items(item, write_gen, error, existing, outcome)
        except ReplayMismatchError as error:
            return self.raise_or_report_mismatch(identity_value, error)

    def raise_or_report_mismatch(self, identity_value: object, error: ReplayMismatchError) -> RowReceipt:
        """End a write that a value made again stopped: raise, or leave the row as it is and say so in the receipt."""
        if self._on_error == "raise":
            raise error
        return RowReceipt(str(identity_value), WriteOutcome.SKIPPED, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")

    def _refused_items(
        self, item: Mapping[str, object], write_gen: int, error: ChildItemsError, existing: dict[str, object] | None, outcome: WriteOutcome
    ) -> RowReceipt:
        """End a write whose items were refused before any child write: raise, or store a total-loss ERROR row, also over a
        COMPLETE one (#499). It keeps the stamp only of a dict that its stored child rows still hold."""
        if self._on_error == "raise":
            raise error
        recorded = {} if existing is None else self._provenance.recorded_fan_outs(existing)
        held = {name: source for name, source in recorded.items() if name not in item or getattr(item[name], "stamp", None) == source.stamp}
        row_item = {**{name: value for name, value in item.items() if name not in self._spec.source_fan_outs}, **held}
        self._error_parent(row_item, self._source_inputs(row_item), write_gen, error, existing)
        return RowReceipt(str(item[self._identity]), outcome, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")

    def _reconciled_parent(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        provided_names: set[str],
        plan: ReconcileColumns,
        outcome: WriteOutcome,
        write_gen: int,
        child_gens: ChildGenerations,
        before: ChildWrites,
    ) -> Generator[RunGraph, Any, RowReceipt | None]:
        """Converge a stored row column by column.

        Returns ``None`` when the stored values cannot support column-scoped
        reconciliation, which is the caller's signal to derive the whole graph.
        """
        identity_value = item[self._identity]
        existing = plan.row
        try:
            reconciled = yield from self._reconcile(item, existing, provided=provided_names)
        except (ChildItemsError, ReplayMismatchError):
            raise
        except Exception as error:
            if self._on_error == "raise":
                raise
            if plan.parent_skipped:
                return self._unchanged_parent_receipt(identity_value, before)
            yield from self._store_brought_children(item, child_gens)
            self._error_parent(item, source_inputs, write_gen, error, existing)
            return RowReceipt(str(identity_value), outcome, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")

        if isinstance(reconciled, _PausedConvergence):
            return (
                yield from self._write_waiting_parent(
                    item,
                    source_inputs,
                    reconciled.outputs,
                    reconciled.provenances,
                    reconciled.pause,
                    reconciled.provenance,
                    write_gen,
                    child_gens,
                    existing,
                    outcome,
                )
            )
        if isinstance(reconciled, _DegradedConvergence):
            if plan.parent_skipped and not reconciled.degradation.stopped:
                return self._unchanged_parent_receipt(identity_value, before)
            return (
                yield from self._degraded_parent(
                    item,
                    source_inputs,
                    write_gen,
                    child_gens,
                    existing,
                    outcome,
                    reconciled.degradation,
                    provenances=reconciled.provenances,
                    kept=existing,
                )
            )
        if isinstance(reconciled, ReconcileUnavailable):
            return None
        finished = yield from self._apply_reconciled(
            item,
            source_inputs,
            existing,
            reconciled,
            plan.parent_skipped,
            write_gen,
            child_gens,
        )
        if not finished:
            return stopped_receipt(identity_value, outcome)
        if plan.parent_skipped:
            # A DerivedChildren selection means the fan-out boundary re-ran to
            # return the items again, so this pass DID derive — even when
            # every child row it then wrote was an unchanged re-stamp and the
            # only other effect was retiring a stale row (an extra child row
            # left behind by an interrupted write).
            rebuilt = any(isinstance(selection, DerivedChildren) for selection in reconciled.children)
            return self._unchanged_parent_receipt(identity_value, before, rebuilt=rebuilt)
        return RowReceipt(str(identity_value), outcome, RowStatus.COMPLETE)

    def _derived_parent(
        self,
        item: dict[str, Any],
        source_inputs: dict[str, Any],
        provided_names: set[str],
        existing: dict[str, Any] | None,
        parent_skipped: bool,
        outcome: WriteOutcome,
        write_gen: int,
        child_gens: ChildGenerations,
        before: ChildWrites,
        *,
        fresh: bool = False,
    ) -> Generator[RunGraph, Any, RowReceipt]:
        """Run the whole graph for one row and store what it produced; ``fresh`` runs every child's graph too."""
        identity_value = item[self._identity]
        graph, taken, reused = self._whole_run(item, provided_names, None if fresh else existing)
        inputs = self.run_inputs(graph, taken, identity_value)
        try:
            result = (yield RunGraph(graph, inputs, degrade=self._degrade())) if graph.nodes else {}
        except Exception as error:
            if self._on_error == "raise":
                raise
            if parent_skipped:
                return self._unchanged_parent_receipt(identity_value, before)
            yield from self._store_brought_children(item, child_gens, fresh)
            self._error_parent(item, source_inputs, write_gen, error, existing)
            return RowReceipt(str(identity_value), outcome, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")

        recorded = None if fresh or existing is None else self._provenance.stored_values(existing)
        degradation = self._run_degradation(graph, result)
        if degradation is not None:
            degradation = replace(degradation, values={**reused, **self._provenance.digest_outputs(degradation.values, recorded)})
            if degradation.stopped:
                if fresh and existing is not None and not degradation.values and self._row_unchanged(item, existing):
                    return self._receipt_for_row(identity_value, WriteOutcome.SKIPPED, existing)
                return (
                    yield from self._degraded_parent(
                        item, source_inputs, write_gen, child_gens, existing, outcome, degradation, kept=existing, fresh=fresh
                    )
                )
            if parent_skipped:
                return self._unchanged_parent_receipt(identity_value, before)
            return (yield from self._degraded_parent(item, source_inputs, write_gen, child_gens, existing, outcome, degradation, fresh=fresh))

        outputs = {**reused, **self._provenance.digest_outputs(_run_values(result), recorded)}
        pause = _run_pause(result)
        if pause is not None:
            ran = self._executed_nodes(result) | (self._graph.nodes.keys() - graph.nodes.keys())
            provenances = self._rows.provenances_for_values({**item, **outputs}, pause, ran=ran)
            return (
                yield from self._write_waiting_parent(
                    item,
                    source_inputs,
                    outputs,
                    provenances,
                    pause,
                    _pause_provenance(provenances, pause),
                    write_gen,
                    child_gens,
                    existing,
                    outcome,
                    fresh=fresh,
                )
            )

        unfinished = yield from self._insert_children(item, outputs, self._spec.children, child_gens, fresh)
        if parent_skipped and not unfinished:
            # The boundary re-ran, so its recorded count may have moved (a
            # stale or legacy stamp, or a set of distinct child identities that
            # changed). Leaving it would send every later sync() back through
            # the graph.
            row = self._rows.parent_row(item, source_inputs, outputs, write_gen, RowStatus.COMPLETE)
            stamps = {key.removeprefix(PROVENANCE_PREFIX): value for key, value in row.items() if key.startswith(PROVENANCE_PREFIX)}
            rebuilt = False
            if existing is not None and self._parent_stamps_stale(existing, stamps):
                self._rows.evolve_for_metadata(item)
                self._commit.write_rows(self._spec.name, [row])
                self._commit.cleanup_parent(identity_value, write_gen)
                rebuilt = self._parent_rewrite_derives(existing, row)
            self._commit.cleanup_children(identity_value, child_gens)
            return self._unchanged_parent_receipt(identity_value, before, rebuilt=rebuilt)

        row = self._settled_parent(item, source_inputs, outputs, write_gen, unfinished)
        self._commit.write_rows(self._spec.name, [row])
        if existing is not None:
            self._commit.cleanup_parent(identity_value, write_gen)
            self._commit.cleanup_children(identity_value, child_gens)
        return self._receipt_for_row(identity_value, outcome, row)

    # -- public write plans --------------------------------------------------

    def insert(self, items: list[dict[str, Any]]) -> WriteOperation:
        write_gen = self._commit.next_write_gen()
        receipts: list[RowReceipt] = []
        for item in items:
            self._commit.start()
            receipts.append((yield from self._insert_one(item, write_gen)))
            self._commit.publish()
        return TableReceipt(tuple(receipts))

    def _prepare_update(
        self,
        identity_value: str,
        changes: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], bool, int]:
        existing = self._commit.read_one(self._spec.name, self._identity, identity_value)
        if existing is None:
            raise KeyError(
                f"HyperTable row does not exist.\n\nIdentity: {self._identity}={identity_value!r}\n\n"
                "Nothing from this call was written.\n\n"
                "How to fix: insert the row before updating it, or use an existing identity."
            )
        item: dict[str, Any] = {self._identity: identity_value}
        for column in self._spec.columns:
            if column.role not in ("source", "answer") or column.name not in existing:
                continue
            if column.role == "source" or not self._provenance.column_is_null(existing[column.name]):
                item[column.name] = normalize_value(existing[column.name])
        spec_columns = {column.name for column in self._spec.columns}
        for key, value in existing.items():
            if key not in spec_columns and not is_internal_column(key):
                item[key] = normalize_value(value)
        item.update(self._provenance.recorded_fan_outs(existing))
        item.update(changes)
        derivation_inputs = {column.name for column in self._spec.columns if column.role in ("source", "answer")}.union(self._spec.source_fan_outs)
        needs_rederive = any(key in derivation_inputs for key in changes)
        write_gen = self._commit.next_write_gen()
        return item, existing, needs_rederive, write_gen

    def update(self, identity_value: str, changes: dict[str, Any]) -> WriteOperation:
        self._commit.start()
        receipt = yield from self._update_one(identity_value, changes)
        self._commit.publish()
        return receipt

    def _update_one(self, identity_value: str, changes: dict[str, object]) -> Generator[RunGraph, object, RowReceipt]:
        item, existing, needs_rederive, write_gen = self._prepare_update(identity_value, changes)
        if not needs_rederive:
            # Metadata-only: no derivation, but a row IS written, so the receipt
            # reports the physical effect rather than claiming a skip (#248).
            self._rows.evolve_for_metadata({self._identity: identity_value, **changes})
            row = {key: normalize_value(value) for key, value in existing.items()}
            row.update(changes)
            row["_write_gen"] = write_gen
            self._commit.write_rows(self._spec.name, [row])
            self._commit.cleanup_parent(identity_value, write_gen)
            return self._receipt_for_row(identity_value, WriteOutcome.UPDATED, existing)

        return (yield from self._insert_one(item, write_gen, provided=set(changes)))

    def rederive_row(self, identity_value: str, sources: dict[str, Any]) -> WriteOperation:
        """Run one row's whole derivation again from its stored sources and answers, its children's too.

        ``sources`` replaces the stored values it names, a dict the row brings for ``map_over`` included; without it that
        dict's items come from the stored child rows. A name that is not a source is a ``ValueError``.
        Nothing stored is reused: no step is skipped because its inputs match, and no child row reconciles against
        its own row or a lineage donor. What was set on a child row after its birth (``_child_annotations``) is kept.
        A cache inside a component still answers unless the caller turns it off. ``KeyError`` when the row is not
        stored.
        """
        known = [*(column.name for column in self._spec.columns if column.role == "source"), *self._spec.source_fan_outs]
        unknown = sorted(set(sources) - set(known))
        if unknown:
            raise ValueError(
                "HyperTable.rederive_row() takes new values for source columns only.\n\n"
                f"Not sources: {', '.join(unknown)}\n"
                f"Sources: {', '.join(known) or 'none'}\n\n"
                "How to fix: change an answer or an annotation with update(), then call rederive_row()."
            )
        self._commit.start()
        item, _existing, _needs_rederive, write_gen = self._prepare_update(identity_value, sources)
        receipt = yield from self._insert_one(item, write_gen, fresh=True)
        self._commit.publish()
        return receipt

    def delete(self, identity_value: str) -> None:
        self._commit.start()
        self._delete_one(identity_value)
        self._commit.publish()

    def _delete_one(self, identity_value: str) -> None:
        if self._commit.read_one(self._spec.name, self._identity, identity_value) is None:
            return
        self._commit.delete_row_and_children(identity_value)

    def _row_unchanged(self, item: dict[str, Any], existing: dict[str, Any]) -> bool:
        inputs = self._source_inputs(item)
        return existing.get("_row_fingerprint") == self._provenance.root_fingerprint(inputs)

    def _children_need_repair(self, existing: dict[str, Any]) -> bool:
        """Read-only damage probe for the unchanged-parent sync fast path (#204, #314).

        A child is damaged when it is physically absent or when it is stored as
        an error row: both are repaired by re-running only that child. The probe
        compares each child table's recorded fan-out count (the
        ``<provenance>#<count>`` value stamped on the parent row) against the
        physically present deduplicated child rows, and reads their ``_status``
        so a stored failure is not counted as a healthy child (#314). One
        ``read_rows`` per child table per parent row; never writes.

        A child spec whose boundary also produces a stored parent column is
        probed like any other — the probe is read-only either way. When it
        finds damage, the ordinary write plan reaches the same
        ``ReconcileUnavailable`` -> ``_derived_parent`` repair ``insert()``
        already takes for that shape (``Provenance.next_reconcile_step``), so
        both verbs give one damage one answer (#468).
        """
        identity_value = existing[self._identity]
        for child_spec in self._spec.children:
            if child_spec.child_graph is None or not child_spec.map_input:
                continue
            _, expected = split_boundary_provenance(existing.get(f"_provenance_{child_spec.map_input}"))
            if expected is None:
                continue
            rows = self._commit.read_rows(
                child_spec.name,
                (("_parent_id", "eq", identity_value),),
                columns=(child_spec.identity, "_parent_id", "_write_gen", "_status"),
            )
            present = dedup_child_rows(rows, child_spec.identity)
            if len(present) != expected or any(RowStatus.of_stored(row) is RowStatus.ERROR for row in present):
                return True
        return False

    def sync(self, items: list[dict[str, Any]]) -> WriteOperation:
        self._commit.start()
        rows = self._commit.read_rows(self._spec.name)
        existing_by_id = {str(row[self._identity]): row for row in dedup_rows(rows, self._identity) if row.get(self._identity) is not None}
        incoming_ids: set[str] = set()
        receipts: list[RowReceipt] = []
        write_gen = self._commit.next_write_gen()

        for item in items:
            identity_value = str(item[self._identity])
            incoming_ids.add(identity_value)
            receipts.append((yield from self._sync_one(item, existing_by_id.get(identity_value), write_gen)))
            self._commit.publish()

        deleted = 0
        for identity_value in existing_by_id:
            if identity_value not in incoming_ids:
                self._delete_one(identity_value)
                self._commit.publish()
                deleted += 1
        return TableReceipt(tuple(receipts), deleted=deleted)

    def _sync_one(self, item: dict[str, object], existing: dict[str, object] | None, write_gen: int) -> Generator[RunGraph, object, RowReceipt]:
        """Converge one incoming row, given the row stored when ``sync`` began."""
        if existing is None:
            return (yield from self._insert_one(item, write_gen))
        identity_value = str(item[self._identity])
        changed_names = item.keys() - {self._identity}
        with contextlib.suppress(ChildItemsError):
            item = {**item, **self._provenance.fan_out_sources(item, existing, parent=item[self._identity])}
        if self._row_unchanged(item, existing) and RowStatus.of_stored(existing) is RowStatus.COMPLETE:
            if self._provenance.row_missing_stamp(existing, RECIPE_COLUMN):
                self._commit.refresh_missing_stamps(existing, self._rows, self._provenance)
            if self._children_need_repair(existing):
                # The ordinary write plan does the repair, and reports it:
                # its receipt is HEALED when the rebuilt children landed
                # healthy, never SKIPPED on a path that wrote rows.
                return (yield from self._insert_one(item, write_gen))
            return RowReceipt(identity_value, WriteOutcome.SKIPPED, RowStatus.COMPLETE)
        if self._row_unchanged(item, existing):
            return (yield from self._insert_one(item, write_gen))
        if self._history is not None and self._commit.read_one(self._spec.name, self._identity, identity_value) is None:
            raise StaleRowError(table=self._spec.name, id=identity_value)
        return (yield from self._update_one(identity_value, {key: value for key, value in item.items() if key in changed_names}))

    def set_rows(self, where: _Predicate, fields: dict[str, Any]) -> int:
        content_keys = {column.name for column in self._spec.columns if column.content_key}.union(self._spec.source_fan_outs)
        blocked = sorted(content_keys.intersection(fields))
        if blocked:
            raise ValueError(
                "HyperTable.set() cannot update content-key fields.\n\n"
                f"Fields: {', '.join(blocked)}\n\n"
                "How to fix: update annotation metadata only; converge content changes with update()."
            )
        require_public_changes("HyperTable.set()", self._identity, fields)
        refuse_computed_columns("HyperTable.set()", self._spec, fields)
        self._commit.start()
        rows = self._commit.read_newest_roots(where)
        if not rows:
            return 0
        self._rows.evolve_for_metadata({self._identity: rows[0][self._identity], **fields})
        write_gen = self._commit.next_write_gen()
        updated = []
        for row in rows:
            new_row = {key: normalize_value(value) for key, value in row.items()}
            new_row.update(fields)
            new_row["_write_gen"] = write_gen
            updated.append(new_row)
        self._commit.write_rows(self._spec.name, updated)
        for row in rows:
            self._commit.cleanup_parent(row[self._identity], write_gen)
        self._commit.publish()
        return len(updated)

    def derive_column(self, column: str, *, backfill: bool) -> WriteOperation:
        self._commit.start()
        if backfill:
            self._rows.evolve_for_backfill_column(column)
        node = self._provenance.producing_node(column)
        write_gen = self._commit.next_write_gen()
        rows = dedup_rows(self._commit.read_rows(self._spec.name), self._identity)
        receipts: list[RowReceipt] = []
        for existing in rows:
            if backfill and not self._provenance.column_is_null(existing.get(column)):
                receipts.append(self._receipt_for_row(existing[self._identity], WriteOutcome.SKIPPED, existing))
                continue
            receipts.append((yield from self._derive_column_of(existing, column, node, write_gen)))
            self._commit.publish()
        return TableReceipt(tuple(receipts))

    def _derive_column_of(self, existing: dict[str, object], column: str, node: HyperNode, write_gen: int) -> Generator[RunGraph, object, RowReceipt]:
        """Run ``node`` again for one stored row, and what depends on it."""
        existing = self._provenance.restated(existing)
        identity_value = existing[self._identity]
        child_gens = self._commit.child_generations(write_gen)
        derived_names = {derived.name for derived in self._provenance.derived_columns()}
        values = self._provenance.stored_values(existing)
        item = {name: value for name, value in values.items() if name == self._identity or name not in derived_names}
        try:
            self._provenance.fan_out_sources(item, existing, parent=identity_value)
        except ChildItemsError as error:
            if self._on_error == "raise":
                raise
            return RowReceipt(str(identity_value), WriteOutcome.SKIPPED, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")
        source_inputs = self._source_inputs(item)
        stale_target_row = {key: normalize_value(value) for key, value in existing.items()}
        for target_column in self._provenance.node_columns(node):
            cell = f"{PROVENANCE_PREFIX}{target_column.name}"
            stale_target_row[cell] = stale_stamp(existing.get(cell))
        try:
            reconciled = yield from self._reconcile(item, stale_target_row, is_final=True)
        except ReplayMismatchError as error:
            return self.raise_or_report_mismatch(identity_value, error)
        except Exception as error:
            if self._on_error == "raise":
                raise
            self._error_parent(item, source_inputs, write_gen, error, existing)
            return RowReceipt(str(identity_value), WriteOutcome.UPDATED, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")
        if isinstance(reconciled, _DegradedConvergence):
            if reconciled.degradation.stopped and not reconciled.derived:
                return self._receipt_for_row(identity_value, WriteOutcome.SKIPPED, existing)
            if reconciled.degradation.stopped and not self._degrade():
                return stopped_receipt(identity_value, WriteOutcome.SKIPPED)
            return (
                yield from self._degraded_parent(
                    item,
                    source_inputs,
                    write_gen,
                    child_gens,
                    existing,
                    WriteOutcome.UPDATED,
                    reconciled.degradation,
                    provenances=reconciled.provenances,
                    kept=existing,
                )
            )
        if isinstance(reconciled, _PausedConvergence):
            return (
                yield from self._write_waiting_parent(
                    item,
                    source_inputs,
                    reconciled.outputs,
                    reconciled.provenances,
                    reconciled.pause,
                    reconciled.provenance,
                    write_gen,
                    child_gens,
                    existing,
                    WriteOutcome.UPDATED,
                )
            )
        if isinstance(reconciled, ReconcileUnavailable):
            raise RuntimeError(
                "HyperTable could not converge a re-derived column.\n\n"
                f"Column: {column!r}\n\n"
                "How to fix: call rederive_row() for the row, which runs its whole graph, or run insert() or sync() with changed sources."
            )
        try:
            finished = yield from self._apply_reconciled(item, source_inputs, existing, reconciled, False, write_gen, child_gens)
        except RunStopped:
            self._commit.discard_children(identity_value, child_gens)
            return stopped_receipt(identity_value, WriteOutcome.SKIPPED)
        except ChildItemsError as error:
            if self._on_error == "raise":
                raise
            self._error_parent(item, source_inputs, write_gen, error, existing)
            return RowReceipt(str(identity_value), WriteOutcome.UPDATED, RowStatus.ERROR, error=f"{type(error).__name__}: {error}")
        if not finished:
            return stopped_receipt(identity_value, WriteOutcome.UPDATED)
        return RowReceipt(str(identity_value), WriteOutcome.UPDATED, RowStatus.COMPLETE)
