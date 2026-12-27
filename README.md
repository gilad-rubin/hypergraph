<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gilad-rubin/hypergraph/master/assets/hypergraph-white-text.png">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/gilad-rubin/hypergraph/master/assets/hypergraph-dark-text.png">
    <img alt="hypergraph" src="https://raw.githubusercontent.com/gilad-rubin/hypergraph/master/assets/hypergraph-dark-text.png" width="400">
  </picture>
</p>

<div align="center">
  <a href="https://gilad-rubin.gitbook.io/hypergraph"><strong>Docs</strong></a> ·
  <a href="https://github.com/gilad-rubin/hypergraph/issues/new"><strong>Report Bug</strong></a> ·
  <a href="https://github.com/gilad-rubin/hypergraph/issues/new"><strong>Feature Request</strong></a> ·
  <a href="https://gilad-rubin.gitbook.io/hypergraph/getting-started/comparison"><strong>Comparison</strong></a>
</div>

<br>

<p align="center">
  <a href="https://deepwiki.com/gilad-rubin/hypergraph"><img src="https://deepwiki.com/badge.svg" alt="DeepWiki"/></a>
  <a href="https://github.com/gilad-rubin/hypergraph/blob/master/LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"/></a>
</p>

A unified framework for Python workflow orchestration. DAG pipelines, agentic workflows, and everything in between.

- **Unified** - One framework for data pipelines and agentic AI. Same elegant code.
- **Hierarchical** - Graphs nest as nodes. Build big from small, tested pieces.
- **Versatile** - Sync, async, streaming. Branches, loops, human-in-the-loop. No limits.
- **Minimal** - No state schemas. No boilerplate. Just functions.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gilad-rubin/hypergraph/master/docs/spectrum-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/gilad-rubin/hypergraph/master/docs/spectrum-light.svg">
  <img alt="Hypergraph execution spectrum" src="https://raw.githubusercontent.com/gilad-rubin/hypergraph/master/docs/spectrum-light.svg">
</picture>

## Installation

hypergraph needs Python 3.10 or later. Start a project with `uv` (in a project you already have, run only `uv add`):

```bash
uv init --python 3.13 hypergraph-demo && cd hypergraph-demo
uv add "hypergraph-py>=0.2.0b1"
```

Or use `pip`, in a virtual environment:

```bash
pip install "hypergraph-py>=0.2.0b1"
```

The current release is a beta. Naming its version selects it without turning on pre-releases for your other dependencies.

The distribution is named `hypergraph-py`; the Python import remains `hypergraph`.

The base install runs graphs. Add an extra for what you need, for example `pip install "hypergraph-py[checkpoint]>=0.2.0b1"`:

| Extra | What it adds |
|---|---|
| `checkpoint` | Saved runs in SQLite, resume after a crash, and the Durable Host |
| `materialization` | HyperTable on LanceDB, with vector search |
| `batch` | HyperTable on SQLite, without search |
| `cache` | Disk cache for node results |
| `progress` | Progress bars |
| `otel` | OpenTelemetry export |
| `telemetry` | Logfire, with progress bars |
| `daft` | `DaftRunner` for columnar and distributed runs |
| `viz`, `notebook` | Graphs and widgets in Jupyter |
| `all` | All of the above |

Saving a graph as a PNG also needs a browser: `pip install playwright && playwright install chromium`.

> **Beta**: Stable-beta APIs receive a deprecation warning and at least one minor release of grace before removal. Experimental surfaces are identified in the documentation and may change with changelog notes.

## Quick Start

Define functions. Name their outputs. hypergraph connects them automatically.

Save this as `quickstart.py` and run it with `uv run python quickstart.py`, or `python quickstart.py` if you used `pip`. It needs no API key:

```python
from hypergraph import Graph, node, SyncRunner

@node(output_name="embedding")
def embed(text: str) -> list[float]:
    # Your embedding model here
    return [0.1, 0.2, 0.3]

@node(output_name="docs")
def retrieve(embedding: list[float]) -> list[str]:
    # Your vector search here
    return ["Document 1", "Document 2"]

@node(output_name="answer")
def generate(docs: list[str], query: str) -> str:
    # Your LLM here
    return f"Based on {len(docs)} docs: answer to {query}"

# Edges inferred from matching names
graph = Graph(nodes=[embed, retrieve, generate])

# Run the graph
runner = SyncRunner()
result = runner.run(graph, {"text": "RAG tutorial", "query": "What is RAG?"})
print(result["answer"])  # Based on 2 docs: answer to What is RAG?
```

`embed` produces `embedding`. `retrieve` takes `embedding`. Connected automatically.

### Runner Input Shorthand

Runners accept inputs either via `values={...}` or kwargs shorthand.

```python
# Same effect
runner.run(graph, values={"text": "RAG tutorial", "query": "What is RAG?"})
runner.run(graph, text="RAG tutorial", query="What is RAG?")
```

Rules:
- `values` + kwargs are merged.
- Duplicate keys across both raise `ValueError`.
- Kwargs shorthand only accepts flat graph inputs, such as `query=...`.
- Use `values={...}` for dotted or nested graph inputs, such as `{"inner.x": 1}`.
- Runner option names (`select`, `map_over`, `max_concurrency`, etc.) stay reserved.
- If an input name matches an option name, pass it in `values={...}`.

## Examples

### Branching

Route execution based on conditions.

```python
from hypergraph import ifelse

@ifelse(when_true="fast_path", when_false="full_rag")
def check_cache(query: str) -> bool:
    return query in cache

graph = Graph(nodes=[check_cache, fast_path, full_rag, merge])
```

### Agentic Loops

Multi-turn conversations, iterative refinement, agent workflows — define when to loop, when to stop.

```python
from hypergraph import END, Graph, NodeContext, node, route

@node(output_name="docs")
def retrieve(messages: list) -> list[str]:
    return db.search(messages[-1]["content"])

@node(output_name="response")
async def generate(docs: list, messages: list, ctx: NodeContext) -> str:
    chunks = []
    async for chunk in llm.stream(docs, messages):
        ctx.stream(chunk)  # show it live
        chunks.append(chunk)
    return "".join(chunks)

@node(output_name="messages")
def accumulate(messages: list, response: str) -> list:
    return messages + [{"role": "assistant", "content": response}]

@route(targets=["retrieve", END])
def should_continue(messages: list) -> str:
    if len(messages) > 10:
        return END
    return "retrieve"

graph = Graph(
    nodes=[retrieve, generate, accumulate, should_continue],
    entrypoint="retrieve",
)
```

The graph loops back to `retrieve` until `should_continue` returns `END`.

### Hierarchical Composition

Graphs are nodes. Test pieces independently. Reuse across workflows.

```python
# Inner graph: RAG pipeline
rag = Graph(nodes=[embed, retrieve, generate], name="rag")

# Outer graph: full workflow
workflow = Graph(nodes=[
    validate_input,
    rag.as_node(),      # Nested graph as a node
    format_output,
])
```

Each nested graph runs to completion before the outer graph continues. Test the RAG pipeline alone, then compose it into larger workflows.

### Human-in-the-Loop

Pause execution for user input. Resume with a response.

```python
from dataclasses import dataclass
from typing import ClassVar

from hypergraph import AsyncRunner, Graph, interrupt, node

@dataclass(frozen=True)
class Confirm:  # The concrete vocabulary ships in a companion package.
    answer_type: ClassVar[object] = bool
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()

@node(output_name="draft")
def generate_draft(prompt: str) -> str:
    return f"Draft: {prompt}"

@interrupt(answer_name="decision")
def approval(draft: str) -> Confirm:
    return Confirm(prompt="Publish this draft?", evidence=(draft,))

@node(output_name="result")
def finalize(draft: str, decision: bool) -> str:
    return draft if decision else "not published"

graph = Graph(nodes=[generate_draft, approval, finalize])
runner = AsyncRunner()

result = await runner.run(graph, {"prompt": "Write a blog post"})
# result.paused == True; result.pause.value is the Confirm question

result = await runner.run(graph, {
    "prompt": "Write a blog post",
    result.pause.response_key: True,
})
# Completed!
```

### Durable Host

Save work before it runs. A worker executes it, a crash loses nothing, and a question can wait for its answer for days. Needs the `checkpoint` extra.

```python
from hypergraph import HostRuntime

runtime = HostRuntime("./data/runs.db", deployment_version="v1", worker_id="web-1")
post = Graph([generate_draft, approval, finalize], name="post")
host = await runtime.serving(post)

receipt = await host.submit(post, {"prompt": "Write a blog post"})
view = await runtime.client.follow(receipt.run_ref, until="resting")

slot = await runtime.client.get_run_slot(receipt.run_ref)
await runtime.client.answer(receipt.run_ref, pause_id=slot.pause_id, value=True)
```

One SQLite file serves one machine. See [Run Durable Work](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/run-durable-work.md).

### HyperTable

Keep a graph's outputs in a table that derives only what changed. Needs the `materialization` extra.

```python
from hypergraph.materialization import LanceDBStore

@node(output_name="word_count")
def count_words(text: str) -> int:
    return len(text.split())

documents = Graph([count_words], name="documents").as_table(
    identity="document_id",
    store=LanceDBStore("./data/documents"),
)

documents.insert(document_id="d-1", text="Hello table")
documents.insert(document_id="d-1", text="Hello table")  # skipped: nothing changed
documents.update("d-1", text="Hello durable table")      # derived again
documents.get("d-1")["word_count"]                       # 3
```

See [Getting started with HyperTable](https://github.com/gilad-rubin/hypergraph/blob/master/docs/08-hypertable/getting-started.md).

### Native Debugging and OTel Export

- **Native-first** - In supported notebooks, `inspect=True` opens one live view while capturing execution evidence; `result.inspect()` returns an explicit settled display.
- **OTel opt-in** - Add `OpenTelemetryProcessor()` only when you want to export execution data to Jaeger, Honeycomb, Datadog, or another tracing backend.
- **Structured spans** - Hypergraph exports graph/map run spans, child node spans, and explicit attributes such as `workflow_id`, `run_id`, `item_index`, `graph_name`, and `node_name`.

```python
from hypergraph import SyncRunner

# Before: correlate the status, log, and failure surfaces by hand.
result = SyncRunner().run(graph, values, error_handling="continue")
print(result.status, result.log, result.failure)

# After: opt into successful values and open one explicit inspection view.
result = SyncRunner().run(
    graph,
    values,
    inspect=True,
    error_handling="continue",
)
result.inspect()
```

Current-process inspection does not require a checkpointer. Add one only for
resume, fork, retry, restart, or historical queries. Use OpenTelemetry when the
same run must reach an external backend:

```python
from hypergraph import SyncRunner
from hypergraph.events.otel import OpenTelemetryProcessor

result = SyncRunner().run(
    graph,
    values,
    event_processors=[OpenTelemetryProcessor()],
)
```

Nested graphs and `map()` runs show up as a span tree rather than a flat log,
while captured inspect values stay inside Hypergraph. See
[Debug Workflows](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/debug-workflows.md)
for native inspection and
[execution observability](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/observe-execution.md) for OTel setup.

### Control Work After It Starts

Blocking runners remain the simplest path when a caller only needs the final
answer. Background handles add a small live-control seam when an application
must keep serving the user:

```python
# Before: the caller waits until every document settles.
batch = runner.map(document_graph, {"document": documents}, map_over="document")

# After: the caller immediately gets a process-local handle.
handle = runner.start_map(
    document_graph,
    {"document": documents},
    map_over="document",
)

# Maya clicks Stop while work is live.
handle.stop(info={"requested_by": "Maya"})
batch = handle.result(raise_on_failure=False)

print(len(batch))                    # real claimed outcomes
print(batch.requested_count)         # all requested documents
print(batch.unstarted_item_indexes)  # inputs never claimed after stop
```

`AsyncRunner.start_run()` and `start_map()` also return their handle without
`await`; only `await handle.result()` waits. Handles are process-local—use a
checkpointer for durable history and a new execution after process loss, not
for handle reconnection. See
[Control Work After It Starts](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/control-background-execution.md).

See the docs for more patterns: [multi-agent orchestration](https://gilad-rubin.gitbook.io/hypergraph/patterns/05-multi-agent), [rename & adapt](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/rename-and-adapt.md), [batch processing with map](https://gilad-rubin.gitbook.io/hypergraph/how-to-guides/batch-processing), [streaming](https://github.com/gilad-rubin/hypergraph/blob/master/docs/03-patterns/06-streaming.md), and [caching](https://github.com/gilad-rubin/hypergraph/blob/master/docs/03-patterns/08-caching.md).

## Key Features

### Graph Introspection

```python
graph = Graph(nodes=[embed, retrieve, generate])

# What does a graph need?
print(graph.inputs)
# InputSpec(required=('text', 'query'), optional=(), bound={})

# Get a compact human-readable summary of the active graph scope
print(graph.describe())
# unnamed
#   Inputs:
#     required: text (str), query (str)
#   Outputs: embedding (list[float]) → docs (list[str]) → answer (str)
#   Nodes: embed → retrieve → generate

# Pre-fill inputs for reuse
configured = graph.bind(query="What is RAG?")

# Return only specific outputs
focused = graph.select("answer", "docs")

# Start execution from a specific node (skip upstream)
partial = graph.with_entrypoint("retrieve")

print(partial.describe())
# unnamed
#   Inputs:
#     required: embedding (list[float]), query (str)
#   Outputs: docs (list[str]) → answer (str)
#   Nodes: retrieve → generate

# Hide type hints when you just want names
print(graph.describe(show_types=False))

# Enable build-time type checking across node boundaries
graph = Graph(nodes=[...], strict_types=True)
```

### Build-Time Validation

Typos, missing connections, dead ends — caught when you build the graph, not at runtime.

```python
@route(targets=["step_a", "step_c"])  # Typo: the node is called 'step_b'
def decide(x: int) -> str:
    return "step_c"

graph = Graph(nodes=[decide, step_a, step_b])
# GraphConfigError: Gate 'decide' targets unknown node 'step_c'
#
#   -> Available nodes: ['decide', 'step_a', 'step_b']
#
#   Did you mean 'step_a' or 'step_b'?
```

### Interactive Visualization

See your graph structure instantly — in notebooks or as standalone HTML.

```python
graph.visualize()                           # Display in notebook: steps only
graph.visualize(depth=1, show_types=True)   # Expand nested graphs, show types
graph.visualize(show_inputs=True)           # Also draw every input as a box
graph.visualize(show_bounded_inputs=False)  # Leave bound inputs out
graph.visualize(filepath="graph.html")      # Save standalone HTML
```

The diagram shows steps only; hover a step (or tap it) to see its inputs as ghost pills beside it. Bound inputs are included, faded and dashed. Supports dark/light themes, expand/collapse for nested graphs, a Show Inputs toggle, and type annotation display. All assets bundled — works offline.

### Pure Functions Stay Pure

```python
# Test without the framework
def test_embed():
    result = embed.func("hello")
    assert len(result) == 768
```

Your functions are just functions. No state objects to mock. No framework setup.

## Why Hypergraph?

DAG frameworks can't handle agents. Agent frameworks have too much ceremony. You shouldn't need different tools for data pipelines and agentic AI.

Hypergraph spans the full spectrum — from batch data pipelines to multi-turn AI agents — with the same minimal API. See how it [compares to other frameworks](https://gilad-rubin.gitbook.io/hypergraph/getting-started/comparison).

## Design Principles

1. **Pure functions** - Nodes are testable without the framework
2. **Composition over configuration** - Nest graphs, don't configure flags
3. **Unified execution** - Topo over SCCs, local iteration for feedback
4. **Fail fast** - Validate at build time, not runtime
5. **Explicit dependencies** - All inputs visible in function signatures

Execution mental model:
- **DAGs** execute in topological order
- **Cycles** execute as local feedback regions until quiescence
- **Gates** are runtime activation on top of the same model, and control edges participate in SCC planning so gate-driven loops stay in the same execution region

## Architecture Notes

- Runner entrypoints (`run`/`map`) use shared lifecycle templates:
  - `SyncRunnerTemplate` for sync orchestration
  - `AsyncRunnerTemplate` for async orchestration
- Shared input parsing for `values + kwargs` lives in:
  - `src/hypergraph/runners/_shared/input_normalization.py`
- Any future run-level event iterator should reuse the same normalization
  rules; the shipped incremental batch API is `map_iter()`.

## Beyond AI/ML

> **Note**: While the examples above focus on AI/ML use cases, hypergraph is a general-purpose workflow framework. It has no dependencies on LLMs, vector databases, or any AI tooling. Use it for any multi-step workflow: ETL pipelines, business process automation, testing harnesses, or anything else that benefits from graph-based orchestration.

## Documentation

- [Getting Started](https://gilad-rubin.gitbook.io/hypergraph/core-concepts/getting-started) - Core concepts and first steps
- [Routing Guide](https://gilad-rubin.gitbook.io/hypergraph/patterns/02-routing) - Conditional routing, agentic loops, and real-world patterns
- [Philosophy](https://gilad-rubin.gitbook.io/hypergraph/design/philosophy) - Why hypergraph exists
- [API Reference: Nodes](https://gilad-rubin.gitbook.io/hypergraph/api-reference/nodes) - FunctionNode, GraphNode, and HyperNode
- [API Reference: Runners](https://gilad-rubin.gitbook.io/hypergraph/api-reference/runners) - SyncRunner, AsyncRunner, and execution model
- [API Reference: Events](https://gilad-rubin.gitbook.io/hypergraph/api-reference/events) - Event types, processors, and RichProgressProcessor
- [API Reference: Graph](https://gilad-rubin.gitbook.io/hypergraph/api-reference/graph) - Graph construction and validation
- [API Reference: Gates](https://gilad-rubin.gitbook.io/hypergraph/api-reference/gates) - RouteNode, @route decorator, and END sentinel
- [Observe Execution](https://gilad-rubin.gitbook.io/hypergraph/how-to-guides/observe-execution) - Progress bars and custom event processors
- [Run Durable Work](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/run-durable-work.md) - Submit, follow, answer and rerun work that survives a restart
- [HyperTable](https://github.com/gilad-rubin/hypergraph/blob/master/docs/08-hypertable/overview.md) - Tables that derive only what changed
- [Control Work After It Starts](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/control-background-execution.md) - Background handles, cooperative stop, and durable recovery
- [Human-in-the-Loop](https://github.com/gilad-rubin/hypergraph/blob/master/docs/03-patterns/07-human-in-the-loop.md) - `@interrupt` decorator, pause/resume, and handler patterns
- [Caching](https://github.com/gilad-rubin/hypergraph/blob/master/docs/03-patterns/08-caching.md) - In-memory and disk caching for node results
- [Visualize Graphs](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/visualize-graphs.md) - Interactive graph visualization in notebooks and HTML

## License

MIT
