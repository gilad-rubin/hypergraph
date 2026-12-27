# Events API Reference

The event system lets you observe graph execution without modifying your workflow logic. Events are emitted at key points — run start/end, node start/end, routing decisions — and delivered to processors you provide. The same processors can be passed to blocking `run()` / `map()` and background `start_run()` / `start_map()` calls.

- **Event types** - Immutable dataclasses for each execution milestone
- **EventProcessor** - Sync base class for consuming events
- **AsyncEventProcessor** - Async-aware variant for async runners
- **TypedEventProcessor** - Auto-dispatches to typed handler methods
- **RichProgressProcessor** - Hierarchical Rich progress bars out of the box
- **ConsoleProcessor / LiveConsole** - The console: a live, bounded HTML view over one run or map (what `show_progress=True` renders in notebooks). Its durable twin over submitted work is [`hypergraph.host.watch`](host.md#watching-submissions-live-hypergraphhostwatch)
- **FailureLogProcessor** - Opt-in: logs each failed node's real message and traceback to a standard `logging` logger. See [FailureLogProcessor](#failurelogprocessor)

## Overview

```python
from hypergraph import SyncRunner, RichProgressProcessor

runner = SyncRunner()
result = runner.run(graph, inputs, event_processors=[RichProgressProcessor()])
```

Processors can also travel with the graph itself — see
[Graph-Carried Processors](#graph-carried-processors).

Events flow through this pipeline:

```mermaid
flowchart LR
    runner["Runner"] -- emits event --> dispatcher["EventDispatcher"] -- "on_event()" --> processor["each EventProcessor"]
```

Two contracts hold everywhere processors appear:

1. **Processors observe only, and are failure-isolated.** A processor never
   changes execution, and dispatch is best-effort: if a processor raises, the
   error is logged and the run continues (`EventDispatcher(strict=True)`
   propagates instead, for tests that want loud failures). One deliberate
   observability-plane effect exists: `OpenTelemetryProcessor` makes its run
   and node spans the ambient OTel context around the code they cover, so
   third-party instrumentation inside node bodies nests under the node span
   (see [Observe Execution](../05-how-to/observe-execution.md#ambient-context-third-party-telemetry-nests-under-node-spans)).
   Workflow behavior — routing, values, results — is never affected.
2. **Graph-carried processors merge with call-site processors — never
   replace.** Runners dispatch to
   `[*graph.default_event_processors, *event_processors]`: carrying processors
   on a graph never silences what a caller passes, and passing processors at
   the call site never silences what the graph carries.

---

## Event Types

All events inherit from `BaseEvent` and are frozen dataclasses (immutable after creation).

### BaseEvent

```python
@dataclass(frozen=True)
class BaseEvent:
    run_id: str                    # Unique identifier for the run
    span_id: str                   # Unique identifier for this event's scope
    parent_span_id: str | None     # Parent scope, or None for root runs
    workflow_id: str | None        # Persisted workflow identifier, if any
    item_index: int | None         # Mapped child index, if any
    timestamp: float               # Unix timestamp
```

Every event carries tracing context: `run_id` groups events from the same execution, `span_id` uniquely identifies the scope, and `parent_span_id` links nested graphs to their parents.

### RunStartEvent

Emitted when a graph run begins.

```python
@dataclass(frozen=True)
class RunStartEvent(BaseEvent):
    graph_name: str              # Name of the graph
    is_map: bool                 # True if this is a map() operation
    map_size: int | None         # Number of items in map, if applicable
    parent_workflow_id: str | None
    forked_from: str | None
    fork_superstep: int | None
    retry_of: str | None
    retry_index: int | None
    is_resume: bool
```

### RunEndEvent

Emitted when a graph run completes (successfully or not).

```python
@dataclass(frozen=True)
class RunEndEvent(BaseEvent):
    graph_name: str              # Name of the graph
    status: str                  # "completed", "failed", "paused", "partial", or "stopped"
    error: str | None            # Privacy-safe error projection if failed (never str(exception))
    duration_ms: float           # Wall-clock duration in milliseconds
    batch_total_items: int | None
    batch_completed_items: int | None
    batch_failed_items: int | None
    batch_paused_items: int | None
    batch_stopped_items: int | None
    batch_outcome: str | None
    batch_restored_items: int | None
    error_detail: ErrorDetail | None  # Unredacted failure detail (in-memory only)
```

For map parents, `batch_completed_items` remains inclusive of checkpoint-restored successes and `batch_restored_items` reports that subset. OpenTelemetry processors export the same value as `hypergraph.batch.restored_items`. Restored children were skipped, so they do not emit new child execution events.

All existing batch counts describe real settled child outcomes. If cooperative
stop curtails a background map, unstarted inputs are not included in
`batch_total_items` or any child count and do not emit child start/end events.
Requested scope is available on `MapResult.requested_count` and
`MapResult.unstarted_item_indexes`; no new event count field is added. The
parent event's `status` and `batch_outcome` still report `"stopped"`.

### NodeStartEvent

Emitted when a node begins execution.

```python
@dataclass(frozen=True)
class NodeStartEvent(BaseEvent):
    node_name: str               # Name of the node
    graph_name: str              # Graph containing the node
    superstep: int | None        # Zero-indexed superstep, if known
    trace_inputs: dict | None    # Input kwargs, only when the node opted into trace_io
```

### NodeEndEvent

Emitted when a node completes successfully.

```python
@dataclass(frozen=True)
class NodeEndEvent(BaseEvent):
    node_name: str               # Name of the node
    graph_name: str              # Graph containing the node
    superstep: int | None        # Zero-indexed superstep, if known
    duration_ms: float           # Wall-clock duration in milliseconds
    cached: bool                 # True if result was served from cache
    trace_outputs: dict | None   # Outputs by name, only when the node opted into trace_io
```

`trace_inputs` / `trace_outputs` are present only for nodes that resolve
`trace_io` on (`@node(trace_io=True)`, or a `Graph(..., trace_io=True)`
default). They carry live objects for span export and are never persisted —
no durable record changes shape or content because a node opted in. See
[Observe execution](../05-how-to/observe-execution.md).

### NodeAttemptStartEvent

Emitted when one callable invocation (attempt) begins inside an
attempt-managed node — a node declaring `retry=` and/or `timeout=`. One
logical execution emits `1 × NodeStartEvent`, `N × NodeAttemptStartEvent`,
`N × NodeAttemptEndEvent`, and `1 × (NodeEndEvent | NodeErrorEvent)`. A cache
hit emits zero attempt events; nodes without a policy emit none either.

```python
@dataclass(frozen=True)
class NodeAttemptStartEvent(BaseEvent):
    node_name: str               # Name of the node
    graph_name: str              # Graph containing the node
    superstep: int | None        # Zero-indexed superstep, if known
    attempt_series_id: str       # Attempt-series identity (durable when checkpointed)
    attempt_number: int          # One-based attempt number
    max_attempts: int            # Series budget (counts the initial invocation)
    timeout_seconds: float | None       # Configured per-attempt timeout
    attempt_deadline_at: datetime | None  # Absolute per-attempt deadline
    series_deadline_at: datetime | None   # Immutable retry-window deadline
```

`parent_span_id` is the logical node span — attempt events never open a
second node span.

### NodeAttemptEndEvent

Emitted when one callable invocation settles. Intermediate failed attempts
emit this event and nothing else: no `NodeErrorEvent`, no logical error-count
bump, no progress-row completion, no span close. No end event is fabricated
after process death — the durable attempt record alone transitions to
`OUTCOME_UNKNOWN`.

```python
@dataclass(frozen=True)
class NodeAttemptEndEvent(BaseEvent):
    node_name: str               # Name of the node
    graph_name: str              # Graph containing the node
    superstep: int | None        # Zero-indexed superstep, if known
    attempt_series_id: str       # Attempt-series identity
    attempt_number: int          # One-based attempt number
    outcome: str                 # "succeeded" | "failed" | "timed_out" | "cancelled"
    settlement: str              # "returned" | "raised" | "cancelled"
    deadline_scope: str | None   # "attempt" | "series" | None
    deadline_elapsed: bool       # Witnessed fact: a cooperative deadline elapsed
    cancellation_requested: bool # Witnessed fact: cancellation was requested
    duration_ms: float           # Attempt wall-clock duration
    error_type: str | None       # Qualified exception type for failed attempts
    retry_scheduled: bool        # True when another attempt was granted
    retry_not_before: datetime | None  # Persisted absolute wake time for a granted retry
```

`deadline_elapsed`, `cancellation_requested`, and the settled `outcome` are
three independent facts — no field ever claims `work_stopped=True` for
arbitrary user code. A suppressed cancellation that returns a real value
settles as `outcome="succeeded"` with its deadline evidence intact.

### NodeErrorEvent

Emitted when a node fails with an exception — once per logical failure, never
for intermediate retry attempts.

```python
@dataclass(frozen=True)
class NodeErrorEvent(BaseEvent):
    node_name: str               # Name of the node
    graph_name: str              # Graph containing the node
    error: str                   # Privacy-safe error projection (never str(exception))
    error_type: str              # Fully qualified exception type
    superstep: int | None        # Zero-indexed superstep, if known
    diagnostic: Diagnostic | None  # Typed privacy-safe diagnostic
    error_detail: ErrorDetail | None  # Unredacted failure detail (in-memory only)
```

`error` carries the safe projection — exception type name, stable diagnostic
code, and static wording — and is what every durable record stores.
`error_detail` is the unredacted counterpart (`message`, `type_name`,
`traceback`) for live consumers that must debug the failure; it rides
in-memory events only and is never persisted. The exact exception object
still stays on local surfaces (`RunResult.error`, `get_failure_evidence`).

The OpenTelemetry export uses `error_detail` by default, following standard
`record_exception`; `OpenTelemetryProcessor(redact_errors=True)` exports the
safe projection instead. `FailureLogProcessor` writes the same detail to a
standard `logging` logger when no collector is running; see
[FailureLogProcessor](#failurelogprocessor). See
[Errors — diagnostic code registry](errors.md#diagnostic-code-registry).

### RouteDecisionEvent

Emitted when a routing node (`@route` or `@ifelse`) makes a decision.

```python
@dataclass(frozen=True)
class RouteDecisionEvent(BaseEvent):
    node_name: str               # Name of the routing node
    graph_name: str              # Graph containing the node
    decision: str | list[str]    # Chosen target(s)
    node_span_id: str | None     # Routing node span, when available
    superstep: int | None        # Zero-indexed superstep, if known
```

### SuperstepStartEvent

Emitted at the start of each superstep, before the ready node batch for that
round is executed.

```python
@dataclass(frozen=True)
class SuperstepStartEvent(BaseEvent):
    graph_name: str              # Graph containing the superstep
    superstep: int               # Zero-indexed superstep number
```

### InterruptEvent

Emitted when execution pauses for human-in-the-loop input.

```python
@dataclass(frozen=True)
class InterruptEvent(BaseEvent):
    node_name: str               # Node that triggered the interrupt
    graph_name: str              # Graph containing the node
    value: object                # Interrupt payload
    response_param: str          # Parameter name for the response
    superstep: int | None        # Zero-indexed superstep, if known
```

### StopRequestedEvent

Emitted when a cooperative stop is first accepted. The first request owns
`info`; repeated requests do not emit replacement metadata.

```python
@dataclass(frozen=True)
class StopRequestedEvent(BaseEvent):
    graph_name: str              # Graph being stopped
    info: object                 # Optional stop metadata
```

A stopped background map emits exactly one parent-level stop event, including
when stop arrives before any child is claimed. Claimed children may emit their
own stop events at child graph boundaries; those do not replace the parent
event.

### StreamingChunkEvent

Emitted when a node calls `ctx.stream(chunk)` to publish a live-preview chunk
without changing the node's return value.

```python
@dataclass(frozen=True)
class StreamingChunkEvent(BaseEvent):
    chunk: object                # Streamed token, fragment, or payload
    node_name: str               # Node that emitted the chunk
    graph_name: str              # Graph containing the node
```

Inherited `run_id`, `workflow_id`, and `item_index` fields correlate the chunk
with its run, persisted workflow, and mapped item. Inherited `parent_span_id`
is the span of the emitting node, so consumers can attach chunks to the exact
node execution even when siblings run concurrently.

`workflow_id` is the **qualified** path — `<batch>/<item>/<child>/...` — so it
already encodes the mapped item index and the whole nesting path. It is `None`
when the caller supplied no `workflow_id`; `run_id` is always set. `node_name`
is the node's **local** name inside its own graph (`'streamer'`, never
`'child.streamer'`). Route interleaved chunks by the pair
`(workflow_id, node_name)`; see
[Route Interleaved Chunks From Nested Graphs and Map Items](../05-how-to/observe-execution.md#route-interleaved-chunks-from-nested-graphs-and-map-items).

### CacheHitEvent

Emitted when a node result is served from cache instead of being executed.

```python
@dataclass(frozen=True)
class CacheHitEvent(BaseEvent):
    node_name: str               # Name of the cached node
    graph_name: str              # Graph containing the node
    cache_key: str               # The cache key that was hit
    superstep: int | None        # Zero-indexed superstep, if known
```

### InnerCacheEvent

Emitted when a hypercache-decorated call happens inside a running node. This
bridge activates when `hypercache` is installed, including via
`pip install 'hypergraph-py[cache]'`. The event is emitted when the installed
Hypercache version exposes its public observer API.

```python
@dataclass(frozen=True)
class InnerCacheEvent(BaseEvent):
    node_name: str               # Name of the graph node that triggered the call
    graph_name: str              # Graph containing the node
    instance: str                # Qualified cache instance name
    operation: str               # Cached method name
    hit: bool                    # True if served from cache
    stale: bool                  # True if the cached value was stale
    refreshing: bool             # True if background refresh was triggered
    wrote: bool                  # True if a new value was written
    mode: str                    # Cache mode in effect
    shared: bool                 # True if this call joined an in-flight compute

    @property
    def outcome(self) -> Literal["hit", "joined", "computed"]: ...
```

`outcome` says what one call actually cost, in one word. Counting computed
work as "calls minus hits" makes it a *ceiling*: a call that joined another
caller's in-flight single-flight did no work of its own and is not a second
computation. `hit` keeps its exact previous meaning, and `shared` is
reported only by a Hypercache that carries the distinction — an older one
leaves it `False`, which reads as `computed`.

### Event (Union Type)

```python
Event = (
    RunStartEvent | RunEndEvent | NodeStartEvent
    | NodeAttemptStartEvent | NodeAttemptEndEvent | NodeEndEvent
    | NodeErrorEvent | RouteDecisionEvent | SuperstepStartEvent
    | InterruptEvent | StopRequestedEvent | CacheHitEvent
    | StreamingChunkEvent | InnerCacheEvent
)
```

---

## Processor Interfaces

### EventProcessor

Base class for synchronous event consumers.

```python
class EventProcessor:
    def on_event(self, event: Event) -> None:
        """Called for every event."""

    def shutdown(self) -> None:
        """Called once when the run completes. Flush buffers here."""
```

**Example — logging processor:**

```python
from hypergraph import EventProcessor

class LoggingProcessor(EventProcessor):
    def on_event(self, event):
        print(f"[{type(event).__name__}] {event.span_id}")
```

### AsyncEventProcessor

Extends `EventProcessor` with async variants. The async runner prefers `on_event_async` and `shutdown_async` when available, falling back to sync methods otherwise.

```python
class AsyncEventProcessor(EventProcessor):
    async def on_event_async(self, event: Event) -> None:
        """Async version of on_event."""

    async def shutdown_async(self) -> None:
        """Async version of shutdown."""
```

### TypedEventProcessor

Auto-dispatches `on_event` to typed handler methods. Override only the events you care about — unhandled types are silently ignored.

```python
class TypedEventProcessor(EventProcessor):
    def on_run_start(self, event: RunStartEvent) -> None: ...
    def on_run_end(self, event: RunEndEvent) -> None: ...
    def on_node_start(self, event: NodeStartEvent) -> None: ...
    def on_node_attempt_start(self, event: NodeAttemptStartEvent) -> None: ...
    def on_node_attempt_end(self, event: NodeAttemptEndEvent) -> None: ...
    def on_node_end(self, event: NodeEndEvent) -> None: ...
    def on_node_error(self, event: NodeErrorEvent) -> None: ...
    def on_route_decision(self, event: RouteDecisionEvent) -> None: ...
    def on_superstep_start(self, event: SuperstepStartEvent) -> None: ...
    def on_interrupt(self, event: InterruptEvent) -> None: ...
    def on_stop_requested(self, event: StopRequestedEvent) -> None: ...
    def on_cache_hit(self, event: CacheHitEvent) -> None: ...
    def on_streaming_chunk(self, event: StreamingChunkEvent) -> None: ...
    def on_inner_cache(self, event: InnerCacheEvent) -> None: ...
```

**Example — timing processor:**

```python
from hypergraph import TypedEventProcessor, NodeEndEvent

class SlowNodeDetector(TypedEventProcessor):
    def on_node_end(self, event: NodeEndEvent) -> None:
        if event.duration_ms > 1000:
            print(f"⚠️  Slow node: {event.node_name} ({event.duration_ms:.0f}ms)")
```

---

## Graph-Carried Processors

A graph can carry default event processors so instrumentation survives being
handed to any runner — no need to thread `event_processors=` through every
call site.

```python
from hypergraph import Graph, SyncRunner

instrumented = graph.with_processors(MyProcessor())   # new Graph (immutable)

SyncRunner().run(instrumented, inputs)                # MyProcessor observes the run
SyncRunner().map(instrumented, items, map_over="x")   # …and every map, on any runner
```

### Graph.with_processors

```python
def with_processors(self, *processors: EventProcessor) -> Graph: ...
```

Returns a **new** graph carrying `(*existing, *processors)` — accumulative and
chainable, like `bind()` and `select()`. The original graph is unchanged.
Raises `TypeError` if an argument is not an `EventProcessor`.

### Graph.default_event_processors

```python
@property
def default_event_processors(self) -> tuple[EventProcessor, ...]: ...
```

The carried processors as a tuple (default `()`).

### Merge semantics

Every runner merges carried processors in front of call-site ones:

```python
[*graph.default_event_processors, *event_processors]
```

- **Merge, never replace** — both sets observe the same run (see the
  contracts in [Overview](#overview)). Nothing is deduplicated: carrying the
  **same processor instance** at more than one level (call-site and carried,
  or on both an outer graph and a graph nested inside it) delivers that
  instance the same events more than once — carry stateful processors like
  `OpenTelemetryProcessor` at exactly one level. Reusing one instance across
  *separate* runs, concurrent or sequential, is supported:
  `OpenTelemetryProcessor` tracks each run's spans independently and defers
  its span sweep until the last concurrent run settles.
- All entry points participate: `run()`, `map()` (including the top-level map
  span), and `map_iter()` (which delegates through `run()` per item, so
  carried processors observe each item; there is no top-level map span).
- Nested `GraphNode` sub-runs forward carried processors exactly like
  call-site processors, so a processor carried by the outer graph observes
  inner-graph events too.
- `DaftRunner` does not support events: it warns and ignores carried
  processors, exactly as it already does for explicit `event_processors`.
- `repr(graph)` appends `· N processors` when processors are carried:

```text
Graph: my_graph | 3 nodes | 2 edges | no cycles · 1 processor
```

---

## RichProgressProcessor

Hierarchical Rich progress bars for graph execution. Requires the `rich` package.

```bash
pip install 'hypergraph-py[progress]'
# or
pip install rich
```

### Usage

```python
from hypergraph import SyncRunner, RichProgressProcessor

runner = SyncRunner()
result = runner.run(graph, inputs, event_processors=[RichProgressProcessor()])
```

### Constructor

```python
class RichProgressProcessor(TypedEventProcessor):
    def __init__(
        self,
        *,
        transient: bool = True,
        force_mode: Literal["tty", "notebook", "non-tty", "auto"] = "auto",
    ) -> None: ...
```

**Args:**
- `transient` - If `True` (default), progress bars are removed after completion. Set to `False` to keep them visible.
- `force_mode` - Controls output mode:
  - `"auto"` (default): notebook kernel → notebook HTML bars, TTY → Rich live bars, else milestone log
  - `"tty"`: force Rich live bars
  - `"notebook"`: force the notebook HTML bar renderer
  - `"non-tty"`: force plain-text milestone logging (useful for CI/log pipelines)

Retried attempts reach every renderer as cumulative truth (`n↺` on the node's
bar), and the completion line carries the run-level header
`N/total · F failed · R retries · C cached`.

### Visual Output

**Single run:**

```text
📦 my_graph ━━━━━━━━━━━━━━━━━━━━ 100% 3/3
```

**Nested graph:**

```text
📦 outer_graph ━━━━━━━━━━━━━━━━━ 100% 3/3
  🌳 inner_rag ━━━━━━━━━━━━━━━━━ 100% 2/2
```

**Map operation:**

```text
🗺️ scrape_graph Progress ━━━━━━━ 100% 50/50
  📦 fetch ━━━━━━━━━━━━━━━━━━━━━ 100% 50/50
  📦 parse ━━━━━━━━━━━━━━━━━━━━━ 100% 50/50
```

**Map with failures:**

```text
🗺️ scrape_graph Progress ━━━━━━━ 100% 50/50 (3 failed)
  📦 fetch ━━━━━━━━━━━━━━━━━━━━━ 100% 50/50
  📦 parse ━━━━━━━━━━━━━━━━━━━━━  94% 47/50
```

### Non-TTY Milestones

In non-TTY mode, map progress is logged at fixed milestones (10%, 25%, 50%, 75%, 100%) instead of rendering live bars:

```text
[14:20:00] 🗺️ scrape_graph: 50% (50/100)
```

### Visual Conventions

| Icon | Meaning |
|------|---------|
| 📦 | Regular node (depth 0) |
| 🌳 | Nested graph node (depth > 0) |
| 🗺️ | Map-level progress bar |

Indentation reflects nesting depth. Failed nodes show `[red]FAILED[/red]` in the description.

---

## The Console

`ConsoleProcessor` folds one run's event stream into a bounded payload;
`render_console(payload)` turns it into one self-contained HTML frame; and
`LiveConsole` renders that frame into ONE IPython display handle, updated in
place while the run executes and settled at shutdown — the frame a saved
notebook keeps. In a notebook, `show_progress=True` selects `LiveConsole`
automatically; passing `RichProgressProcessor(force_mode=...)` explicitly
keeps the bars instead.

```python
from hypergraph import AsyncRunner, LiveConsole

console = LiveConsole(item_labels=("orders", "line items"))
result = await AsyncRunner().map(graph, values, map_over="item_id", event_processors=[console])
```

**Constructor (all optional):**
- `item_labels` — unit names per fan-out level (level 0 = the run/map's own items, level 1 = the first nested map's items, ...). Defaults to "items" / "child items".
- `capacity` — a callable returning `[{name, busy, cap, waiting, paused_seconds}, ...]` describing shared work lanes; the Lanes section renders only when provided.
- `title` / `subtitle` — header text; default to the root graph's name.
- `refresh_seconds` (`LiveConsole` only) — in-place re-render cadence.

The console shows hierarchy (nested `as_node().map_over(...)` fan-outs are
first-class rows with their own child counts), the run-level header line
`N/total · F failed · R retries · C cached`, a failures pane, retry and cache
badges — all derived from the run's own events, cumulative truth only.

**Upcoming nodes.** A graph's topology is settled at construction, so every
node is drawn from the first frame, in the graph's own execution order,
instead of appearing only once work reaches it. `RunStartEvent.plan` carries
`Graph.execution_plan()`, and each row reads:

| row state | meaning |
|---|---|
| `queued` | in the graph, not started yet — it runs if the run reaches the end |
| `may run` | a gate or route controls it (`Graph.controlled_by`); it may never run at all |
| running / done | measured, with its share, median and badges |

A gated node that never ran stays `may run`: the branch not taken is neither
a failure nor an omission, and the console never presents an uncertain node
as pending. The durable submission watch has no equivalent — the Run Home
read models expose no per-run pending node boundary — so it reports condition
and elapsed only, never a guess.

**The reader's collapse survives the refresh.** A live frame replaces the
whole display handle several times a second, which would otherwise wipe any
expand/collapse the reader chose. Every frame carries a small inline script
that re-applies the stored collapse and selection before paint, keyed by a
stable per-graph key (`hypergraph:console:<key>:…`) in `localStorage`, with a
window-scoped fallback where a front end refuses storage. Row ids derive from
the node path, so they never move between frames. Interactivity itself is
CSS-only: a front end that strips scripts loses the persistence, not the
collapse.

**Theme.** The frame goes through hypergraph's own widget theme wrapper
(`hypergraph._repr.theme_wrap`), which detects JupyterLab, VS Code and Marimo
themes and otherwise follows the system preference; every colour is a CSS
`light-dark()` pair. The console defines no detector of its own.

Attached via `Host.serve(event_processors=[LiveConsole()])` it renders each
durable Run **this process's worker** executes, per-item live (a new root run
resets the fold). A notebook that only SUBMITTED has no events to fold — the
worker may be another process — so a console over durable submissions reads
durable truth instead: `hypergraph.host.watch` (`watch_submissions`,
`SubmissionWatcher`, `ConsolePanel`) folds the same design from Run Home read
models, for both `submit` and `submit_batch`; see [host.md](host.md).

---

## FailureLogProcessor

A failed durable run keeps only the privacy-safe projection of its failure —
`ModuleNotFoundError [HG_NODE_FAILED]: Node 'parse' raised
ModuleNotFoundError.` — so without a live consumer of `error_detail` nothing
records *which* module was missing. `FailureLogProcessor` is that consumer
for deployments without an OpenTelemetry collector: it writes every
`NodeErrorEvent`'s real message and formatted traceback to a standard
`logging` logger, `"hypergraph.failures"` by default, at `ERROR`.

```python
import logging

from hypergraph import AsyncRunner, FailureLogProcessor, HostRuntime

logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")

runner = AsyncRunner(event_processors=[FailureLogProcessor()])

# Durable execution: every Run this runtime's worker executes.
runtime = HostRuntime("runs.db", event_processors=[FailureLogProcessor()])
```

It goes wherever processors go: `SyncRunner(event_processors=...)`, a
per-call `run(..., event_processors=[...])`, `graph.with_processors(...)`,
and `serve(..., event_processors=[...])`.

**Constructor:**

```python
class FailureLogProcessor(TypedEventProcessor):
    def __init__(
        self,
        logger: logging.Logger | str = "hypergraph.failures",
        *,
        level: int = logging.ERROR,
    ) -> None: ...
```

- `logger` — a `logging.Logger`, or a name resolved with `logging.getLogger`.
  `"hypergraph.failures"` is a child of `"hypergraph"`, next to
  `"hypergraph.host"` and `"hypergraph.checkpointers"`.
- `level` — the `int` level of every record. A level name such as `"ERROR"`
  or a `bool` raises `TypeError`.

**One record per `NodeErrorEvent`:**

```text
ERROR hypergraph.failures: node 'parse' in graph 'ingest' failed (run_id=run-96d287c7cec5, workflow_id=doc-7): ModuleNotFoundError: No module named 'pdfminer_missing'
Traceback (most recent call last):
  ...
  File "ingest.py", line 8, in parse
    import pdfminer_missing
ModuleNotFoundError: No module named 'pdfminer_missing'
```

The first line names the node, its graph (dropped for an unnamed graph), the
`run_id`, and `workflow_id` / `item_index` when the event has them, then the
exception type and message. The formatted traceback follows, truncated at
16 KiB like `error_detail` itself. The record has no `exc_info` (the event
carries formatted text, not an exception object) and no `extra` attributes.
The message uses lazy `%`-args, and nothing is formatted when the logger
would drop the record.

The processor mirrors the event stream, so:

- a retried node logs once, when its retries are exhausted; a retry that
  recovers logs nothing;
- each failed `map()` item logs its own record, with its `item_index`;
- a nested failure logs once per nesting level, innermost first —
  `node 'boom' in graph 'inner'`, then `node 'inner' in graph 'outer'` — with
  the same headline;
- it logs node failures only. A run-level failure that emits no
  `NodeErrorEvent` (an `InfiniteLoopError`, for instance) is not logged by
  this processor; `RunEndEvent.error_detail` carries it.

**Where records go** is your logging config. With no logging configured at
all, an `ERROR` record still reaches stderr through Python's
`logging.lastResort`. A record is emitted on the thread that emitted the
event — the caller's thread for `SyncRunner`, a background thread for
`start_run()`, the event loop for `AsyncRunner` and a Host worker — and the
handlers run inline. Stream and file handlers are fine; put a slow network
handler behind `logging.handlers.QueueHandler`. The processor holds no
per-run state, so one instance may be shared by concurrent runs.

**Privacy.** The processor is **opt-in**: nothing is logged unless you
install it. Exception messages and tracebacks can contain sensitive text —
credentials, personal or clinical data — and it writes them verbatim.
Hypergraph persists none of it: every durable record keeps the safe
projection whatever this processor does (see
[the privacy boundary](errors.md#the-privacy-boundary)). Your log handlers,
though, may persist what they receive, so treat the logger's destination
like any other place sensitive data can land. If you want only the safe
projection in your logs, subclass `TypedEventProcessor` and log
`event.error` instead.

---

## EventDispatcher

Manages processor lifecycle and event delivery. You typically don't interact with this directly — runners create it internally from `event_processors`.

```python
class EventDispatcher:
    def __init__(
        self,
        processors: list[EventProcessor] | None = None,
        *,
        strict: bool = False,
    ) -> None: ...

    @property
    def active(self) -> bool:
        """True if there is at least one registered processor."""

    def emit(self, event: Event) -> None:
        """Send event to every processor synchronously."""

    async def emit_async(self, event: Event) -> None:
        """Send event to every processor, using async when available."""

    def shutdown(self) -> None:
        """Shut down all processors. Best-effort unless strict."""

    async def shutdown_async(self) -> None:
        """Shut down all processors, using async when available."""
```

By default dispatch is best-effort — a raising processor is logged and
skipped. With `strict=True` exceptions propagate immediately (useful in
tests). Runners always construct non-strict dispatchers.

---

## Event Sequence

A typical DAG run emits events in this order:

```text
RunStartEvent(graph_name="rag")
  NodeStartEvent(node_name="embed")
  NodeEndEvent(node_name="embed")
  NodeStartEvent(node_name="retrieve")
  NodeEndEvent(node_name="retrieve")
  NodeStartEvent(node_name="generate")
  NodeEndEvent(node_name="generate")
RunEndEvent(graph_name="rag", status="completed")
```

For cached nodes, the sequence includes a `CacheHitEvent`:

```text
NodeStartEvent(node_name="embed")
CacheHitEvent(node_name="embed", cache_key="abc123...")
NodeEndEvent(node_name="embed", cached=True, duration_ms=0.0)
```

For map operations, each item gets its own `RunStartEvent`/`RunEndEvent` pair nested under the map's span:

```text
RunStartEvent(is_map=True, map_size=3)
  RunStartEvent(graph_name="pipeline")   # item 1
    NodeStartEvent / NodeEndEvent ...
  RunEndEvent(graph_name="pipeline")
  RunStartEvent(graph_name="pipeline")   # item 2
    ...
  RunEndEvent(graph_name="pipeline")
  ...
RunEndEvent(status="completed")
```

For nested graphs, `parent_span_id` links inner events to the outer run:

```text
RunStartEvent(graph_name="outer")
  NodeStartEvent(node_name="validate")
  NodeEndEvent(node_name="validate")
  NodeStartEvent(node_name="rag")        # GraphNode start
    RunStartEvent(graph_name="rag", parent_span_id=<outer_span>)
      NodeStartEvent(node_name="embed")
      NodeEndEvent(node_name="embed")
      ...
    RunEndEvent(graph_name="rag")
  NodeEndEvent(node_name="rag")          # GraphNode end
RunEndEvent(graph_name="outer")
```
