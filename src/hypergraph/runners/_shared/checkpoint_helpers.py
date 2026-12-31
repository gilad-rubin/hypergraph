"""Shared checkpoint helpers for building StepRecords.

Pure data transformation — no I/O, no durability dispatch.
Used by both AsyncRunner and SyncRunner to build step records
after each superstep completes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hypergraph.checkpointers.types import StepRecord, StepStatus, _utcnow
from hypergraph.runners._shared.state_restore import graphnode_child_workflow_id

if TYPE_CHECKING:
    from hypergraph.checkpointers.types import Checkpoint
    from hypergraph.graph import Graph
    from hypergraph.nodes.base import HyperNode
    from hypergraph.runners._shared.state import GraphState, NodeExecution


def build_superstep_records(
    workflow_id: str,
    superstep_idx: int,
    state: GraphState,
    ready_node_names: list[str],
    prev_sequences: dict[str, int],
    node_order: dict[str, int],
    step_counter: int,
    graph: Graph,
    superstep_error: BaseException | None = None,
    is_pause: bool = False,
    stopped: bool = False,
    child_run_ids: dict[str, str | None] | None = None,
    attempted_node_names: tuple[str, ...] | set[str] | None = None,
    node_errors: dict[str, BaseException] | None = None,
) -> tuple[list[StepRecord], int]:
    """Build StepRecords for nodes scheduled in a completed superstep.

    Uses ready_node_names (not set-diff on node_executions keys) so that
    cyclic re-executions are captured. ``prev_sequences`` holds the
    ``NodeExecution.sequence`` each node had before the superstep: a node that
    completed in it has a new one, also when it read the same inputs again.

    Returns (records, updated_step_counter).
    """
    if superstep_error is not None and attempted_node_names is not None:
        attempted = set(attempted_node_names)
        ready_node_names = [name for name in ready_node_names if name in attempted]

    sorted_names = sorted(ready_node_names, key=lambda name: node_order.get(name, 0))
    records: list[StepRecord] = []

    for name in sorted_names:
        execution = state.node_executions.get(name)
        now = _utcnow()
        node_type = type(graph._nodes[name]).__name__ if name in graph._nodes else None
        # The executor records the child id it actually used (crash-window
        # restore and retention-pruned re-executions can diverge from the
        # precomputed candidate); prefer that ground truth for the receipt.
        recorded_child_run_id = state.graphnode_child_run_ids.get(name)
        if recorded_child_run_id is not None:
            child_run_id = recorded_child_run_id
        elif child_run_ids is not None and name in child_run_ids:
            child_run_id = child_run_ids[name]  # type: ignore[assignment]
        else:
            child_run_id = _compute_child_run_id(  # type: ignore[assignment]
                workflow_id,
                name,
                graph,
                state,
                had_previous_execution=name in prev_sequences,
            )

        if is_pause and (execution is None or not _is_fresh(name, execution, prev_sequences)):
            # Interrupt node raised PauseExecution before producing outputs.
            # Check explicitly: if the node has no fresh execution, it paused.
            record = StepRecord(
                run_id=workflow_id,
                superstep=superstep_idx,
                node_name=name,
                index=step_counter,
                status=StepStatus.PAUSED,
                input_versions={},
                node_type=node_type,
                created_at=now,
                child_run_id=child_run_id,
            )
        elif execution is not None:
            is_fresh = _is_fresh(name, execution, prev_sequences)
            if is_fresh:
                if stopped and _left_row_unfinished(graph._nodes.get(name), execution):
                    continue
                record = StepRecord(
                    run_id=workflow_id,
                    superstep=superstep_idx,
                    node_name=name,
                    index=step_counter,
                    status=StepStatus.COMPLETED,
                    input_versions=execution.input_versions,
                    values=_normalize_values(execution.outputs),
                    duration_ms=execution.duration_ms,
                    cached=execution.cached,
                    decision=_normalize_decision(state.routing_decisions.get(name)),
                    node_type=node_type,
                    created_at=now,
                    completed_at=now,
                    child_run_id=child_run_id,
                    partial=stopped,
                )
            elif superstep_error is not None:
                node_error = _error_for_node(name, node_errors, superstep_error)
                record = StepRecord(
                    run_id=workflow_id,
                    superstep=superstep_idx,
                    node_name=name,
                    index=step_counter,
                    status=StepStatus.FAILED,
                    input_versions=execution.input_versions,
                    error=_extract_error_message(node_error, node_name=name),
                    public_reason=_public_reason(node_error),
                    node_type=node_type,
                    created_at=now,
                    child_run_id=child_run_id,
                )
            else:
                continue
        elif superstep_error is not None:
            node_error = _error_for_node(name, node_errors, superstep_error)
            record = StepRecord(
                run_id=workflow_id,
                superstep=superstep_idx,
                node_name=name,
                index=step_counter,
                status=StepStatus.FAILED,
                input_versions={},
                error=_extract_error_message(node_error, node_name=name),
                public_reason=_public_reason(node_error),
                node_type=node_type,
                created_at=now,
                child_run_id=child_run_id,
            )
        else:
            continue

        records.append(record)
        step_counter += 1

    return records, step_counter


def _left_row_unfinished(node: HyperNode | None, execution: NodeExecution) -> bool:
    """Whether a table step saved its row unfinished, so a resume of the stopped run has to run the step again."""
    from hypergraph.materialization._node import MaterializationNode

    return isinstance(node, MaterializationNode) and not any(receipt.completed or receipt.paused for receipt in execution.outputs.values())


def _is_fresh(name: str, execution: NodeExecution, prev_sequences: dict[str, int]) -> bool:
    """Check if a node execution is fresh (not stale from a prior superstep)."""
    return execution.sequence != prev_sequences.get(name)


def _compute_child_run_id(
    workflow_id: str,
    node_name: str,
    graph: Graph,
    state: GraphState,
    *,
    had_previous_execution: bool,
) -> str | None:
    """Deterministic child_run_id for GraphNode steps."""
    from hypergraph.nodes.graph_node import GraphNode

    node = graph._nodes.get(node_name)
    if isinstance(node, GraphNode):
        if not had_previous_execution:
            return f"{workflow_id}/{node_name}"
        return graphnode_child_workflow_id(workflow_id, node_name, state)
    return None


def _failure_cause(error: BaseException) -> BaseException:
    """The exception a failed StepRecord describes: the cause, when one is chained."""
    return error.__cause__ if error.__cause__ is not None else error


def _extract_error_message(error: BaseException, node_name: str | None = None) -> str:
    """Privacy-safe error projection for the durable StepRecord.

    StepRecords are durable content: they carry the stable diagnostic code and
    exception type name, never ``str(exception)`` (raw messages can embed
    secrets). The exact exception object stays on local surfaces.
    """
    from hypergraph.diagnostics import safe_error_text

    return safe_error_text(_failure_cause(error), node_name=node_name)


def _public_reason(error: BaseException) -> str | None:
    """The static reason the failure's exception class declares.

    The exception the node raised speaks first — ``raise ScanNeedsOcr() from
    err`` keeps ScanNeedsOcr's reason, not ``err``'s. Only when it declares
    nothing is the cause asked, which is where a framework wrapper such as
    ``ExecutionError`` keeps the node's own exception.
    """
    from hypergraph.diagnostics import declared_public_reason

    return declared_public_reason(error) or declared_public_reason(_failure_cause(error))


def _error_for_node(
    node_name: str,
    node_errors: dict[str, BaseException] | None,
    superstep_error: BaseException,
) -> BaseException:
    if node_errors is None:
        return superstep_error
    return node_errors.get(node_name, superstep_error)


def checkpoint_offsets(checkpoint: Checkpoint | None) -> tuple[int, int]:
    """Compute (superstep_offset, step_offset) from a checkpoint's steps.

    When resuming a workflow, new steps must not collide with existing ones.
    The offsets ensure superstep and step_counter continue from where the
    previous run left off.
    """
    if checkpoint is None:
        return 0, 0
    steps = checkpoint.steps
    if not steps:
        return 0, 0
    superstep_offset = max(s.superstep for s in steps) + 1
    step_offset = max(s.index for s in steps) + 1
    return superstep_offset, step_offset


def _normalize_decision(decision: Any) -> str | list[str] | None:
    """Convert routing decision to a JSON-serializable form.

    Gate nodes store the END sentinel (a class) as a decision value.
    This converts it to the string "END" for persistence.
    """
    if decision is None:
        return None
    from hypergraph.nodes.gate import END as _END

    if decision is _END:
        return "END"
    if isinstance(decision, list):
        return [("END" if d is _END else d) for d in decision]
    return decision


def _normalize_values(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert node output values to JSON-serializable form.

    Gate node outputs contain the END sentinel (a class) as a routing
    decision value (e.g. ``_should_continue: END``). Replace with the
    string ``"END"`` so the JSON serializer can handle it.
    """
    if values is None:
        return None
    from hypergraph.nodes.gate import END as _END

    return {k: ("END" if v is _END else v) for k, v in values.items()}
