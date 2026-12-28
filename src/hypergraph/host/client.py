"""RunHomeClient — backend-neutral inspection of existing work.

A client is constructed from a Run Home alone — no Definition code needed.
It owns ``get`` and ``watch`` for existing runs; submission stays with the
Host. The same surface runs against SQLite now and other backends later.
"""

from __future__ import annotations

import asyncio
import builtins
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from difflib import get_close_matches
from typing import TYPE_CHECKING, Any, cast

from hypergraph.checkpointers.types import BoundaryState, NodeBoundary, PauseSlot, StepFailure, WorkflowStatus
from hypergraph.host._attempt_census import folded_census, validate_census_request, validate_run_ids
from hypergraph.host._batch_store import BatchAcceptance, DefinitionPin
from hypergraph.host._bus import _bus_for, _PreviewBus
from hypergraph.host.batch import BatchTolerance
from hypergraph.host.definition import DefinitionId
from hypergraph.host.errors import FollowDeadlineExpired, RerunError
from hypergraph.host.fingerprint import batch_fingerprint, start_fingerprint
from hypergraph.host.refs import BatchCommandReceipt, BatchRef, BatchSubmitReceipt, CommandReceipt, RunRef, SubmitReceipt
from hypergraph.host.views import (
    BATCH_COUNT_KEYS,
    BATCH_OUTCOME_ABANDONED,
    BATCH_OUTCOME_DEAD_LETTER,
    BATCH_OUTCOME_RECOVERY_EXHAUSTED,
    SUBMISSION_STATE_DEAD_LETTER,
    SUBMISSION_STATE_EXHAUSTED,
    SUBMISSION_STATE_FINISHED,
    SUBMISSION_STATE_PAUSED,
    TERMINAL_WORKFLOW_STATUSES,
    BatchItemView,
    BatchOutcome,
    BatchUpdate,
    BatchView,
    RunFailure,
    RunOutcome,
    RunQuery,
    RunUpdate,
    RunView,
    WaitingCondition,
    is_child_settled,
    item_condition,
)

if TYPE_CHECKING:
    from hypergraph.checkpointers.types import Run
    from hypergraph.host.home import RunHome


_RETRY_LINEAGE_LIMIT = 32

#: The two arrivals a ``watch`` may wait for. Closed on purpose: "when is
#: this over?" has exactly two honest answers, and a caller that could pass
#: a predicate would be defining a third the store cannot evaluate.
WATCH_UNTIL_SETTLED = "settled"
WATCH_UNTIL_RESTING = "resting"
WATCH_UNTIL_VALUES: frozenset[str] = frozenset({WATCH_UNTIL_SETTLED, WATCH_UNTIL_RESTING})


def _validate_until(until: str, verb: str = "watch") -> None:
    """One vocabulary check for every verb that takes ``until``.

    ``verb`` only names the call site in the message: ``watch`` and
    ``follow`` wait for the same two arrivals, and a second rule is how they
    would drift apart.
    """
    if until not in WATCH_UNTIL_VALUES:
        raise ValueError(
            f"{verb}() until must be {WATCH_UNTIL_SETTLED!r} or {WATCH_UNTIL_RESTING!r}, got {until!r}.\n\n"
            f"How to fix:\n"
            f"  until={WATCH_UNTIL_SETTLED!r}  # (the default) end when the work is accounted for good\n"
            f"  until={WATCH_UNTIL_RESTING!r}  # also end when the only thing left is parked on a person"
        )


def _now_iso() -> str:
    """The timestamp a live (non-durable) preview carries."""
    return datetime.now(timezone.utc).isoformat()


def _drain(queue: asyncio.Queue | None) -> list[tuple[str, dict[str, Any]]]:
    """Take every preview already queued, without blocking.

    Previews only exist when a worker runs in this process; ``None`` (no
    preview bus) simply yields nothing to fan in.
    """
    if queue is None:
        return []
    drained: list[tuple[str, dict[str, Any]]] = []
    while True:
        try:
            drained.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return drained


def _parse_iso(value: str) -> datetime:
    """Parse an ISO timestamp from either store ('Z' runs rows, offset submissions)."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _parse_cursor(after: str | int | None) -> int:
    """Normalize a watch cursor to a durable sequence number."""
    if after is None:
        return 0
    if isinstance(after, int):
        return max(after, 0)  # negative seqs clamp to the stream start
    if isinstance(after, str) and after.startswith("seq:"):
        try:
            return max(int(after[len("seq:") :]), 0)
        except ValueError:
            pass
    raise ValueError(f"Invalid watch cursor {after!r}. Expected None, an int seq, or a 'seq:N' cursor string from a durable RunUpdate.")


def _parse_batch_cursor(after: str | int | None) -> int:
    """Normalize a Batch watch cursor to a durable bseq number."""
    if after is None:
        return 0
    if isinstance(after, int):
        return max(after, 0)  # negative bseqs clamp to the stream start
    if isinstance(after, str) and after.startswith("bseq:"):
        try:
            return max(int(after[len("bseq:") :]), 0)
        except ValueError:
            pass
    raise ValueError(f"Invalid batch watch cursor {after!r}. Expected None, an int bseq, or a 'bseq:N' cursor string from a durable BatchUpdate.")


#: Submission states a rerun may revive WITHOUT a terminal runs row. Both are
#: parking decisions the Host made rather than outcomes a run reached — the
#: recovery brake, and the dead letter — so such a run may never have executed
#: at all, and rerun is the one verb that brings the work back.
_REVIVABLE_SUBMISSION_STATES: frozenset[str] = frozenset({SUBMISSION_STATE_EXHAUSTED, SUBMISSION_STATE_DEAD_LETTER})


def _retired_ids(views: Sequence[RunView], submissions: Mapping[str, dict[str, Any] | None]) -> list[str]:
    """Which of these Runs were dead-lettered, so only they are looked up.

    The reason lives in a durable run update, which is one more read. Naming
    the ids first keeps that read proportional to the answer: a page where
    nothing was retired — the ordinary case — issues no query at all.
    """
    return [
        view.workflow_id
        for view in views
        if (submission := submissions.get(view.workflow_id)) is not None and submission["state"] == SUBMISSION_STATE_DEAD_LETTER
    ]


def _child_settled(submission: dict[str, Any], run: Run | None) -> bool:
    """Adapt one joined child row to the shared settled-child rule.

    The rule itself lives in ``views.is_child_settled`` — the rerun gate and
    ``BatchView.settled`` must never disagree about whether a child can
    still change outcome.
    """
    return is_child_settled(submission["state"], run.status.value if run is not None else None)


def _child_bucket(submission: dict[str, Any], run: Run | None) -> tuple[str, str | None]:
    """The one counts bucket and outcome for one child. THE bucket ladder.

    Ordered most-settled-first so a child is never counted twice. The two
    nonterminal buckets read the SUBMISSION, not the runs row, because that
    is where "who owns this child right now" lives:

    - ``paused``: the worker released it to a human. Its runs row still says
      PAUSED, but nobody is executing it and it holds no active-Run slot.
    - ``active``: a worker holds the claim — the only state that means
      "being worked on".
    - ``queued``: awaiting claim. This includes an answered child whose runs
      row is still PAUSED: it is back in claim order, not parked, and not
      yet running.
    """
    if run is not None and run.status in TERMINAL_WORKFLOW_STATUSES:
        return run.status.value, run.status.value
    state = submission["state"]
    if state == SUBMISSION_STATE_EXHAUSTED:
        return BATCH_OUTCOME_RECOVERY_EXHAUSTED, BATCH_OUTCOME_RECOVERY_EXHAUSTED
    if state == SUBMISSION_STATE_DEAD_LETTER:
        # Retired, not merely waiting: no live worker could execute it. It
        # reads settled everywhere so a watch() can end, and carries an
        # outcome so nobody mistakes it for work still to come.
        return BATCH_OUTCOME_DEAD_LETTER, BATCH_OUTCOME_DEAD_LETTER
    if state == SUBMISSION_STATE_PAUSED:
        return "paused", None
    if run is not None and state == "claimed":
        return "active", None
    if run is not None and state == SUBMISSION_STATE_FINISHED:
        # Finished, nonterminal runs row: it started and will not continue.
        # Only a tolerance trip closes admission on a started child, so this
        # is the abandoned disposition — never "unstarted", which would deny
        # that steps ran.
        return BATCH_OUTCOME_ABANDONED, BATCH_OUTCOME_ABANDONED
    if run is not None:
        return "queued", None
    if state == SUBMISSION_STATE_FINISHED:
        # Finished with no runs row: stopped before first execution, or a
        # tolerance trip that closed admission before it ever ran.
        return "unstarted", None
    return "queued", None


def _build_batch_view(
    home_uri: str,
    batch: dict[str, Any],
    child_rows: dict[str, tuple[dict[str, Any], Run | None]],
    tripped: bool,
    *,
    admission_full: bool = False,
) -> BatchView:
    """Build the keyed BatchView from the manifest row and joined children.

    Every manifest item lands in exactly one counts bucket and gets one
    ``BatchItemView``; outcomes, items, and unstarted items stay keyed by
    logical item key in manifest order — completion order never changes
    result identity.
    """
    item_keys = list(json.loads(batch["items_json"]))
    counts = {key: 0 for key in BATCH_COUNT_KEYS}
    items: dict[str, BatchItemView] = {}
    outcomes: dict[str, str | None] = {}
    unstarted: list[str] = []
    abandoned: list[str] = []
    for key in item_keys:
        submission, run = child_rows[key]
        bucket, outcome = _child_bucket(submission, run)
        if bucket == "unstarted":
            unstarted.append(key)
        elif bucket == BATCH_OUTCOME_ABANDONED:
            abandoned.append(key)
        counts[bucket] += 1
        outcomes[key] = outcome
        workflow_id = submission["workflow_id"]
        # The item's waiting condition comes from the SAME computation
        # RunView uses, so an item view and client.get(item.run_ref) can
        # never disagree about why the item waits.
        view = _build_view(home_uri, workflow_id, submission, run, admission_full=admission_full)
        items[key] = BatchItemView(
            item_key=key,
            run_ref=RunRef(home=home_uri, run_id=workflow_id),
            workflow_id=workflow_id,
            status=run.status if run is not None else None,
            waiting=view.waiting if view is not None else None,
            outcome=outcome,
            started=run is not None,
        )
    # Settlement uses THE settled-child rule, the same one the rerun gate
    # applies — a child is never settled for rerun and in flight for the view.
    settled = all(_child_settled(submission, run) for submission, run in child_rows.values())
    return BatchView(
        batch_ref=BatchRef(home=home_uri, batch_id=batch["batch_id"]),
        workflow_id=batch["workflow_id"],
        definition_id=DefinitionId(batch["definition_name"], batch["def_version"], batch["def_struct_hash"]),
        counts=counts,
        items=items,
        outcomes=outcomes,
        unstarted_items=tuple(unstarted),
        abandoned_items=tuple(abandoned),
        settled=settled,
        tolerance_tripped=tripped,
        retry_of=batch["retry_of"],
    )


def _started_child_ids(child_rows: dict[str, tuple[dict[str, Any], Run | None]]) -> list[str]:
    """Workflow ids of children that actually executed.

    Only these have step rows, so only these are worth asking the store
    about — an unstarted child would cost a placeholder and return nothing.
    """
    return [submission["workflow_id"] for submission, run in child_rows.values() if run is not None]


def _build_run_outcome(
    home_uri: str,
    run_id: str,
    submission: dict[str, Any] | None,
    run: Run | None,
    state: dict[str, Any] | None,
    failure: StepFailure | None,
) -> RunOutcome:
    """Project one run's durable rows into a ``RunOutcome``.

    ``settled`` routes through the SAME predicate as ``BatchView`` and the
    rerun gate, so a run is never settled for one reader and in flight for
    another. The returned ref is rebuilt from THIS Home's uri, exactly as
    ``_build_view`` does: an outcome must never claim a foreign home while
    carrying rows this Home returned. Outputs appear only once the run is settled AND started:
    reporting a partial fold mid-flight would hand a caller a result that
    can still change.
    """
    started = run is not None
    settled = _child_settled(submission, run) if submission is not None else (run is not None and run.status in TERMINAL_WORKFLOW_STATUSES)
    outputs = (state or {}) if (settled and started) else None
    return RunOutcome(
        run_ref=RunRef(home=home_uri, run_id=run_id),
        workflow_id=run_id,
        status=run.status if run is not None else None,
        settled=settled,
        started=started,
        outputs=outputs,
        failure=_run_failure(failure) if settled and failure is not None else None,
    )


def _run_failure(failure: StepFailure) -> RunFailure:
    """THE projection of a run's first errored step into ``RunFailure``.

    ``result()``, ``BatchOutcome`` and ``RunReadModel.failure`` all route
    through here, so one Run never reads two different failures.
    """
    return RunFailure(error=failure.error, node_name=failure.node_name, superstep=failure.superstep, public_reason=failure.public_reason)


def _build_batch_outcome(
    batch: dict[str, Any],
    child_rows: dict[str, tuple[dict[str, Any], Run | None]],
    home_uri: str,
    states: dict[str, dict[str, Any]],
    failures: dict[str, StepFailure],
) -> BatchOutcome:
    """Project every child into a ``RunOutcome``, keyed in manifest order.

    A child that never executed maps to None rather than an empty outcome:
    Hypergraph does not fabricate results for work that did not run, and
    that has to stay distinguishable from a child that ran and produced
    nothing (``outputs == {}``).
    """
    items: dict[str, RunOutcome | None] = {}
    for key in json.loads(batch["items_json"]):
        submission, run = child_rows[key]
        if run is None:
            items[key] = None
            continue
        workflow_id = submission["workflow_id"]
        items[key] = _build_run_outcome(
            home_uri,
            workflow_id,
            submission,
            run,
            states.get(workflow_id),
            failures.get(workflow_id),
        )
    return BatchOutcome(
        batch_ref=BatchRef(home=home_uri, batch_id=batch["batch_id"]),
        workflow_id=batch["workflow_id"],
        settled=all(_child_settled(submission, run) for submission, run in child_rows.values()),
        items=items,
    )


def _parked_on_human(submission: dict[str, Any] | None) -> bool:
    """True when a PAUSED runs row really means "waiting for a person".

    A run's status stays ``PAUSED`` from the moment it parks until a worker
    resumes it — including the whole interval after its answer commits,
    while it sits in claim order. Only the SUBMISSION knows the difference:
    ``paused`` is parked on a human, anything else means the answer already
    landed and the Host owns the run again. A Tier-0 run (no submission) has
    no such owner, so a paused one is parked by definition.
    """
    return submission is None or submission["state"] == SUBMISSION_STATE_PAUSED


def _pending_condition(submission: dict[str, Any], admission_full: bool) -> WaitingCondition | None:
    """Why an accepted-but-not-executing submission waits."""
    state = submission["state"]
    if state != "pending":
        return WaitingCondition.QUEUED if state == "claimed" else None
    if submission["start_at"] is not None and _parse_iso(submission["start_at"]) > datetime.now(timezone.utc):
        return WaitingCondition.SCHEDULED
    if submission["compat_state"] == "incompatible":
        return WaitingCondition.VERSION_INCOMPATIBLE
    if admission_full:
        # Due, compatible, and claimable — held back only by the active-Run
        # cap. A claimed submission is already executing and holds a slot,
        # so it stays QUEUED until its runs row appears.
        return WaitingCondition.ADMISSION_LIMITED
    return WaitingCondition.QUEUED


def _waiting_condition(submission: dict[str, Any] | None, run: Run | None, admission_full: bool) -> WaitingCondition | None:
    """THE typed waiting computation, shared by RunView and BatchItemView."""
    answered_but_unresumed = run is not None and run.status is WorkflowStatus.PAUSED and not _parked_on_human(submission)
    if run is not None and run.status is WorkflowStatus.PAUSED and not answered_but_unresumed:
        return WaitingCondition.PAUSED
    if submission is None:
        return None
    if submission["state"] == SUBMISSION_STATE_EXHAUSTED:
        return WaitingCondition.RECOVERY_EXHAUSTED
    if submission["state"] == SUBMISSION_STATE_DEAD_LETTER:
        return WaitingCondition.DEAD_LETTER
    if run is not None and not answered_but_unresumed:
        return None  # executing
    # No runs row yet, or an answered pause back in claim order: both are
    # waiting on the Host, and the submission says exactly what for.
    return _pending_condition(submission, admission_full)


def _build_view(
    home_uri: str,
    run_id: str,
    submission: dict[str, Any] | None,
    run: Run | None,
    *,
    admission_full: bool = False,
) -> RunView | None:
    """Build one RunView.

    ``admission_full`` answers "is the active-Run cap out of slots right
    now?" from the STORE — the cap and the claim count are both Home-scoped
    facts, so an operator's client process reports exactly what the worker
    holds back. It is computed once per ``get``/``list`` call so a due,
    compatible, still-pending submission reports ``ADMISSION_LIMITED``
    instead of a bare ``QUEUED``, and it is False for an uncapped Home,
    which never produces the condition at all.
    """
    if submission is None and run is None:
        return None
    waiting = _waiting_condition(submission, run, admission_full)
    definition_id = None
    if submission is not None:
        definition_name = submission["definition_name"]
        definition_id = DefinitionId(submission["definition_name"], submission["def_version"], submission["def_struct_hash"])
    elif run is not None:
        definition_name = run.graph_name or ""
        config = run.config or {}
        definition_id = DefinitionId(definition_name, config.get("deployment_version", ""), config.get("graph_struct_hash", ""))
    else:  # pragma: no cover - guarded by the None check above
        definition_name = ""
    # Lineage never merges: retry_of (repetition) and forked_from
    # (migration) are mutually exclusive at the host surface. The runs row
    # wins when present; the submission's recorded lineage is the fallback
    # (and the truth while the run has not executed yet).
    retry_of = (run.retry_of if run is not None else None) or (submission["retry_of"] if submission is not None else None)
    forked_from = None
    if retry_of is None:
        forked_from = (run.forked_from if run is not None else None) or (submission["forked_from"] if submission is not None else None)
    return RunView(
        run_ref=RunRef(home=home_uri, run_id=run_id),
        workflow_id=run_id,
        definition_name=definition_name,
        status=run.status if run is not None else None,
        waiting=waiting,
        definition_id=definition_id,
        retry_of=retry_of,
        forked_from=forked_from,
        created_at=run.created_at if run is not None else None,
        completed_at=run.completed_at if run is not None else None,
    )


@dataclass(frozen=True)
class _PlannedBatchRerun:
    """The new Batch submission a subset rerun derives from its source.

    Every field is read from the immutable source manifest (or minted for
    the new Batch), so the sync and async mirrors submit byte-identical
    work and differ only in the call they make.

    The new Batch's workflow id is deliberately NOT here: its retry ordinal
    is allocated inside the acceptance transaction (``_submit_batch``), so
    concurrent rerun callers cannot mint the same ``<source>-retry-N``.

    Attributes:
        batch_id: Freshly minted id for the new Batch.
        definition_id: The source's pinned Definition identity, verbatim.
        items: Manifest-ordered ``(item_key, inputs_json)`` pairs for the
            selected source items.
        tolerance_json: The source's pinned tolerance, verbatim (or None).
        fingerprint: Batch fingerprint of the new manifest.
        batch_retry_of: Source ``batch_id`` recorded as Batch lineage.
        child_retry_of: Item key → source child workflow id.
        builder_key: The source's constructor address, read from its
            CHILDREN because ``host_batches`` does not store one — a Batch
            pins exactly one Definition, so one address covers the whole
            manifest and every child row already carries it.
        builder_args_json: The arguments half of that address, verbatim.
    """

    batch_id: str
    definition_id: DefinitionId
    items: list[tuple[str, str]]
    tolerance_json: str | None
    admission_cost: str | None
    fingerprint: str
    batch_retry_of: str
    child_retry_of: dict[str, str]
    child_admission_costs: dict[str, int]
    builder_key: str | None
    builder_args_json: str | None


@dataclass(frozen=True)
class _RunReadSnapshot:
    """One atomic-enough joined snapshot for the UI read-model projection.

    Package-private on purpose: products should consume ``RunReadModel``, not
    rebuild status ladders from Host storage rows. The snapshot keeps the
    projection one level above this client without making it reach through
    ``client._home``.
    """

    view: RunView
    condition: str
    inputs: dict[str, Any]
    accepted_at: datetime | None
    started_at: datetime | None
    settled_at: datetime | None
    updated_at: datetime
    pause_slot: PauseSlot | None
    dead_letter_reason: str | None = None
    #: Was a person EVER asked about this Run? ``pause_slot`` answers it on
    #: the single-Run path, where the slot is loaded whether or not it is
    #: still open; a listing reads it in one bulk statement instead.
    ever_paused: bool = False
    #: The Run's frontier: its PENDING node boundaries. See ``_RowFacts``.
    pending_nodes: tuple[str, ...] = ()
    #: Its place in claim order, when it waits in the claim line.
    runs_ahead: int | None = None
    #: Why it failed, once settled — the same ``RunFailure`` ``result()`` reads.
    failure: RunFailure | None = None


@dataclass(frozen=True)
class _RowFacts:
    """What a read-model page reads in bulk beyond its joined rows.

    Keyed by workflow id and read once per page, never once per Run, so a
    listing of five hundred Runs costs the same few statements as one.

    Attributes:
        pending_nodes: Each executing Run's PENDING node boundaries — the
            nodes the runner recorded as runnable (PRD 0013) that have not
            started settling, in superstep then name order. The FRONTIER:
            siblings queued behind ``max_concurrency`` are pending too, so it
            never claims a node is executing this instant.
        runs_ahead: Each waiting Run's place in claim order — how many
            submissions the Home will claim before it. Only Runs in the claim
            line (pending, compatible, due) have one.
        failures: Each settled, started Run's first errored step, projected
            exactly as ``result()`` projects it.
    """

    pending_nodes: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    runs_ahead: Mapping[str, int] = field(default_factory=dict)
    failures: Mapping[str, RunFailure] = field(default_factory=dict)


def _executing_ids(rows: Sequence[tuple[dict[str, Any] | None, Run | None]]) -> list[str]:
    """Runs whose runs row can still move: only they have a frontier to read.

    A settled Run may keep a PENDING boundary (a sibling a failure stopped
    before it started); it will never run, so it is no frontier at all.
    """
    return [run.id for _, run in rows if run is not None and run.status not in TERMINAL_WORKFLOW_STATUSES]


def _frontier(boundaries: Sequence[NodeBoundary]) -> tuple[str, ...]:
    """The PENDING boundaries' node names, in recorded order."""
    return tuple(boundary.node_name for boundary in boundaries if boundary.state is BoundaryState.PENDING)


def _pending_submission_ids(rows: Sequence[tuple[dict[str, Any] | None, Run | None]]) -> list[str]:
    """Runs that could stand in the claim line: only a ``pending`` submission can.

    A page of settled or executing Runs names none, and skips the read.
    """
    return [submission["workflow_id"] for submission, _ in rows if submission is not None and submission["state"] == "pending"]


def _settled_started_ids(rows: Sequence[tuple[dict[str, Any] | None, Run | None]]) -> list[str]:
    """Runs that ran and can no longer change: the only ones a failure is read for.

    The same settled rule ``_build_run_outcome`` applies, so a listed row and
    ``result()`` agree on whether a Run has a failure yet.
    """
    return [
        run.id
        for submission, run in rows
        if run is not None and (_child_settled(submission, run) if submission is not None else run.status in TERMINAL_WORKFLOW_STATUSES)
    ]


def _assemble_row_facts(
    boundaries: Mapping[str, Sequence[NodeBoundary]],
    claim_places: Mapping[str, int],
    failures: Mapping[str, StepFailure],
) -> _RowFacts:
    return _RowFacts(
        pending_nodes={run_id: _frontier(found) for run_id, found in boundaries.items()},
        runs_ahead=dict(claim_places),
        failures={run_id: _run_failure(failure) for run_id, failure in failures.items()},
    )


@dataclass(frozen=True)
class _StepFact:
    """One durable ``steps`` row, addressed by the Run that owns its work.

    ``run_id`` is the run the step actually executed in — a nested graph's
    child run, or one item of a ``map`` — while ``root_run_id`` is the Host
    Run that drove it. Keeping both is what lets a caller fold per document
    (root) without losing which inner run inside the fan-out was slow.
    """

    run_id: str
    root_run_id: str
    superstep: int
    node_name: str
    node_type: str | None
    status: str
    duration_ms: float
    cached: bool
    error: str | None
    completed_at: str | None


@dataclass(frozen=True)
class _RunTimingFact:
    """One Host Run's own durable totals, plus its Batch address."""

    view: RunView
    batch_id: str | None
    item_key: str | None
    duration_ms: float | None
    node_count: int
    error_count: int


@dataclass(frozen=True)
class _TimingSnapshot:
    """Durable timing facts for ONE selection of Host Runs.

    Package-private on purpose, exactly like ``_RunReadSnapshot``: products
    should consume ``NodeTimingsReadModel``, not fold storage rows.
    """

    home: str
    definition: str | None
    runs: tuple[_RunTimingFact, ...]
    steps: tuple[_StepFact, ...]


def _validate_timing_request(definition: str | None, limit: int, descend: bool, run_ids: Sequence[str] | None) -> None:
    """Refuse a timing request the store cannot honor, before it reads."""
    if definition is not None and not isinstance(definition, str):
        raise TypeError(f"node_timings() definition must be a Definition name string or None, got {type(definition).__name__}.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"node_timings() limit must be a positive int, got {limit!r}.")
    if not isinstance(descend, bool):
        raise TypeError(f"node_timings() descend must be a bool, got {type(descend).__name__}.")
    validate_run_ids(run_ids, verb="node_timings")


def _own_runs_only(root_ids: Sequence[str]) -> dict[str, str]:
    """Each selected Run owning only itself — the walk NOT taken.

    ``_descendant_run_ids`` returns exactly this shape plus the nested runs
    beneath each root, so refusing to descend is a different owner map and
    nothing else: the same step read, the same attribution, a narrower set.
    """
    return {run_id: run_id for run_id in root_ids}


def _timing_batch_id(batch: BatchRef | str | None) -> str | None:
    if batch is None or isinstance(batch, str):
        return batch
    if isinstance(batch, BatchRef):
        return batch.batch_id
    raise TypeError(f"node_timings() batch must be a BatchRef, a batch id string, or None, got {type(batch).__name__}.")


def _timing_run_facts(home_uri: str, rows: Sequence[tuple[dict[str, Any], Run | None]], *, admission_full: bool) -> list[_RunTimingFact]:
    """Project joined submission/run rows into per-Run durable totals."""
    facts = []
    for submission, run in rows:
        view = _build_view(home_uri, submission["workflow_id"], submission, run, admission_full=admission_full)
        if view is None:  # pragma: no cover - a submission always builds a view
            continue
        facts.append(
            _RunTimingFact(
                view=view,
                batch_id=submission["batch_id"],
                item_key=submission["item_key"],
                duration_ms=run.duration_ms if run is not None else None,
                node_count=run.node_count if run is not None else 0,
                error_count=run.error_count if run is not None else 0,
            )
        )
    return facts


def _step_facts(rows: Sequence[tuple[Any, ...]], owners: dict[str, str]) -> list[_StepFact]:
    """Shape raw step rows, attributing each to the Host Run that drove it."""
    facts = []
    for run_id, superstep, node_name, node_type, status, duration_ms, cached, error, completed_at in rows:
        facts.append(
            _StepFact(
                run_id=str(run_id),
                root_run_id=owners.get(str(run_id), str(run_id)),
                superstep=int(superstep),
                node_name=str(node_name),
                node_type=None if node_type is None else str(node_type),
                status=str(status),
                duration_ms=float(duration_ms),
                cached=bool(cached),
                error=None if error is None else str(error),
                completed_at=None if completed_at is None else str(completed_at),
            )
        )
    return facts


def _valid_item_keys(manifest: dict[str, Any], limit: int = 20) -> str:
    """Render the source manifest's keys as an error's valid-options list."""
    keys = sorted(manifest)
    if len(keys) <= limit:
        return repr(keys)
    return f"{keys[:limit]!r} … (+{len(keys) - limit} more, {len(keys)} total)"


def _did_you_mean(key: str, manifest: dict[str, Any]) -> str:
    """A ``Did you mean 'X'?`` clause for a misspelled item key, or ''."""
    matches = get_close_matches(key, list(manifest), n=1, cutoff=0.6)
    return f"Did you mean {matches[0]!r}? " if matches else ""


def _plan_batch_rerun(
    batch: dict[str, Any],
    child_rows: dict[str, tuple[dict[str, Any], Run | None]],
    item_keys: Sequence[str] | None,
) -> _PlannedBatchRerun:
    """Validate a subset rerun and derive the new Batch submission.

    Everything is read from the immutable SOURCE manifest — Definition
    identity, per-item inputs, pinned tolerance — so a rerun repeats and
    never redefines. ``item_keys=None`` selects the whole manifest.

    Args:
        batch: The source manifest row.
        child_rows: Source children joined with their runs rows, keyed by
            item key.
        item_keys: Source item keys to repeat, or None for the whole
            manifest.

    Returns:
        The planned submission, ready to hand to ``_submit_batch``.

    Raises:
        TypeError: If ``item_keys`` is not a sequence of strings.
        ValueError: If ``item_keys`` is empty, holds a non-string or empty
            key, or names the same key twice.
        RerunError: If ``item_keys`` names keys outside the source manifest,
            or any selected child is still in flight.
    """
    manifest = json.loads(batch["items_json"])
    if item_keys is None:
        selected = list(manifest)
    else:
        if isinstance(item_keys, str) or not isinstance(item_keys, Sequence):
            raise TypeError(
                f"rerun() item_keys must be a sequence of item key strings, got {type(item_keys).__name__}.\n\n"
                f"Valid item keys: {_valid_item_keys(manifest)}\n\n"
                "How to fix: pass a list of source manifest keys (item_keys=['a', 'b']), "
                "or omit item_keys to repeat the whole manifest."
            )
        seen: set[str] = set()
        for key in item_keys:
            if not isinstance(key, str) or not key:
                raise ValueError(
                    f"rerun() item keys must be non-empty strings, got {key!r}.\n\n"
                    f"Valid item keys: {_valid_item_keys(manifest)}\n\n"
                    "How to fix: name source manifest keys as non-empty strings."
                )
            if key in seen:
                raise ValueError(
                    f"rerun() duplicate item key {key!r}; name every source item at most once.\n\n"
                    "How to fix: drop the repeated key — a rerun mints exactly one new child per selected source item."
                )
            seen.add(key)
        if not seen:
            raise ValueError(
                "rerun() item_keys must name at least one source item; an empty rerun is not a rerun.\n\n"
                f"Valid item keys: {_valid_item_keys(manifest)}\n\n"
                "How to fix: name the source item keys to repeat, or omit item_keys to repeat the whole manifest."
            )
        unknown = [key for key in item_keys if key not in manifest]
        if unknown:
            raise RerunError(
                batch["workflow_id"],
                f"Cannot rerun items {unknown!r} of Batch {batch['workflow_id']!r}: they are not in the source manifest.\n\n"
                f"Valid item keys: {_valid_item_keys(manifest)}\n\n"
                f"How to fix: {_did_you_mean(unknown[0], manifest)}name only keys from the source manifest. "
                "Subset rerun repeats source items only; a different manifest is a new submit_batch().",
            )
        # Manifest order, never caller order: item order is manifest truth.
        selected = [key for key in manifest if key in seen]
    unsettled = [key for key in selected if not _child_settled(*child_rows[key])]
    if unsettled:
        raise RerunError(
            batch["workflow_id"],
            f"Cannot rerun items {unsettled!r} of Batch {batch['workflow_id']!r}: those children are still in flight.\n\n"
            "How to fix: wait for them to settle (watch the Batch, or poll client.get(batch_ref).settled) "
            "and rerun then, or name only settled item keys. Rerun repeats settled work so one logical item "
            "never has two live Runs.",
        )
    pairs = [(key, json.dumps(manifest[key])) for key in selected]
    tolerance = BatchTolerance.from_dict(json.loads(batch["tolerance_json"])) if batch["tolerance_json"] is not None else None
    definition_id = DefinitionId(batch["definition_name"], batch["def_version"], batch["def_struct_hash"])
    return _PlannedBatchRerun(
        batch_id=f"b-{uuid.uuid4().hex[:12]}",
        definition_id=definition_id,
        items=pairs,
        tolerance_json=batch["tolerance_json"],
        fingerprint=batch_fingerprint(
            definition_id,
            {key: json.loads(value) for key, value in pairs},
            tolerance,
            None,
            batch["admission_cost"],
        ),
        admission_cost=batch["admission_cost"],
        batch_retry_of=batch["batch_id"],
        # Each new child records retry_of against its SOURCE child's
        # workflow id — lineage names the run it repeats, not the item key.
        child_retry_of={key: str(child_rows[key][0]["workflow_id"]) for key in selected},
        child_admission_costs={key: int(child_rows[key][0]["admission_cost"]) for key in selected},
        # One Batch pins one Definition, so submit_batch wrote ONE address
        # onto every child: any selected child is authoritative, and
        # `selected` is non-empty by the time this runs.
        builder_key=child_rows[selected[0]][0]["builder_key"],
        builder_args_json=child_rows[selected[0]][0]["builder_args_json"],
    )


def _validate_fresh(fresh: bool) -> None:
    """A repeat either does the work again or it does not — nothing else."""
    if not isinstance(fresh, bool):
        raise TypeError(
            f"rerun() fresh must be a bool, got {type(fresh).__name__}.\n\n"
            "How to fix: pass fresh=True to re-execute the work under retry lineage, "
            "or leave it out to reuse the source's completed steps."
        )


def _reject_run_item_keys(item_keys: Sequence[str] | None) -> None:
    if item_keys is not None:
        raise TypeError(
            "rerun() item_keys is only valid for a BatchRef; a Run has no items.\n\n"
            "How to fix: pass the BatchRef to repeat named Batch items, or drop item_keys to repeat this Run."
        )


def _validate_query(query: RunQuery) -> RunQuery:
    if not isinstance(query, RunQuery):
        raise TypeError(f"list() expects a RunQuery, got {type(query).__name__}.")
    if isinstance(query.limit, bool) or not isinstance(query.limit, int) or query.limit < 1:
        raise ValueError(f"RunQuery.limit must be a positive int, got {query.limit!r}.")
    if query.batch is not None and not isinstance(query.batch, (str, BatchRef)):
        raise TypeError(f"RunQuery.batch must be a BatchRef, a batch id string, or None, got {type(query.batch).__name__}.")
    if query.key is not None and not isinstance(query.key, str):
        raise TypeError(f"RunQuery.key must be an exclusive_key string or None, got {type(query.key).__name__}.")
    if query.key is not None and not query.key.strip():
        raise ValueError("RunQuery.key must be a non-empty exclusive_key string; omit it to list every run.")
    if query.repeated is not None and not isinstance(query.repeated, bool):
        raise TypeError(
            f"RunQuery.repeated must be a bool or None, got {type(query.repeated).__name__}.\n\n"
            "How to fix: pass repeated=False for only the newest repeat of each Run, "
            "repeated=True for only the Runs a rerun replaced, or leave it out for every Run."
        )
    return query


def _query_batch_id(query: RunQuery) -> str | None:
    if query.batch is None:
        return None
    return query.batch.batch_id if isinstance(query.batch, BatchRef) else query.batch


def _row_run_id(submission: dict[str, Any] | None, run: Run | None) -> str:
    """The workflow id of one joined row: its submission's, else its bare runs row's."""
    return submission["workflow_id"] if submission is not None else run.id  # type: ignore[union-attr]


def _filter_list_rows(
    home_uri: str,
    rows: list[tuple[dict[str, Any] | None, Run | None]],
    query: RunQuery,
    *,
    admission_full: bool = False,
    repeated_ids: set[str] | None = None,
) -> list[RunView]:
    """Build views for joined rows and apply the RunQuery filters, newest first.

    ``repeated_ids`` is the store's answer for rows it narrowed; without it ``rows`` are the whole Home.
    """
    cutoff = datetime.now(timezone.utc) - query.older_than if query.older_than is not None else None
    batch_id = _query_batch_id(query)
    views = [_build_view(home_uri, _row_run_id(submission, run), submission, run, admission_full=admission_full) for submission, run in rows]
    # Which Runs a rerun repeated, read off EVERY view before any filter
    # drops the rerun that names them.
    if repeated_ids is None:
        repeated_ids = {view.retry_of for view in views if view is not None and view.retry_of is not None}
    matched: list[tuple[datetime, RunView]] = []
    for (submission, run), view in zip(rows, views, strict=True):
        if view is None:  # pragma: no cover - rows always carry one side
            continue
        if query.repeated is not None and (view.workflow_id in repeated_ids) is not query.repeated:
            continue
        if query.definition is not None and view.definition_name != query.definition:
            continue
        if query.status is not None and view.status is not query.status:
            continue
        if query.waiting is not None and view.waiting is not query.waiting:
            continue
        if batch_id is not None and (submission is None or submission["batch_id"] != batch_id):
            continue
        created_at = run.created_at if run is not None else _parse_iso(submission["created_at"])  # type: ignore[index]
        if cutoff is not None and created_at > cutoff:
            continue
        matched.append((created_at, view))
    matched.sort(key=lambda pair: (pair[0], pair[1].workflow_id), reverse=True)
    return [view for _, view in matched[: query.limit]]


def _validate_batch_listing(definition: str | None, limit: int) -> None:
    """Refuse a listing request the store cannot honor, before it reads."""
    if definition is not None and not isinstance(definition, str):
        raise TypeError(f"list_batches() definition must be a Definition name string or None, got {type(definition).__name__}.")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"list_batches() limit must be a positive int, got {limit!r}.")


def _batch_listing(
    home_uri: str,
    batches: Sequence[dict[str, Any]],
    children: dict[str, dict[str, tuple[dict[str, Any], Run | None]]],
    tripped: frozenset[str],
    *,
    admission_full: bool,
) -> list[tuple[BatchView, datetime]]:
    """Project manifest rows plus their joined children into listed views."""
    return [
        (
            _build_batch_view(
                home_uri,
                batch,
                children.get(str(batch["batch_id"]), {}),
                str(batch["batch_id"]) in tripped,
                admission_full=admission_full,
            ),
            _parse_iso(str(batch["created_at"])),
        )
        for batch in batches
    ]


def _make_read_snapshot(
    view: RunView,
    submission: dict[str, Any] | None,
    run: Run | None,
    inputs: dict[str, Any],
    latest_update: str | None,
    pause_slot: PauseSlot | None,
    dead_letter_reason: str | None = None,
    ever_paused: bool | None = None,
    facts: _RowFacts | None = None,
) -> _RunReadSnapshot:
    """Shape joined storage facts without deriving a UI status word."""
    facts = _RowFacts() if facts is None else facts
    accepted_at = _parse_iso(submission["created_at"]) if submission is not None else None
    started_at = view.created_at  # The Run ledger's own timestamps, as the view already reports them.
    settled_at = view.completed_at
    if settled_at is None and submission is not None and submission["finished_at"] is not None:
        settled_at = _parse_iso(submission["finished_at"])
    timestamps = [value for value in (accepted_at, started_at, settled_at) if value is not None]
    if submission is not None and submission["claimed_at"] is not None:
        timestamps.append(_parse_iso(submission["claimed_at"]))
    if latest_update is not None:
        timestamps.append(_parse_iso(latest_update))
    if pause_slot is not None:
        timestamps.append(pause_slot.created_at)
        if pause_slot.settled_at is not None:
            timestamps.append(pause_slot.settled_at)
    if not timestamps:  # A known Run always has a submission or runs-row timestamp.
        raise RuntimeError(f"Run {view.workflow_id!r} has no durable timestamp.")
    return _RunReadSnapshot(
        view=view,
        condition=_read_model_condition(view, submission, run),
        inputs=dict(inputs),
        accepted_at=accepted_at,
        started_at=started_at,
        settled_at=settled_at,
        updated_at=max(timestamps),
        pause_slot=pause_slot,
        dead_letter_reason=dead_letter_reason,
        # A loaded slot proves it by itself; a listing, which does not load
        # slots, passes what its one bulk pause read found.
        ever_paused=(pause_slot is not None) if ever_paused is None else ever_paused,
        pending_nodes=facts.pending_nodes.get(view.workflow_id, ()),
        runs_ahead=facts.runs_ahead.get(view.workflow_id),
        failure=facts.failures.get(view.workflow_id),
    )


def _read_model_condition(view: RunView, submission: dict[str, Any] | None, run: Run | None) -> str:
    """Adapt a Run to THE existing Batch-item condition priority."""
    outcome = run.status.value if run is not None and run.status in TERMINAL_WORKFLOW_STATUSES else None
    if submission is not None and submission["state"] == SUBMISSION_STATE_FINISHED and run is not None and outcome is None:
        outcome = BATCH_OUTCOME_ABANDONED
    item = BatchItemView(
        item_key="",
        run_ref=view.run_ref,
        workflow_id=view.workflow_id,
        status=view.status,
        waiting=view.waiting,
        outcome=outcome,
        started=run is not None,
    )
    return item_condition(item).removeprefix("waiting: ")


def _reconcile_pause_view(view: RunView, slot: PauseSlot | None) -> RunView:
    """Let the newer pause occurrence prevent a stale parked projection.

    Submission/run rows and the slot are read separately so another process
    may settle the answer between those reads. A settled or absent slot can
    never support ``waiting=PAUSED``; the run is back in Host claim order.
    This one-way reconciliation guarantees a UI never renders a paused badge
    without the open question needed to act on it.
    """
    if view.waiting is WaitingCondition.PAUSED and (slot is None or not slot.is_open):
        return replace(view, waiting=WaitingCondition.QUEUED)
    return view


class RunHomeClient:
    """Inspect existing runs in a Run Home — no graph code required.

    Construct directly from a ``RunHome``::

        client = RunHomeClient(RunHome.open("file:./runs.db"))

    ``rerun`` repeats a settled run — or one the Host parked, whether by
    the recovery brake or as a dead letter — under a new
    workflow id with retry lineage, or mints a new immutable Batch from
    named source item keys; ``stop`` records a durable stop command;
    ``list`` filters joined run views through a typed ``RunQuery``;
    ``answer`` settles one observed durable pause occurrence.
    """

    def __init__(self, home: RunHome, *, _bus: _PreviewBus | None = None) -> None:
        from hypergraph.host.home import RunHome as _RunHome

        if not isinstance(home, _RunHome):
            raise TypeError(f"RunHomeClient expects a RunHome, got {type(home).__name__}. Open one with RunHome.open(uri).")
        self._home = home
        # An explicit bus wins; otherwise pick up the bus serve() registered
        # for this Home URI when a worker lives in the same process.
        self._bus = _bus if _bus is not None else _bus_for(home.uri)

    @property
    def home_uri(self) -> str:
        """The Run Home this client reads — the string in every ref.

        The same value this client stamps into the ``RunRef.home`` and
        ``BatchRef.home`` of every view it builds, so an application holding
        only a durably stored run or batch id can rebuild the ref to read
        against::

            ref = BatchRef(home=client.home_uri, batch_id=stored_batch_id)
        """
        return self._home.uri

    async def get(self, ref: RunRef | BatchRef) -> RunView | BatchView | None:
        """Return persisted facts for ``ref``, or None if unknown.

        Accepts a ``RunRef`` (→ ``RunView``) or a ``BatchRef`` (→
        ``BatchView`` with keyed counts, outcomes, and unstarted items).
        """
        if isinstance(ref, BatchRef):
            batch = await self._home._get_batch(ref.batch_id)
            if batch is None:
                return None
            child_rows = await self._home._batch_child_rows(ref.batch_id)
            return _build_batch_view(
                self._home.uri,
                batch,
                child_rows,
                await self._home._batch_tripped(ref.batch_id),
                admission_full=await self._home._admission_is_full(),
            )
        if not isinstance(ref, RunRef):
            raise TypeError(f"get() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        submission = await self._home._get_submission(ref.run_id)
        run = await self._home.get_run_async(ref.run_id)
        return _build_view(self._home.uri, ref.run_id, submission, run, admission_full=await self._home._admission_is_full())

    def get_sync(self, ref: RunRef | BatchRef) -> RunView | BatchView | None:
        """Sync mirror of ``get``."""
        if isinstance(ref, BatchRef):
            batch = self._home._get_batch_sync(ref.batch_id)
            if batch is None:
                return None
            child_rows = self._home._batch_child_rows_sync(ref.batch_id)
            return _build_batch_view(
                self._home.uri,
                batch,
                child_rows,
                self._home._batch_tripped_sync(ref.batch_id),
                admission_full=self._home._admission_is_full_sync(),
            )
        if not isinstance(ref, RunRef):
            raise TypeError(f"get() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        submission = self._home._get_submission_sync(ref.run_id)
        run = self._home.get_run(ref.run_id)
        return _build_view(self._home.uri, ref.run_id, submission, run, admission_full=self._home._admission_is_full_sync())

    async def inputs(self, ref: RunRef) -> dict[str, Any]:
        """Return the pinned graph-boundary inputs the run started from.

        Returns an empty dict for an unknown run or legacy rows that predate
        durable run inputs, matching the Run Home's persistence contract.
        """
        if not isinstance(ref, RunRef):
            raise TypeError(f"inputs() expects a RunRef, got {type(ref).__name__}.")
        return await self._home.get_run_inputs(ref.run_id)

    def inputs_sync(self, ref: RunRef) -> dict[str, Any]:
        """Sync mirror of ``inputs``."""
        if not isinstance(ref, RunRef):
            raise TypeError(f"inputs() expects a RunRef, got {type(ref).__name__}.")
        return self._home.get_run_inputs_sync(ref.run_id)

    async def result(self, ref: RunRef | BatchRef) -> RunOutcome | BatchOutcome | None:
        """Return what ``ref`` durably produced, or None if unknown.

        Accepts a ``RunRef`` (→ ``RunOutcome``) or a ``BatchRef`` (→
        ``BatchOutcome`` keyed by logical item key, in manifest order).

        The host worker keeps no ``RunResult``, so outputs are reconstructed
        from the checkpointer rows that already back resume — the run's steps
        folded in execution order. No graph code is loaded, and no second
        store exists. See :class:`~hypergraph.host.views.RunOutcome` for the
        four states a caller must distinguish (unknown, unsettled,
        stopped-before-start, ran-and-produced-nothing) and for the two
        caveats on ``outputs``: they are folded step outputs rather than the
        graph's declared outputs, and their JSON-safety comes from the Home's
        default ``JsonSerializer``.

        Failure evidence is the privacy-safe projection the step persisted,
        never raw exception text — the real message and traceback go to the
        OpenTelemetry export instead.

        A Batch reads in a bounded number of statements regardless of child
        count, so 100+ children stay a handful of queries.
        """
        if isinstance(ref, BatchRef):
            batch = await self._home._get_batch(ref.batch_id)
            if batch is None:
                return None
            child_rows = await self._home._batch_child_rows(ref.batch_id)
            started = _started_child_ids(child_rows)
            batch_result = _build_batch_outcome(
                batch,
                child_rows,
                self._home.uri,
                await self._home.get_states(started),
                await self._home.get_step_failures(started),
            )
            items = {
                key: cast(RunOutcome, await self.result(item.run_ref)) if item is not None and item.outputs == {} else item
                for key, item in batch_result.items.items()
            }
            return replace(batch_result, items=items)
        if not isinstance(ref, RunRef):
            raise TypeError(f"result() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        submission = await self._home._get_submission(ref.run_id)
        run = await self._home.get_run_async(ref.run_id)
        if submission is None and run is None:
            return None
        run_ids = [ref.run_id] if run is not None else []
        run_result = _build_run_outcome(
            self._home.uri,
            ref.run_id,
            submission,
            run,
            (await self._home.get_states(run_ids)).get(ref.run_id),
            (await self._home.get_step_failures(run_ids)).get(ref.run_id),
        )
        if not run_result.settled or run_result.outputs != {}:
            return run_result

        seen = {ref.run_id}
        current_submission, current_run = submission, run
        for _ in range(_RETRY_LINEAGE_LIMIT):
            source_id = (current_run.retry_of if current_run is not None else None) or (
                current_submission["retry_of"] if current_submission is not None else None
            )
            if not source_id or source_id in seen:
                return run_result
            seen.add(source_id)
            current_submission = await self._home._get_submission(source_id)
            current_run = await self._home.get_run_async(source_id)
            if current_submission is None and current_run is None:
                return run_result
            source_ids = [source_id] if current_run is not None else []
            source = _build_run_outcome(
                self._home.uri,
                source_id,
                current_submission,
                current_run,
                (await self._home.get_states(source_ids)).get(source_id),
                (await self._home.get_step_failures(source_ids)).get(source_id),
            )
            if source.outputs:
                return replace(run_result, outputs=source.outputs)
        return run_result

    def result_sync(self, ref: RunRef | BatchRef) -> RunOutcome | BatchOutcome | None:
        """Sync mirror of ``result``."""
        if isinstance(ref, BatchRef):
            batch = self._home._get_batch_sync(ref.batch_id)
            if batch is None:
                return None
            child_rows = self._home._batch_child_rows_sync(ref.batch_id)
            started = _started_child_ids(child_rows)
            batch_result = _build_batch_outcome(
                batch,
                child_rows,
                self._home.uri,
                self._home.get_states_sync(started),
                self._home.get_step_failures_sync(started),
            )
            items = {
                key: cast(RunOutcome, self.result_sync(item.run_ref)) if item is not None and item.outputs == {} else item
                for key, item in batch_result.items.items()
            }
            return replace(batch_result, items=items)
        if not isinstance(ref, RunRef):
            raise TypeError(f"result() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        submission = self._home._get_submission_sync(ref.run_id)
        run = self._home.get_run(ref.run_id)
        if submission is None and run is None:
            return None
        run_ids = [ref.run_id] if run is not None else []
        run_result = _build_run_outcome(
            self._home.uri,
            ref.run_id,
            submission,
            run,
            self._home.get_states_sync(run_ids).get(ref.run_id),
            self._home.get_step_failures_sync(run_ids).get(ref.run_id),
        )
        if not run_result.settled or run_result.outputs != {}:
            return run_result

        seen = {ref.run_id}
        current_submission, current_run = submission, run
        for _ in range(_RETRY_LINEAGE_LIMIT):
            source_id = (current_run.retry_of if current_run is not None else None) or (
                current_submission["retry_of"] if current_submission is not None else None
            )
            if not source_id or source_id in seen:
                return run_result
            seen.add(source_id)
            current_submission = self._home._get_submission_sync(source_id)
            current_run = self._home.get_run(source_id)
            if current_submission is None and current_run is None:
                return run_result
            source_ids = [source_id] if current_run is not None else []
            source = _build_run_outcome(
                self._home.uri,
                source_id,
                current_submission,
                current_run,
                self._home.get_states_sync(source_ids).get(source_id),
                self._home.get_step_failures_sync(source_ids).get(source_id),
            )
            if source.outputs:
                return replace(run_result, outputs=source.outputs)
        return run_result

    async def stop(self, ref: RunRef | BatchRef, *, info: Any = None, source_ref: str | None = None) -> CommandReceipt | BatchCommandReceipt:
        """Record a durable stop command for ``ref``.

        The command facts commit before this returns — the stop survives
        process loss. For a ``RunRef`` the command row and its durable
        ``command`` update commit in one transaction; the worker applies it
        on its next scan: an executing run receives
        ``runner.stop(workflow_id, info=info)``; a run that never started
        is finished without executing (no runs row is invented); a run
        that already completed is unaffected. For a ``BatchRef`` ONE
        transaction appends the durable ``stopped`` batch update and writes
        a stop command for every unsettled child: pending children finish
        without ever executing (they become explicit unstarted items) and
        executing children settle cooperatively.

        Returns a receipt with ``duplicate=True`` when the stop was already
        recorded — the first stop's ``info`` wins. ``source_ref`` is an
        opaque caller provenance marker (ADR 0005 A11) stored on the
        command row; it is never authentication and never affects dedup.

        Raises ``AlreadyTerminalError`` when the run (or every Batch child)
        is already settled at write time and ``HostError`` when the ref is
        unknown to this Run Home.
        """
        if isinstance(ref, BatchRef):
            created = await self._home._write_batch_stop(ref.batch_id, info, source_ref)
            return BatchCommandReceipt(batch_ref=ref, duplicate=not created)
        if not isinstance(ref, RunRef):
            raise TypeError(f"stop() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        created = await self._home._write_stop_command(ref.run_id, info, source_ref)
        return CommandReceipt(run_ref=ref, duplicate=not created)

    def stop_sync(self, ref: RunRef | BatchRef, *, info: Any = None, source_ref: str | None = None) -> CommandReceipt | BatchCommandReceipt:
        """Sync mirror of ``stop``."""
        if isinstance(ref, BatchRef):
            created = self._home._write_batch_stop_sync(ref.batch_id, info, source_ref)
            return BatchCommandReceipt(batch_ref=ref, duplicate=not created)
        if not isinstance(ref, RunRef):
            raise TypeError(f"stop() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        created = self._home._write_stop_command_sync(ref.run_id, info, source_ref)
        return CommandReceipt(run_ref=ref, duplicate=not created)

    async def answer(self, ref: RunRef, *, pause_id: str | None = None, value: Any) -> PauseSlot:
        """Settle the pause occurrence ``pause_id`` with one typed ``value``.

        Unlike ``stop`` — a durable command a worker applies later — an
        answer is applied here: the schema check, the compare-and-set on the
        occurrence, the resume-input write, and the durable ``answer`` fact
        commit in one transaction. So this returns the settled
        :class:`~hypergraph.checkpointers.types.PauseSlot` (durable truth)
        rather than a receipt for work still to come.

        Read the occurrence first — ``(await client.get_run_slot(ref))`` or
        ``run.pause_slot`` — and pass its ``pause_id``: every answer names the
        occurrence it observed, so a stale answer can never settle a later
        pause.

        Raises:
            AnswerRejectedError: no ``pause_id``, an unknown one, a run that
                is not paused, or a value failing the slot's
                ``answer_schema``. Nothing is written and the occurrence
                stays open, so a corrected value can answer it.
            PauseAlreadySettledError: this occurrence was already answered;
                the first caller's value wins.
            StalePauseError: a later pause occurrence is current.
        """
        if not isinstance(ref, RunRef):
            raise TypeError(f"answer() expects a RunRef, got {type(ref).__name__}. A Batch answers through its child runs.")
        return await self._home.settle_pause(ref.run_id, pause_id=pause_id, value=value)

    def answer_sync(self, ref: RunRef, *, pause_id: str | None = None, value: Any) -> PauseSlot:
        """Sync mirror of ``answer``."""
        if not isinstance(ref, RunRef):
            raise TypeError(f"answer() expects a RunRef, got {type(ref).__name__}. A Batch answers through its child runs.")
        return self._home.settle_pause_sync(ref.run_id, pause_id=pause_id, value=value)

    async def schedule_answer(
        self,
        ref: RunRef,
        *,
        pause_id: str | None = None,
        value: Any,
        due_at: datetime | str,
        source_ref: str | None = None,
    ) -> CommandReceipt:
        """Arm ONE typed answer to apply when store time reaches ``due_at``.

        This is the durable form of "if nobody answers by Friday, treat it as
        declined" (ADR 0008). It is a pause-scoped command, not a scheduler:
        there is no recurrence, no cron expression, no caller-chosen verb,
        and no non-interrupting reminder — those stay product concerns.

        The scheduled answer is admitted through the SAME refusal cascade
        ``answer`` uses, so an unarmable timer is refused now rather than
        discovered dead later, and it is applied through the same
        compare-and-set, so a human answer and a timer racing the same
        occurrence resolve by commit order:

        ```python
        slot = await client.get_run_slot(ref)
        await client.schedule_answer(
            ref,
            pause_id=slot.pause_id,
            value=False,                       # checked against slot.answer_schema now
            due_at=datetime.now(timezone.utc) + timedelta(hours=72),
            source_ref="review-console:req-91",
        )
        ```

        A human answer voids the timer: once the occurrence is settled — or
        replaced by a later pause in a loop — the scheduled answer can never
        apply. It is not deleted; when it comes due it is refused and the
        command row records the refusal, so the audit trail keeps the timer,
        its due time, its value, and its ``source_ref``.

        Args:
            ref: The paused run's inert address.
            pause_id: The occurrence this answer is armed against, read from
                ``client.get_run_slot(ref)``. Omitting it is an
                ``AnswerRejectedError`` — a timer that does not name its
                occurrence could settle a later pause.
            value: One typed value, validated against the slot's
                ``answer_schema`` before anything is written.
            due_at: When the answer becomes applicable (datetime or ISO
                string, naive read as UTC). Required — an answer with no due
                time is ``client.answer``.
            source_ref: Opaque caller provenance recorded on the command row
                for audit. Never authentication, and never part of dedup.

        Returns:
            ``CommandReceipt`` with ``verb="schedule_answer"`` and
            ``duplicate=True`` when this occurrence already had an unapplied
            scheduled answer — one timer per pause, the first one wins.

        Raises:
            AnswerRejectedError: no ``pause_id``, an unknown one, a run with
                no durable pause, a run that is not paused, or a value
                failing the slot's ``answer_schema``. Nothing is written.
            PauseAlreadySettledError: this occurrence is already answered.
            StalePauseError: a later pause occurrence is current.
        """
        if not isinstance(ref, RunRef):
            raise TypeError(f"schedule_answer() expects a RunRef, got {type(ref).__name__}. A Batch answers through its child runs.")
        created = await self._home._write_scheduled_answer(
            ref.run_id,
            pause_id=pause_id,
            value=value,
            due_at=due_at,
            source_ref=source_ref,
        )
        return CommandReceipt(run_ref=ref, verb="schedule_answer", duplicate=not created)

    def schedule_answer_sync(
        self,
        ref: RunRef,
        *,
        pause_id: str | None = None,
        value: Any,
        due_at: datetime | str,
        source_ref: str | None = None,
    ) -> CommandReceipt:
        """Sync mirror of ``schedule_answer``."""
        if not isinstance(ref, RunRef):
            raise TypeError(f"schedule_answer() expects a RunRef, got {type(ref).__name__}. A Batch answers through its child runs.")
        created = self._home._write_scheduled_answer_sync(
            ref.run_id,
            pause_id=pause_id,
            value=value,
            due_at=due_at,
            source_ref=source_ref,
        )
        return CommandReceipt(run_ref=ref, verb="schedule_answer", duplicate=not created)

    async def get_run_slot(self, ref: RunRef) -> PauseSlot | None:
        """The run's current durable pause occurrence, or None.

        ``settled_at`` says whether it was answered; the run's status says
        whether it is still waiting.
        """
        if not isinstance(ref, RunRef):
            raise TypeError(f"get_run_slot() expects a RunRef, got {type(ref).__name__}.")
        return await self._home.get_pause_slot(ref.run_id)

    def get_run_slot_sync(self, ref: RunRef) -> PauseSlot | None:
        """Sync mirror of ``get_run_slot``."""
        if not isinstance(ref, RunRef):
            raise TypeError(f"get_run_slot() expects a RunRef, got {type(ref).__name__}.")
        return self._home.get_pause_slot_sync(ref.run_id)

    async def list(self, query: RunQuery) -> list[RunView]:
        """List runs matching ``query``, newest first.

        Joins submissions with their runs rows and includes bare Tier-0
        runs (a runs row with no submission). Every filter is the same
        typed vocabulary views report: ``status`` matches the runs row
        (runs without one never match), ``waiting`` is computed exactly
        like ``RunView.waiting``, ``older_than`` compares the row's
        creation time, and ``limit`` caps the result after newest-first
        ordering.

        ``key`` and ``run_ids`` are the filters the store answers: they
        narrow the read in SQL instead of reading every row and discarding
        most of them. ``key`` also drops bare Tier-0 runs, which hold no key,
        so ``RunQuery(key=...)`` is how a submitter finds the live holder of
        a subject. ``run_ids`` lists the named Runs, bare and nested ones
        included, still capped by ``limit``.
        """
        _, views = await self._matching_rows(query)
        return views

    def list_sync(self, query: RunQuery) -> builtins.list[RunView]:
        """Sync mirror of ``list``."""
        _, views = self._matching_rows_sync(query)
        return views

    async def _matching_rows(self, query: RunQuery) -> tuple[builtins.list[tuple[dict[str, Any] | None, Run | None]], builtins.list[RunView]]:
        """The joined rows the store selected for ``query``, and the views that match it.

        Repeats are read first: a rerun accepted in between then adds a row and never hides its source.
        """
        _validate_query(query)
        if query.run_ids is not None and not query.run_ids:
            return [], []
        repeated_ids = None
        if query.repeated is not None and (query.key is not None or query.run_ids is not None):
            repeated_ids = await self._home._repeated_run_ids(exclusive_key=query.key, run_ids=query.run_ids)
        rows = await self._home._list_run_rows(exclusive_key=query.key, run_ids=query.run_ids)
        admission_full = await self._home._admission_is_full()
        return rows, _filter_list_rows(self._home.uri, rows, query, admission_full=admission_full, repeated_ids=repeated_ids)

    def _matching_rows_sync(self, query: RunQuery) -> tuple[builtins.list[tuple[dict[str, Any] | None, Run | None]], builtins.list[RunView]]:
        """Sync mirror of ``_matching_rows``."""
        _validate_query(query)
        if query.run_ids is not None and not query.run_ids:
            return [], []
        repeated_ids = None
        if query.repeated is not None and (query.key is not None or query.run_ids is not None):
            repeated_ids = self._home._repeated_run_ids_sync(exclusive_key=query.key, run_ids=query.run_ids)
        rows = self._home._list_run_rows_sync(exclusive_key=query.key, run_ids=query.run_ids)
        admission_full = self._home._admission_is_full_sync()
        return rows, _filter_list_rows(self._home.uri, rows, query, admission_full=admission_full, repeated_ids=repeated_ids)

    async def _list_batch_views(self, definition: str | None, limit: int) -> builtins.list[tuple[BatchView, datetime]]:
        """Recent Batch views with their acceptance time, newest first.

        Every view is built by ``_build_batch_view`` — THE bucket ladder —
        so a listed census can never disagree with ``get(batch_ref)``. The
        whole page costs a bounded number of statements: one manifest read,
        one joined-children read per id chunk, one trip read, one admission
        probe.
        """
        _validate_batch_listing(definition, limit)
        batches = await self._home._list_batch_rows(definition=definition, limit=limit)
        if not batches:
            return []
        batch_ids = [str(batch["batch_id"]) for batch in batches]
        children = await self._home._batch_children(batch_ids)
        tripped = await self._home._tripped_batch_ids_scan(batch_ids)
        admission_full = await self._home._admission_is_full()
        return _batch_listing(self._home.uri, batches, children, tripped, admission_full=admission_full)

    def _list_batch_views_sync(self, definition: str | None, limit: int) -> builtins.list[tuple[BatchView, datetime]]:
        """Sync mirror of ``_list_batch_views``."""
        _validate_batch_listing(definition, limit)
        batches = self._home._list_batch_rows_sync(definition=definition, limit=limit)
        if not batches:
            return []
        batch_ids = [str(batch["batch_id"]) for batch in batches]
        children = self._home._batch_children_sync(batch_ids)
        tripped = self._home._tripped_batch_ids_sync(batch_ids)
        admission_full = self._home._admission_is_full_sync()
        return _batch_listing(self._home.uri, batches, children, tripped, admission_full=admission_full)

    async def _timing_snapshot(
        self,
        definition: str | None,
        batch: BatchRef | str | None,
        limit: int,
        descend: bool,
        run_ids: Sequence[str] | None,
    ) -> _TimingSnapshot:
        """Durable timing facts for a selection of Host Runs and their descendants.

        Four statements' worth of work regardless of how wide the fan-out
        got: the Runs, the nested runs beneath them, their step rows, and
        one admission probe. ``descend=False`` drops the second of those and
        reports each selected Run's OWN steps. An EMPTY ``run_ids`` asks
        about no Run and reads nothing.
        """
        _validate_timing_request(definition, limit, descend, run_ids)
        batch_id = _timing_batch_id(batch)
        if run_ids is not None and not run_ids:
            return _TimingSnapshot(home=self._home.uri, definition=definition, runs=(), steps=())
        rows = await self._home._timing_run_rows(definition=definition, batch_id=batch_id, limit=limit, run_ids=run_ids)
        runs = _timing_run_facts(self._home.uri, rows, admission_full=await self._home._admission_is_full())
        roots = [fact.view.workflow_id for fact in runs if fact.view.status is not None]
        owners = await self._home._descendant_run_ids(roots) if descend else _own_runs_only(roots)
        steps = _step_facts(await self._home._step_timing_rows(builtins.list(owners)), owners)
        return _TimingSnapshot(home=self._home.uri, definition=definition, runs=tuple(runs), steps=tuple(steps))

    def _timing_snapshot_sync(
        self,
        definition: str | None,
        batch: BatchRef | str | None,
        limit: int,
        descend: bool,
        run_ids: Sequence[str] | None,
    ) -> _TimingSnapshot:
        """Sync mirror of ``_timing_snapshot``."""
        _validate_timing_request(definition, limit, descend, run_ids)
        batch_id = _timing_batch_id(batch)
        if run_ids is not None and not run_ids:
            return _TimingSnapshot(home=self._home.uri, definition=definition, runs=(), steps=())
        rows = self._home._timing_run_rows_sync(definition=definition, batch_id=batch_id, limit=limit, run_ids=run_ids)
        runs = _timing_run_facts(self._home.uri, rows, admission_full=self._home._admission_is_full_sync())
        roots = [fact.view.workflow_id for fact in runs if fact.view.status is not None]
        owners = self._home._descendant_run_ids_sync(roots) if descend else _own_runs_only(roots)
        steps = _step_facts(self._home._step_timing_rows_sync(builtins.list(owners)), owners)
        return _TimingSnapshot(home=self._home.uri, definition=definition, runs=tuple(runs), steps=tuple(steps))

    async def _attempt_census(self, run_ids: Sequence[str] | None, definition: str | None) -> dict[str, int]:
        """The durable attempt ledger, folded to one number per Run.

        One statement per id window, never one per Run: a retry count is a
        COLUMN on an operator's table, and a table that asked a question per
        row would cost more than the answer it renders.
        """
        validate_census_request(run_ids, definition)
        return folded_census(await self._home._attempt_census_rows(run_ids, definition))

    def _attempt_census_sync(self, run_ids: Sequence[str] | None, definition: str | None) -> dict[str, int]:
        """Sync mirror of ``_attempt_census``."""
        validate_census_request(run_ids, definition)
        return folded_census(self._home._attempt_census_rows_sync(run_ids, definition))

    async def _read_model_snapshot(self, ref: RunRef) -> _RunReadSnapshot | None:
        """Joined facts used by ``RunHomeReadModel`` for one Run."""
        if not isinstance(ref, RunRef):
            raise TypeError(f"get_run() expects a RunRef, got {type(ref).__name__}.")
        submission = await self._home._get_submission(ref.run_id)
        run = await self._home.get_run_async(ref.run_id)
        view = _build_view(
            self._home.uri,
            ref.run_id,
            submission,
            run,
            admission_full=await self._home._admission_is_full(),
        )
        if view is None:
            return None
        latest = await self._home._latest_run_update_times([view.workflow_id])
        reasons = await self._home._dead_letter_reasons(_retired_ids([view], {view.workflow_id: submission}))
        facts = await self._row_facts([(submission, run)])
        return await self._snapshot(view, submission, run, latest.get(view.workflow_id), reasons.get(view.workflow_id), facts=facts)

    def _read_model_snapshot_sync(self, ref: RunRef) -> _RunReadSnapshot | None:
        """Sync mirror of ``_read_model_snapshot``."""
        if not isinstance(ref, RunRef):
            raise TypeError(f"get_run() expects a RunRef, got {type(ref).__name__}.")
        submission = self._home._get_submission_sync(ref.run_id)
        run = self._home.get_run(ref.run_id)
        view = _build_view(
            self._home.uri,
            ref.run_id,
            submission,
            run,
            admission_full=self._home._admission_is_full_sync(),
        )
        if view is None:
            return None
        latest = self._home._latest_run_update_times_sync([view.workflow_id])
        reasons = self._home._dead_letter_reasons_sync(_retired_ids([view], {view.workflow_id: submission}))
        facts = self._row_facts_sync([(submission, run)])
        return self._snapshot_sync(view, submission, run, latest.get(view.workflow_id), reasons.get(view.workflow_id), facts=facts)

    async def _list_read_model_snapshots(self, query: RunQuery) -> builtins.list[_RunReadSnapshot]:
        """Joined facts used by ``RunHomeReadModel`` for a filtered Run list."""
        rows, views = await self._matching_rows(query)
        if not views:
            return []
        by_id: dict[str, tuple[dict[str, Any] | None, Run | None]] = {}
        for submission, run in rows:
            if submission is not None:
                by_id[submission["workflow_id"]] = (submission, run)
            elif run is not None:
                by_id[run.id] = (None, run)
        latest = await self._home._latest_run_update_times([view.workflow_id for view in views])
        reasons = await self._home._dead_letter_reasons(_retired_ids(views, {key: pair[0] for key, pair in by_id.items()}))
        # A listing does not load pause slots, so "was a person ever asked"
        # comes from one bulk statement rather than a slot read per row.
        gated = await self._home._ever_paused_ids([view.workflow_id for view in views])
        facts = await self._row_facts([by_id[view.workflow_id] for view in views])
        return [
            await self._snapshot(
                view,
                *by_id[view.workflow_id],
                latest.get(view.workflow_id),
                reasons.get(view.workflow_id),
                view.workflow_id in gated,
                facts=facts,
            )
            for view in views
        ]

    def _list_read_model_snapshots_sync(self, query: RunQuery) -> builtins.list[_RunReadSnapshot]:
        """Sync mirror of ``_list_read_model_snapshots``."""
        rows, views = self._matching_rows_sync(query)
        if not views:
            return []
        by_id: dict[str, tuple[dict[str, Any] | None, Run | None]] = {}
        for submission, run in rows:
            if submission is not None:
                by_id[submission["workflow_id"]] = (submission, run)
            elif run is not None:
                by_id[run.id] = (None, run)
        latest = self._home._latest_run_update_times_sync([view.workflow_id for view in views])
        reasons = self._home._dead_letter_reasons_sync(_retired_ids(views, {key: pair[0] for key, pair in by_id.items()}))
        gated = self._home._ever_paused_ids_sync([view.workflow_id for view in views])
        facts = self._row_facts_sync([by_id[view.workflow_id] for view in views])
        return [
            self._snapshot_sync(
                view,
                *by_id[view.workflow_id],
                latest.get(view.workflow_id),
                reasons.get(view.workflow_id),
                view.workflow_id in gated,
                facts=facts,
            )
            for view in views
        ]

    async def _row_facts(self, rows: Sequence[tuple[dict[str, Any] | None, Run | None]]) -> _RowFacts:
        """The page's bulk facts beyond its joined rows: one read per kind of fact."""
        boundaries = await self._home._node_boundaries_of(_executing_ids(rows))
        claim_places = await self._home._claim_places(_pending_submission_ids(rows))
        failures = await self._home.get_step_failures(_settled_started_ids(rows))
        return _assemble_row_facts(boundaries, claim_places, failures)

    def _row_facts_sync(self, rows: Sequence[tuple[dict[str, Any] | None, Run | None]]) -> _RowFacts:
        """Sync mirror of ``_row_facts``."""
        boundaries = self._home._node_boundaries_of_sync(_executing_ids(rows))
        claim_places = self._home._claim_places_sync(_pending_submission_ids(rows))
        failures = self._home.get_step_failures_sync(_settled_started_ids(rows))
        return _assemble_row_facts(boundaries, claim_places, failures)

    async def _snapshot(
        self,
        view: RunView,
        submission: dict[str, Any] | None,
        run: Run | None,
        latest_update: str | None,
        dead_letter_reason: str | None = None,
        ever_paused: bool | None = None,
        *,
        facts: _RowFacts | None = None,
    ) -> _RunReadSnapshot:
        inputs = json.loads(submission["inputs_json"]) if submission is not None else await self._home.get_run_inputs(view.workflow_id)
        pause_slot = run.pause_slot if run is not None else None
        if pause_slot is None and view.waiting is WaitingCondition.PAUSED:
            pause_slot = await self._home.get_pause_slot(view.workflow_id)
        view = _reconcile_pause_view(view, pause_slot)
        return _make_read_snapshot(view, submission, run, inputs, latest_update, pause_slot, dead_letter_reason, ever_paused, facts)

    def _snapshot_sync(
        self,
        view: RunView,
        submission: dict[str, Any] | None,
        run: Run | None,
        latest_update: str | None,
        dead_letter_reason: str | None = None,
        ever_paused: bool | None = None,
        *,
        facts: _RowFacts | None = None,
    ) -> _RunReadSnapshot:
        inputs = json.loads(submission["inputs_json"]) if submission is not None else self._home.get_run_inputs_sync(view.workflow_id)
        pause_slot = run.pause_slot if run is not None else None
        if pause_slot is None and view.waiting is WaitingCondition.PAUSED:
            pause_slot = self._home.get_pause_slot_sync(view.workflow_id)
        view = _reconcile_pause_view(view, pause_slot)
        return _make_read_snapshot(view, submission, run, inputs, latest_update, pause_slot, dead_letter_reason, ever_paused, facts)

    async def rerun(
        self,
        ref: RunRef | BatchRef,
        *,
        item_keys: Sequence[str] | None = None,
        source_ref: str | None = None,
        fresh: bool = False,
    ) -> SubmitReceipt | BatchSubmitReceipt:
        """Repeat settled work under a new id with retry lineage.

        For a ``RunRef`` the new submission carries the source's pinned
        Definition identity and inputs verbatim — repetition never migrates
        and never overrides inputs (A16); there is deliberately no
        ``inputs`` parameter. The new workflow id is ``<source>-retry-N``
        where N is the next ordinal among the reruns of this source ALREADY
        ACCEPTED — allocated inside the acceptance transaction, so two
        reruns requested before either executes get two ids instead of
        colliding on ``-retry-1``. That ordinal is stored on the submission
        and is the ``retry_index`` the runs row records, so the id and the
        lineage agree whatever order the reruns execute in. The worker
        executes the submission with ``retry_from=<source>``: the new runs
        row records ``retry_of`` and that same ``retry_index``, and **by
        default completed-step checkpoints from the source are reused**.
        That reuse is what makes a rerun the verb for reviving braked,
        dead-lettered, or failed work — the steps that did finish are not
        paid for twice.

        ``fresh=True`` is the other case the verb's name suggests: repeat
        settled work FOR REAL, because a human approved the cost of doing
        it again::

            receipt = await client.rerun(ref, fresh=True)

        It is a fresh ATTEMPT UNDER LINEAGE, and keeps every other
        guarantee — the ``<source>-retry-N`` id minted inside the
        acceptance transaction, ``retry_of`` / ``retry_index`` recorded
        everywhere a default repeat records them (the submission, the runs
        row, ``RunView``, ``RunStartEvent``, the OTel span attributes), the
        source's pinned ``DefinitionId`` and inputs verbatim. It changes
        exactly one thing: the seed checkpoint arrives EMPTY, so every node
        executes. Without it, a rerun of a COMPLETED source settles
        ``completed`` in a millisecond carrying the first run's outcome,
        and nothing runs. ``fresh`` is not ``fork()``: fork changes which
        code runs, ``fresh`` changes only whether history is reused.

        For a ``BatchRef``, ``item_keys`` names source item keys to repeat
        (omit it to repeat the whole manifest) and a **new immutable Batch
        manifest** is minted with a new ``BatchRef``: new child Runs under
        new workflow ids for the selected keys only, carrying the source's
        pinned Definition identity, source inputs, and pinned tolerance.
        The new Batch records ``retry_of`` against the source Batch and
        each child records ``retry_of`` against its source child. The
        source Batch is never mutated — it stays settled and queryable
        forever. Its children reuse their source children's completed
        steps exactly as a Run rerun does, ``fresh=True`` applies to them
        the same way, and each new child carries the source's builder
        address just as a Run repeat does.

        Raises ``RerunError`` when the source is unknown or not terminal
        (rerun repeats settled work only) — unless the source submission
        is recovery-exhausted, which is exactly the rerun case: reviving
        braked work under a fresh workflow id — and, for a Batch, when
        ``item_keys`` names keys outside the source manifest or children
        that are still in flight. ``item_keys`` with a ``RunRef`` is a
        ``TypeError``: a Run has no items. Needs no loaded Definition code
        — unlike ``host.fork()``, which migrates and therefore stays
        Host-side.

        A Run repeat carries the source's ``exclusive_key``: the repeat is
        about the same subject, so it inherits that subject's "one live run"
        rule rather than escaping it. Settled work has already released the
        key, so the ordinary rerun is simply accepted; if something else has
        taken the key since, the repeat collides at acceptance exactly like
        any other submission — adopting the live holder, or raising
        ``WorkflowIdConflictError`` when the values differ. A repeat also
        carries the source's builder address, so a process holding only
        constructors can claim it, and a repeat whose builder truly is gone
        dead-letters as ``builder_missing`` rather than
        ``unserved_identity``.

        ``source_ref`` is opaque caller provenance recorded on the NEW
        submission (the new Batch manifest for a ``BatchRef``), exactly as
        ``submit`` and ``stop`` record it (US58) — repeating settled work is
        an authenticated product action too, and retry lineage alone cannot
        say who asked for it. Audit only: never authentication, never a
        fingerprint input, and never part of dedup.
        """
        _validate_fresh(fresh)
        if isinstance(ref, BatchRef):
            batch, child_rows = await self._require_batch_source(ref)
            plan = _plan_batch_rerun(batch, child_rows, item_keys)
            request = BatchAcceptance(
                batch_id=plan.batch_id,
                # The retry ordinal — and so the id — is allocated inside
                # the acceptance transaction, never before it.
                workflow_id=None,
                definition=DefinitionPin(
                    plan.definition_id.name,
                    plan.definition_id.deployment_version,
                    plan.definition_id.structural_hash,
                ),
                items=tuple(plan.items),
                fingerprint=plan.fingerprint,
                tolerance_json=plan.tolerance_json,
                admission_cost=plan.admission_cost,
                # A repeat starts now, never on the source's past schedule.
                start_at=None,
                source_ref=source_ref,
                batch_retry_of=plan.batch_retry_of,
                child_retry_of=plan.child_retry_of,
                child_admission_costs=plan.child_admission_costs,
                # A repeat is the SAME work, so its children carry the
                # source's constructor address too — without it a repeat
                # manifest is unclaimable by the builder-only fleet that
                # ran the source.
                builder_key=plan.builder_key,
                builder_args_json=plan.builder_args_json,
                fresh=fresh,
            )
            created, row = await self._home._submit_batch(request)
            return BatchSubmitReceipt(
                batch_ref=BatchRef(home=self._home.uri, batch_id=row["batch_id"]),
                workflow_id=row["workflow_id"],
                duplicate=not created,
            )
        if not isinstance(ref, RunRef):
            raise TypeError(f"rerun() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        _reject_run_item_keys(item_keys)
        submission, _run = await self._require_terminal_source(ref)
        inputs_json = submission["inputs_json"]
        definition_id = DefinitionId(submission["definition_name"], submission["def_version"], submission["def_struct_hash"])
        created, row = await self._home._submit(
            # The retry ordinal — and so the id — is allocated inside the
            # acceptance transaction, never before it.
            None,
            definition_id.name,
            definition_id.deployment_version,
            definition_id.structural_hash,
            inputs_json,
            None,
            source_ref,
            fingerprint=start_fingerprint(definition_id, inputs_json, None),
            retry_of=ref.run_id,
            admission_cost=int(submission["admission_cost"]),
            # A repeat is about the SAME subject, so it carries the source's
            # exclusive_key. Dropping it would let a rerun and a fresh submit
            # both be live for one subject — the exact thing the key exists
            # to prevent. If something else holds the key by now, the repeat
            # collides at acceptance like any other submission: it adopts the
            # live holder, or refuses if the values differ.
            exclusive_key=submission["exclusive_key"],
            # And a repeat is the SAME work, so it carries the address that
            # says how to REBUILD it. Dropping it strands the repeat in a
            # fleet that holds only builders, and mislabels the dead letter
            # `unserved_identity` when the truth is `builder_missing`.
            builder_key=submission["builder_key"],
            builder_args_json=submission["builder_args_json"],
            fresh=fresh,
        )
        workflow_id = row["workflow_id"]
        return SubmitReceipt(run_ref=RunRef(home=self._home.uri, run_id=workflow_id), workflow_id=workflow_id, duplicate=not created)

    def rerun_sync(
        self,
        ref: RunRef | BatchRef,
        *,
        item_keys: Sequence[str] | None = None,
        source_ref: str | None = None,
        fresh: bool = False,
    ) -> SubmitReceipt | BatchSubmitReceipt:
        """Sync mirror of ``rerun``."""
        _validate_fresh(fresh)
        if isinstance(ref, BatchRef):
            batch = self._home._get_batch_sync(ref.batch_id)
            if batch is None:
                raise RerunError(ref.batch_id, f"Cannot rerun batch {ref.batch_id!r}: no such Batch in this Run Home.")
            child_rows = self._home._batch_child_rows_sync(ref.batch_id)
            plan = _plan_batch_rerun(batch, child_rows, item_keys)
            request = BatchAcceptance(
                batch_id=plan.batch_id,
                # The retry ordinal — and so the id — is allocated inside
                # the acceptance transaction, never before it.
                workflow_id=None,
                definition=DefinitionPin(
                    plan.definition_id.name,
                    plan.definition_id.deployment_version,
                    plan.definition_id.structural_hash,
                ),
                items=tuple(plan.items),
                fingerprint=plan.fingerprint,
                tolerance_json=plan.tolerance_json,
                admission_cost=plan.admission_cost,
                # A repeat starts now, never on the source's past schedule.
                start_at=None,
                source_ref=source_ref,
                batch_retry_of=plan.batch_retry_of,
                child_retry_of=plan.child_retry_of,
                child_admission_costs=plan.child_admission_costs,
                # A repeat is the SAME work, so its children carry the
                # source's constructor address too — without it a repeat
                # manifest is unclaimable by the builder-only fleet that
                # ran the source.
                builder_key=plan.builder_key,
                builder_args_json=plan.builder_args_json,
                fresh=fresh,
            )
            created, row = self._home._submit_batch_sync(request)
            return BatchSubmitReceipt(
                batch_ref=BatchRef(home=self._home.uri, batch_id=row["batch_id"]),
                workflow_id=row["workflow_id"],
                duplicate=not created,
            )
        if not isinstance(ref, RunRef):
            raise TypeError(f"rerun() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        _reject_run_item_keys(item_keys)
        submission = self._home._get_submission_sync(ref.run_id)
        if submission is None:
            raise RerunError(ref.run_id, f"Cannot rerun {ref.run_id!r}: no such run in this Run Home.")
        run = self._home.get_run(ref.run_id)
        if submission["state"] not in _REVIVABLE_SUBMISSION_STATES and (run is None or run.status not in TERMINAL_WORKFLOW_STATUSES):
            raise RerunError(
                ref.run_id,
                f"Cannot rerun {ref.run_id!r}: the source run is not terminal. Rerun repeats settled work; wait for it to settle or fork/migrate instead.",
            )
        inputs_json = submission["inputs_json"]
        definition_id = DefinitionId(submission["definition_name"], submission["def_version"], submission["def_struct_hash"])
        created, row = self._home._submit_sync(
            # The retry ordinal — and so the id — is allocated inside the
            # acceptance transaction, never before it.
            None,
            definition_id.name,
            definition_id.deployment_version,
            definition_id.structural_hash,
            inputs_json,
            None,
            source_ref,
            fingerprint=start_fingerprint(definition_id, inputs_json, None),
            retry_of=ref.run_id,
            admission_cost=int(submission["admission_cost"]),
            # A repeat is about the SAME subject, so it carries the source's
            # exclusive_key. Dropping it would let a rerun and a fresh submit
            # both be live for one subject — the exact thing the key exists
            # to prevent. If something else holds the key by now, the repeat
            # collides at acceptance like any other submission: it adopts the
            # live holder, or refuses if the values differ.
            exclusive_key=submission["exclusive_key"],
            # And a repeat is the SAME work, so it carries the address that
            # says how to REBUILD it. Dropping it strands the repeat in a
            # fleet that holds only builders, and mislabels the dead letter
            # `unserved_identity` when the truth is `builder_missing`.
            builder_key=submission["builder_key"],
            builder_args_json=submission["builder_args_json"],
            fresh=fresh,
        )
        workflow_id = row["workflow_id"]
        return SubmitReceipt(run_ref=RunRef(home=self._home.uri, run_id=workflow_id), workflow_id=workflow_id, duplicate=not created)

    async def _require_batch_source(self, ref: BatchRef) -> tuple[dict[str, Any], dict[str, tuple[dict[str, Any], Run | None]]]:
        """Return the source Batch manifest row and its joined children."""
        batch = await self._home._get_batch(ref.batch_id)
        if batch is None:
            raise RerunError(ref.batch_id, f"Cannot rerun batch {ref.batch_id!r}: no such Batch in this Run Home.")
        return batch, await self._home._batch_child_rows(ref.batch_id)

    async def _require_terminal_source(self, ref: RunRef) -> tuple[dict[str, Any], Run | None]:
        """Return the source submission + runs row, or raise RerunError.

        A recovery-exhausted or dead-lettered submission is a rerun source
        even without a terminal runs row: rerun is how parked work is
        revived under a fresh workflow id (the runs row may be None or
        nonterminal). The dead letter's case is the plainer one — deploy
        something that can run it, then rerun.
        """
        submission = await self._home._get_submission(ref.run_id)
        if submission is None:
            raise RerunError(ref.run_id, f"Cannot rerun {ref.run_id!r}: no such run in this Run Home.")
        run = await self._home.get_run_async(ref.run_id)
        if submission["state"] in _REVIVABLE_SUBMISSION_STATES:
            return submission, run
        if run is None or run.status not in TERMINAL_WORKFLOW_STATUSES:
            raise RerunError(
                ref.run_id,
                f"Cannot rerun {ref.run_id!r}: the source run is not terminal. Rerun repeats settled work; wait for it to settle or fork/migrate instead.",
            )
        return submission, run

    async def watch(
        self,
        ref: RunRef | BatchRef,
        *,
        after: str | int | None = None,
        poll_interval: float = 0.05,
        until: str = WATCH_UNTIL_SETTLED,
    ) -> AsyncIterator[RunUpdate | BatchUpdate]:
        """Replay durable facts after ``after``, then tail live previews.

        Accepts a ``RunRef`` (yields ``RunUpdate`` with ``seq:N`` cursors)
        or a ``BatchRef`` (yields ``BatchUpdate`` with ``bseq:N`` cursors).
        Durable updates carry ``durable=True`` and a cursor that advances
        monotonically; replay from a stored cursor has no gaps and no
        repeats. Live previews (only when a worker runs in this process)
        carry ``durable=False`` and repeat the last durable cursor — they
        never advance it. Store cursors from durable updates only.

        ``until`` chooses WHICH arrival ends the stream:

        - ``"settled"`` (default) — a run ends at a terminal status; a Batch
          ends once every manifest child is accounted (settled, unstarted,
          or recovery-exhausted).
        - ``"resting"`` — also ends when the only thing left is **parked on
          a person**. A durable interrupt is a human gate, and a gate never
          answers itself: under ``"settled"`` a single paused child holds
          the stream open for as long as nobody looks at it. A bulk operator
          following dozens of sweeps needs "nothing is running or queued" to
          be a reachable state, not a promise the work will finish (issue
          #386).

        Every fact a resting subject earned has already been delivered —
        ``child_paused`` commits in the same transaction as the pause it
        reports — so ``"resting"`` truncates the wait, never the facts. It
        invents no outcome either: a parked child is still not settled, and
        watching again from the stored cursor resumes exactly where this
        stream stopped.

        Stopping a Batch ends its stream under neither value: the
        ``stopped`` fact names no items, and the per-item facts it causes
        commit after it. A ``ref`` unknown to this Run Home terminates
        immediately with no updates, matching ``get()``'s honest ``None``.
        """
        _validate_until(until)
        # Typed as a generator, not an iterator: aclosing() below needs the
        # `aclose` that AsyncIterator does not declare, and both branches
        # are async generators.
        stream: AsyncGenerator[RunUpdate | BatchUpdate, None]
        if isinstance(ref, BatchRef):
            stream = self._watch_batch(ref, after=after, poll_interval=poll_interval, until=until)
        elif isinstance(ref, RunRef):
            stream = self._watch_run(ref, after=after, poll_interval=poll_interval, until=until)
        else:
            raise TypeError(f"watch() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        # aclosing() runs the inner generator's finally (preview unsubscribe)
        # when the caller abandons this one, instead of leaving it to GC.
        async with aclosing(stream) as updates:
            async for update in updates:
                yield update

    async def follow(
        self,
        ref: RunRef | BatchRef,
        *,
        until: str = WATCH_UNTIL_SETTLED,
        deadline: float | None = None,
    ) -> RunView | BatchView | None:
        """Wait for ``ref`` to arrive, then return the view it arrived at.

        The one-line form of ``watch`` for a caller that wants the OUTCOME,
        not the facts along the way — a test asserting a Batch finished, a
        notebook cell that submits and then reads results, a load simulation
        that must fail loudly rather than hang::

            view = await client.follow(batch_ref, deadline=30)   # BatchView
            assert view.settled

        ``until`` is ``watch``'s own two-value vocabulary and means exactly
        the same thing here: ``"settled"`` (the default) waits for the work
        to be accounted for good, ``"resting"`` also returns once the only
        thing left is parked on a person. A Batch holding one child on a
        human gate never reaches ``"settled"`` on its own, so a caller that
        wants "nothing is running or queued" asks for ``"resting"``.

        ``deadline`` is in SECONDS, and ``None`` — the default — waits as
        long as the work does. Passing one turns "this must arrive by now"
        into a typed ``FollowDeadlineExpired`` carrying the LAST OBSERVED
        view, both in its message and as ``error.view``: what it was doing
        when it ran out is the whole reason a deadline was set.

        Returns the same view ``get(ref)`` returns — ``RunView`` for a
        ``RunRef``, ``BatchView`` for a ``BatchRef``, and ``None`` for a ref
        this Run Home does not know, which arrives immediately because
        there is nothing to wait for.

        Implemented over ``watch``, never a second poll loop: the arrival
        rule, the durable cursor and the preview unsubscribe are the
        stream's, and this verb only drains it and reads the result.
        """
        _validate_until(until, verb="follow")
        if not isinstance(ref, (RunRef, BatchRef)):
            raise TypeError(f"follow() expects a RunRef or BatchRef, got {type(ref).__name__}.")
        # Typed as a generator for the same reason `watch` is: aclosing()
        # needs the `aclose` AsyncIterator does not declare.
        stream = cast(AsyncGenerator[RunUpdate | BatchUpdate, None], self.watch(ref, until=until))

        async def drain() -> None:
            async for _update in stream:
                pass

        async with aclosing(stream):
            if deadline is None:
                await drain()
            else:
                try:
                    await asyncio.wait_for(drain(), timeout=deadline)
                except asyncio.TimeoutError:
                    raise FollowDeadlineExpired(ref, deadline=deadline, until=until, view=await self.get(ref)) from None
        return await self.get(ref)

    async def _run_updates_since(self, run_id: str, cursor: int, queue: asyncio.Queue | None) -> tuple[builtins.list[RunUpdate], int, bool]:
        """Durable facts after ``cursor``, then whatever previews are queued.

        Returns ``(updates, cursor, had_durable)``. Previews repeat the last
        durable cursor, so only durable rows advance it.
        """
        rows = await self._home._read_run_updates(run_id, cursor)
        updates = []
        for seq, kind, payload, created_at in rows:
            cursor = seq
            updates.append(RunUpdate(cursor=f"seq:{seq}", durable=True, kind=kind, payload=json.loads(payload), timestamp=created_at))
        updates.extend(
            RunUpdate(cursor=f"seq:{cursor}", durable=False, kind=kind, payload=payload, timestamp=_now_iso()) for kind, payload in _drain(queue)
        )
        return updates, cursor, bool(rows)

    async def _run_stream_ended(self, run_id: str, *, until: str) -> bool | None:
        """Has this run arrived? ``None`` means the ref is unknown here.

        Which arrival counts is ``until``'s to say. ``"settled"`` reads
        exactly what it always did — an executing run answers from its runs
        row alone, so the poll loop costs no extra statement. ``"resting"``
        additionally ends on a run parked on a PERSON, and that one needs
        the submission: a runs row stays ``PAUSED`` from the moment it parks
        until a worker resumes it, including the whole interval after the
        answer commits, so only ``_parked_on_human`` tells the two apart.
        """
        run = await self._home.get_run_async(run_id)
        if run is not None and run.status in TERMINAL_WORKFLOW_STATUSES:
            return True
        if run is not None and until == WATCH_UNTIL_SETTLED:
            return False
        submission = await self._home._get_submission(run_id)
        if run is not None:
            return run.status is WorkflowStatus.PAUSED and _parked_on_human(submission)
        if submission is None:
            # Unknown ref: nothing to replay, nothing to tail.
            return None
        # No runs row, so the SUBMISSION is the only thing that can say the
        # work is over — stop-before-start, never-admitted, braked by the
        # recovery cap, or dead-lettered. THE settled rule decides, the same
        # one BatchView uses, because a watch that cannot end is the silent
        # park wearing a different hat: the caller waits forever on work that
        # will never move again.
        return is_child_settled(submission["state"], None)

    async def _watch_run(self, ref: RunRef, *, after: str | int | None, poll_interval: float, until: str) -> AsyncGenerator[RunUpdate, None]:
        """Replay one run's durable sequence, then tail its previews."""
        cursor = _parse_cursor(after)
        queue = self._bus.subscribe(ref.run_id) if self._bus is not None else None
        terminal = False
        try:
            while True:
                updates, cursor, had_durable = await self._run_updates_since(ref.run_id, cursor, queue)
                for update in updates:
                    yield update
                if had_durable:
                    continue
                if terminal:
                    return
                ended = await self._run_stream_ended(ref.run_id, until=until)
                if ended is None:
                    return
                terminal = ended
                if not terminal:
                    await asyncio.sleep(poll_interval)
        finally:
            self._unsubscribe(ref.run_id, queue)

    def _unsubscribe(self, run_id: str, queue: asyncio.Queue | None) -> None:
        if queue is not None and self._bus is not None:
            self._bus.unsubscribe(run_id, queue)

    def _subscribe_children(self, child_rows: dict[str, Any]) -> dict[str, tuple[str, asyncio.Queue]]:
        """One preview queue per manifest child, keyed by child run id."""
        if self._bus is None:
            return {}
        return {
            submission["workflow_id"]: (item_key, self._bus.subscribe(submission["workflow_id"]))
            for item_key, (submission, _run) in child_rows.items()
        }

    async def _batch_updates_since(
        self, batch_id: str, cursor: int, queues: dict[str, tuple[str, asyncio.Queue]]
    ) -> tuple[builtins.list[BatchUpdate], int, bool]:
        """Durable Batch facts after ``cursor``, then fanned-in child previews."""
        rows = await self._home._read_batch_updates(batch_id, cursor)
        updates = []
        for bseq, kind, payload, created_at in rows:
            cursor = bseq
            updates.append(BatchUpdate(cursor=f"bseq:{bseq}", durable=True, kind=kind, payload=json.loads(payload), timestamp=created_at))
        for run_id, (item_key, queue) in queues.items():
            updates.extend(
                BatchUpdate(
                    cursor=f"bseq:{cursor}",
                    durable=False,
                    kind=kind,
                    payload={**payload, "run_id": run_id, "item_key": item_key},
                    timestamp=_now_iso(),
                )
                for kind, payload in _drain(queue)
            )
        return updates, cursor, bool(rows)

    async def _watch_batch(self, ref: BatchRef, *, after: str | int | None, poll_interval: float, until: str) -> AsyncGenerator[BatchUpdate, None]:
        """Replay the per-Batch durable sequence, then tail child previews.

        Durable facts (``manifest``, ``child_settled``,
        ``tolerance_tripped``, ``child_unstarted``, ``stopped``) come from
        batch_updates with one gap-free ``bseq`` cursor. Live previews
        are fanned in from every child run's preview queue (same process
        only) and carry the child's ``run_id``/``item_key``; they never
        advance the cursor. The generator ends once every manifest child is
        accounted — settled, unstarted, recovery-exhausted, or
        dead-lettered — and every
        committed fact has been delivered, or, under ``until="resting"``,
        once the only unaccounted children are parked on a person. A durable
        ``stopped`` fact is a control fact, never end-of-stream: the
        per-item facts a stop causes commit after it.
        """
        cursor = _parse_batch_cursor(after)
        # The manifest is immutable, so the child set is read once.
        queues = self._subscribe_children(await self._home._batch_child_rows(ref.batch_id))
        terminal = False
        try:
            while True:
                updates, cursor, had_durable = await self._batch_updates_since(ref.batch_id, cursor, queues)
                for update in updates:
                    yield update
                if had_durable:
                    continue
                if terminal:
                    return
                if await self._home._get_batch(ref.batch_id) is None:
                    # Unknown ref: nothing to replay, nothing to tail.
                    return
                # A durable stop is NOT end-of-stream: `_write_batch_stop`
                # appends `stopped` first and writes child stop commands the
                # gate applies later, each committing its own
                # `child_unstarted` fact. The stream ends only once every
                # manifest child is accounted (A9) — or, under "resting",
                # once the rest is waiting on a person.
                terminal = (
                    await self._home._all_children_resting(ref.batch_id)
                    if until == WATCH_UNTIL_RESTING
                    else await self._home._all_children_settled(ref.batch_id)
                )
                if not terminal:
                    await asyncio.sleep(poll_interval)
        finally:
            for run_id, (_item_key, queue) in queues.items():
                self._unsubscribe(run_id, queue)
