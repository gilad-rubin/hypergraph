"""Exceptions for hypergraph execution runtime."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from hypergraph.runners._shared.policy_manifest import PolicyFieldChange
    from hypergraph.runners._shared.results import FailureEvidence
    from hypergraph.runners._shared.state import GraphState


_CURRENT_FAILURE_EVIDENCE_INVOCATION: ContextVar[object | None] = ContextVar(
    "_CURRENT_FAILURE_EVIDENCE_INVOCATION",
    default=None,
)
_ANY_FAILURE_EVIDENCE_INVOCATION = object()


class MissingInputError(Exception):
    """Required input not provided to runner.

    Raised when attempting to execute a graph without providing all required
    input values (those not satisfied by edges, bindings, or defaults).

    Attributes:
        missing: List of missing input names
        provided: List of provided input names
        message: Human-readable error message
    """

    def __init__(
        self,
        missing: list[str],
        provided: list[str] | None = None,
        message: str | None = None,
    ) -> None:
        self.missing = missing
        self.provided = provided or []
        self.message = message or self._default_message()
        super().__init__(self.message)

    def _default_message(self) -> str:
        missing_str = ", ".join(f"'{m}'" for m in self.missing)
        msg = f"Missing required inputs: {missing_str}"
        if self.provided:
            provided_str = ", ".join(f"'{p}'" for p in self.provided)
            msg += f"\nProvided: {provided_str}"
        return msg


class InfiniteLoopError(Exception):
    """Exceeded maximum iterations in cyclic graph execution.

    Raised when a graph with cycles exceeds the max_iterations limit
    without reaching a stable state.

    Attributes:
        max_iterations: The limit that was exceeded
        message: Human-readable error message
    """

    def __init__(
        self,
        max_iterations: int,
        message: str | None = None,
    ) -> None:
        self.max_iterations = max_iterations
        self.message = message or self._default_message()
        super().__init__(self.message)

    def _default_message(self) -> str:
        return (
            f"Graph execution exceeded {self.max_iterations} iterations. "
            f"The graph may have an infinite loop, or you may need to increase "
            f"max_iterations."
        )


class IncompatibleRunnerError(Exception):
    """Runner doesn't support required graph features.

    Raised when attempting to execute a graph with a runner that lacks
    necessary capabilities (e.g., SyncRunner with async nodes).

    Attributes:
        message: Human-readable error message describing the incompatibility
        node_name: Optional name of the incompatible node
        capability: Optional name of the missing capability
        code: Optional stable diagnostic code (e.g. ``"HG_TIMEOUT_UNSUPPORTED"``)
    """

    def __init__(
        self,
        message: str,
        *,
        node_name: str | None = None,
        capability: str | None = None,
        code: str | None = None,
    ) -> None:
        self.message = message
        self.node_name = node_name
        self.capability = capability
        self.code = code
        super().__init__(message)


class AttemptTimeoutError(TimeoutError):
    """An async attempt settled cancelled after its deadline elapsed.

    The deadline is cooperative: Hypergraph requested cancellation and waited
    for the callable to settle before raising this exception. The exception is
    therefore evidence of a cancelled settlement, not a claim that arbitrary
    external work or side effects stopped at the deadline.

    Attributes:
        code: Stable diagnostic code ``"HG_ATTEMPT_TIMEOUT"``.
    """

    code = "HG_ATTEMPT_TIMEOUT"

    def __init__(self, node_name: str, timeout_seconds: float) -> None:
        self.node_name = node_name
        self.timeout_seconds = timeout_seconds
        super().__init__(
            f"Node {node_name!r} exceeded its {timeout_seconds:g}s attempt timeout; "
            "Hypergraph requested cancellation and the async callable settled cancelled."
        )


class RetryWindowExpiredError(TimeoutError):
    """A retry-series window elapsed during active async work.

    Hypergraph requested cooperative cancellation and waited for settlement.
    A late real value or a cancellation-cleanup exception takes precedence and
    this exception is not raised in those cases.

    Attributes:
        code: Stable diagnostic code ``"HG_RETRY_WINDOW_EXPIRED"``.
    """

    code = "HG_RETRY_WINDOW_EXPIRED"

    def __init__(self, node_name: str, retry_window_seconds: float) -> None:
        self.node_name = node_name
        self.retry_window_seconds = retry_window_seconds
        super().__init__(
            f"Node {node_name!r} exceeded its {retry_window_seconds:g}s retry window during active work; "
            "Hypergraph requested cancellation and the async callable settled cancelled."
        )


class ExecutionError(Exception):
    """Wraps an exception that occurred during graph execution.

    Carries the partial GraphState accumulated before the error, plus
    per-superstep failure attribution as real constructor parameters.

    Attributes:
        partial_state: GraphState snapshot from before the failure
        attempted_node_names: Names of nodes attempted in the failing
            superstep. Empty when the failure cannot be attributed to
            specific nodes (e.g. a scheduler-level error).
        node_errors: Mapping of node name to the exception that node raised.
        node_failures: Attributable leaf-node failures in deterministic order.
    """

    def __init__(
        self,
        cause: BaseException,
        partial_state: GraphState,
        attempted_node_names: tuple[str, ...] = (),
        node_errors: Mapping[str, BaseException] | None = None,
        node_failures: tuple[FailureEvidence, ...] = (),
    ) -> None:
        self.partial_state = partial_state
        self.attempted_node_names = tuple(attempted_node_names)
        self.node_errors: dict[str, BaseException] = dict(node_errors) if node_errors else {}
        self.node_failures = tuple(node_failures)
        super().__init__(str(cause))
        self.__cause__ = cause

    @property
    def failure(self) -> FailureEvidence | None:
        """First attributable node failure, if one exists."""
        return self.node_failures[0] if self.node_failures else None


class _NodeExecutionError(ExecutionError):
    """Runner-owned wrapper proving failure arose in the current invocation."""

    def __init__(
        self,
        cause: BaseException,
        partial_state: GraphState,
        attempted_node_names: tuple[str, ...] = (),
        node_errors: Mapping[str, BaseException] | None = None,
        node_failures: tuple[FailureEvidence, ...] = (),
        *,
        invocation_token: object | None,
    ) -> None:
        self._invocation_token = invocation_token
        super().__init__(
            cause,
            partial_state,
            attempted_node_names,
            node_errors,
            node_failures,
        )


class _FailureEvidenceCarrier(Exception):
    """Typed suppressed context used when map re-raises a child error."""

    def __init__(
        self,
        error: BaseException,
        node_failures: tuple[FailureEvidence, ...],
        invocation_token: object | None,
    ) -> None:
        self.error = error
        self.node_failures = tuple(node_failures)
        self._invocation_token = invocation_token
        super().__init__()


@contextmanager
def _failure_evidence_context(
    error: BaseException,
    node_failures: tuple[FailureEvidence, ...],
) -> Iterator[None]:
    """Install typed evidence as the standard context for a caller re-raise."""
    try:
        raise _FailureEvidenceCarrier(
            error,
            node_failures,
            _get_failure_evidence_invocation(),
        )
    except _FailureEvidenceCarrier:
        yield


def _get_failure_evidence_invocation() -> object | None:
    """Return the nearest GraphNode invocation token in this execution context."""
    return _CURRENT_FAILURE_EVIDENCE_INVOCATION.get()


@contextmanager
def _bind_failure_evidence_invocation(invocation_token: object | None) -> Iterator[None]:
    """Bind a GraphNode invocation token for its delegated executor call."""
    if invocation_token is None:
        yield
        return

    reset_token = _CURRENT_FAILURE_EVIDENCE_INVOCATION.set(invocation_token)
    try:
        yield
    finally:
        _CURRENT_FAILURE_EVIDENCE_INVOCATION.reset(reset_token)


def _get_failure_evidence_from_context(
    error: BaseException | None,
    *,
    invocation_token: object = _ANY_FAILURE_EVIDENCE_INVOCATION,
) -> tuple[FailureEvidence, ...] | None:
    """Return evidence from trusted context, or None when none is present."""
    if error is None:
        return None

    seen = {id(error)}
    current = BaseException.__getattribute__(error, "__context__")
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current) is _NodeExecutionError:
            if current.__cause__ is not error:
                return ()
            if invocation_token is not _ANY_FAILURE_EVIDENCE_INVOCATION and current._invocation_token is not invocation_token:
                return ()
            return current.node_failures
        if isinstance(current, _NodeExecutionError):
            return ()
        if isinstance(current, ExecutionError):
            return ()
        if type(current) is _FailureEvidenceCarrier:
            if current.error is not error:
                return ()
            if invocation_token is not _ANY_FAILURE_EVIDENCE_INVOCATION and current._invocation_token is not invocation_token:
                return ()
            return current.node_failures
        if isinstance(current, _FailureEvidenceCarrier):
            return ()
        current = BaseException.__getattribute__(current, "__context__")
    return None


def get_failure_evidence(error: BaseException | None) -> tuple[FailureEvidence, ...]:
    """Return node-failure evidence carried by a runner exception chain."""
    contextual = _get_failure_evidence_from_context(error)
    if contextual is not None:
        return contextual
    if error is None:
        return ()
    return error.node_failures if isinstance(error, ExecutionError) else ()


class WorkflowAlreadyCompletedError(Exception):
    """Raised when attempting to resume a workflow that is already completed."""

    def __init__(self, workflow_id: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow '{workflow_id}' is already completed. Fork to create a new lineage.")


def _compacted_restore_message(
    *,
    workflow_id: str,
    source_run_id: str,
    pruned_nodes: tuple[str, ...],
    retention: str | None,
    window: int | None,
    is_retry: bool,
) -> str:
    """Wording for the fork/resume/retry boundary refusal (#239)."""
    if source_run_id == workflow_id:
        operation = f"resume '{workflow_id}'"
    else:
        verb = "retry" if is_retry else "fork"
        operation = f"{verb} '{workflow_id}' from '{source_run_id}'"
    policy = f"retention='{retention}'" if retention else "compacting retention"
    if window is not None:
        policy = f"{policy} (window={window})"
    names = ", ".join(repr(name) for name in pruned_nodes)
    label = "node" if len(pruned_nodes) == 1 else "nodes"
    return (
        f"Cannot {operation}: {policy} compacted the step records for {label} "
        f"{names}. Their VALUES were folded into the retention baseline, but their EXECUTION "
        "identity was not — restoring here would silently re-invoke them.\n\n"
        "How to fix:\n"
        "  Use retention='full' or retention='latest' for lineages you fork or resume, or\n"
        "  start a new workflow_id and re-run from its inputs instead.\n\n"
        "The named nodes are the ones the baseline recorded folding, so a value another "
        "node happens to produce under the same name does not implicate them. A baseline "
        "written before Hypergraph recorded that provenance falls back to matching output "
        "names, which can over-report."
    )


def _compacted_nested_message(node_name: str) -> str:
    """Wording for the in-run nested crash-window refusal (#235/#277).

    Only an UNATTRIBUTABLE baseline reaches here: one written before retention
    carriers recorded which nodes they folded. A carrier that does record it
    answers THIS question outright — but answering it does not make compacted
    history restorable in general, because the fork/resume boundary still
    refuses a lineage whose folded producers lost their only step record. The
    standing guidance is therefore unchanged.
    """
    return (
        f"Cannot safely recover nested graph '{node_name}': this run's compacted step "
        "history predates producer provenance on retention baselines, so Hypergraph "
        "cannot distinguish a crash-window restore from a legitimate re-execution.\n\n"
        "How to fix:\n"
        "  Use retention='full' or retention='latest' for workflows that combine nested "
        "graphs with resume/crash recovery — they never prune a node's only step record. "
        "Forking a compacted lineage is refused for the same reason — start a new "
        "workflow_id and re-run from its inputs instead.\n\n"
        "A run compacted by this version records which nodes each baseline folded, which "
        "is what makes this question answerable; it does not make windowed retention safe "
        "to fork or resume."
    )


class CompactedRetentionError(Exception):
    """Raised when compacted history makes execution restoration ambiguous.

    Two boundaries raise it, and they share one diagnostic vocabulary:

    - The fork/resume/retry boundary (#239), before anything executes, when
      the source run's retention baseline folded away the step records of
      nodes the target would otherwise re-invoke. ``pruned_nodes`` names them.
    - The nested crash-window restore (#235), in-run, when a GraphNode's
      parent history was compacted by a version that did not record which
      nodes the baseline folded, so a restore cannot be told apart from a
      legitimate re-execution. ``node_name`` names the GraphNode.

    Attributes:
        node_name: The GraphNode that could not be recovered, when the nested
            boundary raised; ``None`` at the fork/resume/retry boundary.
        workflow_id: The workflow whose restore was refused (boundary form).
        source_run_id: The lineage source the restore read from (boundary form).
        pruned_nodes: Nodes whose execution identity compaction folded away.
        is_retry: Whether the refused restore was a ``retry_from=``, so the
            message names the operation the caller actually asked for.
        code: Stable diagnostic code ``"HG_COMPACTED_RETENTION"``.
    """

    code = "HG_COMPACTED_RETENTION"

    def __init__(
        self,
        node_name: str | None = None,
        *,
        workflow_id: str | None = None,
        source_run_id: str | None = None,
        pruned_nodes: tuple[str, ...] = (),
        retention: str | None = None,
        window: int | None = None,
        is_retry: bool = False,
    ) -> None:
        self.node_name = node_name
        self.workflow_id = workflow_id
        self.source_run_id = source_run_id
        self.pruned_nodes = pruned_nodes
        self.is_retry = is_retry
        if pruned_nodes:
            super().__init__(
                _compacted_restore_message(
                    workflow_id=workflow_id or "",
                    source_run_id=source_run_id or "",
                    pruned_nodes=pruned_nodes,
                    retention=retention,
                    window=window,
                    is_retry=is_retry,
                )
            )
        else:
            super().__init__(_compacted_nested_message(node_name or ""))


class CheckpointCoercionError(Exception):
    """A stored checkpoint value could not be rebuilt as its annotated model.

    Restore re-mints typed models from the graph's annotations. When that
    fails — a model whose shape changed since the run was checkpointed, a
    hand-written value, a serializer that lost a field — the value is
    refused there rather than passed on as a raw ``dict`` for a node to trip
    over several supersteps later (#408).

    ``name`` is filled in by ``coerce_checkpoint_values``, which is the level
    that knows which value it was reading; the raising level knows only the
    model. The underlying validation error is kept as ``__cause__``.
    """

    def __init__(self, model: type, cause: BaseException, name: str | None = None) -> None:
        self.model = model
        self.cause = cause
        self.name = name
        subject = f"checkpoint value {name!r}" if name else "a checkpoint value"
        self.message = (
            f"Cannot restore {subject} as {model.__name__}: {type(cause).__name__}: {cause}\n\n"
            "How to fix: if the model changed shape since this run was checkpointed, fork the run into "
            "the new Definition (host.fork) or start a fresh one — a resumed run must be able to rebuild "
            "the values it stored. If the annotation is wrong, correct it and re-run."
        )
        super().__init__(self.message)


class WorkflowStoppedError(Exception):
    """Raised when a stopped workflow is rerun without an explicit signal."""

    def __init__(self, workflow_id: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(
            f"Workflow '{workflow_id}' is stopped and cannot resume without an explicit signal.\n\n"
            "The stopped workflow keeps its partial checkpoint state and lineage.\n\n"
            "How to fix:\n"
            "  Pass a non-empty runtime value mapping to resume the same workflow_id, "
            "or pass override_workflow=True to fork a new lineage."
        )


class GraphChangedError(Exception):
    """Raised when graph structure changed for an existing workflow lineage."""

    def __init__(self, workflow_id: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(
            f"Graph structure changed for workflow '{workflow_id}'. Fork instead of resuming in place.\n\n"
            "How to fix:\n"
            "  Resume with the stored graph, or adopt the changed graph on a fresh\n"
            "  lineage: fork_from=..., override_workflow=True, or a new workflow_id.\n"
            "  A map() batch has only the last of these: fork_from and\n"
            "  override_workflow are run() options."
        )


class RetryPolicyChangedError(Exception):
    """A node's retry/timeout policy changed for an existing workflow lineage.

    Raised on same-``workflow_id`` resume BEFORE checkpoint restoration and
    before any user code runs, when the graph's effective per-node policy
    manifest no longer matches the manifest stored with the run's
    configuration. Same-workflow resume continues the persisted attempt
    series and its remaining budget, so the policy must stay identical; a
    fork or a new workflow may adopt a new policy freely.

    Changing a policy never invalidates successful-output caches — policy
    identity is deliberately separate from graph and cache identity.

    Attributes:
        workflow_id: The workflow whose resume was rejected.
        changes: Field-level differences (``PolicyFieldChange`` records with
            ``node_name``, ``field``, ``stored``, and ``current``).
        code: Stable diagnostic code ``"HG_RETRY_POLICY_CHANGED"``.
    """

    code = "HG_RETRY_POLICY_CHANGED"

    def __init__(self, workflow_id: str, changes: tuple[PolicyFieldChange, ...]) -> None:
        self.workflow_id = workflow_id
        self.changes = tuple(changes)
        detail = "\n".join(f"  {change.node_name}.{change.field}: stored {change.stored!r} -> current {change.current!r}" for change in self.changes)
        super().__init__(
            f"Retry/timeout policy changed for workflow '{workflow_id}' [{self.code}].\n\n"
            f"Field-level changes against the stored policy manifest:\n{detail}\n\n"
            "Same-workflow resume continues the persisted attempt series and its "
            "remaining budget, so the policy must stay identical.\n\n"
            "How to fix:\n"
            "  Resume with the original policy, or adopt the new policy on a fresh\n"
            "  lineage: fork_from=..., override_workflow=True, or a new workflow_id.\n"
            "  A map() batch has only the last of these: fork_from and\n"
            "  override_workflow are run() options.\n"
            "  Cached successful outputs remain valid either way."
        )


class AttemptOutcomeUnknownError(Exception):
    """A resumed node's last durable attempt has an unknown outcome.

    Raised on same-workflow resume when the last consumed durable attempt is
    ``OUTCOME_UNKNOWN``: the previous process durably reserved the attempt but
    was lost before its outcome was witnessed, so external side effects may
    have completed. There is no witnessed user exception to preserve — this
    focused error instructs the operator to reconcile external state before
    retrying or forking.

    Attributes:
        node_name: The node whose attempt outcome is unknown.
        series_id: The durable attempt series carrying the evidence.
        attempt_number: One-based number of the unknown-outcome attempt.
        code: Stable diagnostic code ``"HG_ATTEMPT_OUTCOME_UNKNOWN"``.
    """

    code = "HG_ATTEMPT_OUTCOME_UNKNOWN"

    def __init__(self, node_name: str, series_id: str, attempt_number: int) -> None:
        self.node_name = node_name
        self.series_id = series_id
        self.attempt_number = attempt_number
        super().__init__(
            f"Attempt #{attempt_number} of node {node_name!r} (series {series_id!r}) was durably "
            "reserved, but its process was lost before the outcome was witnessed "
            f"[{self.code}].\n\n"
            "External side effects of that attempt may have completed, so Hypergraph "
            "refuses to silently re-run the node.\n\n"
            "How to fix:\n"
            "  1. Reconcile external side effects of the unknown attempt first.\n"
            "  2. Then resume this workflow again to retry, or fork / start a new\n"
            "     workflow for a fresh attempt series."
        )


class HostError(Exception):
    """Base class for durable-host errors.

    Defined here rather than in ``hypergraph/host/errors.py`` — which
    re-exports it as the canonical import — because durable-host errors are
    also raised from layers BELOW the host: a pause settlement refused inside
    a checkpointer surfaces through ``RunHomeClient.answer``, so
    ``except HostError`` must catch it. ``hypergraph.exceptions`` is the only
    module every layer can import without a cycle.
    """


class WorkflowForkError(Exception):
    """Raised when fork arguments are invalid for the requested workflow."""


class InputOverrideRequiresForkError(Exception):
    """Raised when input values are provided while resuming an existing workflow."""

    def __init__(self, workflow_id: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Cannot pass input values when resuming workflow '{workflow_id}'. Use checkpoint + new workflow_id to fork.")


class WorkflowAlreadyRunningError(Exception):
    """Raised when an execution starts for a workflow_id that is already active.

    At most one active execution per ``workflow_id``. If you need independently
    controlled work, use different workflow IDs.
    """

    def __init__(self, workflow_id: str) -> None:
        self.workflow_id = workflow_id
        super().__init__(
            f"Workflow '{workflow_id}' already has an active execution. "
            f"Only one active execution per workflow_id at a time.\n\n"
            f"How to fix:\n"
            f"  Wait for the current execution to complete, or use a different workflow_id."
        )


class ChildItemsError(ValueError):
    """The value ``map_over(..., identity=...)`` maps over, from a step or from the row itself, cannot become child rows.

    A HyperTable fan-out takes a dict: each key names a child row, each value is
    that row's item. Any other value is refused, and so is a key that is
    missing, empty or of another type than the child table's identity column,
    an item that is not a set of named fields, and an item whose own identity
    field differs from its key. The write is refused before any child graph
    runs and before any child row of that parent is written, restamped or
    retired, for every child table of the row, checked together. Under
    ``on_error="store"`` the parent is stored as an ERROR row carrying this
    message instead. (A row that predates the recipe stamp is the exception:
    ``sync()`` refreshes that stamp first, which can restamp its stored child
    rows and retire a duplicate copy of one.)

    Attributes:
        table: The child table the items would have been written to.
        identity: The child identity column (``map_over(..., identity=...)``).
        parent: The parent row's identity value.
    """

    def __init__(self, *, table: str, identity: str, parent: str, problem: str, fix: str) -> None:
        self.table = table
        self.identity = identity
        self.parent = parent
        super().__init__(
            f"Child table {table!r} {problem} under parent {parent!r}.\n\n"
            f"map_over(..., identity={identity!r}) takes a dict: each key is the {identity} of one child row, each value is its item. "
            "No child graph ran and no child row of this parent was written.\n\n"
            f"How to fix: {fix}"
        )


class DuplicateChildIdentityError(ChildItemsError):
    """Two keys of one fan-out's dict name the same child row.

    A child row is keyed by ``(parent identity, child identity)`` and the child
    identity compares as text, so ``1`` and ``"1"`` would share one row and one
    item's derived values would be silently lost. Refused like every other
    ``ChildItemsError``.

    Attributes:
        value: The identity, as text, that two keys share.
    """

    def __init__(self, *, table: str, identity: str, value: str, parent: str) -> None:
        self.value = value
        super().__init__(
            table=table,
            identity=identity,
            parent=parent,
            problem=f"got two items with {identity}={value!r}",
            fix=f"give every item a {identity} of its own, and keep all the keys one type.",
        )


class StaleRowError(RuntimeError):
    """Another write changed the row, or one of its child rows, while this write was deriving it.

    Raised by a HyperTable with ``keep_history=True``. A write notes the table's
    revision before it reads a row and commits the row and its child rows at
    once, only if nothing committed to them since. Nothing of the refused row
    was written; rows that the same call committed before it stay.

    Attributes:
        table: The root table.
        id: The root row's identity.
    """

    def __init__(self, *, table: str, id: str | int) -> None:
        self.table = table
        self.id = id
        super().__init__(
            f"Row {id!r} of table {table!r} changed while this write was deriving it.\n\n"
            "Another write committed to the row or to one of its child rows after this one read them. "
            "Nothing of this row was written.\n\n"
            "How to fix: make the same call again; it starts from the row as it is now."
        )


class ReplayMismatchError(RuntimeError):
    """A value a table does not store was made again for a step, and it is not the value a kept column was made from.

    Nothing of the row was written. Attributes: ``table``, the row's ``id``, and the ``column`` that came out differently."""

    def __init__(
        self,
        *,
        table: str,
        id: object,
        column: str,
        is_comparable: bool,
        is_child: bool,
        dependent: str | None = None,
        is_sibling: bool = False,
        reader: str | None = None,
        outcome: str | None = None,
        parent: object | None = None,
        child_table: str | None = None,
    ) -> None:
        self.table = table
        self.id = id
        self.column = column
        outcome = outcome or (
            "and this time it came out differently"
            if is_comparable
            else "and nothing can tell whether it comes out the same, because its type cannot be compared"
        )
        rederive = "rederive_row() for its parent row" if is_child else f"rederive_row({id!r}), or rederive({column!r}) for every row"
        written = "Nothing of this row was written."
        if child_table is not None:
            kept = f"The rows of table {child_table!r} were made from the earlier one and stay, so {reader!r} would not match them."
            rederive = f"rederive_row({id!r})"
        elif parent is not None:
            kept = "What else the row holds came from the earlier item."
            rederive = f"rederive_row({parent!r}) for its parent row, or store {column!r}"
            written = "No step of this row ran."
        elif dependent is None:
            kept = "A branch keeps the row's other columns, and they can have been made from the earlier one."
        else:
            kept = (
                f"{dependent!r} was made {'with' if is_sibling else 'from'} the earlier one and stays, "
                f"so {reader!r} {'would' if is_comparable else 'might'} not match it."
            )
            rederive += f", or store {column!r}"
        super().__init__(f"Row {id!r} of table {table!r} needs {column!r} again, {outcome}. {kept} {written}\nHow to fix: call {rederive}.")
