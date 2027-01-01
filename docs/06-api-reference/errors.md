# Errors

Hypergraph rejects unsupported execution promises before user code runs and
preserves the exact exception that actually settled an attempt. This page
covers the retry/timeout exceptions, the [HyperTable errors](#hypertable-errors)
and the stable [diagnostic code registry](#diagnostic-code-registry); runner
and graph APIs document their other validation errors next to each operation.

## The privacy boundary

Local object surfaces keep the **exact exception object**: the raised
exception, `RunResult.error`, and `FailureEvidence.error`. Durable surfaces —
`NodeErrorEvent.error` / `RunEndEvent.error`, `RunLog`, checkpoint
`StepRecord`s, attempt ledger rows, and `RunResult.to_dict()` — receive only a
privacy-safe `Diagnostic` projection: stable codes, exception type names,
node identity, counts/timing, booleans, and static help. Raw inputs, response
bodies, exception arguments, stack traces, and arbitrary `repr` never enter a
durable record.

The one piece of wording an application adds is a **public reason**:

```python
class ScanNeedsOcr(Exception):
    public_reason = "This scan needs OCR before it can be read."
```

It is static text an exception *class* declares for a product to show a
person. It is stored with the failed `StepRecord` (`StepRecord.public_reason`),
rides the `Diagnostic` as `public_reason`, and reads back as
`RunFailure.public_reason` and `RunReadModel.failure.public_reason`.
Only the class attribute is read — an instance attribute, however it is set,
is ignored — so the text is fixed when the code is written and cannot carry a
run's inputs, paths or response bodies. A subclass inherits its parent's
reason, and `raise ScanNeedsOcr() from err` keeps `ScanNeedsOcr`'s reason
(the chained cause is asked only when the raised exception declares nothing).
Anything but a non-empty string declares nothing, and a failure whose class
declares nothing keeps `public_reason=None`. The type-only
`error` projection is unchanged either way.

A few surfaces sit deliberately outside that boundary, because a scrubbed
failure cannot be debugged. In-memory events carry an `error_detail`
companion (`ErrorDetail`: `message`, `type_name`, `traceback`) alongside the
safe `error`. The OpenTelemetry export uses it by default — matching
standard `Span.record_exception` — and the opt-in
[`FailureLogProcessor`](events.md#failurelogprocessor) writes it to a
standard `logging` logger. Hypergraph persists none of it: spans go to your
collector and log records go wherever your application's logging config
sends them. `OpenTelemetryProcessor(redact_errors=True)` puts the export
back on the safe projection for regulated deployments. See
[Observe execution](../05-how-to/observe-execution.md#exception-detail-and-redacting-it).

```python
try:
    runner.run(graph, values)
except httpx.ReadTimeout as error:
    failure = get_failure_evidence(error)[0]
    print(failure.error is error)          # True — the exact object, locally
    print(failure.diagnostic.code)         # HG_RETRY_EXHAUSTED
    print(failure.diagnostic.docs_ref)     # docs/06-api-reference/errors.md#hg-retry-exhausted
```

The `Diagnostic` dataclass (`code`, `severity`, `problem`, `location`,
`context`, `how_to_fix`, `docs_ref`) serializes with
`schema="hypergraph.diagnostic/v1"` via `Diagnostic.to_wire()`. Codes and
context field meanings are stable; wording and additive fields may evolve.

## Retry and timeout errors

### AttemptTimeoutError

```python
from hypergraph import AttemptTimeoutError
```

Raised when an async attempt crosses its `@node(timeout=...)` deadline,
Hypergraph requests cancellation, and the callable settles cancelled.

```python
class AttemptTimeoutError(TimeoutError):
    node_name: str
    timeout_seconds: float
```

The exception means cancellation was requested and awaited. It does not claim
that external work or side effects stopped at the deadline. It enters the
retry loop only when its type (or an intentional superclass) is listed in the
node's `RetryPolicy.retry_on` allowlist.

If the callable suppresses cancellation and returns a value, Hypergraph accepts
that late success instead. If cancellation cleanup raises another exception,
that exact exception replaces `AttemptTimeoutError` and its own type decides
retry eligibility.

### RetryWindowExpiredError

```python
from hypergraph import RetryWindowExpiredError
```

Raised when `RetryPolicy.retry_window` expires during active async work,
Hypergraph requests cancellation, and the callable settles cancelled.

```python
class RetryWindowExpiredError(TimeoutError):
    node_name: str
    retry_window_seconds: float
```

The same late-value and cleanup-exception precedence as
`AttemptTimeoutError` applies. The retry window is a whole-series deadline;
attempt execution, backoff, persistence overhead, cancellation settlement,
and process downtime all consume it.

### RetryPolicyChangedError (HG_RETRY_POLICY_CHANGED)

```python
from hypergraph import RetryPolicyChangedError
```

Raised when a run resumes an existing `workflow_id` whose stored per-node
retry/timeout policy manifest no longer matches the graph. The rejection
happens before checkpoint restoration, before the stored run configuration
can be overwritten, and before any user code runs.

```python
class RetryPolicyChangedError(Exception):
    workflow_id: str
    changes: tuple[PolicyFieldChange, ...]  # node_name, field, stored, current
    code = "HG_RETRY_POLICY_CHANGED"
```

```python
try:
    runner.run(graph, workflow_id="onboard-u-42")
except RetryPolicyChangedError as error:
    print(error)
# Retry/timeout policy changed for workflow 'onboard-u-42' [HG_RETRY_POLICY_CHANGED].
#
# Field-level changes against the stored policy manifest:
#   charge_card.max_attempts: stored 3 -> current 5
# ...
```

Same-workflow resume continues the persisted attempt series and its
remaining budget, so the effective policy must stay identical. A deliberate
new lineage is free to change it: `fork_from=...`, `override_workflow=True`,
or a new `workflow_id`.

`map()` applies the same rule at the parent batch boundary, before any item
executes and before the batch row is rewritten. A batch has no
`fork_from`/`override_workflow` shortcut, so its new lineage is a fresh
`workflow_id`. See
[Batch Processing — Resuming Batches](../05-how-to/batch-processing.md#resuming-batches).

Policy identity is separate from graph and cache identity: a policy change
never triggers `GraphChangedError` and never invalidates cached successful
outputs. Runs recorded before the manifest existed skip this validation; the
attempt ledger still rejects a mismatched fingerprint at the next durable
attempt reservation. See
[Checkpointers — Policy Compatibility on Resume](checkpointers.md#policy-compatibility-on-resume).

### IncompatibleRunnerError for timeout

Framework `timeout=` is rejected before execution when Hypergraph cannot make
the cooperative promise: under `SyncRunner`, on a sync function/generator
under `AsyncRunner`, or through a delegated/backend runner without native
capability.

```python
class IncompatibleRunnerError(Exception):
    node_name: str | None
    capability: str | None
```

For timeout rejection, `capability == "supports_cooperative_timeout"` and
`code == "HG_TIMEOUT_UNSUPPORTED"`. The error states that Hypergraph did not
run the node and gives both fixes: make the node async with
cancellation-aware I/O, or configure the client library's own timeout.

### AttemptOutcomeUnknownError (HG_ATTEMPT_OUTCOME_UNKNOWN)

```python
from hypergraph import AttemptOutcomeUnknownError
```

Raised on same-workflow resume when the last consumed durable attempt is
`OUTCOME_UNKNOWN`: the previous process durably reserved the attempt but was
lost before its outcome was witnessed, so external side effects may have
completed. There is no witnessed user exception to preserve, and Hypergraph
refuses to silently re-run the node.

```python
class AttemptOutcomeUnknownError(Exception):
    node_name: str
    series_id: str
    attempt_number: int
    code = "HG_ATTEMPT_OUTCOME_UNKNOWN"
```

Reconcile external side effects of the unknown attempt first; then resume the
workflow again to retry, or fork / start a new workflow for a fresh attempt
series.

## HyperTable errors

### ChildItemsError

```python
from hypergraph import ChildItemsError
```

Raised by a HyperTable write when the value that `map_over(..., identity=...)`
maps over cannot become child rows. That value is a dict of child identity to
item, which a step returns or each row brings. Refused are a value that is no
dict, a key that is missing, empty or of another type than the identity column,
an item without named fields, an item whose own identity field differs from its
key, and a row without the dict it has to bring. The
write is refused before any child graph runs and before any child row of that
parent is written, so the rows it already has stay as they are.

```python
class ChildItemsError(ValueError):
    table: str      # the child table, e.g. "page_number"
    identity: str   # the child identity column, e.g. "page_number"
    parent: str     # the parent row's identity value
```

Under `on_error="store"` the parent is stored as an `ERROR` row carrying this
message instead of raising. See
[Child tables](../08-hypertable/api-reference.md#child-tables).

### DuplicateChildIdentityError

```python
from hypergraph import DuplicateChildIdentityError
```

The `ChildItemsError` raised when two keys of the dict name one child row. The
child key is `(parent identity, child identity)` and compares as text, so `1`
and `"1"` would share one child row and one item's derived values would be lost.

```python
class DuplicateChildIdentityError(ChildItemsError):
    value: str      # the identity, as text, that two keys share
```

### StaleRowError

```python
from hypergraph import StaleRowError
```

Raised by a write to a HyperTable with `keep_history=True` when another write
committed to the row, or to one of its child rows, after this one read them.
Nothing of that row was written. Rows that the same `insert([...])` or `sync()`
committed before it stay.

```python
class StaleRowError(RuntimeError):
    table: str       # the root table, e.g. "doc"
    id: str | int    # the root row's identity
```

Make the same call again: it starts from the row as it is now. See
[Two writers at once](../08-hypertable/api-reference.md#two-writers-at-once).

### ReplayMismatchError

```python
from hypergraph import ReplayMismatchError
```

Raised by a write to a HyperTable when a step needs a value that no row holds, the
step that makes it ran again, and it is not the value that something the row keeps
was made from. Nothing of that row was written. No row holds:

- a step's output that the table leaves out (`exclude=` or `@node(ephemeral=True)`);
- a field of the mapped items that the table leaves out. `table` and `id` name the
  child row, and no child step has run;
- the dict that a step returns for `map_over`, when a step of the table's own graph
  reads it. `column` is the dict's name. Its keys, and the fields that the child rows
  tell of, have to be the same.

```python
class ReplayMismatchError(RuntimeError):
    table: str       # the table of the row, e.g. "doc"
    id: str | int    # the row's identity
    column: str      # the left-out column that came out differently
```

A value of a type that cannot be compared raises it before the step that makes
the value runs again. In a `rederive()`, or a branch's `sync()`, other steps can
have run by then; nothing of the row is written either way. Call
`rederive_row(id)`, or `rederive(column)` for every row, or store the column. For
a child row, call `rederive_row()` with the identity of its parent: the message
names it when a field of the mapped item came out differently.

A Materialization Branch's `sync()` raises it too, for a column that was left out
before and is stored again, in a row that does not hold the value yet.
Under `on_error="store"` a root row stays as it was and its receipt says
`SKIPPED` with status `ERROR`; a root table's child row becomes an `ERROR` row,
while a branch's `sync()` leaves child rows unchanged and reports the error in
the root row's receipt the same way. See
[When the value comes out differently](../08-hypertable/api-reference.md#when-the-value-comes-out-differently).

## Diagnostic code registry

Every terminal execution failure carries a typed, privacy-safe `Diagnostic`
on its `FailureEvidence` (`failure.diagnostic`), on `NodeErrorEvent`, and in
`RunResult.to_dict()`. `diagnostic.docs_ref` anchors into this registry.
Codes are stable; wording may evolve.

### <a id="hg-node-failed"></a>HG_NODE_FAILED

An ordinary node failure: the exception was not retry-eligible (no policy, or
its type is not in the node's `retry_on` allowlist). The exact exception is
re-raised / kept on `RunResult.error`; inspect it locally.

### <a id="hg-retry-policy-invalid"></a>HG_RETRY_POLICY_INVALID

A `RetryPolicy` declaration was rejected at construction time: an empty or
non-`Exception` `retry_on` allowlist, a non-positive count, or an invalid
timing/jitter field. Fix the declaration; nothing was executed.

### <a id="hg-timeout-unsupported"></a>HG_TIMEOUT_UNSUPPORTED

A node declares `timeout=` that the selected runner/callable cannot enforce
cooperatively (sync callables, `SyncRunner`, delegated backends without the
capability). Raised as `IncompatibleRunnerError` before user code runs.

### <a id="hg-attempt-timeout"></a>HG_ATTEMPT_TIMEOUT

An async attempt crossed its per-attempt deadline, cancellation was
requested, and the callable settled cancelled (`AttemptTimeoutError`). The
deadline is cooperative — this is evidence of a cancelled settlement, not a
claim that external work stopped.

### <a id="hg-retry-exhausted"></a>HG_RETRY_EXHAUSTED

A retry-eligible failure could not be granted another attempt. The
diagnostic's `context.limit` names the boundary that stopped it:
`"max_attempts"` (budget consumed, including across resume) or
`"retry_window"` (the persisted wake time lies at or beyond the immutable
series deadline). The exact final underlying exception is preserved locally.

### <a id="hg-retry-window-expired"></a>HG_RETRY_WINDOW_EXPIRED

The series retry window elapsed during active async work, cancellation was
requested, and the callable settled cancelled (`RetryWindowExpiredError`).

### <a id="hg-attempt-outcome-unknown"></a>HG_ATTEMPT_OUTCOME_UNKNOWN

Resume found the last consumed durable attempt in `OUTCOME_UNKNOWN`
(`AttemptOutcomeUnknownError`). Reconcile external side effects before
retrying or forking.

### <a id="hg-retry-policy-changed"></a>HG_RETRY_POLICY_CHANGED

Same-workflow resume was rejected because the effective per-node
retry/timeout policy manifest changed (`RetryPolicyChangedError`). Resume
with the original policy, or adopt the new one on a fresh lineage.

### <a id="hg-attempt-persistence-failed"></a>HG_ATTEMPT_PERSISTENCE_FAILED

Persisting a durable attempt reservation or outcome failed. The original
storage exception propagates unchanged with this code attached; the
write-through gate stops before user code or another retry begins.

### <a id="hg-runner-policy-unsupported"></a>HG_RUNNER_POLICY_UNSUPPORTED

The selected runner cannot execute a node's declared retry/timeout policy
(for example, generic Hypergraph policy under `DaftRunner`). Run
policy-bearing nodes on `SyncRunner`/`AsyncRunner`, or use the runner's
native options where offered.

### <a id="hg-compacted-retention"></a>HG_COMPACTED_RETENTION

A fork or resume was refused because retention compaction destroyed the
execution identity it would need (`CompactedRetentionError`). Under
`retention="windowed"`, a pruned step's VALUES survive in the retention
baseline but its step record does not — so a restore sees a node with every
input available and no execution on record, and re-invokes it for real.

The fork/resume boundary refuses before anything executes and names the
affected nodes on `error.pruned_nodes`. For a carrier written at schema v8 or
later those names are the carrier's recorded `folded_producers`, so a same-named
value from another producer does not implicate a node; for an older carrier,
which recorded none, they come from matching output names against the folded
values, which is safe but can over-report. The in-run nested guard raises the
same error for a `GraphNode` crash window and names it on `error.node_name`;
since schema v8 it does so only for a carrier that recorded no producers at all,
because a carrier that did answers that question outright.

Use `retention="full"` or `retention="latest"` for lineages you fork or
resume, or start a new `workflow_id` and re-run from its inputs.
