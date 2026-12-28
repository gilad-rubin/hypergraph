# Durable Host

A durable host lets one process ask for work durably and leave: submission is
persisted before execution, a product-owned worker executes it, and any other
process can inspect and follow the run through a small client. It is additive
— direct `runner.run()` / `start_run()` (Tier 0) are unchanged, and the host
is never required.

{% hint style="info" %}
This page covers the local Tier 1 host: `HostRuntime`, `serve()`, `RunHome`,
`Host`, and `RunHomeClient`. For direct execution semantics see [Runners](runners.md);
for process-local background handles see
[Control Work After It Starts](../05-how-to/control-background-execution.md).
For a short path through the whole flow, start with
[Run Durable Work](../05-how-to/run-durable-work.md).
`client.answer()` settles a durable pause **and re-admits the run** in one
transaction — see [Answering a Pause](#answering-a-pause).
{% endhint %}

Install the SQLite driver with `pip install "hypergraph-py[checkpoint]"`.

{% hint style="warning" %}
**One SQLite Run Home file serves one machine.** Several processes on that
machine may share it ([several workers](#several-workers-may-share-one-run-home));
several servers may not, and neither may a network drive. This is by design: a
multi-server Postgres Run Home was dropped on 2026-12-26 to keep the Host lean.
{% endhint %}

## Owning a Host Process

Use `HostRuntime` when one application process should own the Run Home, serve
Definitions as they become known, and keep one worker alive:

```python
from hypergraph import HostRuntime

runtime = HostRuntime("./data/runs.db", deployment_version="2026.07.3")

# The Home opens here, not when HostRuntime is constructed. An unbound graph
# gets AsyncRunner; an explicit graph.with_runner(...) binding is preserved.
host = await runtime.serving(refund_graph)
receipt = await host.submit(refund_graph, {"claim_id": "c-42"})

# Additive and idempotent: the existing worker and active Runs stay in place.
await runtime.serving(triage_graph)

client = runtime.client
await runtime.close()  # stop claiming, drain active Runs, close the Home
```

`serving()` returns the same `Host` on every call. Re-serving the same
Definition identity is a no-op; a new name is added to the live worker. A
served name cannot be replaced with a structurally different Definition, or
with [other bound values](#bound-values-under-one-served-name), without closing
and creating a new runtime. Worker startup runs the ordinary
restart scan, so unfinished durable work is re-adopted without resubmission.

### Opening without blocking the event loop

`await runtime.open()` opens the Run Home and returns the runtime's
`RunHomeClient`. It starts no worker:

```python
client = await runtime.open()
```

Opening creates or migrates the database, which can take a while on a large
one or wait for another process's write. `open()` does that on a worker thread,
so an application can await it at startup and keep answering. `serving()`,
`serving_builder()`, `registering()` and `registering_builder()` open the Home
the same way when `open()` was not called first, and concurrent first calls
share one opening. A failed `open()` raises its error and can be called again.
A cancelled one waits for the thread to finish before it raises
`CancelledError`, so `close()` afterwards leaves nothing open.

`runtime.client` stays the synchronous way in, and a first access opens the
Home on the calling thread. While one of the calls above is still opening it,
a first access raises `RuntimeError`: use the client that `open()` returns.

### Registering without working

`serving()` does two things: it registers a Definition, and it makes this
process an executor. Submission is graph-first, so a process that wants its
work run **somewhere else** still has to hold the Definition it submits
against — and now that a Home admits several workers, `serving()` would make
every such submitter an executor of everything it submits.

`registering()` is the other half on its own:

```python
host = await client_runtime.registering(refund_graph)   # no worker starts
receipt = await host.submit(refund_graph, {"claim_id": "c-42"},
                            builder=("refunds", {"region": "eu"}))
```

`registering_builder(key, builder)` is the constructor mirror. Calling
`serving()` afterwards arms the worker over the same registrations, which is
how a process decides to run the work itself after finding out nobody else
will — typically after `NoServingWorkerError` said so at submit.

`serving_builder(key, builder)` is ready on return: it waits until this
worker's constructor key is visible in the Run Home's live coverage. A client
process may submit that builder address immediately after the call completes;
it does not need to poll for worker startup.

`worker_id=` names the worker this runtime starts. The default is a fresh
per-process name, which is right for a throwaway process and wrong for a
supervised one: a restart under a new name is a stranger to its own
outstanding claims and waits out their lease instead of reclaiming them at
once. Name a supervised deployment after the DEPLOYMENT. A name belongs to
[one live worker at a time](#one-live-worker-per-name).

`max_active_runs=` declares [Host work admission](#host-work-admission) for
the Home this runtime opens, so a process that lets the runtime own the Home
does not need a cap-writer at boot:

```python
runtime = HostRuntime(
    "./data/runs.db",
    deployment_version="2026.09.1",
    worker_id="worker-api",
    max_active_runs=4,    # this deployment executes 4 Runs at once
)
```

It carries `open()`'s rule exactly: passing it **writes through** (an explicit
`None` sets unlimited), and omitting it **adopts whatever the store already
holds** — so a restart that names no cap never clobbers one an operator tuned,
while a restart that names one re-asserts it, which is the point of declaring
it in code. Over-limit work is not rejected; it waits in claim order as
`ADMISSION_LIMITED`. A cap that is not a positive int or `None` is refused by
`HostRuntime(...)` itself, not later by the first `serving()` call.

`max_admission_units=` declares the weighted budget beside it, by the same
rules: written through when passed, cleared by `None`, adopted when omitted,
and refused at construction when it is not a positive int or `None`.

`client` is the runtime's `RunHomeClient` and is also lazy: accessing it before
`serving()` opens the Home for detached reads without starting a worker. If the
worker task exits with an exception, the next `serving()`, `client`, or
`close()` call raises `RuntimeError` with that exception as its cause rather
than silently starting a replacement. A later call may start the worker again.

`close()` is idempotent. It stops new claims, uses the Host's bounded drain,
and closes the Home; queued submissions remain persisted for the next process.
The same runtime may be used again after closing, which lazily reopens it.

### Rebuilding a ref from a stored id

A `RunRef`/`BatchRef` is an inert pair: the Run Home uri plus an id. An
application usually persists only the id — the half a person recognises — and
then needs the uri back to read against it later. `runtime.uri` and
`client.home_uri` are that string, read-only on both:

```python
runtime = HostRuntime("./data/runs.db", deployment_version="2026.09.1")

runtime.uri                  # "data/runs.db" — no Home is opened by reading it
runtime.client.home_uri      # the same string, once the Home is open

ref = BatchRef(home=runtime.uri, batch_id=stored_batch_id)
view = await runtime.client.get(ref)   # None if this Home never saw that Batch
```

`runtime.uri == runtime.client.home_uri == receipt.run_ref.home` always, before
and after the lazy open — so a process that owns its Run Home no longer has to
keep the location in a second place of its own. The property reports the
location exactly as the Home does, `":memory:"` included; it does not
canonicalise or validate anything. `RunHomeClient(home).home_uri` is
`home.uri`, for a client opened without a runtime.

## Observing Durable Execution

A durable Run is executed by a runner the library built, so an application
cannot pass `event_processors=` to the `run()` call the way it does in
process. `event_processors=` on `HostRuntime` (and on `serve()`) is that seam:

```python
from hypergraph.events.otel import OpenTelemetryProcessor

runtime = HostRuntime(
    "./data/runs.db",
    deployment_version="2026.07.3",
    event_processors=[OpenTelemetryProcessor(enrich_openinference=True)],
)
```

Every durable Run this worker executes gets these processors — whichever
Definition it belongs to, and whichever runner that Definition carries, since
they are added at execution rather than baked into one runner. They arrive
ahead of the worker's own per-Run preview processor, matching the
carried-before-call-site order used everywhere else.

One instance is shared across concurrent Runs, so a processor must be safe to
use that way. Dispatch is best-effort: a processor that raises is logged and
cannot break the Run, the preview bus, or `watch()`. Passing nothing is the
default and changes nothing. A bare processor where a sequence is expected
raises `TypeError` at construction.

## Serving Definitions

Bind each root graph to its runner, then `serve()` the Definitions against
one Run Home:

```python
from hypergraph import AsyncRunner, SyncRunner, serve, RunHome

triage = triage_graph.with_runner(SyncRunner())     # Graph.with_runner: root binding
refund = refund_graph.with_runner(AsyncRunner())

host = serve(refund, triage,
             home=RunHome.open("file:./runs.db"),
             deployment_version="2026.07.3")
```

`serve()` clones each bound runner onto the Home's checkpointer via
`runner.with_checkpointer(...)` — the runner instance you passed is never
mutated, and the clone's nested-graph executors are rebuilt against the
clone so GraphNode child workflows persist to the same Run Home. Every
graph must have a `name` and a bound runner (readable back via the
read-only `graph.bound_runner` property); a runner without checkpoint/event
capability (for example `DaftRunner`) fails loudly at construction.

## Definition Identity and `accepts=`

Every submission pins the complete Definition identity as a typed
`DefinitionId(name, deployment_version, structural_hash)` value (ADR 0007);
it travels with the submission and shows up on `RunView.definition_id`.

A worker claims a submission only when its pinned identity matches a served
Definition exactly, or matches a prior identity the deployment explicitly
declares with `accepts=`:

```python
from hypergraph import DefinitionId

host = serve(ingest, home=RunHome.open("file:./runs.db"),
             deployment_version="2026.07.3",
             accepts=(DefinitionId("ingest", "2026.06.1", "44de…"),))
#            → this worker now drains runs parked under the old identity
```

**A narrowed graph is a different Definition.** `select()` and
`with_entrypoint()` change what a run produces and what it executes, and a
worker executes the *served* graph object — so the identity a submission pins
folds the narrowing in:

```python
full = Graph([cheap, costly], name="pipeline").with_runner(AsyncRunner())
host = serve(full, home=home, deployment_version="v1")

await host.submit(full.with_entrypoint("costly"), {"cheap": 2})
# UnservedGraphError: ... this Graph has <hash>, because it is narrowed by
# with_entrypoint('costly') and the served one is not. Narrowing is part of
# Definition identity: a worker executes the SERVED graph object, so a
# narrowing this host never saw would be discarded silently.
#
# How to fix: serve the narrowed graph as its own Definition —
# serve(graph.with_entrypoint('costly'), ..., home=home) — or drop the
# with_entrypoint('costly') at the submit call site.

host = serve(full.with_entrypoint("costly"), home=home, deployment_version="v1")
await host.submit(full.with_entrypoint("costly"), {"cheap": 2})   # accepted; `cheap` never runs
```

The refusal names **both** narrowings, so a host that serves one narrowing
and is handed another is told what it actually serves rather than advised to
drop a modifier that would still not match.

A graph carrying neither modifier pins `graph.structural_hash` byte for
byte, so nothing already submitted moves. Configuration that changes no
structure and no active node set is *not* identity: `with_runner()` and
`with_provider_limit()` are excluded, and so is `bind()` — a bound value
pre-fills an input, and which values belong in a recipe fingerprint is
a separate question.

### Bound values under one served name

Because `bind()` is not identity, two graphs that differ only in what they bind
resolve to the same served Definition, and its Runs use the values of the graph
that was served first. So a graph that binds **other** values under a served
name is refused with `ValueError`, naming the inputs that differ: by
`serving()`, `registering()` and `host.add_definition()`, and by `submit()` and
`submit_batch()`. Give each setup its own graph name. A submitted graph that
leaves those inputs unbound is accepted and takes the served values.

Bound values are compared by content, including arrays and tables, and a
component by what its `cache_key()` or `_config()` reports. Two separate objects
that report nothing (a client, a store) cannot be compared: the served one stays
in use and a `UserWarning` names the input. Define `cache_key()` on the
component to settle it.

### Computing the pinned hash

`definition_struct_hash(graph)` is the hash a Definition pins — the value
that must appear in an `accepts=` entry, and the value stored on every
submission (`RunView.definition_id.structural_hash`):

```python
from hypergraph.host import definition_struct_hash

definition_struct_hash(full) == full.structural_hash                   # True — not narrowed
definition_struct_hash(full.select("costly")) == full.structural_hash  # False
```

Use it whenever you need the identity of a graph you hold *without* a Host:
building an `accepts=` declaration, or matching rows you read out of an
existing Run Home.

Without a matching declaration the worker refuses the submission: it stays
persisted and unclaimed, its view reports
`WaitingCondition.VERSION_INCOMPATIBLE`, and the worker logs a warning
naming the pinned identity it cannot serve. Every `accepts=` entry must be
a `DefinitionId` (anything else is a `TypeError` at `serve()`), and each
entry is validated structurally at `serve()` time: it must name a
Definition this host serves and its structural hash must equal that
Definition's pinned hash — `definition_struct_hash(graph)`, which for a
narrowed graph is **not** `graph.structural_hash` — and anything else is a
`ValueError`, because an undrainable declaration would park submissions
forever (ADR 0007).

### Upgrading: hosts that serve a narrowed graph

Before narrowing became identity-bearing, a host serving
`graph.select(...)` or `graph.with_entrypoint(...)` pinned the *unnarrowed*
`graph.structural_hash`. After upgrading, the same code serving the same
object pins `definition_struct_hash(graph)` — a different value — so
submissions already stored under the old hash no longer match:

```python
view = await client.get(ref)
view.waiting      # WaitingCondition.VERSION_INCOMPATIBLE — parked, never lost
```

Only hosts that serve a **narrowed** graph are affected; an unnarrowed
Definition's hash is unchanged, so its stored work keeps draining. If yours
serves one:

- **Drain (or stop) the queue before upgrading.** Nothing parks, and there is
  nothing to migrate.
- **Already parked, and the narrowing is a `select()`?** Serve the
  *unnarrowed* graph — its identity is still the old hash — from a worker
  deployment of its own, and the backlog drains there; retire that deployment
  once it is empty. A selection takes the same inputs the whole graph takes,
  so the stored inputs still fit (check that they satisfy every *required*
  input: a selection that narrowed the input surface leaves the unnarrowed
  run short of one). Be deliberate: those runs execute unnarrowed, which is
  more than the old host ran, because the old pinned hash could not tell the
  two apart — that is the bug being fixed.
- **Already parked, and the narrowing is a `with_entrypoint()`?** There is no
  drain: that backlog's stored inputs are mid-graph values, which the
  unnarrowed Definition refuses (`Providing values for internal parameters:
  ['cheap']`). Stop and resubmit.
- **Stop them and resubmit** against the narrowed Definition with a new
  `workflow_id` and the same inputs — always available, and the only path
  that runs exactly what the narrowing says.

`accepts=` cannot bridge the two, and neither can `host.fork(into=…)`: both
require structural compatibility, because seeding history from recorded
checkpoints means the structures have to agree (ADR 0007).

## Serving Builders: work that travels as data

`serve()` registers Definition **instances** — graph objects this process
holds in memory. That is enough when the process that configures the work is
also the one that runs it. It is not enough when they differ: a submission
pins its `DefinitionId` and its inputs, never a way to *rebuild* the graph,
so a worker that never saw the configuration cannot construct it.

`serve_builder()` registers **constructors** beside those instances:

```python
def review_graph(args):                       # args arrive as JSON on the row
    return build_review(kind=args["kind"], corpus=args["corpus"]).with_runner(AsyncRunner())

host = serve(home=RunHome.open("file:./runs.db"),           # no graphs required
             builders={"review.retrieval": review_graph})
host.serve_builder("review.generation", generation_graph)   # or one at a time
```

A submission then carries that address alongside its pinned identity:

```python
receipt = await host.submit(
    graph, {"case_id": "c-42"},
    builder=("review.retrieval", {"kind": "retrieval", "corpus": "protocols"}),
)
```

Any process that registered `"review.retrieval"` can claim that row, call the
builder with the recorded arguments, and execute it. This is Celery's task
registry and Temporal's workflow types, in the Run Home: the wire carries a
name plus arguments, and each worker resolves the name locally.

Three properties are worth stating plainly:

- **The pinned identity still decides what runs.** The built Definition is
  compared to the identity the submission pinned. A mismatch raises
  `BuilderIdentityError` at submit and dead-letters at claim
  (`builder_identity_mismatch`); it never executes. Registering a builder
  grants no authority to change what a submission means — changed topology is
  a `fork`, not a substitution.
- **A builder is called once per address.** Construction is memoized on
  `(key, arguments)`, so a 500-item Batch builds its Definition once.
- **`builder=` is not part of the dedup fingerprint.** A duplicate
  resubmission returns the stored receipt and never rewrites the address the
  row was accepted with — and for the same reason, a
  [`rerun()`](#rerun-repeat-settled-work) copies it onto the repeat: the
  address is part of what the submission asserts, not a detail of the call
  that made it.

Submitting a builder address nothing can resolve raises
`NoServingWorkerError` at the call site. "Nothing" means neither this
process's registry nor any worker with a fresh pulse in `host_workers` — the
durable registry each `work_forever()` writes at startup, refreshes while it
runs, and withdraws on a clean exit. Recording a builder address means *some
process will rebuild this*, so an address nobody answers to is caught before
400 rows exist rather than found hours later as a queue with no executor.

## Dead Letters: work that will never start

A submission is dead-lettered when nothing would change by trying again —
either nothing alive can execute it, or the Definition that owns it was
handed the work and refused to start it. Both used to be silent stalls; a
dead letter is the settled, named exit for them.

An unclaimable submission has two very different futures, and the Run Home
distinguishes them instead of parking both in silence.

If something alive serves the pinned Definition **name** — this worker at a
different version, or another worker outright — the submission parks as
before: `compat_state='incompatible'`,
`WaitingCondition.VERSION_INCOMPATIBLE`, drainable by an `accepts=`
declaration. That is a rolling deployment, and the work is waiting.

If *nothing* alive answers to that name, and no live builder registers its
key, the submission is retired as a **dead letter**:

- `state='dead_letter'`, which is settled — so `watch()` ends, and a Batch
  containing it reaches `settled` instead of hanging on it forever;
- a durable `dead_lettered` run update carrying the reason, so a detached
  reader learns it from the stream alone;
- `child_settled` on its Batch with outcome `dead_letter`, counted in its own
  `BatchView.counts` bucket;
- `WaitingCondition.DEAD_LETTER` on the view, and on `RunReadModel` a
  `failed` badge with `condition="dead_letter"` plus the exact
  `dead_letter_reason`;
- revivable with `client.rerun()`, exactly like recovery-exhausted work —
  deploy something that can run it, then rerun.

| `dead_letter_reason` | What to do about it |
|---|---|
| `unserved_identity` | Nothing serves that Definition name. Serve it where the work should run. |
| `builder_missing` | The row names a builder key nothing registered. Register it on the worker. |
| `builder_identity_mismatch` | A registered builder produced a different Definition than the pinned one. Reconcile the builder, or `fork` deliberately. |
| `builder_failed` | The builder raised. Fix the constructor; the exception type is on the durable fact. |
| `start_refused` | The Definition was here and refused to start this submission — the stored inputs are not its boundary inputs, or a restore-time check rejected them. Correct the cause, then `client.rerun()`. |

`start_refused` is the one reason that is not about deployment. The worker
claimed the submission, called the Definition's runner, and the call raised
before any `runs` row existed: nothing executed and nothing was recorded.

It is reserved for refusals a retry is **guaranteed** to reproduce —
boundary-input validation (`ValueError`, `MissingInputError`),
`IncompatibleRunnerError`, and the lineage and restore guards
(`GraphChangedError`, `RetryPolicyChangedError`, `WorkflowAlreadyCompletedError`,
`WorkflowStoppedError`, `CompactedRetentionError`, `CheckpointCoercionError`,
`InputOverrideRequiresForkError`). Each is a pure function of what is stored and
served — the inputs, the recorded history, the Definition's graph and policies,
that graph's bound runner — and a re-adoption can change none of them, so it
could only repeat the refusal while holding an admission slot. The exception
type is on the durable fact (`error`) and the full traceback is in a worker
`WARNING`.

**The same refusal on a resume is a failed Run, not a dead letter.** When an
earlier attempt already left a `runs` row — the process died, or the Run was
answered after a pause — and the resume is refused, for example with
`RetryPolicyChangedError` after a deploy changed a node's retry policy, no node
runs and the Run settles `FAILED`. Its last `status` update carries
`reason: "resume_refused"` and the exception type as `error`. The admission slot
is released, `watch()` ends, and a Batch waiting on the Run settles. A Run that
had already settled keeps its outcome. `client.rerun(ref)` revives a refused Run
under a new id, reusing the steps it committed, and is free to run under the new
policy.

Two neighbouring cases are deliberately **not** dead letters:

- a raise before the first `runs` row that is anything else — a locked
  store, a dropped connection — says nothing about the work, so it keeps
  exactly the path it had before: the row stays `claimed` by the worker
  that took it, which goes on renewing its lease, and it is re-adopted only
  once that worker stops renewing (it exits, or it loses the lease), under
  the pinned `recovery_cap` brake's budget. A live worker does not release
  a claim it failed to start — unchanged here, and tracked separately;
- a raise *after this attempt* started the Run, for the same reason one step
  later: the attempt committed something, so the submission stays claimed and
  is recovered the same way.

Those two are what `host.worker_errors` collects: the exception of every
execution that ended with its submission still claimed, each also logged at
`ERROR` with its traceback. A refusal is handled, so it is not in that list.

A tolerance trip deliberately does **not** count dead letters as failures —
including `start_refused`, where the work arguably did fail. One rule for the
whole dead-letter class is the deliberate choice: the child settles either
way, which is what a Batch waiting on it needs, and tripping would relabel
the remaining items "unstarted" and bury the reason they really have.

## Submitting a Run

```python
receipt = await host.submit(refund, {"claim_id": "c-42"},
                            workflow_id="refund-c-42")
receipt.run_ref        # RunRef — inert, JSON-serializable address
receipt.duplicate      # True when an identical nonterminal submission existed
```

Submission is **graph-first**: you pass the `Graph` object you served, not a
Definition-name string. The Host resolves it by the graph's own pinned
identity — its `name` **and** its `structural_hash` — so the code you hold a
reference to is the code that runs. A graph this host does not serve, or one
whose structure has drifted from the served Definition, raises
`UnservedGraphError` at the call site instead of being accepted and parked;
a bare string raises `TypeError`. The same rule covers `submit_batch()` and
`fork(..., into=graph)`. A graph narrowed by `select()` or
`with_entrypoint()` is a Definition of its own — see [Definition Identity and
`accepts=`](#definition-identity-and-accepts).

`values` are checked against that Definition's **boundary inputs** at accept
time, the same check `submit_batch()` applies per item: a key the served
graph does not take (a mid-graph parameter, a typo) or a missing required
input raises `ValueError` naming the expected fields, and nothing is
accepted. Stored values are immutable, so a refusal the Definition would
raise at execution time is a [`start_refused` dead letter](#dead-letters-work-that-will-never-start)
with nobody left to correct it. `fork()`, `client.rerun()` and the recovery
paths do not re-check: they replay values a door already accepted.

The submission commits to the Run Home **before** any execution: process
loss after `submit()` returns cannot erase durable intent. Each submission
also records a **start fingerprint** over the pinned `DefinitionId`, the
normalized inputs, and the requested `start_at`. Resubmitting the same
`workflow_id`:

- **fingerprint-identical and nonterminal** → returns the existing receipt
  with `duplicate=True` (webhook-style retries are safe; nothing new is
  written);
- **fingerprint mismatch** (different identity, inputs, or `start_at`) →
  `WorkflowIdConflictError`;
- **terminal history** → `AlreadyTerminalError`, whether or not the
  fingerprint matches. Completed history never changes identity; use
  `client.rerun()` to repeat a settled run.

Host submissions, Batches, and **host-less runs share one `workflow_id`
namespace**. A Run Home is also an ordinary checkpointer, so a run may exist
with no submission behind it — executed directly against the store (Tier 0).
The host holds no pinned identity or fingerprint for such a run, so it can
never adopt or dedupe into it: reusing that id raises `AlreadyTerminalError`
when the host-less run is terminal and `WorkflowIdConflictError` while it is
still running. The same check covers a Batch's `workflow_id` and every
generated child id (`<batch workflow_id>:<item key>`).

`host.submit_sync(...)` is the synchronous mirror.

### One live run per subject

`workflow_id` names the **submission**. `exclusive_key` names the **subject**
the submission is about, and at most one **live** run may hold one:

```python
receipt = await host.submit(
    review_graph,
    {"document_id": document_id},
    exclusive_key=f"review:{document_id}",   # one live review per document
)
receipt.duplicate        # True when a live run already held the key
receipt.workflow_id      # that live run's id — not the one this call minted
```

This is the "make sure exactly one of these is running" ask, and it replaces
deriving ids from the subject plus an ordinal and scanning the run list
first. The key is looked up inside the same acceptance transaction as every
other identity decision, and a partial unique index over the live submission
states backs it — so two doors **submitting** (or rerunning) under ids from
different series cannot both be live for one subject, and no caller needs a
pre-submit scan. [`host.fork()`](#fork-migrate-to-new-code) is outside that
rule by design: a fork migrates existing work to a different Definition
identity rather than submitting new work about the subject, so the forked run
claims no key — claiming one would make every fork collide with the very run
it is migrating.

- **a live run holds the key** → nothing is written and that run's receipt
  comes back with `duplicate=True`, exactly like `workflow_id` dedup;
- **the caller's values differ from the holder's** → `WorkflowIdConflictError`
  naming the key, the holder, and which aspect differs. Adopting would
  silently discard what this caller asked for, so it refuses instead;
- **the holder has settled** (finished, recovery-exhausted, dead-lettered) →
  the key is free and the next submission starts a **new** run. The
  constraint is one *live* run per key, not one run ever.

A submission's subject is fixed at acceptance. Resubmitting a known
`workflow_id` with a **different** `exclusive_key` is therefore
`WorkflowIdConflictError` with `aspect="exclusive_key"`, not a dedupe that
drops the key — the key is not part of the start fingerprint, so nothing
else would have caught it.

[`client.rerun()`](#rerun-repeat-settled-work) carries the source's key onto the
repeat: a repeat is about the same subject, so it inherits that subject's
rule instead of escaping it. Settled work has already released the key, so
the ordinary rerun is simply accepted; if something else has taken the key
since, the repeat collides at acceptance like any other submission.

Find the holder with [`client.list(RunQuery(key=...))`](#listing-runs). The
key is not part of the start fingerprint.

`submit_batch()` deliberately does **not** accept `exclusive_key` (passing it
is a `TypeError`): a Batch already has an exclusive identity — its required
`workflow_id`, unique in the manifest table — and its children are identified
by the manifest's item keys.

`submit()` also accepts `start_at` (a `datetime` or ISO string) for a
one-shot delayed start — no external timer service — see
[Delayed Start](#delayed-start).

`submit()` also accepts `recovery_cap` (default `3`): how many progressless
crash re-adoptions park the run as recovery-exhausted instead of resuming
it — see [Crash Recovery and the Recovery Brake](#crash-recovery-and-the-recovery-brake).
It is a recovery budget, not an identity fact, so it is **not** part of the
start fingerprint: an identical resubmission with a different cap dedupes and
keeps the first cap. The cap must be an `int >= 0` (`0` brakes on the first
progressless re-adoption).

`RunRef` carries identity only — `home` and `run_id`, plus
`to_dict()`/`from_dict()`. It has no status, result, or control methods and
is never a durable handle: live control stays process-local (ADR 0004).

## Submitting a Batch

A durable Batch is an **immutable manifest** of unique logical item keys,
each mapped to one independent child Run with its own pinned inputs (PRD
0019) — never a durable parent `MapResult`:

```python
from hypergraph import BatchTolerance

receipt = await host.submit_batch(
    ingest,                                    # the served Graph object
    {"work_item_id": ["protocol-17", "protocol-18"], "reviewer": "ops"},
    map_over="work_item_id",                   # which inputs expand per item
    identity="work_item_id",                   # which expanded input names the item
    workflow_id="batch-drop-42",
    tolerance=BatchTolerance(max_failed=2, max_failed_percent=25),  # optional
)
receipt.batch_ref          # BatchRef — inert, JSON-serializable address
receipt.duplicate          # True when an identical nonterminal Batch existed
```

Callers that already hold per-item records can submit them without
transposing into parallel collections. Persisted inputs remain plain mappings:

```python
receipt = await host.submit_batch(
    ingest,
    [
        {"case_label": "station-a", "pdf_uri": "papers/17.pdf", "page_count": 8},
        {"case_label": "station-b", "pdf_uri": "papers/18.pdf", "page_count": 5},
    ],
    identity="case_label",
    admission_cost="page_count",
    workflow_id="batch-drop-43",
)
```

Every item field except the identity must be a graph boundary input, every
required boundary input must be present, and the resulting mapping must be
JSON-serializable. A manifest-only identity such as `case_label` above is
removed from each child's pinned inputs, so the graph never sees it. These
checks and identity validation all happen before acceptance.

`admission_cost` optionally names a positive-integer item field. The Host
validates and freezes that cost on each child submission; reruns preserve
the stored accounting. When omitted, every child costs one unit.

`submit_batch` speaks the same **input-expansion vocabulary as runner map**
— `values` plus `map_over` (one name or a sequence) and `map_mode`
(`"zip"`, the default, or `"product"`) — and then **freezes** the expansion
into the immutable manifest. Names not in `map_over` are broadcast to every
item, exactly as in `runner.map(...)`. Two knobs runner map has are
deliberately absent: durable concurrency comes from
[Host work admission](#host-work-admission), not a per-call
`max_concurrency`, and durable failure policy comes from `tolerance`, not
`error_handling`.

`identity` names one **expanded** field whose value is the logical item key —
the identity every count, outcome, and durable fact is reported under. It
must be a name in `map_over` for runner-shaped values, but it does not need
to be a graph input. A manifest-only identity is retained as the manifest
key and omitted from child Run inputs. Each identity value must be a
JSON-safe scalar (a non-empty `str`, or an `int`), unique across the
manifest; missing, empty, non-scalar (including `bool`, `float`, and `None`),
or duplicate keys raise `ItemKeyError` before anything is written. A key
containing `/` raises `ItemKeyError` too: the key composes this item's child
workflow id, where `/` is reserved for hierarchy, so accepting it would
accept an item no worker could ever claim. It is refused rather than escaped
— an escaped key would read back differently in every keyed outcome. The
same rule applies to `workflow_id` itself on both `submit` and `submit_batch`
(a `ValueError`), since every child id is composed from it. Expanding
to zero items is a `ValueError` — an empty Batch is not a Batch.

**One transaction** persists all of it — the manifest row (Definition
identity, item keys with pinned inputs, the tolerance declaration, the
start intent), one child submission per item key (child workflow id
`<workflow_id>:<item_key>`), and the `manifest` fact at per-Batch durable
sequence `bseq=1`. A kill anywhere inside acceptance leaves the Batch fully
absent, never half-accepted. Expansion order is the manifest order used for
keyed outcomes.

There is deliberately no `host.map()`. Two new-work verbs cover durable
submission — `submit` for one Run, `submit_batch` for many — and a `map`
verb would promise an immediate `MapResult` while a durable Batch returns a
receipt for work that has not started yet.

Children are **ordinary Runs**: they flow through the same
claim/execute/stop/recovery machinery as submitted runs — each gets a
`RunView`, a run-level `watch`, durable stop, and crash recovery — with
their Batch membership recorded. `host.submit_batch_sync(...)` is the
synchronous mirror.

Dedup mirrors `submit`, over a start fingerprint covering the pinned
Definition identity, the normalized manifest, the pinned tolerance,
`start_at`. Resubmitting the same `workflow_id`:

- **fingerprint-identical and nonterminal** → the existing receipt with
  `duplicate=True`, naming the same `BatchRef`;
- **fingerprint mismatch** (different identity, items, tolerance, or
  `start_at`) → `WorkflowIdConflictError`;
- **fully settled Batch** → `AlreadyTerminalError`, whether or not the
  fingerprint matches.

Run and Batch workflow ids share one namespace: reusing an id owned by a
plain run submission (or a run id owned by a Batch) is a conflict too — and
so is one already owned by a host-less run, for the Batch id and for every
generated child id alike.

`BatchTolerance(max_failed=…, max_failed_percent=…)` pins optional failure
thresholds into the manifest at acceptance — never `serve()` configuration
— and is part of the dedup fingerprint. At least one threshold must be set;
`max_failed` is an `int >= 0`, `max_failed_percent` a whole `int` between 0
and 100 whose denominator is the fixed manifest item count. See
[Failure tolerance](#failure-tolerance-and-the-trip) for what happens when
one is exceeded.

`BatchSubmitReceipt` mirrors `SubmitReceipt` (inert, with `batch_ref`,
`workflow_id`, `duplicate`). `BatchRef` mirrors `RunRef`: identity only
(`home`, `batch_id`, plus `to_dict()`/`from_dict()`), no live methods,
never a durable handle.

## Inspecting and Watching a Batch

The same client verbs accept a `BatchRef`:

```python
view = await client.get(receipt.batch_ref)   # BatchView: keyed persisted facts
view.counts          # every manifest item in exactly one bucket:
                     # {"completed": 1, "failed": 0, "active": 0, "paused": 1,
                     #  "queued": 1, "unstarted": 0, "abandoned": 0, ...}
                     # — all keys always present
view.items           # item key -> BatchItemView (per-item truth, below)
view.outcomes        # item key -> terminal status ("completed" / "failed" /
                     # ...) for settled children, None while in flight
view.unstarted_items # item keys whose child never executed — never
                     # invented results
view.abandoned_items # item keys whose child HAD started when a tolerance
                     # trip closed admission — reconcile before rerunning
view.settled         # True when no child is active, paused, or queued
view.tolerance_tripped  # True once a pinned tolerance was exceeded
view.retry_of        # source batch_id when minted by client.rerun(batch_ref)
```

Counts are keyed by **logical item key**, never by completion order or
child workflow id. The terminal buckets (`completed`, `failed`, `partial`,
`stopped`) come from the child runs row; `active` is a child claimed and
executing; `paused` a child parked on a durable pause slot waiting for a
human; `queued` a child not yet started but still claimable;
`recovery_exhausted` a parked child (it counts as settled); `unstarted` a
child that finished without ever executing (stop-before-start, or a
tolerance trip that closed admission before it ran); `abandoned` a child
that HAD started when a tolerance trip closed admission.

`unstarted` and `abandoned` are separate for the same reason `active` and
`paused` are. An unstarted item ran nothing, so it is safe to rerun from
scratch. An abandoned item committed steps and may already have landed side
effects, so it is the one an operator has to reconcile first. Calling both
"unstarted" would say nothing happened when something did.

`active` and `paused` are separate buckets because they answer different
operational questions. `active` means *this item is consuming a worker right
now*; `paused` means *this item is consuming nothing and is waiting on a
person*. A paused child holds no active-Run admission slot, so a Batch of
100 items where 99 are parked on questions still lets the hundredth run
under `max_active_runs=1`.

The vocabulary stops there. There is deliberately no bucket for a document
the operator considered and chose *not* to submit — see
[what the census does not count](#what-the-census-does-not-count).

`view.items` is the per-item view — one `BatchItemView` per manifest key, so
a caller learns an item's whole situation without cross-referencing three
maps:

```python
item = view.items["protocol-17"]
item.item_key        # "protocol-17" — the logical key, not the child run id
item.run_ref         # RunRef for the child — inert, addresses client.get/answer/stop
item.workflow_id     # "<batch workflow_id>:protocol-17"
item.status          # WorkflowStatus | None — the child runs row, None before it starts
item.waiting         # WaitingCondition | None — PAUSED, QUEUED, ADMISSION_LIMITED, …
item.outcome         # terminal status once settled ("completed" / "recovery_exhausted" / …)
item.started         # False until the child has a runs row at all
```

`item.run_ref` is the address you answer or stop an individual child
through: `await client.answer(item.run_ref, pause_id=…, value=…)`.

Printing one reads as a single line — the item, where it is, and its child
run — so triaging a Batch in a REPL or notebook needs no destructuring:

```text
>>> view.items["protocol-17"]
BatchItem: protocol-17 | waiting: paused | drop-2026-07:protocol-17
```

The middle field answers "where is this item?" in priority order: a settled
`outcome` if it has one, else the `waiting` condition (the actionable
thing), else a bare running `status`, else `unstarted` — the same word
`view.unstarted_items` uses. In a notebook it renders as a panel with the
child's address; `set_display_mode("plain")` falls back to the text form.

`client.watch(batch_ref, after=cursor)` follows the whole Batch through one
gap-free per-Batch durable sequence, yielding `BatchUpdate` values with
`bseq:N` cursors. Every manifest or child-outcome change appends one
`batch_updates` row — and where a child fact and a Batch fact commit
together, they land in the same transaction.
Batch update writes are append-only and never backpressure child execution.
Durable facts are `manifest` (bseq 1), `child_settled` (a child settled for
good, with `item_key`, `workflow_id`, and `status` — a terminal status, or
`"recovery_exhausted"` when the recovery brake parked the child — plus
`error` and `node_name` when it failed, see below),
`child_paused` (a child parked on a human, with `item_key`, `workflow_id`,
`run_ref`, and the `pause_id` of the occurrence), `child_runnable` (that
child's answer settled and it is claimable again, naming the `pause_id` that
was answered), `tolerance_tripped` (carrying both `unstarted_items` and
`abandoned_items`), `child_abandoned` (a started child a trip closed
admission on, with `item_key` and `workflow_id`), `child_unstarted` (an item that ended
unstarted without the trip fact naming it — a stopped Batch's child that
never executed, or a child a crash returned to pending after the trip —
with `item_key` and `workflow_id`), and `stopped`; live previews fanned in
from child runs arrive with `update.durable is False`, repeat the last
durable cursor, and never advance it:

```python
cursor = None
async for update in client.watch(receipt.batch_ref, after=cursor):
    if update.durable:
        cursor = update.cursor             # "bseq:N" — store this
```

A failed child's `child_settled` fact also says **why**, so a reconnecting
consumer that only replays `batch_updates` from a cursor renders
`"failed: TimeoutError"` without a second read:

```python
async for update in client.watch(receipt.batch_ref):
    if update.durable and update.kind == "child_settled":
        print(update.payload["item_key"], update.payload["status"])
        # work-a81f43c129 failed
        print(update.payload.get("error"), update.payload.get("node_name"))
        # TimeoutError [HG_NODE_FAILED]: Node 'convert_pdf' raised TimeoutError.  convert_pdf
```

`error` is the same privacy-safe projection `RunFailure.error` carries — the
exception type, a stable `HG_*` code, and static wording, never raw message
text (see [errors](errors.md)) — and it is byte-identical to what
`client.result(batch_ref).items[key].failure.error` reports for that child:
one string, two readers. `node_name` appears when the step recorded one. Both
keys are **absent** (not null) for a child with no errored step behind it, and
for the two
non-run outcomes: `recovery_exhausted` is the brake parking a child rather
than a node raising, and a dead letter's reason already rides its own
`dead_lettered` run update. The read happens inside the transaction already
settling the child, so it never backpressures the child's commit path.

`child_paused` and `child_runnable` are **lifecycle** facts, not
end-of-stream facts: a child can pause, be answered, resume, and pause again
at a second interrupt, appending a new pair each time. Only `child_settled`,
`child_unstarted`, `child_abandoned`, and the trip's `unstarted_items` /
`abandoned_items` account an item for good.

A Batch watch terminates once **every manifest child is accounted** —
settled, unstarted, abandoned, or recovery-exhausted — and every committed
fact has been delivered. Stopping a Batch does **not** end its stream:
`stopped` is a durable control fact appended *before* the child stop
commands it writes, and each of those commits its own `child_unstarted`
fact afterwards. The stream accounts **every manifest item exactly once**,
so a detached watcher never has to read the view to learn an outcome:
settled children by their `child_settled` fact (parked children included),
items a tolerance trip closed admission on by the `tolerance_tripped`
payload's `unstarted_items` and `abandoned_items`, and any item that
reaches closed admission afterwards — a stopped Batch's child, or one a
crash returned to pending after the trip — by its own `child_unstarted`
fact if it never started, or `child_abandoned` if it had. `get(batch_ref)`
is still the keyed view.
Reconnecting from a stored cursor replays with no gaps and no repeats,
across process restarts, with no graph code. A `BatchRef` unknown to the
Home terminates immediately with no updates. `client.get_sync(batch_ref)`
is the synchronous mirror of `get()`.

### What the census does not count

Every bucket names an item Hypergraph **accepted**, so
`sum(view.counts.values())` is the manifest size — the work that was
submitted, never the size of the corpus that manifest was drawn from. The
count vocabulary is closed, and it has no `excluded` bucket for a document
the operator considered and deliberately did not submit.

Such an item has no pinned inputs and no child to run, so there is nothing
legal to declare in the first place: every required graph boundary input
must be present on every item, and expanding to zero items is refused
because [an empty Batch is not a Batch](#submitting-a-batch). A Batch is the
record of **accepted durable intent**, and *why* a document was held back —
operator-blocked, out of scope, already handled elsewhere — is product
policy the Host has no word for.

So the operator line that reconciles a sweep against the corpus is assembled
product-side, from the one number only the product holds:

```python
excluded = len(inventory) - len(view.items)   # len(view.items) == sum(view.counts.values())
```

On a `list_batches` row the same manifest size is already `item_count`, so a
bulk dashboard does that subtraction per sweep without opening a single
Batch. Keep each excluded key's reason beside the inventory, next to the
policy that produced it: the Batch stays the record of what was accepted,
and the product stays the record of what was considered.

## Watching Submissions Live: `hypergraph.host.watch`

The console over durable work, for **both** submit verbs. The executing
worker may be another process, so there is no event stream to fold — the
live picture derives from Run Home read models (`get_batch` / `get_run`,
`list_runs`, `client.result`, `retry_census`), O(items) reads per poll and
bounded rendering: the only per-item list drawn is the items actually
RUNNING, everything else is an exceptions-only list.

A `RunRef` from `submit` and a `BatchRef` from `submit_batch` fold into the
same picture — a lone Run is a submission of one item — so a mixed list is
one console, and a submit receipt may be passed in place of its ref.

```python
from hypergraph.host import ConsolePanel, watch_submissions

batch = await host.submit_batch(graph, values, map_over="item_id", identity="item_id")
one = await host.submit(graph, {"item_id": "a81f43"})
snapshot = await watch_submissions(host.client, [batch, one], draw=ConsolePanel())
```

- `watch_submissions(client_or_watcher, refs, *, refresh_seconds=3.0, max_watch_minutes=90.0, slow_multiple=3.0, stop_after_minutes=None, adopted=0, note="", until_submitted=None, draw=None)` — poll until every submission RESTS (settled or parked on a human; a parked item would never settle without an answer). `refs` accepts `BatchRef`, `RunRef`, or the receipts carrying them. `max_watch_minutes` stops the PICTURE and drops the poll to a heartbeat; only `stop_after_minutes` abandons the watch. `refs` is read live, so a caller still submitting passes the list it appends to plus `until_submitted`.
- `SubmissionWatcher(client)` — the fold: `await watcher.progress(ref)` returns one `SubmissionProgress` (census, per-item condition words, elapsed, durable failure evidence, and the attempt-ledger retry census). A Batch costs four read-model calls per poll; a lone Run costs three, because `get_run` carries what `get_batch` and `list_runs` split.
- `SubmissionProgress` — one submission: `ref`, `is_batch`, `definition`, `counts` (the closed `BATCH_COUNT_KEYS` vocabulary, so a Run's census merges with a Batch's), `items`, `running`, `parked`, `resting`, plus the pace: `rate` and `eta_seconds`.
- `WatchSnapshot` — every watched submission as one picture: `done/total`, merged `counts`, the bounded `running` list, `parked`, `exceptions` (failures, open gates, retried items, stragglers past `slow_multiple` × median), `resting`, and the same `rate` / `eta_seconds` folded across every submission.
- Drawing: `ConsolePanel()` renders the console frame into ONE IPython display handle (the resting frame is what a saved notebook keeps); `LogPanel(every_seconds)` logs one line; `render_snapshot(snapshot)` / `snapshot_line(snapshot)` are the pure renderers.

Not drawn: "which node is it on right now". The console reports condition,
status, elapsed, and attempt count; a page that wants the step reads
`RunReadModel.pending_nodes` (the Run's frontier, above), never a guess.
A ref this Home never accepted contributes nothing to the picture, and an
unread submission is *unknown*, never "resting".

### Throughput and ETA

`rate` (items settled per **second**) and `eta_seconds` live on
`SubmissionProgress` and fold identically onto `WatchSnapshot`, so a
notebook does not recompute items/hour from settlement timestamps:

```python
progress = await SubmissionWatcher(host.client).progress(batch)
if progress.rate is not None:
    print(f"{progress.rate * 3600:,.1f} items/h · ~{progress.eta_seconds:,.0f}s left")
```

Three rules they keep:

- **Wall clock, not per-item duration.** `rate` is settled items over the
  span the work has *occupied* — never `1 / median`, which reads one item's
  duration as the whole submission's pace and is wrong by however many
  children the admission cap runs at once.
- **`rate` is the MACHINE's pace: human thinking time never enters it.**
  An item that has **ever** been parked — still waiting, or answered eight
  hours ago — is in neither half of the rate: not in the settled count, and
  not in the span, at either edge. "Ever", not "currently", because a
  resumed item's settlement instant lands however long the person took past
  the machine's real position, and letting it back in would understate the
  achieved rate in exactly the resting frame a saved notebook keeps.
  `eta_seconds` applies that machine pace to everything unsettled except
  what is parked *right now*; an item whose answer has arrived can move on
  its own again, so it counts as work remaining. `parked` stays its own
  number.
- **`None`, never a guess.** Both are `None` until at least one item has
  settled without a person's help, over a span with width, and
  `render_snapshot` / `snapshot_line` print the pace only when both are not
  `None` — nothing beats "∞ items/h". A submission where every item passed
  through a gate reports no rate at all.

`RunReadModel.ever_paused` is the durable fact this rests on: `pause` is the
present tense and goes back to `None` the moment an answer lands, while the
Run Home keeps the answered pause slot — so the watch reads "was a person
ever involved" off the row it already had, with no extra call.

`BatchView` deliberately gains nothing here: it is a projection of durable
Batch *facts*, and a fact has no elapsed time. The pace is derived, per
poll, from timestamps the watch already reads.

## Failure Tolerance and the Trip

A pinned `BatchTolerance` **trips** when failure-equivalent children
**strictly exceed** either threshold. Both are evaluated independently, so
either one exceeded trips the Batch:

```python
tolerance=BatchTolerance(max_failed=2, max_failed_percent=25)  # over 8 items
# 2 failures → tolerated (2 is not more than 2, and 25% of 8 is exactly 2)
# 3 failures → tripped
```

The percentage denominator is always the **total logical manifest item
count pinned at acceptance** — it never shrinks to the items that happen to
have settled, so an early failure can never read as 100%.

**Failure equivalence.** A child counts toward tolerance when its run
`failed` or its submission is recovery-exhausted. Paused, queued, delayed,
admission-limited, and unstarted children never count — and neither do
`partial` or `stopped` runs.

**What a trip does**, all in the same transaction as the child fact that
caused it (so the `child_settled` and `tolerance_tripped` rows land at
consecutive `bseq` values and a reader never sees a Batch that should have
tripped but has not):

- **closes new child admission** — no pending child is claimed again, and a
  child a crash returns to pending is not re-admitted either (that refusal
  appends its own durable `child_unstarted` fact in the same transaction as
  the state flip, so the stream accounts the item too);
- **lets already-claimed children settle** — running work is never killed;
- **marks every remaining item explicitly unstarted** — named by item key,
  never a fabricated failure;
- **leaves the Batch truthfully partial** — mixed outcomes with explicit
  unstarted items, never a failed Batch and never a stopped one.

A trip is a **Batch fact, not a `WorkflowStatus`**: it appears as
`view.tolerance_tripped`, as the durable `tolerance_tripped` update (with
`failed`, `total_items`, the pinned thresholds, and the `unstarted_items`
admission closed), and nowhere in any run's status.

## Stopping a Batch

`client.stop(batch_ref, info=None)` records a **durable Batch stop**: one
transaction appends the `stopped` batch update and writes a durable stop
command for every unsettled child:

- **pending children** finish without ever executing — no runs row is
  invented; they become explicit `unstarted_items`, each recorded by its
  own `child_unstarted` Batch fact in the same transaction as the flip (the
  `stopped` fact carries only the verb and info, so this is how the stream
  names them);
- **executing children** receive the stop on the worker's next scan and
  settle cooperatively as `STOPPED`;
- **settled children** are unaffected.

```python
receipt = await client.stop(receipt.batch_ref, info={"reason": "drop recalled"})
receipt.verb          # "stop"
receipt.duplicate     # True when the Batch was already stopped
```

`BatchCommandReceipt` mirrors `CommandReceipt` (inert, with `batch_ref`,
`verb`, `duplicate`). Stopping a Batch whose children all settled raises
`AlreadyTerminalError`; an unknown `BatchRef` raises `HostError`.
`client.stop_sync(batch_ref, ...)` is the synchronous mirror.

## Inspecting and Watching

`host.client` is the one `RunHomeClient` for the Home. A client can also be
constructed directly — no graph code required — which is how a small
operator process inspects work it never submitted:

```python
from hypergraph import RunHome, RunHomeClient, WaitingCondition

client = RunHomeClient(RunHome.open("file:./runs.db"))

view = await client.get(receipt.run_ref)   # RunView: persisted facts
view.status                                # WorkflowStatus | None
view.waiting                               # WaitingCondition | None (typed,
                                           # never a WorkflowStatus)

cursor = None
async for update in client.watch(receipt.run_ref, after=cursor):
    if update.durable:
        cursor = update.cursor             # "seq:N" — store this
```

Every committed Run fact carries a monotonic per-Run durable sequence.
`watch(ref, after=cursor)` replays every fact after the cursor in order — no
gaps, no repeats, safe across process restarts — then tails live previews.
Previews arrive with `update.durable is False`, repeat the last durable
cursor, and **never advance it**; store cursors from durable updates only.
A `ref` unknown to the Home (neither a submission nor a runs row)
terminates immediately with no updates — matching `get()`'s honest `None`
— instead of polling forever. `get_sync()` is the synchronous mirror of
`get()`.

### What the kinds are

`update.kind` names the fact, and `update.durable` says who may have written it.

A **durable** update is either a framework fact — the closed vocabulary
`submitted`, `run_started`, `step`, `status`, `command`, `answer`,
`recovery_exhausted`, `dead_lettered`, `run_reset` — or a fact a **node** wrote
through [`ctx.record(kind, payload)`](nodes.md#nodecontext), which is any other
name. A **non-durable** update is a live preview, and its `kind` is the class
name of the event behind it (`StreamingChunkEvent`, `NodeStartEvent`, …) — never
a node's vocabulary, and never a framework fact. So `update.durable` is the check
that separates the two worlds; `kind` separates framework from node inside the
durable one:

```python
@node(output_name="answer")
async def agent_turn(prompt: str, ctx: NodeContext) -> str:
    ctx.record("tool_call", {"name": "search", "args": {"q": prompt}})
    ...

async for update in client.watch(run_ref):
    if update.durable and update.kind == "tool_call":
        show_tool_call(update.payload)
```

Node facts share the run's one gap-free sequence with host facts, so they
replay in the order they happened, they arrive for a watcher that connects
after the node finished, and each one commits on its own. A node may not
borrow a framework kind — `ctx.record("step", …)` raises
[`ReservedFactKindError`](#errors) — so a consumer switching on `kind` can
trust that `step` means what this page says it means.

### Waiting for work to stop moving

`watch(ref, until=...)` chooses which arrival ends the stream:

```python
async for update in client.watch(batch_ref, until="resting"):
    ...   # ends when nothing is running or queued — even if a gate is open
```

- `"settled"` (default) — a run ends at a terminal status; a Batch ends once
  every manifest child is accounted (settled, unstarted, or
  recovery-exhausted).
- `"resting"` — also ends when the only thing left is **parked on a person**.

A durable interrupt is a human gate, and a gate never answers itself: under
`"settled"` one paused child holds the stream open for as long as nobody
looks at it. An operator following many sweeps needs "nothing is running or
queued" to be a reachable state, not a promise the work will finish.

`"resting"` truncates the *wait*, never the facts — `child_paused` commits in
the same transaction as the pause it reports, so it is already delivered when
the stream ends — and it invents no outcome: a parked child is still not
settled, and watching again from the stored cursor resumes exactly where the
resting stream stopped. `BatchView.resting` is the same predicate for a
caller that polls instead of watching.

`WaitingCondition` is a closed enum — `QUEUED`, `SCHEDULED`, `PAUSED`,
`VERSION_INCOMPATIBLE`, `ADMISSION_LIMITED`, `RECOVERY_EXHAUSTED`,
`DEAD_LETTER` — so waiting work never looks alike and callers branch on
typed values. `waiting`
is `None` while a Run executes or is terminal — including while a running
Run is queued behind a [provider permit](#provider-resource-admission),
which is execution, not waiting.

### Following one ref to its arrival

`watch` streams the facts along the way. A caller that wants the **outcome** —
a test asserting a Batch finished, a notebook cell that submits and then reads
results, a load simulation that must fail loudly rather than hang — asks for
the view the work arrived at:

```python
view = await client.follow(batch_ref, deadline=30)          # BatchView
assert view.settled

view = await client.follow(run_ref, until="resting", deadline=30)   # RunView
```

`follow` is `watch`'s wait, not a second poll loop: the arrival rule, the
durable cursor and the preview unsubscribe are the stream's, and `until` is
the same closed two-value vocabulary with the same meaning. It returns exactly
what `get(ref)` returns — `RunView` for a `RunRef`, `BatchView` for a
`BatchRef`, and `None` for a ref this Run Home does not know, which arrives
immediately because there is nothing to wait for.

`deadline` is in **seconds**, and `None` — the default — waits as long as the
work does. Passing one turns "this must have arrived by now" into a typed
`FollowDeadlineExpired` carrying the last observed view, in its message and as
`error.view`:

```python
try:
    await client.follow(batch_ref, deadline=30)
except FollowDeadlineExpired as expired:
    expired.view.counts        # {"completed": 7, "paused": 1, "queued": 2, ...}
    expired.until              # "settled" — what it was waiting for
```

"What was it doing when it ran out" is the whole reason a deadline was set, so
it is never a bare timeout. A Batch holding one child on a human gate never
reaches `"settled"` on its own, and the fix is `until="resting"` rather than a
larger deadline.

[`watch_submissions`](#watching-submissions-live-hypergraphhostwatch) is the
other half of this surface and answers a different question: many refs at
once, drawn as a live picture, with the drawing deadline in minutes and a
`stop_after_minutes` that logs and returns the last snapshot rather than
raising. `follow` is one ref, no picture, and a refusal a test can assert on.

### Serving truthful UI read models

Products that need HTTP or UI rows should build on `RunHomeReadModel`
instead of translating `RunView` independently:

```python
from hypergraph import RunHomeReadModel, RunQuery

read = RunHomeReadModel(client)

# A framework-agnostic route is now only serialization plus a domain join.
async def list_ingest_runs(titles: dict[str, str]) -> list[dict]:
    rows = await read.list_runs(RunQuery(definition="ingest"))
    return [
        {**row.to_dict(), "title": titles[row.inputs["document_id"]]}
        for row in rows
    ]
```

`client` is any `RunHomeClient`; a process that owns its Host passes
[`HostRuntime.client`](#owning-a-host-process), which opens the Home for
detached reads without starting a worker. `list_runs` takes the same
`RunQuery` as [`client.list`](#listing-runs) and returns its rows in the
same newest-first order; the read layer never re-sorts.

Each `RunReadModel` carries a closed coarse `status` (`queued`, `running`,
`paused`, or an exact terminal `WorkflowStatus` value) and the precise Run
Home `condition` that produced it. For example, scheduled and
version-incompatible work both renders as queued while retaining
`"scheduled"` or `"version_incompatible"` as its condition. Terminal values
come from `TERMINAL_STATUS_VALUES`; they are not copied into another enum.

Rows also carry pinned inputs, acceptance/start/settlement timestamps, the
latest durable fact timestamp, and an open `PauseReadModel` when the Run is
parked on a person. The pause exposes the graph-authored question unchanged
(`ask`), its exact durable JSON `answer_schema`, and options when the answer
is option-shaped, so a new gate needs no read-surface change. `pause` is
strictly the present tense; `ever_paused` is the boolean that outlives the
answer, for readers — [throughput](#throughput-and-eta) above — that must
keep human deliberation out of a machine number.

Four more fields answer what a queue page asks of every row, each read for
the whole page in one statement, never one per Run:

```python
rows = await read.list_runs(RunQuery(definition="ingest", repeated=False))
for row in rows:
    if row.status == "running":
        print(row.workflow_id, "on", ", ".join(row.pending_nodes))   # "on read"
    elif row.runs_ahead is not None:
        print(row.workflow_id, f"{row.runs_ahead} ahead")             # "2 ahead"
    elif row.failure is not None:
        print(row.workflow_id, row.failure.public_reason or f"failed at {row.failure.node_name}")
```

- `pending_nodes` — which step the Run is on: the node boundaries its runner
  recorded as runnable before dispatching them (the durable
  [pending-node boundary](checkpointers.md#pending-node-boundaries-internal)) that have not started
  settling, in superstep then name order. It is the Run's **frontier**:
  siblings waiting behind `max_concurrency` are pending too, so render it as
  "at this step", never as proof that a node is executing this instant. A
  nested graph shows as its graph node's name. Empty until the Run starts
  and once it settles.
- `runs_ahead` — how many Runs the Home will claim before this one: its
  0-based place in [claim order](#host-work-admission) (oldest acceptance
  first) among every submission waiting to be claimed, whatever its
  Definition. `0` is next. `None` unless the Run waits in that line —
  executing, paused on a person, scheduled for later, parked and settled
  Runs have no place in it. An answered pause re-enters at its original
  acceptance time. Claim order is first come, first served, even under a
  `max_admission_units` budget, where a head that does not fit holds
  everything behind it. Only workers serving different Definitions can take
  work out of this order, because a worker skips rows it cannot run.
- `failure` — the same `RunFailure` [`client.result()`](#reading-results)
  reads, once the Run settled with an errored step. `failure.error` stays
  the type-only projection; `failure.public_reason` is the wording a person
  may see, when the exception class declared one
  ([the privacy boundary](errors.md#the-privacy-boundary)).
- `RunQuery(repeated=False)` — only the newest repeat of each Run, so a page
  shows one row per subject after a [rerun](#rerun-repeat-settled-work)
  (see [Listing Runs](#listing-runs)).

`get_batch(batch_ref)` returns a `BatchReadModel`: the existing Batch census
plus one `BatchItemReadModel.word` per manifest item. Those words come
directly from `item_condition()`, and counts come directly from `BatchView`;
the read layer does not maintain a second bucket ladder. Every model has a
`to_dict()` of JSON-safe primitives, and every async method has a `_sync`
mirror. Hypergraph intentionally does not mount an HTTP router: the core has
no web-framework dependency, and products remain responsible for
authorization and for deciding which pinned inputs or pause evidence may
cross their HTTP boundary.

`list_batches(definition=None, limit=50)` answers the question a bulk
operator asks before they hold any ref at all — *which sweeps did this Run
Home accept?*:

```python
for row in await read.list_batches(definition="ingest", limit=20):
    print(row.workflow_id, row.created_at, row.counts, row.settled)
```

Rows are `BatchSummaryReadModel`: `batch_ref`, `workflow_id`,
`definition_id`, `created_at`, `item_count`, the same `counts` census
`get_batch` reports, `settled`, `tolerance_tripped`, and `retry_of`. They
carry no per-item map on purpose — a listing stays bounded by the page, not
by the manifests in it — so open the one Batch you care about with
`get_batch(row.batch_ref)`. Ordering is newest acceptance first with
`batch_id` as the total tie-breaker, and the whole page costs a bounded
number of statements however many children it spans.

### What did the work cost?

`node_timings(definition=None, batch=None, limit=200, descend=True, run_ids=None)` folds the **durable**
timing facts the execution journal already committed — `steps.duration_ms`,
`cached`, `error`, and each Run's own `duration_ms`/`node_count`:

```python
timings = await read.node_timings(batch=receipt.batch_ref)

for node in timings.nodes:          # heaviest first
    print(node.node_name, node.executions, node.cached, node.total_seconds, node.average_ms)
```

Nothing is measured here, so the answer outlives the process that produced
it: a notebook kernel that died mid-sweep still owes its operator the cost
of the work it drove, and this is where that answer lives.

`NodeTimingsReadModel` carries three things:

| field | what it is |
| --- | --- |
| `nodes` | `NodeTimingReadModel` per node name — `executions`, `cached`, `errors`, `total_seconds`, `average_ms` — ordered heaviest first |
| `runs` | `RunTimingReadModel` per Host Run — its own wall `duration_ms`, `node_count`, `error_count`, and Batch address |
| `steps` | every `StepTimingReadModel` row, so a caller folds the same facts its own way (per document, per superstep, per hour) |

`average_ms` averages over executions that **actually ran**: a cache hit
returns in microseconds and would otherwise report a node as fast when what
really happened is that it was skipped. It is `None` when every execution
was a cache hit — an honest "nothing ran", not a zero.

The fold walks `runs.parent_run_id`, so a Host Run's nested graphs and every
item of a `map` land in the same aggregate, each step keeping its own
`workflow_id` alongside the `root_workflow_id`/`item_key` that drove it. A
join matching only `runs.id = host_submissions.workflow_id` throws exactly
that fan-out evidence away. A Run's `duration_ms` is wall time and is *not*
the sum of its nodes' — a fan-out runs its pages concurrently, so both
numbers are true and answer different questions.

`descend=False` declines that walk and reports only the steps each named Run
committed **itself** — the outer graph's own cost, fan-out aside:

```python
whole = await read.node_timings(definition="ingest")                  # pages included
outer = await read.node_timings(definition="ingest", descend=False)   # the document's own nodes
```

The selection is identical either way; only the fold narrows. The two
answers differ by the entire fan-out and neither estimates the other, so a
report quoting one should say which it read.

`run_ids` narrows the selection to the Host Runs you name, by workflow id:

```python
timings = await read.node_timings(run_ids=["claims:c-42", "claims:c-43"])
```

It combines with `definition` and `batch` (a Run must match all of them) and
applies before `limit`, so an old Run is found however many newer ones there
are; raise `limit` to name more than 200. A repeated id counts once, and an id
no submission has, a nested run's included, selects nothing. An empty sequence
asks about no Run and reads nothing. Anything but a sequence of strings is a
`TypeError`. `node_timings_sync` takes the same arguments.

That walk reaches a `HyperTable` fan-out too. A table drives its derivation
recipe with its **own** runner, so the checkpointer a nested `GraphNode`
inherits for free never reached the recipe, and the widest, most expensive
part of an ingestion left no durable cost behind. Inside a durable Run a
recipe runner that records nowhere now inherits the Run Home the outer graph
records to, and each page's recipe run lands under the Host Run that drove
it — same `root_workflow_id`, same `item_key`:

```python
timings = await read.node_timings(batch=receipt.batch_ref)
pages = [step for step in timings.steps if step.node_name == "render_page"]
pages[0].root_workflow_id        # the Host Run — an inner run has no submission of its own
```

Two boundaries hold. A table whose runner already carries a `checkpointer=`
keeps it: the product said where its recipe runs belong. And a table driven
**outside** a durable Run — a notebook calling `insert`/`sync`/`rederive`
itself — records nothing, exactly as before; inheritance belongs to the Run,
not to the table. The cost is real write volume: a page node is a step row,
and the Run Home commits every mutation synchronously, so a wide sweep buys
its per-page cost with per-page rows. That commit is also on the **data
path**: every page recipe run now writes to the Run Home synchronously while
the document is being derived, so a Run Home write failure can fail a
document that previously could not fail for that reason. Recipe runs still
carry **generated**
workflow ids rather than ids derived from the row being built; addressing
them is not supported yet.

**Is this enough to replace a stage-timing recorder?** For cost, yes: per
node, per Run, per item, `duration_ms`/`cached`/`error`, durable and readable
by a process that never loaded the graph — including the fan-out stages an
in-process recorder was usually wrapped around to catch. The one fact it
does not carry is *live*: a step row is committed when a step **finishes**,
so nothing here says which node an item is on right now. Stall detection is
[`watch_submissions`](#watching-submissions-live-hypergraphhostwatch), and it
answers at item granularity — what is running, how long it has been running,
and which items are stragglers past `slow_multiple` × median — never a
per-node guess. A recorder that only accumulated stage durations is
replaceable; one that also alerted on a *stage* running long keeps that half
here, one level coarser.

### Did anything retry?

`retry_census(run_ids=None, definition=None)` reads the durable attempt
ledger — the evidence a node's retries leave **below** the graph, where the
Run's own status never shows them:

```python
attempts = await read.retry_census(definition="ingest")
struggling = {run_id: tries for run_id, tries in attempts.items() if tries > 1}
```

The value is the **highest** attempt any one node of that Run reached, never
a sum: *"this Run needed a fourth try somewhere"* is the fact an operator
acts on. A Run appears only when a node of it was attempt-managed — a
declared `RetryPolicy` or timeout — so an absent Run never opened a series,
and a Run reported as `1` was managed and succeeded on its first invocation.

Runs are keyed by the run that **executed** the retried node, so a nested
graph's retries answer under the nested run's own id: a page's fourth try is
the page's, not silently the document's. `run_ids` narrows to a selection —
an empty sequence asks about no Run and reads nothing — and `definition`
narrows to the Host Runs one Definition has submissions for. Either way the
census costs one statement per id window, never one per Run.

Every `RunHomeReadModel` method **reads**: it issues `SELECT`s against the
Run Home the caller already opened, opens no second connection, and creates
or migrates nothing. That is what makes it safe against a store another
process owns — unlike `SqliteRunInspector`, which needs a
`SqliteCheckpointer` and therefore a schema-ensuring write on open.

## Reading Results

`client.result(ref)` answers what durable work **produced**. The worker keeps
no `RunResult`, so outputs are reconstructed from the same checkpointer rows
that back resume — no graph code, no second store.

```python
outcome = await client.result(receipt.run_ref)   # RunOutcome | None
outcome.status                                   # WorkflowStatus | None
outcome.outputs                                  # dict | None
outcome.failure                                  # RunFailure | None
outcome.to_dict()                                # JSON-safe primitives
```

Four situations a caller must tell apart, and how each reads:

| situation | `result()` | `started` | `settled` | `outputs` |
| --- | --- | --- | --- | --- |
| never submitted here | `None` | — | — | — |
| submitted, still in flight | outcome | any | `False` | `None` |
| stopped/closed before starting | outcome | `False` | `True` | `None` |
| ran and produced nothing | outcome | `True` | `True` | `{}` |

So `outputs is None` never means "produced nothing" — that is `{}`.
`settled` uses the same settled-child rule as `BatchView` and the rerun
gate, so a Run is never settled for one reader and in flight for another; a
paused Run is **not** settled, because an outstanding answer can still
change it.

Two honest caveats on `outputs`:

- They are the run's **folded step outputs**, not a projection narrowed to
  the graph's declared outputs. Narrowing needs the `Graph` object, and this
  client is graph-free by contract, so it reports every value the run's
  steps produced rather than guessing.
- They are JSON-safe because a Run Home's checkpointer defaults to
  `JsonSerializer`. A Home explicitly configured with `PickleSerializer`
  returns whatever it stored; `to_dict()` falls back to `repr` for anything
  that will not serialize.

`RunFailure` carries the **privacy-safe** projection the step persisted —
an exception type name, a stable `HG_*` code, and static wording — never
raw exception message text, which Hypergraph does not persist (see
[the privacy boundary](errors.md#the-privacy-boundary)). The real message,
type, and traceback go to the
[OpenTelemetry export](../05-how-to/observe-execution.md#exception-detail-and-redacting-it)
instead, or to a `logging` logger through the opt-in
[`FailureLogProcessor`](events.md#failurelogprocessor), so a failure is
debugged there and merely identified here.

What a product may show a person is `RunFailure.public_reason`: static
wording the exception **class** declares, stored with the failed step beside
`error` ([the privacy boundary](errors.md#the-privacy-boundary)):

```python
class ScanNeedsOcr(Exception):
    public_reason = "This scan needs OCR before it can be read."

outcome.failure.public_reason   # "This scan needs OCR before it can be read."
outcome.failure.error           # "app.ScanNeedsOcr [HG_NODE_FAILED]: Node 'read' raised app.ScanNeedsOcr."
```

It is `None` when the class declared nothing; say something generic then,
and let `node_name` say where.

A `BatchRef` reads every child at once:

```python
outcome = await client.result(receipt.batch_ref)   # BatchOutcome | None
outcome.items                                      # item_key -> RunOutcome | None
```

`items` is keyed by logical item key in **manifest order** — completion
order never changes result identity. An item whose child never executed maps
to `None`: Hypergraph does not fabricate results for work that did not run,
and that stays distinct from a child that ran and produced nothing
(`outputs == {}`). The whole Batch reads in a bounded number of statements
regardless of child count, so 100+ children stay a handful of queries.

`result_sync()` is the synchronous mirror.

## Stopping a Run

`client.stop(ref, info=None)` records a **durable stop command**: the
command row and its `command` update commit in one transaction before the
call returns, so the stop survives process loss. The worker applies it on
its next scan:

- **executing run** → the runner receives `stop(workflow_id, info=info)`;
  the run settles as `STOPPED` cooperatively (in-flight nodes finish).
- **stop landed before first execution** → the run never executes and no
  runs row is invented; the submission settles as finished.
- **run completed before the stop was observed** → the command is marked
  applied with no effect.

```python
receipt = await client.stop(receipt.run_ref, info={"reason": "user asked"})
receipt.verb          # "stop"
receipt.duplicate     # True when an unapplied stop already existed
```

- **run parked on a durable pause** → the run is not terminal, so the stop
  is accepted and waits, landing the next time that run executes.

`CommandReceipt` mirrors `SubmitReceipt`: inert, with `run_ref`, `verb`,
and `duplicate`. A second stop while one is still unapplied dedupes with
`duplicate=True` — **the first stop's `info` wins**. Stopping a run that is
already terminal at write time raises `AlreadyTerminalError`; stopping an
id unknown to the Home raises `HostError`. `client.stop_sync(...)` is the
synchronous mirror.

Like `submit()`, `stop()` accepts an optional opaque `source_ref`
(`client.stop(ref, info=..., source_ref="ops-console")`) recorded on the
command row for audit (ADR 0005 A11) and carried on the durable `command`
update so `watch()` can join a product's authenticated action to Host
history. Every surface that accepts work records it the same way —
`submit()`, `submit_batch()`, `stop()`, `schedule_answer()`, `rerun()`, and
`fork()` — so provenance survives a repeat or a migration instead of ending
at the original submission. It is **never**
authentication and **never** part of dedup: two commands differing only in
`source_ref` are the same command. The worker only delivers a stop to a run the Definition's
runner reports as live (`runner.has_active_run(workflow_id)`), so a stop
never lands on a stale or not-yet-registered execution.

## Answering a Pause

When a run pauses at an `InterruptNode`, the occurrence is persisted as a
**durable pause slot** — question, answer port, answer schema, and a unique
`pause_id` — committed with the `PAUSED` transition and never before the
paused step, so a committed `PAUSED` run always has its slot. See
[Durable Pause Slots](checkpointers.md#durable-pause-slots) for the record
itself.

Read the occurrence, then answer the one you observed:

```python
slot = await client.get_run_slot(ref)      # None when the run has no pause
slot.pause_id                              # 'refund-c-42:8:approval'
slot.question["prompt"]                    # 'Approve this refund?'
slot.answer_schema                         # {'type': 'boolean'}

settled = await client.answer(ref, pause_id=slot.pause_id, value=True)
settled.answer                             # True
settled.settled_at                         # set — the occurrence is closed
```

`answer()` returns the settled `PauseSlot` rather than a `CommandReceipt`:
unlike `stop()` — a command a worker applies later — an answer is applied
immediately, and the schema check, the compare-and-set on `pause_id`, the
resume-input write, and the durable `answer` fact all commit in one
transaction. `client.answer_sync(...)` and `client.get_run_slot_sync(...)`
are the synchronous mirrors. `answer()` takes a `RunRef` only; a Batch is
answered through its child runs.

Every answer names the occurrence it observed, so the three refusals stay
distinguishable:

| Error | Raised when |
|---|---|
| `AnswerRejectedError` | no `pause_id`, an unknown one, a run with no durable pause, a run that is not paused, or a value failing `answer_schema` |
| `PauseAlreadySettledError` | this occurrence was already answered — the first caller's value wins |
| `StalePauseError` | a later pause occurrence is current (carries `.current_pause_id`) |

All three subclass `PauseSettlementError`, which is a `HostError` — so
`except HostError` around client calls catches them like any other
durable-host refusal.

A rejected value is refused **before any write**, so the occurrence stays
open and a corrected value can still answer it. Answer-versus-stop races
resolve by commit order: an answer that commits first stands (a later stop is
still accepted and settles the run), while a stop whose terminal transition
commits first makes the answer raise `AnswerRejectedError` and leaves the
slot open.

**A parked run is in flight, not settled.** When a hosted run pauses, the
worker releases its active-Run slot but the submission is recorded as
`paused`, never `finished`: the run is nonterminal and a human decision is
outstanding. So `watch(run_ref)` and `watch(batch_ref)` keep following it, a
Batch containing a paused child reports `settled=False` with that child
counted `paused`, and `client.stop()` on a parked run is **accepted** rather
than refused as terminal. A `paused` submission is not claimable — parking
is not re-admission.

That is also why a wait loop needs
[`until="resting"`](#waiting-for-work-to-stop-moving): the run is genuinely
unfinished, so `until="settled"` is right to keep waiting — but nothing will
move until a person acts, and a caller that only wants "is anything still
running?" must be able to say so.

### Answering re-admits the run

Settlement does not just write resume input; it **makes the run runnable
again**, in the same transaction:

```python
settled = await client.answer(item.run_ref, pause_id=slot.pause_id,
                              value=DuplicateDecision.REPLACE)
# one commit: schema check → CAS on pause_id → answer + resume input →
#             run `answer` fact → Batch `child_runnable` fact →
#             submission paused → pending
```

There is no window in which an accepted answer exists but the run is still
parked, and none in which a run is re-admitted without its answer durably
stored. Process death between the two is therefore not a state the store can
hold: the answer either committed with the re-admission or neither happened,
and an idle worker picks the run up on its next scan.

The worker resumes the **same** checkpointed workflow id with **only** the
settled `{response_key: answer}` — never the pinned start inputs again, which
strict checkpoint resume would refuse as an input override
(`InputOverrideRequiresForkError`). Execution continues from the checkpoint,
so the answer can route the rest of the graph anywhere the graph allows: a
different downstream branch, a loop back to a second interrupt (which mints a
new `pause_id` and parks again), or straight to a terminal status.

Two races resolve **only by commit order**, never by wall clock:

- **answer vs stop** — an answer that commits first stands and the run
  resumes; a stop whose terminal transition commits first makes the answer
  raise `AnswerRejectedError` and leaves the slot open. Stopping a paused
  child is a *stop*, not a duplicate-resolution decision: the run settles
  `STOPPED` and the domain question stays unanswered.
- **answer vs answer** — the first commit wins with
  `PauseAlreadySettledError` for the loser, and exactly one
  `child_runnable` fact is appended, so a doubly-answered item can never
  continue twice.

{% hint style="info" %}
Tier 0 resume — `runner.run(graph, {slot.response_key: slot.answer}, workflow_id=...)`
— is unchanged, and remains how you resume a run you never submitted to a host.
{% endhint %}

## Scheduling an Answer

"If nobody approves this within 72 hours, treat it as declined" is a
**scheduled answer**: one typed value armed against one observed pause
occurrence, applied when store time reaches `due_at`.

```python
from datetime import datetime, timedelta, timezone

slot = await client.get_run_slot(ref)
receipt = await client.schedule_answer(
    ref,
    pause_id=slot.pause_id,
    value=False,                                            # checked against slot.answer_schema NOW
    due_at=datetime.now(timezone.utc) + timedelta(hours=72),
    source_ref="review-console:req-91",
)
receipt.verb          # "schedule_answer"
receipt.duplicate     # True when this occurrence already had an unapplied timer
```

It is admitted through the **same refusal cascade** `answer()` uses, so an
unarmable timer is refused now rather than discovered dead in three days:
no `pause_id`, an unknown one, a superseded one, an already-answered one, a
run that is not paused, or a value failing `answer_schema` all raise before
anything is written. One timer per occurrence — a second `schedule_answer`
for the same pause returns `duplicate=True` and the first one's value wins.
`client.schedule_answer_sync(...)` is the synchronous mirror.

`due_at` is required (an answer with no due time is `answer()`) and is
normalized to a UTC ISO timestamp exactly like `start_at`, because the
worker decides both with **one due-row scan**: each pass takes one `now`
**from the store's own clock** and applies it to submissions whose
`start_at` has arrived and to scheduled answers whose `due_at` has arrived.
One clock, so a worker whose process clock drifts never claims early or
fires late, and two workers on one Home agree on which rows are due. There
is no second timer service, and there is no recurrence — cron, repeating
schedules, and a generic scheduled-command surface are deliberately out of
scope, as are non-interrupting reminders, human-task assignment, and
escalation, which stay product concerns.

**A human answer voids its timer.** Firing goes through the same
compare-and-set on the occurrence that `answer()` does, so a human answer
and a timer racing the same pause resolve by **commit order** — no
preference rule:

| At fire time | Recorded outcome | Result |
|---|---|---|
| the occurrence is still open | `settled` | the scheduled value settles it |
| a human (or another writer) answered first | `already_settled` | the timer is voided; the earlier answer stands |
| a later pause occurrence is current | `superseded` | the timer is voided; it can never fire into a different question |
| the run is no longer paused | `rejected` | the timer is voided; the occurrence stays open |

A voided timer is **recorded, never deleted**: the command row keeps its
pause id, due time, value, and `source_ref`, and gains the outcome that
firing produced. The audit trail keeps the timer that lost, along with why.

The outcome is always the truth about **that** timer, because the
settlement attempt and the outcome it earns commit in **one transaction**,
and a worker claims the timer inside that transaction before settling. A
worker that crashes mid-fire leaves the pause open and the timer unapplied
— it fires cleanly next pass — and a second worker scanning the same due
row records nothing rather than relabelling the winner's row.

Firing is itself a durable Run fact, so a detached `watch(run_ref)` learns
the fate without any store query:

```python
async for update in client.watch(ref):
    if update.kind == "command" and update.payload["verb"] == "schedule_answer":
        update.payload["pause_id"]    # the occurrence it was armed against
        update.payload["due_at"]      # when it became applicable
        update.payload["source_ref"]  # who armed it
        update.payload["outcome"]     # None while armed; the outcome once fired
```

Arming and firing emit the same payload shape — `outcome` is `None` on the
arming fact and one of the four values above on the fact that settles or
voids it — so the stream alone accounts for every timer.

## Listing Runs

`client.list(query)` filters joined run views through a typed `RunQuery` —
submissions joined with their runs rows, plus bare Tier-0 runs (a runs row
with no submission). Results come newest first, capped at `query.limit`
(default 100):

```python
from datetime import timedelta
from hypergraph import RunQuery, WaitingCondition
from hypergraph.checkpointers.types import WorkflowStatus

stuck = await client.list(RunQuery(waiting=WaitingCondition.RECOVERY_EXHAUSTED))
old = await client.list(RunQuery(older_than=timedelta(hours=1)))
failed = await client.list(RunQuery(definition="refund", status=WorkflowStatus.FAILED))
held = await client.list(RunQuery(key="review:doc-41"))   # one subject's runs
named = await client.list(RunQuery(run_ids=["refund-7", "refund-9"]))   # these Runs
```

Every field is a typed value — never a free string: `definition` matches
the Definition name, `status` matches the runs row (runs without one never
match), `waiting` is computed exactly like `RunView.waiting`, `batch`
accepts a `BatchRef` or a bare batch id string and restricts results to
that Batch's children, and `older_than` compares creation time. Omitted
fields match everything. `limit` must be a positive `int`.
`client.list_sync(...)` is the synchronous mirror.

`repeated` filters by whether a [rerun](#rerun-repeat-settled-work) has
repeated the Run — whether another Run names it as its `retry_of`.
`repeated=False` keeps only the newest repeat of each lineage (a Run never
rerun is its own newest), which is what a page listing one row per subject
wants; `repeated=True` keeps only the Runs a rerun replaced:

```python
latest = await client.list(RunQuery(definition="ingest", repeated=False))
```

It is decided over every Run in the Home before any other filter, so a
failed source that a completed rerun repeated is still left out of
`RunQuery(status=WorkflowStatus.FAILED, repeated=False)`. A source rerun
twice has two newest repeats, and both are kept.

`key` and `run_ids` are the filters the **store** answers rather than Python.
`key` narrows the read to one [`exclusive_key`](#one-live-run-per-subject) through
`idx_host_submissions_key` — an index SEARCH rather than a table scan
filtered afterwards — and bare Tier-0 runs, which hold no key, drop out
entirely. Every run ever
submitted under the key matches, newest first, so the live holder (at most
one) is the first row.

`run_ids` lists only the Runs you name, by workflow id, through the primary
keys, so the read costs what the named Runs cost however many the Home holds:

```python
ids = ["refund-7", "refund-9"]
views = await client.list(RunQuery(run_ids=ids, limit=max(len(ids), 1)))
```

- It combines with every other field: a Run must match all of them. Results
  stay newest first, whatever order the ids came in.
- `limit` still applies, 100 by default. Pass `limit=max(len(ids), 1)` to list
  every named Run; `limit=0` is refused, hence the `max`.
- A repeated id counts once and an unknown id matches nothing. An empty
  sequence lists nothing and reads nothing; `None` restricts nothing.
- Anything but a sequence of strings is a `TypeError` and a blank id a
  `ValueError`, both raised when the `RunQuery` is built.
- A bare Tier-0 run or a nested run is listed when you name it.
  [`node_timings(run_ids=...)`](#what-did-the-work-cost) differs: it selects only
  Runs that have a submission, so such an id selects nothing there.
- With `repeated`, a named Run counts as repeated even when the rerun that
  names it is not among `run_ids`. That check reads the lineage of every
  submission in the Home, so its cost grows with the Home.

`RunView.created_at` and `RunView.completed_at` expose the Run ledger's own
timestamps (`None` until the corresponding runs-row event exists). Read the
graph-boundary values pinned when a Run started without reaching into the
Run Home:

```python
inputs = await client.inputs(run_view.run_ref)
```

`client.inputs_sync(...)` is the synchronous mirror. It returns `{}` for an
unknown Run or a legacy runs row that predates durable input persistence.

## Rerun: Repeat Settled Work

`client.rerun(ref)` repeats terminal work under a new id with retry
lineage — it lives on the client because it needs **no loaded Definition
code**: the new submission carries the source's pinned `DefinitionId` and
inputs verbatim.

```python
rerun_receipt = await client.rerun(receipt.run_ref)
rerun_receipt.workflow_id      # "refund-c-42-retry-1"
```

The id is `<source>-retry-N`, where N is the next ordinal among the reruns
of that source **already accepted**. The ordinal is allocated inside the
acceptance transaction and stored on the submission, so two reruns requested
before either executes get two ids (`-retry-1`, `-retry-2`) instead of
colliding, and concurrent callers each get their own.

The worker executes the rerun with `retry_from` lineage: the new runs row
records `retry_of` and the **same** `retry_index` the id was minted with —
whatever order the reruns execute in — and **by default** completed-step
checkpoints from the source are reused (see
[`fresh=True`](#freshtrue-repeat-the-work-not-just-the-lineage) to repeat
the work instead). There is deliberately **no input override** — the
signature is `rerun(ref)` and passing `inputs=` is a `TypeError`; changed
inputs use a normal new `submit()`. The source must exist and be terminal,
else `RerunError` — with one exception: a **recovery-exhausted** source is
exactly the rerun case (reviving braked work), so `rerun()` accepts it even
without a terminal runs row. `rerun()` also takes the same optional opaque
`source_ref` `submit()` and `stop()` take, recorded on the new submission —
retry lineage says what was repeated, `source_ref` says who asked.
`client.rerun_sync(...)` is the synchronous mirror.

A repeat carries the source's [`exclusive_key`](#one-live-run-per-subject),
because it is about the same subject and must obey that subject's "one live
run" rule rather than escape it. A settled source has already released its
key, so the ordinary rerun is accepted; if something else has taken the key
since, the repeat collides at acceptance like any other submission —
adopting the live holder (`duplicate=True`), or raising
`WorkflowIdConflictError` when the values differ.

A repeat also carries the source's [**builder address**](#serving-builders-work-that-travels-as-data),
so work submitted as data stays claimable by a process that holds only
constructors — and a repeat whose builder really is gone dead-letters as
`builder_missing` rather than `unserved_identity`. A Batch repeat's children
carry it too, read from the source children the repeat is derived from.

### `fresh=True`: repeat the work, not just the lineage

Checkpoint reuse is what makes `rerun()` the verb for reviving braked,
dead-lettered, or failed work: the steps that did finish are not paid for
twice. It is a trap for the other reading of the name. A rerun of a
**COMPLETED** source has no unfinished steps left, so it settles
`completed` in a millisecond carrying the first run's outcome and nothing
executes — including when a human approved the cost of a real redo.

```python
# a human confirmed the costly redo — actually do it again
receipt = await client.rerun(ref, fresh=True)
```

A fresh repeat is a fresh **attempt under lineage**. It keeps every other
rerun guarantee — the `<source>-retry-N` id minted inside the acceptance
transaction, the source's pinned `DefinitionId` and inputs verbatim, still
no input override — and changes exactly one thing: the seed checkpoint
arrives empty, so every node executes.

The lineage is recorded everywhere a default repeat records it, so nothing
downstream can tell the two apart except by what ran:

| | `retry_of` / `retry_index` | node calls |
|---|---|---|
| default repeat of a COMPLETED run | submission, runs row, `RunView`, `RunStartEvent`, `hypergraph.retry_of` / `hypergraph.retry_index` span attributes | 0 |
| `fresh=True` | the same, all of them | every node |

The intent is recorded on the repeat's `submitted` acceptance fact, in the
same transaction that accepts it, so a process that dies between accepting
the repeat and running it still runs it fresh.

It applies to `rerun(batch_ref, ...)` the same way: without it a Batch
repeat's children inherit their source children's completed steps, with it
they re-execute. `fresh` is not [`fork()`](#fork-migrate-to-new-code) —
fork changes *which code* runs, `fresh` changes only *whether history is
reused*. Anything but a `bool` is a `TypeError`.

### Item-scoped Batch rerun

`client.rerun(batch_ref, item_keys=[...])` repeats **named source items**.
It never mutates the source Batch: it mints a **new immutable manifest**
with a new `BatchRef`, containing new child Runs for the selected keys
only, carrying the source's pinned `DefinitionId`, source inputs, and
pinned tolerance:

```python
rerun_receipt = await client.rerun(receipt.batch_ref,
                                   item_keys=["protocol-20", "protocol-21"])
rerun_receipt.batch_ref        # NEW BatchRef — a new manifest, not a mutation
rerun_receipt.workflow_id      # "batch-drop-42-retry-1"
```

- **Lineage.** The new Batch records `retry_of` against the source
  `batch_id` (readable as `BatchView.retry_of`), and each new child records
  `retry_of` against its **source child's workflow id**. The source Batch
  stays settled and queryable forever. The Batch's `-retry-N` ordinal is
  allocated inside the acceptance transaction, exactly like a Run rerun's,
  so concurrent rerun callers never collide on one manifest.
- **Keys.** Only keys present in the source manifest are accepted;
  anything else is a `RerunError` naming the offending keys. Selected
  children must already be settled — a child still in flight is a
  `RerunError`, so one logical item never has two live Runs. Omit
  `item_keys` to repeat the whole manifest.
- **No overrides.** There is no `inputs` parameter here either, and
  `item_keys` with a `RunRef` is a `TypeError` (a Run has no items).
  Definition-identity changes go through `fork()`.

`client.rerun_sync(batch_ref, item_keys=[...])` is the synchronous mirror.

## Fork: Migrate to New Code

`host.fork(ref, into=..., reason=...)` migrates an existing run to a served
Definition — it lives on the Host because migration targets **loaded
Definition code**. The new run is seeded from the source's recorded history,
pinned to the target's `DefinitionId`, and records `forked_from` lineage
plus your reason on the submission:

```python
fork_receipt = await host.fork(run_ref, into=refund,
                               reason="2026.07.3 schema migration, approved by ops")
fork_receipt.workflow_id       # "refund-c-42-fork-a1b2c3"
```

Compatibility is checked **at fork time**: the target Definition's
`structural_hash` must equal the source submission's pinned hash (history
seeding requires restorable checkpoints), else `ForkCompatibilityError`
naming both identities. `reason` must be a non-empty string, and `into` is a
served `Graph` object like every other new-work verb — an unserved one is
refused at the call site with `UnservedGraphError`. `fork()` takes the same
optional opaque `source_ref` the other accepting surfaces take, recorded on
the new submission — `reason` says why the migration happened, `source_ref`
says which authenticated action asked for it. `host.fork_sync(...)` is
the synchronous mirror.

Rerun and fork lineage never merge: `RunView.retry_of` and
`RunView.forked_from` are mutually exclusive, so queries can always tell
repetition from migration.

## The Worker

Product-owned processes execute submitted work:

```python
await host.work_forever(worker_id="labbox")   # blocks; explicit lifecycle
host.shutdown()                               # from another task: bounded drain
```

`shutdown()` stops new claims and lets in-flight runs finish within
`drain_timeout`. A run still executing then is cancelled and left active, as a
killed process leaves it: the worker keeps its claim, and the next worker under
the same name resumes it from its last committed step. (A run cancelled any
other way, outside a stopping worker, settles `FAILED`.) Process supervision (systemd, FastAPI lifespan, cron)
restarts the worker — Hypergraph runs no control-plane server.

### Several workers may share one Run Home

Each claim is an atomic compare-and-set that also takes a **lease**:
`claimed_by` records which worker holds the submission, and `lease_until`
the instant after which anybody may adopt it. A live worker renews its
leases at a third of `lease_ttl` (90 s by default), and every worker's poll
pass adopts claims whose lease has run out. So two workers can never hold
one submission, and a worker that dies does not strand its work — nothing
has to decide whether it died, only whether it stopped renewing.

```python
await host.work_forever("api", lease_ttl=90.0)       # the default
await host.work_forever("notebook", lease_ttl=90.0)  # legal, same Home
```

Adoption is not a fence and does not pretend to be one. A presumed-dead
worker may wake up and finish; what it can no longer do is **commit**,
because the adopted submission carries a new claim and every transition
that speaks for one execution compare-and-sets on the claim it was handed.

A restart under the same `worker_id` reclaims that name's outstanding work at
once, which is what makes a supervised restart resume immediately instead of
waiting out the lease; a clean `shutdown()` surrenders its leases and withdraws
its registration, so work moves without waiting either.

### One live worker per name

A worker holds its `worker_id` for as long as `work_forever()` runs, through a
small lock file beside the database. The operating system releases the lock when
the process ends, however it ends, so a restarted worker takes its name, and its
claims, back at once.

A second worker started while the first is alive, as in a rolling deploy, does
not get the name. It logs a warning and runs as `<worker_id>@<random>`: it
leaves the first worker's claims alone, claims other work, and keeps that name
until it stops. Claims an earlier worker left under the plain name then wait for
their lease. Give each live worker its own `worker_id` to avoid both. The same
warning and suffix appear where the lock file cannot be locked: a directory the
process cannot write to, or Windows.

Earlier releases enforced one worker per Home with an OS-level lock, and a
second `work_forever` raised `WorkerLockError`. That rule is retired: the
error is still exported for one release but nothing raises it.

## Host Work Admission

`RunHome.max_active_runs` caps how many Runs a worker executes at once.
The cap is a **Home-scoped fact stored in the Run Home**, not a setting on
one Python object, so it is **tunable at runtime from anywhere that can open
the Home** — including a one-off operator process while the worker keeps
running:

```python
# In the operator's shell — the worker is a different process.
home = RunHome.open("file:./runs.db")
home.max_active_runs = 1     # shed load; the live worker's next claim honors it
home.max_active_runs = None  # unlimited (the default)
home.max_active_runs         # reads what the store holds
```

Passing `max_active_runs` to `open()` **writes it through**; omitting it
**adopts whatever the store already holds**. That is the difference between
declaring the cap and merely connecting:

```python
RunHome.open("file:./runs.db", max_active_runs=4)     # sets the cap to 4
RunHome.open("file:./runs.db", max_active_runs=None)  # sets it to unlimited
RunHome.open("file:./runs.db")                        # adopts the stored cap
```

A process that never opens the Home itself declares the same cap on
[`HostRuntime`](#owning-a-host-process), which forwards it to the `open()`
call it makes: `HostRuntime("./data/runs.db", max_active_runs=4)`. It forwards
`max_admission_units`, below, the same way.

For differently sized Runs, `max_admission_units` adds a durable weighted
budget while `max_active_runs` remains an independent safety cap:

```python
home = RunHome.open(
    "file:./runs.db",
    max_active_runs=128,
    max_admission_units=64,
)
```

The oldest eligible submissions reserve their persisted costs. Normal work
fits within the budget, except that at least two non-oversized Runs may be
admitted to keep the worker useful. An item whose cost exceeds the budget is
never rejected: it waits until it can run alone. Pausing releases the
reservation; answering returns the Run to ordinary FIFO admission. Because
usage is derived from durable `claimed` submissions, another process and a
restarted worker reconstruct the same reservations without a process-local
ledger. Set `max_admission_units=None` for unlimited weighted admission.

For a memory ceiling, configure this single page-denominated budget as the
minimum of the utilization-derived page target and the page count that fits
the available-memory estimate. Input JSON or source-file bytes are not used
as a proxy for resident parsed-page memory.

Over-limit work **waits in claim order** — oldest submission first, ties
broken by insertion order so the ordering is total. It is never rejected and
never cancelled: the submission stays persisted and pending, its view
reports `WaitingCondition.ADMISSION_LIMITED`, and it claims the moment a
slot frees. Lowering the cap below the work already outstanding revokes
nothing; those Runs finish and the next claim simply waits. The cap must be
an `int >= 1` or `None`.

**What holds a slot.** A *claimed* Run — one a worker owns end to end,
whether it is starting, executing, settling, or parked on a provider permit
— holds one slot. Queued, scheduled, paused, version-incompatible, and
recovery-exhausted Runs hold **none**.

```python
limited = await client.list(RunQuery(waiting=WaitingCondition.ADMISSION_LIMITED))
```

Because the cap and the claim count are both stored facts, a
`RunHomeClient` in an inspection process reports exactly the work the worker
is holding back — no separate configuration to keep in sync. An uncapped
Home never reports `ADMISSION_LIMITED` at all.

Overflow strategies are deliberately **absent** in v1: there is no reject,
no cancel-oldest, no cancel-newest, no keyed fairness, and no
expression-language admission key. Overload delays work; it never drops it.

## Provider-Resource Admission

Host work admission is not the same control as a limit on an external
resource, and Hypergraph keeps them apart. Which tool owns that limit
depends on what is scarce:

- **An HTTP provider's API quota** is spent per HTTP attempt, so it belongs
  at the client's transport, which admits each attempt on its own — for
  example hyperlimit's `LimitedTransport` on an `httpx.AsyncClient` (see
  [Not for HTTP provider quotas](nodes.md#not-for-http-provider-quotas)).
- **A scarce process-local resource** — a GPU, a local model, a subprocess
  pool, database connections — is what a `ProcessLocalLimiter` budgets. The
  name states its scope: it coordinates only this process, and this tier
  ships no distributed limiter.

```python
from hypergraph import ProcessLocalLimiter

budget = ProcessLocalLimiter(max_in_flight=4)
budget.max_in_flight    # 4
budget.in_flight        # permits held right now
```

Three injection scopes, narrowest budget last:

```python
class LocalEmbedder:                      # component scope — the object
    def __init__(self) -> None:           # that owns the resource
        self._gpu = ProcessLocalLimiter(max_in_flight=2)

    def embed(self, text: str) -> list[float]:
        with self._gpu:                   # acquired at the exact scarce use
            return self._model.encode(text)

@node(output_name="embedding", provider_limit=ProcessLocalLimiter(max_in_flight=2))
def embed(text: str) -> list[float]: ...  # node scope

graph = graph.with_provider_limit(ProcessLocalLimiter(max_in_flight=8))
#                                         graph scope (immutable, metadata only)
```

Several graphs and nodes reuse one shared component, so letting the
component own the budget keeps the permit held for the scarce use and
nothing else. Graph- and node-scope limits are **work budgets**: the permit
covers the whole node execution — retries, backoff, and cache hits inside
the body included — which is why they suit a local resource and not a
provider quota. Give each scope its own limiter instance — the pools are
not reentrant.

A graph budget is a shared object, so two concurrent Runs of the same graph
draw on the same permits — what a per-call runner budget cannot express.
`graph.with_provider_limit(...)` returns a new Graph and changes no
structure: `structural_hash` and therefore Definition identity are
untouched. Nested graphs are covered: a graph run inside `as_node()`
inherits the enclosing budget and composes its own on top, so a node stays
covered when it moves into a nested graph.

**Waiting for a permit is neither a failure nor a retry attempt.** The wait
happens outside the attempt coordinator, so ordinary throttling reserves no
attempt, consumes no `RetryPolicy` budget, and runs down no node `timeout`.
A claimed Run parked on a permit is *executing*: `RunView.waiting` is
`None`, its status is unchanged, and it still holds its Host slot.

## Delayed Start

`submit()` and `submit_batch()` accept `start_at` (a `datetime` or ISO
string) for one-shot future work — no external timer service:

```python
receipt = await host.submit(refund, {"claim_id": "c-42"},
                            workflow_id="refund-c-42",
                            start_at=datetime(2026, 8, 1, 9, 0, tzinfo=timezone.utc))
```

The submission persists immediately, so a restart cannot lose the schedule.
It is normalized to a UTC ISO timestamp at submit time (naive inputs read as
UTC; offsets converted), so equivalent spellings of the same instant dedupe
identically — and it is part of the **start fingerprint**, so the same id
with a different `start_at` is a `WorkflowIdConflictError`.

**Store time controls eligibility.** Until the Run Home's clock reaches
`start_at`, the submission is never claimed and its view reports
`WaitingCondition.SCHEDULED`. A **past** `start_at` is immediately eligible
(it reports `QUEUED`, not `SCHEDULED`). Scheduled work holds no active-Run
slot, so a delayed backlog never blocks work that is due now.

`client.stop(ref)` on future work **prevents execution**: when the time
arrives the pre-run gate finishes the submission without ever running the
graph and without inventing a runs row — the same stop-before-first-execution
path a queued run takes.

## Crash Recovery and the Recovery Brake

When a worker dies mid-run (SIGKILL, power loss), the next worker's startup
scan re-adopts the orphaned submission and **resumes** the run from its saved
steps. [What Runs Again After a Crash](#what-runs-again-after-a-crash) says
which steps that repeats. A run that settled before the crash — including
`STOPPED` — is finished and never resumed.

Nested runs are resumed under their own ids when the id is derived: a nested
graph's `parent/node`, a map item's `parent/i`. A nested run that is never
re-addressed — a table page recipe mints a fresh run id per attempt — is left
`active` by the dead worker, and the resume runs a new one beside it. In the
same transaction that settles the submission (finished, or parked
recovery-exhausted), every nested run still `active` beneath it is settled
`STOPPED`, with `reason: "abandoned_incarnation"` on its `status` run update,
and its never-started node boundaries are dropped. On a finish that is the
orphaned recipe run; on a recovery-exhausted park it is also any derived-id
child the brake stopped resuming. The Host never resumes that tree under
these ids again, but a worker whose lease lapsed may still finish a nested
run and write over the settle, which is a benign correction. The Run's own
row and `PAUSED` nested runs are never touched. Tier-0 runs (a runner with a
checkpointer, no Host) have no recovery owner and are not swept.

Unbounded resume would loop a poison run forever, so every submission
carries a recovery brake (`recovery_cap` at submit time, default `3`). The
brake counts **progressless re-adoptions**:

- every re-adoption of a crashed (claimed-but-unfinished) submission at
  worker startup increments `recovery_attempts` — a run killed mid-flight
  *with* committed steps therefore shows `recovery_attempts=1` after the
  restart scan;
- **new committed progress** — a saved `StepRecord`, a durable pause, or a
  terminal transition — resets the counter to 0 at commit time (a status
  flip back to `active` at claim/re-adoption does **not**; neither does the
  resume itself, since journal-skipped steps are not re-saved);
- when the incremented count reaches the cap, the submission is parked as
  recovery-exhausted: workers stop claiming it, a durable
  `recovery_exhausted` update is recorded, and the view reports
  `WaitingCondition.RECOVERY_EXHAUSTED`. Parking is a settled,
  failure-equivalent **child outcome**, so a parked Batch child also gets a
  `child_settled` Batch fact with `status: "recovery_exhausted"` in that
  same transaction — the stream reports the parked child exactly as
  `BatchView.outcomes` does.

`client.rerun(ref)` revives braked work under a fresh workflow id.

### What Runs Again After a Crash

A superstep is the set of steps that are ready together. Their results are
saved when the whole superstep ends, before the next one starts, so that save
is the crash boundary:

| Where the step was when the worker died | On resume |
|---|---|
| In a superstep that was saved | Its result is reused and it does not run again, also when a gate chose it. A step with `wait_for` can be an exception, below |
| In the interrupted superstep, still running | Runs again |
| In the interrupted superstep, already finished beside a slower step | Runs again: its result was not saved yet. This is by design; its boundary reads [`SETTLED_UNRECORDED`](checkpointers.md#pending-node-boundaries-internal) |

**Known gap: a step with `wait_for` can run again even though it was saved.**
Resume does not restore which value the step last waited for, so it reads as
new. A step that no gate controls runs again. A gate with `wait_for` decides
again, and the step it chooses runs again too.

So a step that acts outside the graph (an email, a payment, a paid model call)
happens at least once, not exactly once. Make repeating it harmless: send an
idempotency key the other system honours, and take the key from the run's
inputs, such as `claim_id`. A key made inside the step is new on every try and
protects nothing. Putting the effect in a superstep of its own, after the steps
it would otherwise run beside, keeps a slower sibling's crash from repeating it.

## Errors

| Error | Raised when |
|---|---|
| `WorkerLockError` | **retired** — nothing raises it. A Run Home admits several workers; the name is exported for one release so an old `except` clause still imports |
| `UnservedGraphError` | `submit`, `submit_batch`, or `fork(into=…)` names a `Graph` this host does not serve, one whose `structural_hash` drifted from the served Definition, or one narrowed by `select()` / `with_entrypoint()` the host did not serve |
| `ItemKeyError` | `submit_batch` `identity` names a field outside `map_over`, or an item's key is missing, empty, non-scalar, duplicated, or contains `/` (reserved by the child workflow id) |
| `AlreadyTerminalError` | a terminal `workflow_id` is reused for submit, submit_batch, or stop (including a fully settled Batch) |
| `WorkflowIdConflictError` | a nonterminal `workflow_id` is reused with a different start fingerprint (Run or Batch), or a Batch id collides with existing work |
| `ForkCompatibilityError` | `host.fork()` targets a structurally incompatible Definition |
| `NoServingWorkerError` | `submit` or `submit_batch` names a `builder=` key neither this process nor any live worker registers |
| `BuilderIdentityError` | a registered builder produced a Definition other than the identity the submission pins |
| `RerunError` | `client.rerun()` names a missing or nonterminal source (recovery-exhausted and dead-lettered sources are allowed) |
| `FollowDeadlineExpired` | `client.follow(ref, deadline=…)` ran out of seconds before the ref reached `until`; carries the last observed view as `.view` |
| `HostError` | base class for host-specific errors; also raised directly for an unknown stop target |
| `AnswerRejectedError` | `client.answer()` named no/unknown occurrence, a run that is not paused, or a value failing `answer_schema` |
| `PauseAlreadySettledError` | `client.answer()` re-answered a settled occurrence |
| `StalePauseError` | `client.answer()` named an occurrence a later pause superseded |
| `ReservedFactKindError` | a node's `ctx.record(kind, …)` borrowed a framework-owned `kind` (`step`, `status`, `child_settled`, …); raised before any write, and raised wherever the node runs |

The three pause refusals share the base class `PauseSettlementError` and live
with the checkpointer that raises them
(`hypergraph.checkpointers`); they are re-exported from `hypergraph`.
`PauseSettlementError` is itself a `HostError` (and still a `RuntimeError`),
so the single `except HostError` in the table above covers every row.
