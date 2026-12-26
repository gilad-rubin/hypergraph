# Observe Execution

Hypergraph's event system lets you observe graph execution without modifying your workflow logic. Pass event processors to blocking `runner.run()` / `runner.map()` or background `runner.start_run()` / `runner.start_map()` calls to receive events as they happen.

Use native inspection when a person needs to investigate one current run. Use
events or OpenTelemetry when software must consume many runs:

```python
# Before: inspect status and logs separately after settlement.
result = runner.run(graph, values, error_handling="continue")
print(result.status, result.log, result.failure)

# After: capture successful values and return one explicit inspect view.
result = runner.run(graph, values, inspect=True, error_handling="continue")
result.inspect()
```

The inspect view stays inside Hypergraph and does not require a checkpointer.
See [Debug Workflows](debug-workflows.md) for capture limits, saved-notebook
sensitivity, degraded views, and map failure drill-down.

## Rich Progress Bars

The fastest way to observe execution — hierarchical progress bars powered by Rich.

```bash
pip install 'hypergraph-py[progress]'
```

```python
from hypergraph import SyncRunner, RichProgressProcessor

runner = SyncRunner()
result = runner.run(graph, inputs, event_processors=[RichProgressProcessor()])
```

Output:

```
📦 my_graph ━━━━━━━━━━━━━━━━━━━━ 100% 3/3
  🌳 inner_rag ━━━━━━━━━━━━━━━━━ 100% 2/2
```

Works with `map()` too — failed items are tracked automatically:

```python
results = runner.map(graph, {"url": urls}, map_over="url",
                     event_processors=[RichProgressProcessor()])
```

```
🗺️ scrape_graph Progress ━━━━━━━ 100% 50/50 (3 failed)
  📦 fetch ━━━━━━━━━━━━━━━━━━━━━ 100% 50/50
  📦 parse ━━━━━━━━━━━━━━━━━━━━━  94% 47/50
```

### Non-TTY Fallback (CI and Piped Logs)

`RichProgressProcessor` auto-detects whether stdout is a TTY:

- **TTY**: live Rich progress bars (default terminal experience)
- **Non-TTY** (CI, redirected output): plain-text progress logs

In non-TTY mode, map runs log milestone progress at **10%**, **25%**, **50%**, **75%**, and **100%**:

```text
[14:20:00] 🗺️ scrape_graph: 25% (25/100)
[14:20:08] 🗺️ scrape_graph: 50% (50/100)
```

You can override auto-detection for testing/debugging:

```python
from hypergraph import RichProgressProcessor

# Force plain-text mode even in a local terminal
processor = RichProgressProcessor(force_mode="non-tty")

# Force Rich live bars (useful in tests that provide a TTY-like stream)
processor = RichProgressProcessor(force_mode="tty")
```

## Log Node Failures

Durable records store only the safe projection of a failure — the exception
type, never its message — so a failed run with no collector attached leaves
no clue about *why* it failed. Install `FailureLogProcessor` to send each
failed node's real message and traceback to the standard `logging` logger
`"hypergraph.failures"`:

```python
import logging

from hypergraph import FailureLogProcessor, SyncRunner

logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")

runner = SyncRunner(event_processors=[FailureLogProcessor()])
result = runner.run(graph, {"path": "a.pdf"}, error_handling="continue")
```

Output:

```text
ERROR hypergraph.failures: node 'parse' in graph 'ingest' failed (run_id=run-96d287c7cec5): ModuleNotFoundError: No module named 'pdfminer_missing'
Traceback (most recent call last):
  ...
ModuleNotFoundError: No module named 'pdfminer_missing'
```

Pass `FailureLogProcessor("app.failures", level=logging.WARNING)` to route
records to your own logger, and `HostRuntime(..., event_processors=[FailureLogProcessor()])`
to cover durable runs. It is opt-in because exception text can carry
sensitive data; Hypergraph persists none of it, but your log handlers may.
See [FailureLogProcessor](../06-api-reference/events.md#failurelogprocessor)
for the record format, nesting and retry behavior, and threading.

## OpenTelemetry Export

Use OpenTelemetry when you want Hypergraph runs to show up in external
observability backends such as Jaeger, Honeycomb, Datadog, or Logfire.
Hypergraph's native `result.inspect()` view, failure evidence, and checkpoint
tools remain the primary debugging experience; OTel is the export layer.

```bash
pip install 'hypergraph-py[otel]'
```

```python
from hypergraph import SyncRunner
from hypergraph.events.otel import OpenTelemetryProcessor

runner = SyncRunner()
result = runner.run(
    graph,
    inputs,
    event_processors=[OpenTelemetryProcessor()],
)
```

Hypergraph emits:

- Run spans for graph and `map()` scopes
- Child node spans for node execution
- Span events for supersteps, routing, cache hits, pauses, stops, forks, resumes, and retries
- Explicit attributes such as `workflow_id`, `run_id`, `item_index`, `graph_name`, `node_name`, and batch summary counts

### Attempt Span Events

A retrying or timeout-bearing node stays ONE logical node span. Each callable
invocation projects as a pair of span events on that span —
`hypergraph.attempt.start` and `hypergraph.attempt.end` — carrying
`hypergraph.attempt.*` attributes (`series_id`, one-based `number`,
`max_attempts`, `outcome`, `settlement`, `deadline_scope`,
`deadline_elapsed`, `cancellation_requested`, `duration_ms`, `error_type`,
`retry_scheduled`, `retry_not_before`).

Intermediate failed attempts never mark the node span as error and never
close it; only the terminal escaping failure sets error status. A cache hit
opens no attempts and emits no attempt span events.

### Exception Detail, and Redacting It

Exported spans carry the **real** exception by default: span error status,
`exception.message`, `exception.type`, and `exception.stacktrace` come from
the exact raised exception. This matches standard OTel
`Span.record_exception`, and it is what makes a trace debuggable.

```python
OpenTelemetryProcessor(redact_errors=True)
```

turns that off: the export falls back to the privacy-safe projection —
exception type names and stable `hypergraph.diagnostic.code` values, never
raw message text (which can embed secrets; see the OTel `exception.message`
sensitivity warning). Use it where exception text may carry regulated data.
`exception.type` is unaffected either way; only message text and the
stacktrace are redacted.

The redaction flag governs the **export only**. Durable Hypergraph records —
RunLog, StepRecord, checkpoints, the attempt ledger, `RunResult.to_dict()` —
always store the safe projection, whatever this flag says. The exact
exception object stays local on `RunResult.error` and
`get_failure_evidence(...)`; the in-memory `NodeErrorEvent.error_detail` /
`RunEndEvent.error_detail` fields carry the same raw detail for live
consumers and are never persisted. See
[Errors — diagnostic code registry](../06-api-reference/errors.md#diagnostic-code-registry).

### Node Inputs and Outputs on Spans

Off by default. Opt a node in with `@node(trace_io=True)`, or default a whole
graph with `Graph(..., trace_io=True)` / `graph.with_trace_io()`:

```python
@node(output_name="answer", trace_io=True)
def call_llm(prompt: str) -> str: ...
```

An opted-in node's span carries OpenInference `input.value` /
`input.mime_type` (the input kwargs) and `output.value` / `output.mime_type`
(the outputs by name), JSON-serialized, so Phoenix and similar backends
render them natively.

- **Precedence**: processor kill switch > node explicit > graph default > off.
  A node's own `trace_io=True`/`False` always beats the graph default;
  leaving it unset (`None`) follows the graph.
- **Kill switch**: `OpenTelemetryProcessor(redact_payloads=True)` refuses
  every payload regardless of node or graph opt-ins.
- **Caps**: each value is truncated past `max_payload_chars` (default 4096)
  and then marked `text/plain`, because a cut JSON document is not JSON.
  Values that serialize as neither JSON nor `repr` are omitted; capture never
  fails or slows a run.
- **Boundary**: payloads ride spans only. No durable record changes shape or
  content because a node opted in.

### One Processor Across Concurrent Runs

A single `OpenTelemetryProcessor` — passed to several `run()` calls, or
carried by a graph via `with_processors` — is safe under concurrent
top-level runs. Each run's spans are tracked independently, and the
processor's span sweep happens when the *last* concurrent run settles, not
the first.

Link a run back to its trace with `processor.trace_id_for(run_id)`:

```python
processor = OpenTelemetryProcessor()
result = runner.run(graph, inputs, event_processors=[processor])
trace_id = processor.trace_id_for(result.run_id)  # 32-char hex, or None
```

It is populated when the run's span starts, survives the processor shutdown
the runner performs before `run()` returns, and is kept for the last 1024
runs.

### Tag Spans and Keep the Global Tracer Untouched

`OpenTelemetryProcessor` accepts constructor options for embedding
hypergraph telemetry inside a host platform:

```python
from opentelemetry.sdk.trace import TracerProvider
from hypergraph.events.otel import OpenTelemetryProcessor

provider = TracerProvider()  # private provider — configure exporters yourself

processor = OpenTelemetryProcessor(
    extra_attributes={"deployment.environment": "staging"},
    tracer_provider=provider,
    set_success_status=False,
    enrich_openinference=False,
)
```

- `extra_attributes` is merged onto **every** span the processor creates —
  run roots and node spans alike. All spans rather
  than the root only: it is cheap, and lets backends filter on any span.
  Hypergraph's own attributes win on key collisions.
- `tracer_provider` writes spans on the provider you pass instead of the
  global one. The global tracer provider is neither consulted nor modified —
  a host can keep its provider fully private. With the default `None`, the
  tracer is looked up on the global provider exactly as before.
- `set_success_status=True` explicitly marks genuinely completed spans `OK`.
  The default is `False`, following the OTel instrumentation-library rule;
  paused, stopped, partial, and failed work is never marked `OK`.
- `enrich_openinference=True` adds `openinference.span.kind=CHAIN` and
  `graph.node.*`. This is Hypergraph's opt-in interpretation: `graph.node.id`
  and `.name` are the logical graph/node name, while `.parent_id` is the
  containing logical graph/node name (not an OTel span id, workflow id, or DAG
  edge). OpenInference does not itself guarantee this mapping.

Span names use user vocabulary; structure is in `hypergraph.span.role`:

```text
outer                       role=graph
└── inner                   role=graph, node_name=inner
    └── double              role=node
```

The first child run of each live ordinary node is structurally collapsed into
that node's physical span. This applies independently per owner and at every
nesting depth. A nested map therefore uses the owner as `role=map`, followed
by stable `<graph>.item` item spans. `role=node` selects ordinary node work
only; `role=graph|map` includes collapsed GraphNodes. To select every node
execution, ordinary and collapsed, filter for the presence of
`hypergraph.node_name`.

On a collapsed span, outer node identity stays at `graph_name`, `run_id`,
`workflow_id`, and `duration_ms`; inner values are under
`hypergraph.nested.*`. Batch and lineage attributes remain at their existing
keys. A collapsed run's resume/fork/retry links are added after span creation,
so they remain queryable but cannot influence head sampling. The same is true
of the collapsed `graph`/`map` role and nested/map/lineage attributes: the
owner span starts as a node before the processor observes its child run. Use
tail sampling when those final attributes must influence retention. Eventless
delegation and a checkpoint-restored GraphNode emit no child run: their
uncollapsed span stays `role=node` with no `nested.*`, and ambient context is
still restored normally.

Migration from prefixed spans has four breaking parts: names no longer have
`graph `/`map `/`node ` prefixes; nested GraphNodes produce one span instead
of two; the identity keys on that span now mean the outer node and inner
identity moved to `nested.*`; and OTel API, SDK, and HTTP exporter now require
at least 1.24 for post-creation lineage links. Extra attributes cannot spoof
Hypergraph-owned role, identity, or nested attributes.

### Ambient Context: Third-Party Telemetry Nests Under Node Spans

While a run executes, `OpenTelemetryProcessor` makes its spans the **ambient
OTel context** for the code they cover — the run root around the run, each
node span around that node's body. Any OTel-instrumented library called
inside a node (an openinference-instrumented OpenAI client, an agent SDK, a
database driver) parents its spans under the node span automatically, with
zero coupling on either side:

```python
from opentelemetry import trace
from hypergraph import Graph, SyncRunner, node
from hypergraph.events.otel import OpenTelemetryProcessor

tracer = trace.get_tracer("my.instrumentation")

@node(output_name="answer")
def call_llm(prompt: str) -> str:
    # Any instrumented call here — this explicit span stands in for one —
    # picks up the node span as its parent from the ambient context.
    with tracer.start_as_current_span("ChatCompletion"):
        return llm.complete(prompt)

SyncRunner().run(Graph([call_llm], name="rag"), {"prompt": "hi"},
                 event_processors=[OpenTelemetryProcessor()])
```

```text
rag
└── call_llm
    └── ChatCompletion        ← nested under the node, same trace
```

Without ambient activation the `ChatCompletion` span would attach to
whatever context was current before `.run()` — a sibling of the node at
best, a separate trace when no outer span existed. Activation holds for
`SyncRunner`, `AsyncRunner` (concurrent nodes each get their own context —
no cross-node or cross-map-item leakage), and per-item map runs. The
previous ambient context is restored when the run ends, including on
failure. Runs without an `OpenTelemetryProcessor` never touch OTel context
(nothing is imported or attached).

Span *parentage* is unchanged by activation — hypergraph still parents its
own run and node spans explicitly, so exported span structure is identical
to before; activation only changes what
`opentelemetry.context.get_current()` returns inside the bracketed code.

To correlate your own logging with the current node span from inside a node body, call `current_node_span()`:

```python
from hypergraph import Graph, node, SyncRunner, current_node_span

@node(output_name="result")
def do_work(x: int) -> int:
    ref = current_node_span()
    # NodeSpanRef(run_id="...", span_id="...", node_name="do_work", graph_name=...)
    my_logger.info("processing", extra={"span_id": ref.span_id if ref else None})
    return x * 2

runner = SyncRunner()
runner.run(Graph([do_work]), {"x": 5})
```

`current_node_span()` returns `None` outside of node execution (for example, if called at module import time).

Its `workflow_id` names the persisted workflow the node runs in, so code deep inside a node (a tool an agent calls, a
log handler) can say which durable run it belongs to: the `workflow_id` given to `run()`, and for one item of a Host
Batch, `"<batch workflow_id>:<item key>"`. It is `None` for a run with no workflow id. `run_id` is the runner's own
id for the run's events, not the workflow's.

`current_node_span` and `NodeSpanRef` are exported from `hypergraph` and
`hypergraph.runners`, and their defining module, `hypergraph.runners.observability`,
is a public path — an instrumentation library that soft-imports the accessor can
depend on it:

```python
try:
    from hypergraph.runners.observability import current_node_span
except ImportError:  # hypergraph not installed
    current_node_span = lambda: None
```

Mapped work uses a parent `map` span plus child graph spans per item:

```text
evaluate_batch                    role=map
├── evaluate_batch.item   item_index=0
├── evaluate_batch.item   item_index=1
└── evaluate_batch.item   item_index=2
```

Parent `map` spans export aggregate outcome attributes instead of vague blobs:

- `hypergraph.batch.total_items`
- `hypergraph.batch.completed_items`
- `hypergraph.batch.failed_items`
- `hypergraph.batch.paused_items`
- `hypergraph.batch.stopped_items`
- `hypergraph.batch.outcome`

These counts describe real settled child outcomes. If Maya stops a ten-item
background map after four items were claimed, OTel exports counts for those
four real children and `hypergraph.batch.outcome="stopped"`. Read
`MapResult.requested_count == 10` and `unstarted_item_indexes` for the requested
scope; Hypergraph does not add synthetic child spans or a new OTel requested
count.

Rich native debugging data stays inside Hypergraph on purpose:

- Raw inputs and outputs
- Checkpoint snapshots
- Streamed chunks
- Inspect-only UI payloads

`StopRequestedEvent.info` preserves the first accepted stop request. The OTel
stop span event records that the request occurred but intentionally does not
export the arbitrary `info` payload. Repeating `handle.stop(...)` or
`runner.stop(...)` does not rewrite native event metadata. A stopped background
map always emits one parent-level stop event, even if no child was claimed.

## Custom Event Processors

### Collect All Events

Use `EventProcessor` to receive every event:

```python
from hypergraph import EventProcessor

class ListProcessor(EventProcessor):
    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)

collector = ListProcessor()
runner.run(graph, inputs, event_processors=[collector])

for event in collector.events:
    print(f"{type(event).__name__}: {event.span_id}")
```

### Handle Specific Event Types

Use `TypedEventProcessor` to handle only the events you care about:

```python
from hypergraph import TypedEventProcessor, NodeEndEvent, NodeErrorEvent

class PerformanceMonitor(TypedEventProcessor):
    def __init__(self, threshold_ms: float = 500):
        self.threshold_ms = threshold_ms
        self.slow_nodes = []

    def on_node_end(self, event: NodeEndEvent) -> None:
        if event.duration_ms > self.threshold_ms:
            self.slow_nodes.append((event.node_name, event.duration_ms))
            print(f"⚠️  {event.node_name}: {event.duration_ms:.0f}ms")

    def on_node_error(self, event: NodeErrorEvent) -> None:
        print(f"❌ {event.node_name}: {event.error_type} - {event.error}")

monitor = PerformanceMonitor(threshold_ms=200)
runner.run(graph, inputs, event_processors=[monitor])
print(f"Slow nodes: {monitor.slow_nodes}")
```

### Async Processors

For async runners, use `AsyncEventProcessor`:

```python
from hypergraph import AsyncEventProcessor, AsyncRunner

class AsyncMetricsProcessor(AsyncEventProcessor):
    async def on_event_async(self, event):
        await metrics_client.send(type(event).__name__, event.timestamp)

    async def shutdown_async(self):
        await metrics_client.flush()

runner = AsyncRunner()
result = await runner.run(graph, inputs,
                          event_processors=[AsyncMetricsProcessor()])
```

The async runner calls `on_event_async` when available, falling back to `on_event` for sync processors. You can mix sync and async processors in the same list.

### Route Interleaved Chunks From Nested Graphs and Map Items

Concurrent map items and nested graphs all publish `ctx.stream()` chunks into
the *same* processor, interleaved. Route them with the pair
`(event.workflow_id, event.node_name)`:

```python
from collections import defaultdict

from hypergraph import StreamingChunkEvent, TypedEventProcessor

class ChunkRouter(TypedEventProcessor):
    """Fan interleaved preview chunks out to one sink per streaming node."""

    def __init__(self):
        self.sinks: dict[tuple[str, str], list[object]] = defaultdict(list)

    def on_streaming_chunk(self, event: StreamingChunkEvent) -> None:
        route = (event.workflow_id, event.node_name)
        self.sinks[route].append(event.chunk)
```

Both halves of the key are needed, and neither is enough alone:

- **`workflow_id` is the qualified path**, `<batch>/<item>/<child>/...`. It
  already encodes the map item index *and* the whole nesting path, so you never
  add `item_index` to the key. A child graph that streams from two nodes emits
  two chunk sources under one `workflow_id`.
- **`node_name` is the node's *local* name inside its own graph** —
  `'streamer'`, never `'left.streamer'`. Two nested graphs can each hold a node
  called `streamer`, so the local name is not unique on its own.

| Run shape | `workflow_id` | `node_name` | `graph_name` | `item_index` |
| --- | --- | --- | --- | --- |
| flat run | `wf` | `streamer` | `outer` | `None` |
| nested run | `wf/left` | `streamer` | `drafting` | `None` |
| nested inside a map item | `wf/1/left` | `streamer` | `drafting` | `1` |

`item_index` is `None` for an ordinary `run()` and an `int` only inside
`map()`/`map_iter()`. Use it for display or per-item progress, not as part of
the route — a route built from `workflow_id` needs no `None` special case:

```python
label = f"item {event.item_index}" if event.item_index is not None else "run"
```

`event.parent_span_id` (the span of the emitting node) is public and stable if
you already correlate with spans, but the route above does not need it.

**When there is no `workflow_id`.** `workflow_id` is whatever the caller passed
to `run()`, `map()` or `map_iter()`; it is `None` only when the caller passed
nothing. Route those runs by `run_id`, which is always set and is distinct per
run — including one run per nested child graph and one per mapped item:

```python
route = (event.workflow_id or event.run_id, event.node_name)
```

Prefer `workflow_id` when you have one: it is *your* stable name, so it still
identifies the same node across a resume or a reconnect, while `run_id` is
fresh on every execution.

**The drop policy this inherits.** Preview delivery never backpressures graph
execution. When a slow consumer fills a run handle's buffer, the oldest queued
`StreamingChunkEvent` is discarded first and `handle.dropped_chunks` reports how
many were dropped; lifecycle events are never dropped. A consumer that must see
every chunk uses its own event processor and transport policy, as `ChunkRouter`
above does. See [Streaming](../03-patterns/06-streaming.md) for the full
buffering and sink discussion.

## Carry Processors on the Graph

Instead of threading `event_processors=` through every call site, a graph can
carry its own default processors. The instrumented graph survives being handed
to any runner:

```python
instrumented = graph.with_processors(OpenTelemetryProcessor())

SyncRunner().run(instrumented, inputs)                  # spans exported
await AsyncRunner().map(instrumented, items, map_over="x")  # spans exported
```

`with_processors(...)` returns a **new** graph (immutable, like `bind()`), and
is accumulative — each call appends to what the graph already carries. The
repr shows what a graph carries:

```text
>>> instrumented
Graph: my_graph | 3 nodes | 2 edges | no cycles · 1 processor
```

Two contracts hold (see the [Events API Reference](../06-api-reference/events.md#overview)):

1. Processors observe only and are failure-isolated — a raising processor is
   logged, never breaking the run.
2. Carried processors **merge** with call-site processors, never replace:
   runners dispatch to `[*graph.default_event_processors, *event_processors]`.

Notes:

- `map()` delivers the top-level map events and every per-item event to
  carried processors; `map_iter()` delegates through `run()` per item, so
  carried processors observe each item (there is no top-level map span).
- Nested `GraphNode` sub-runs forward carried processors like call-site ones,
  so an outer graph's processor observes inner-graph events too.
- `DaftRunner` does not support events — it warns and ignores carried
  processors, exactly as it does for explicit `event_processors`.

## Multiple Processors

Pass multiple processors to observe different aspects simultaneously:

```python
result = runner.run(
    graph,
    inputs,
    event_processors=[
        RichProgressProcessor(),    # Visual progress
        PerformanceMonitor(),       # Slow node detection
        ListProcessor(),            # Event collection
    ],
)
```

## Real-World Example: Logging Execution History

```python
import json
from pathlib import Path
from hypergraph import TypedEventProcessor, RunStartEvent, RunEndEvent, NodeEndEvent

class ExecutionLogger(TypedEventProcessor):
    """Write a JSON log of each run for debugging or auditing."""

    def __init__(self, log_dir: str = "logs"):
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(exist_ok=True)
        self._entries = []

    def on_run_start(self, event: RunStartEvent) -> None:
        self._run_id = event.run_id
        self._entries = []

    def on_node_end(self, event: NodeEndEvent) -> None:
        self._entries.append({
            "node": event.node_name,
            "duration_ms": event.duration_ms,
            "timestamp": event.timestamp,
        })

    def on_run_end(self, event: RunEndEvent) -> None:
        log = {
            "run_id": self._run_id,
            "graph": event.graph_name,
            "status": event.status,
            "duration_ms": event.duration_ms,
            "nodes": self._entries,
        }
        path = self._log_dir / f"{self._run_id}.json"
        path.write_text(json.dumps(log, indent=2))
```

## Real-World Example: Route Tracing

Track which paths your routing nodes take:

```python
from hypergraph import TypedEventProcessor, RouteDecisionEvent

class RouteTracer(TypedEventProcessor):
    def __init__(self):
        self.decisions = []

    def on_route_decision(self, event: RouteDecisionEvent) -> None:
        self.decisions.append({
            "node": event.node_name,
            "decision": event.decision,
        })

tracer = RouteTracer()
runner.run(agent_graph, inputs, event_processors=[tracer])

for d in tracer.decisions:
    print(f"  {d['node']} → {d['decision']}")
```

## Error Handling

Event processors use best-effort delivery. If a processor raises an exception, the error is logged but execution continues uninterrupted. This ensures observability code never breaks your workflow.

## See Also

- [Events API Reference](../06-api-reference/events.md) — Full type definitions and dispatcher internals
- [Runners API Reference](../06-api-reference/runners.md) — `event_processors` parameter on `run()` and `map()`
