"""Execution-state initialization, checkpoint replay, and workflow identity."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from hypergraph.checkpointers.types import StepRecord, StepStatus
from hypergraph.exceptions import CheckpointCoercionError, CompactedRetentionError
from hypergraph.nodes.base import HyperNode
from hypergraph.runners._shared.state import GraphState, NodeExecution

if TYPE_CHECKING:
    from hypergraph.checkpointers.types import Checkpoint
    from hypergraph.graph import Graph
    from hypergraph.nodes.graph_node import GraphNode


def initialize_state(
    graph: Graph,
    values: dict[str, Any],
    *,
    checkpoint: Checkpoint | None = None,
) -> GraphState:
    """Initialize execution state with provided input values.

    Args:
        graph: The graph being executed
        values: Input values provided to runner.run()

    Returns:
        Initial GraphState with input values set
    """
    if checkpoint is None:
        state = GraphState()
        # Set initial values for all provided inputs
        for name, value in values.items():
            state.update_value(name, value)
        return state

    return initialize_state_with_checkpoint(
        graph=graph,
        checkpoint_values=checkpoint.values,
        runtime_values=values,
        steps=checkpoint.steps,
    )


def _extract_model_type(hint: Any) -> type | None:
    """Extract a Pydantic BaseModel or dataclass type from a type hint.

    Handles: Model, Optional[Model], Model | None, list[Model].
    Returns the concrete model class (or the full list[Model] hint), else None.

    The parameterized-generic branches are checked *before* the bare
    ``isinstance(hint, type)`` branch on purpose: on Python 3.10
    ``isinstance(list[X], type)`` is True (it became False in 3.11), so a leading
    scalar check would misclassify ``list[Model]`` and return None there.
    """
    import types as _types
    from typing import Union, get_args, get_origin

    if hint is None:
        return None

    origin = get_origin(hint)

    # list[Model] — unwrap and check element type
    if origin is list:
        args = get_args(hint)
        if args and isinstance(args[0], type) and _is_model_class(args[0]):
            return hint  # return the full list[Model] hint
        return None

    # tuple[...] — JSON persistence round-trips tuples as lists, so any
    # parameterized tuple annotation is worth reconstructing on restore.
    if origin is tuple:
        return hint

    # Optional[Model] / Union[Model, None] / Model | None (PEP 604)
    if origin is Union or isinstance(hint, _types.UnionType):
        args = [a for a in get_args(hint) if a is not type(None)]  # type: ignore[assignment]
        if len(args) == 1 and isinstance(args[0], type) and _is_model_class(args[0]):
            return args[0]
        return None

    # Bare model class — guarded by `origin is None` so parameterized generics
    # (e.g. list[Model], which is `isinstance(..., type)` on 3.10) never land here.
    if origin is None and isinstance(hint, type) and _is_model_class(hint):
        return hint

    return None


def _is_model_class(cls: type) -> bool:
    """Check if cls is a Pydantic BaseModel or a dataclass."""
    import dataclasses

    if hasattr(cls, "model_validate"):
        return True
    return bool(dataclasses.is_dataclass(cls))


def _coerce_value(value: Any, hint: Any) -> Any:
    """Reconstruct a typed value from a deserialized dict/list."""
    from typing import get_args, get_origin

    if value is None:
        return None

    origin = get_origin(hint)

    # list[Model] — coerce each element
    if origin is list:
        if not isinstance(value, list):
            return value
        args = get_args(hint)
        if not args:
            return value
        elem_type = args[0]
        return [_coerce_single(item, elem_type) for item in value]

    # tuple[...] — rebuild the tuple, coercing model elements where annotated
    if origin is tuple:
        return _coerce_tuple(value, hint)

    # Scalar model
    if isinstance(hint, type):
        return _coerce_single(value, hint)

    return value


def _coerce_tuple(value: Any, hint: Any) -> Any:
    """Reconstruct an annotated tuple from a JSON-deserialized list."""
    from typing import get_args

    if not isinstance(value, (list, tuple)):
        return value
    args = get_args(hint)
    if len(args) == 2 and args[1] is Ellipsis:
        elem = args[0]
        if isinstance(elem, type) and _is_model_class(elem):
            return tuple(_coerce_single(item, elem) for item in value)
        return tuple(value)
    if args and len(args) == len(value):
        return tuple(
            _coerce_single(item, elem) if isinstance(elem, type) and _is_model_class(elem) else item for item, elem in zip(value, args, strict=False)
        )
    return tuple(value)


def _coerce_single(value: Any, model: type) -> Any:
    """Rebuild one stored dict as its annotated model, or refuse loudly.

    A value with nothing to rebuild is returned unchanged: it is already the
    model, or it is not a dict at all (a plain string stored for a plain
    annotation), or the annotation is neither a pydantic model nor a
    dataclass. Those are the silent-by-design paths.

    What is NOT silent any more is a dict that WAS supposed to become this
    model and could not (#408). Returning it handed the resumed run a
    ``dict`` where a node's annotation said a model, and the failure surfaced
    as an ``AttributeError`` several nodes later with nothing pointing back
    at the restore.

    Note:
        A dataclass is CONSTRUCTED, not validated — dataclasses do not check
        field types, so a stored ``{"value": "nope"}`` for ``value: float``
        rebuilds a ``Metric(value="nope")``. Only a construction failure
        (a missing required field, say) is caught here. Annotate with a
        pydantic model where the stored shape must be enforced.

    Raises:
        CheckpointCoercionError: The dict could not become the model.
    """
    import dataclasses

    if isinstance(value, model):
        return value
    if not isinstance(value, dict):
        return value
    try:
        if hasattr(model, "model_validate"):
            return model.model_validate(value)
        if dataclasses.is_dataclass(model):
            return model(**{k: v for k, v in value.items() if k in {f.name for f in dataclasses.fields(model)}})
    except Exception as exc:
        raise CheckpointCoercionError(model, exc) from exc
    return value


def _build_output_type_map(graph: Graph) -> dict[str, Any]:
    """Build a map from value name to its annotated type hint.

    Checks both output annotations (from producers) and input annotations
    (from consumers) so that fork/checkpoint-restore works even when the
    forked graph doesn't contain the original producer node.
    """
    type_map: dict[str, Any] = {}
    for node_obj in graph._nodes.values():
        # Output types from the producing node
        for output_name in node_obj.data_outputs:
            hint = node_obj.get_output_type(output_name)
            if hint is not None:
                resolved = _extract_model_type(hint)
                if resolved is not None:
                    type_map[output_name] = resolved
        # Input types from consuming nodes
        for input_name in node_obj.inputs:
            if input_name in type_map:
                continue
            hint = node_obj.get_input_type(input_name)
            if hint is not None:
                resolved = _extract_model_type(hint)
                if resolved is not None:
                    type_map[input_name] = resolved
    return type_map


def coerce_checkpoint_values(
    graph: Graph,
    values: dict[str, Any],
) -> dict[str, Any]:
    """Reconstruct typed models from deserialized checkpoint dicts.

    Walks the graph's output type annotations and converts plain dicts
    back into Pydantic models or dataclasses where the type is known.

    This is the level that knows the NAME of the value being restored, so a
    refusal from below is re-raised carrying it: "cannot restore checkpoint
    value 'score' as Score" is actionable, "cannot restore a dict" is not.

    Raises:
        CheckpointCoercionError: A stored value could not be rebuilt as the
            model its annotation names.
    """
    type_map = _build_output_type_map(graph)
    coerced = dict(values)
    for name, value in coerced.items():
        hint = type_map.get(name)
        if hint is None:
            continue
        try:
            coerced[name] = _coerce_value(value, hint)
        except CheckpointCoercionError as refused:
            raise CheckpointCoercionError(refused.model, refused.cause, name=name) from refused.cause
    return coerced


def initialize_state_with_checkpoint(
    *,
    graph: Graph,
    checkpoint_values: dict[str, Any],
    runtime_values: dict[str, Any],
    steps: list[StepRecord],
) -> GraphState:
    """Restore GraphState from checkpoint state with one ordered step replay.

    Note:
        Invariant: for every name, the LAST completed step that produced it
        records ``output_versions[name] == state.versions[name]``. Both numbers
        come from one absolute counter, never from a recount of the producer
        rows this restore happens to see — after compaction the surviving
        consumer rows still carry the ORIGINAL run's version numbers, which a
        recount cannot reach, and the explicit-edge producer check would then
        reject a correctly restored value and hand the consumer its default.

        The counter is only final once the whole history has been walked, so
        the last producers are versioned in a post-pass: the row that raises a
        name's version may come either before its producer (a loop node that
        re-reads what it emits) or after it (a node that emits a name it never
        reads). The retention carrier is excluded — it is a fold marker, not an
        execution, and nothing may start attributing folded values to it.

        A saved output moves its version as it did live: a new or changed value
        does, an equal one does not, an interrupt's answer always does. A
        consumer row past the replayed version proves a write whose row is gone,
        so the value held before the next write is unknown and that write counts
        as a change.
    """
    from hypergraph.nodes.gate import GateNode
    from hypergraph.runners._shared.readiness import _is_node_activated_by_decision, settle_restored_decisions

    state = GraphState()
    state.values = coerce_checkpoint_values(graph, checkpoint_values)

    graph_input_names = set(graph.inputs.all)
    bound_names = set(graph.inputs.bound)
    seeded_inputs = {name for name in checkpoint_values if name in graph_input_names and name not in bound_names}
    replayed = GraphState(versions={name: 1 for name in seeded_inputs})
    answer_outputs = {node.name: interrupt_answers(node, state) for node in graph.iter_nodes()}
    last_producers: dict[str, str] = {}

    completed_steps = sorted(
        (step for step in steps if step.status == StepStatus.COMPLETED),
        key=lambda step: (step.superstep, step.index),
    )
    state.routing_decisions = _decisions_without_a_row(graph, state.values, {step.node_name for step in completed_steps})
    acted_on: dict[str, set[str]] = {}
    for step in completed_steps:
        input_versions = dict(step.input_versions or {})
        step_values = dict(step.values or {})
        from_carrier = is_retention_baseline(step)
        for input_name, consumed_version in input_versions.items():
            if int(consumed_version) > replayed.get_version(input_name):
                replayed.versions[input_name] = int(consumed_version)
                replayed.values.pop(input_name, None)

        answered = frozenset() if step.cached else answer_outputs.get(step.node_name, frozenset())
        output_versions: dict[str, int] = {}
        for output_name, value in step_values.items():
            if output_name in answered:
                replayed.record_answer(output_name, value)
            else:
                replayed.update_value(output_name, value)
            output_versions[output_name] = replayed.get_version(output_name)
            if not from_carrier:
                last_producers[output_name] = step.node_name

        state.node_executions[step.node_name] = NodeExecution(
            node_name=step.node_name,
            input_versions=input_versions,
            outputs=step_values,
            output_versions=output_versions,
            duration_ms=step.duration_ms,
            cached=step.cached,
            sequence=step.index,
            child_run_id=step.child_run_id,
        )
        if isinstance(graph._nodes.get(step.node_name), GateNode):
            state.routing_decisions[step.node_name] = _restored_decision(graph._nodes[step.node_name], step_values, step.decision)
            acted_on[step.node_name] = set()
        for gate_name in graph.controlled_by.get(step.node_name, []):
            if _is_node_activated_by_decision(step.node_name, state.routing_decisions.get(gate_name)):
                acted_on.setdefault(gate_name, set()).add(step.node_name)

    state.versions = replayed.versions

    # A name's last producer owns the version the replay ended up holding: a
    # surviving consumer row can raise that counter after its producer's row
    # replayed, and only the finished walk knows the final number.
    for output_name, producer_name in last_producers.items():
        execution = state.node_executions.get(producer_name)
        if execution is not None and output_name in execution.output_versions:
            execution.output_versions[output_name] = state.versions[output_name]

    type_map = _build_output_type_map(graph)
    answer_names = _waiting_answers(graph, steps)
    inputs_changed = False
    for name in list(runtime_values):
        hint = type_map.get(name)
        if hint is not None:
            runtime_values[name] = _coerce_value(runtime_values[name], hint)
        if name in answer_names:
            state.pending_answers[name] = state.get_version(name) + 1
        restored_version = state.get_version(name)
        state.update_value(name, runtime_values[name])
        if name not in answer_names and state.get_version(name) != restored_version:
            inputs_changed = True
    settle_restored_decisions(graph, state, acted_on, inputs_changed=inputs_changed)
    state.resume_values = frozenset(runtime_values) if is_interrupt_resume_payload(graph, runtime_values) else frozenset()

    return state


def _restored_decision(gate: HyperNode, values: dict[str, Any], recorded: Any) -> Any:
    """Return a saved decision as this graph's gate makes it: an ``@ifelse`` may now name other targets."""
    from hypergraph.nodes.gate import END, IfElseNode

    routing_value = f"_{gate.name}"
    if isinstance(gate, IfElseNode) and routing_value in values:
        return gate.when_true if bool(values[routing_value]) else gate.when_false
    if isinstance(recorded, list):
        return [END if target == "END" else target for target in recorded]
    return END if recorded == "END" else recorded


def _decisions_without_a_row(graph: Graph, values: dict[str, Any], completed_nodes: set[str]) -> dict[str, Any]:
    """Read the decisions of gates whose completed row is gone from their saved routing values."""
    from hypergraph.nodes.gate import GateNode

    return {
        node.name: _restored_decision(node, values, values[f"_{node.name}"])
        for node in graph._nodes.values()
        if isinstance(node, GateNode) and node.name not in completed_nodes and f"_{node.name}" in values
    }


def generate_workflow_id() -> str:
    """Create a compact auto-generated workflow id."""
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"run-{day}-{uuid.uuid4().hex[:6]}"


def is_interrupt_resume_payload(
    graph: Graph,
    values: dict[str, Any],
) -> bool:
    """Return True when runtime values only provide interrupt response outputs.

    This enables paused workflow continuation with the same ``workflow_id``
    while keeping strict no-override lineage semantics for normal inputs.
    """
    if not values:
        return False

    allowed_outputs = _collect_interrupt_resume_keys(graph)

    return bool(allowed_outputs) and set(values).issubset(allowed_outputs)


def _waiting_answers(graph: Graph, steps: list[StepRecord]) -> set[str]:
    """The answers the checkpoint is paused for: those of each node whose latest step, failed ones aside, is a pause."""
    latest_status: dict[str, StepStatus] = {}
    for step in sorted(steps, key=lambda step: (step.superstep, step.index)):
        if step.status in (StepStatus.PAUSED, StepStatus.COMPLETED):
            latest_status[step.node_name] = step.status
    paused_nodes = tuple(node for node in graph.iter_nodes() if latest_status.get(node.name) == StepStatus.PAUSED)
    return _collect_interrupt_resume_keys_from_nodes(paused_nodes)


def _collect_interrupt_resume_keys(
    graph: Graph,
    *,
    prefix: str = "",
) -> set[str]:
    """Collect valid interrupt resume keys for this graph scope.

    Interrupt outputs are projected through GraphNode boundary maps the same
    way ordinary outputs are.
    """
    from hypergraph.nodes.graph_node import GraphNode

    allowed_outputs: set[str] = set()
    for node in graph.iter_nodes():
        if node.is_interrupt:
            allowed_outputs.update(f"{prefix}{output}" for output in node.data_outputs)
            continue
        if isinstance(node, GraphNode):
            nested_keys = _collect_interrupt_resume_keys_from_nodes(node.iter_active_inner_nodes())
            allowed_outputs.update(f"{prefix}{node.map_resume_key_from_original(key)}" for key in nested_keys)
    return allowed_outputs


def _collect_interrupt_resume_keys_from_nodes(
    nodes: tuple[HyperNode, ...],
    *,
    prefix: str = "",
) -> set[str]:
    """Collect interrupt resume keys from an explicit active node scope."""
    from hypergraph.nodes.graph_node import GraphNode

    allowed_outputs: set[str] = set()
    for node in nodes:
        if node.is_interrupt:
            allowed_outputs.update(f"{prefix}{output}" for output in node.data_outputs)
            continue
        if isinstance(node, GraphNode):
            nested_keys = _collect_interrupt_resume_keys_from_nodes(node.iter_active_inner_nodes())
            allowed_outputs.update(f"{prefix}{node.map_resume_key_from_original(key)}" for key in nested_keys)
    return allowed_outputs


def graphnode_resume_values(node: GraphNode, state: GraphState) -> dict[str, Any]:
    """The answers a GraphNode's child run resumes with, under the child graph's own names.

    An answer this resume brought always reaches its question, on any pass of an
    outer loop. Before the node's first completion, a value given up front for one
    of its outputs does too; on a later pass that value is the last pass's output.
    """
    values: dict[str, Any] = {}
    if node.name not in state.node_executions:
        node_input_set = set(node.inputs)
        prefix = f"{node.name}."
        if not node.namespaced:
            for key, value in state.values.items():
                suffix = key.removeprefix(prefix)
                if suffix != key and suffix not in node_input_set:
                    values[node.resolve_original_output_name(suffix)] = value
        for key, value in state.values.items():
            if key in node.outputs and key not in node_input_set:
                values[node.resolve_original_output_name(key)] = value
    if state.pending_answers and node.map_config is None:
        for key in _collect_interrupt_resume_keys_from_nodes(node.iter_active_inner_nodes()):
            address = node.map_resume_key_from_original(key)
            if address in state.pending_answers:
                values[key] = state.values[address]
    return values


def interrupt_answers(node: HyperNode, state: GraphState) -> frozenset[str]:
    """The outputs of ``node`` that an interrupt answered, in the node itself or in the graph it wraps.

    ``take_answers`` records them when the node runs. A restored step has no
    record, so every output an interrupt inside can answer counts.
    """
    from hypergraph.nodes.graph_node import GraphNode

    if isinstance(node, GraphNode) and node.map_config is not None:
        return frozenset()
    if node.name in state.node_answers:
        return state.node_answers[node.name]
    return frozenset(_collect_interrupt_resume_keys_from_nodes((node,)))


def take_answers(node: HyperNode, state: GraphState) -> frozenset[str]:
    """Record and return the answers this pass of ``node`` took.

    Those are the pending answers to its questions and, for a GraphNode, the
    answers its child run reported.
    """
    from hypergraph.nodes.graph_node import GraphNode

    reported: frozenset[str] = frozenset()
    if isinstance(node, GraphNode):
        if node.map_config is not None:
            return frozenset()
        reported = state.node_answers.get(node.name, frozenset())
    taken = reported | (_collect_interrupt_resume_keys_from_nodes((node,)) & state.pending_answers.keys())
    state.node_answers[node.name] = taken
    return taken


def discard_pending_answers(node: HyperNode, state: GraphState) -> None:
    """Forget the resume answers a completed node had its chance to take, so its next question is asked."""
    if state.pending_answers:
        for name in _collect_interrupt_resume_keys_from_nodes((node,)):
            state.pending_answers.pop(name, None)


def answered_outputs(graph: Graph, state: GraphState) -> frozenset[str]:
    """The graph's outputs whose current value is an interrupt's answer."""
    answered: set[str] = set()
    for node in graph.iter_nodes():
        execution = state.node_executions.get(node.name)
        if execution is None or execution.cached:
            continue
        answered.update(name for name in interrupt_answers(node, state) if execution.output_versions.get(name) == state.get_version(name))
    return frozenset(answered)


def graphnode_child_workflow_id(
    workflow_id: str | None,
    node_name: str,
    state: GraphState,
) -> str | None:
    """Return a child workflow id for a GraphNode execution.

    The first execution keeps the historical ``parent/node`` form so paused
    nested workflows can resume with the same id. Re-executions append a stable
    suffix derived from the previous execution's versions so checkpointed outer
    cycles don't collide with completed child runs. An execution that returned
    equal values moved no version, so the suffix also passes the one it ran under.
    """
    if workflow_id is None:
        return None

    base = f"{workflow_id}/{node_name}"
    execution = state.node_executions.get(node_name)
    if execution is None:
        return base

    # output_versions are recorded after the previous execution completed, so
    # they already reflect the suffix we want for the next child run. For nodes
    # without recorded outputs, input_versions reflect the pre-execution state,
    # so advance one step beyond the highest seen value.
    iteration = max(execution.output_versions.values()) if execution.output_versions else max(execution.input_versions.values(), default=0) + 1
    previous_suffix = (execution.child_run_id or "").rpartition("/")[2]
    if previous_suffix.isdecimal():
        iteration = max(iteration, int(previous_suffix) + 1)
    return f"{base}/{iteration}"


# Mirrors the private retention-carrier constants in
# checkpointers/sqlite.py and checkpointers/memory.py. Unprefixed: they are a
# cross-module internal contract, read from lineage.py as well as from here.
RETENTION_BASELINE_NODE_NAME = "__retained_state__"
RETENTION_BASELINE_NODE_TYPE = "RetentionBaseline"


def is_retention_baseline(step: StepRecord) -> bool:
    """Whether this raw step row is a retention-compaction carrier."""
    return step.node_name == RETENTION_BASELINE_NODE_NAME or step.node_type == RETENTION_BASELINE_NODE_TYPE


def has_prior_completion_evidence(
    steps: list[StepRecord],
    node: GraphNode,
) -> bool:
    """Return durable proof that this parent run completed this GraphNode.

    Callers must pass raw step history queried with ``show_internal=True``:
    retention compaction hides its carrier rows from public step reads.

    A COMPLETED StepRecord for the node itself is durable evidence (normally
    consumed by checkpoint replay before the executor runs; kept here as
    belt-and-suspenders). A retention-baseline carrier is evidence too, but
    only through its recorded provenance (#277): the carrier names the nodes
    whose COMPLETED rows it folded, so this node counts as completed exactly
    when the carrier says it folded THIS node — never because some other
    producer's value happens to share a name with one of its outputs.

    A carrier with no provenance at all (``folded_producers is None``) was
    written before that field existed. Its values cannot be attributed, so
    restore versus re-execution stays ambiguous and is rejected.

    PAUSED/FAILED rows for the node are attempt evidence, not completion
    evidence: the crash window legitimately contains them. The carrier folds
    COMPLETED rows only, for the same reason.

    This is the in-run last-mile guard. ``lineage.validate_restorable_history``
    refuses the same ambiguity earlier and names every affected node, but it
    only sees a fork/resume boundary — compaction that lands mid-run, or a
    checkpointer whose raw history the boundary could not read, still arrives
    here.
    """
    has_unattributable_baseline = False
    for step in steps:
        if step.node_name == node.name and step.status is StepStatus.COMPLETED:
            return True
        if is_retention_baseline(step):
            if step.folded_producers is None:
                has_unattributable_baseline = True
            elif node.name in step.folded_producers:
                return True
    if has_unattributable_baseline:
        raise CompactedRetentionError(node.name)
    return False


def restore_completed_child_outputs(
    node: GraphNode,
    child_values: dict[str, Any],
) -> dict[str, Any]:
    """Project a terminal COMPLETED child workflow's persisted state onto the parent.

    Crash-window recovery: the child workflow committed COMPLETED, but the
    parent crashed before writing its GraphNode StepRecord. On resume the
    parent must not re-invoke the terminal child (that raises
    ``WorkflowAlreadyCompletedError``); instead it restores the child's
    persisted outputs so the missing parent step commits with truthful values.

    Mirrors the normal execution path: values are coerced with the child
    graph's type map (as a real child resume would), filtered to the child
    graph's outputs, and projected through the GraphNode boundary map.
    """
    from hypergraph.runners._shared.outputs import filter_outputs

    restored = GraphState(values=coerce_checkpoint_values(node.graph, child_values))
    return node.map_outputs_from_original(filter_outputs(restored, node.graph))


#: THE character hierarchy is composed with — ``"<parent>/<node>"`` and
#: ``"<parent>/<node>/<iteration>"`` above. A caller-chosen id carrying one
#: reads as a nested run of something else, so it is reserved.
RESERVED_WORKFLOW_ID_CHAR = "/"


def workflow_id_is_reserved(workflow_id: str) -> bool:
    """Whether this id could never name a top-level run of its own.

    THE one predicate every door asks, so a caller-supplied id is refused
    where it is accepted rather than where it is executed. A durable host
    composes ids of its own (``"<batch workflow_id>:<item key>"``) and
    accepts work long before any runner sees it; without this check the
    refusal lands inside a worker thread, where it leaves the submission
    claimed and the work indistinguishable from slow.
    """
    return RESERVED_WORKFLOW_ID_CHAR in workflow_id


def validate_workflow_id(workflow_id: str | None, parent_run_id: str | None) -> None:
    """Reject user-provided workflow_id containing '/' (reserved for hierarchy).

    Only validates user-initiated calls (parent_run_id is None). Internal child
    calls from GraphNode executors legitimately use '/' in hierarchical IDs.
    """
    if workflow_id and workflow_id_is_reserved(workflow_id) and parent_run_id is None:
        raise ValueError(
            f"workflow_id cannot contain '/': {workflow_id!r}. "
            "The '/' character is reserved for hierarchical run IDs "
            "(nested graphs, map items). Choose a different workflow_id."
        )
