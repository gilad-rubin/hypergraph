# Graph API Reference

A **Graph** defines a computation graph from nodes with automatic edge inference.

- **Automatic wiring** - Edges inferred from matching output/input names
- **Build-time validation (`strict_types`)** - Type mismatches caught at construction when `strict_types=True`
- **Hierarchical composition** - Graphs nest as nodes via `.as_node()`
- **Partial input semantics** - `with_entrypoint()` and `select()` narrow inputs to the active subgraph
- **Immutable** - `bind()`, `select()`, `with_entrypoint()`, and other methods return new instances

```python
from hypergraph import node, Graph

@node(output_name="doubled")
def double(x: int) -> int:
    return x * 2

@node(output_name="result")
def add_one(doubled: int) -> int:
    return doubled + 1

# Edges inferred: double → add_one (via "doubled")
g = Graph([double, add_one])
```

Edges are inferred automatically: if node A produces output "x" and node B has input "x", an edge A→B is created.

When multiple producers can satisfy the same consumer input `p`, implicit
inference applies **producer shadow-elimination**:

- Remove edge `u -> v (p)` iff every valid execution path by which `p` could
  flow from `u` to `v` passes through another producer of `p` first.
- If elimination leaves no realizable producer for `(v, p)`, graph
  construction fails with `GraphConfigError` and asks you to add ordering,
  explicit edges, or rename channels.

## Constructor

### `Graph(nodes, *, edges=None, entrypoint=None, name=None, strict_types=False, shared=None, trace_io=False)`

Create a graph from nodes.

```python
from hypergraph import node, Graph

@node(output_name="y")
def process(x: int) -> int:
    return x * 2

# Basic usage — edges inferred from matching names
g = Graph([process])

# With name (required for nesting)
g = Graph([process], name="processor")

# With type validation
g = Graph([process], strict_types=True)
```

**Args:**
- `nodes` (list[HyperNode]): List of nodes to include in the graph
- `edges` (list[tuple] | None): Explicit edge declarations. When `shared` is set, explicit edges are additive (ordering hints on top of auto-inferred edges). Otherwise, disables auto-inference when provided. See [Explicit Edges](#explicit-edges) below.
- `entrypoint` (str | list[str] | tuple[str, ...] | None): Convenience shortcut for `with_entrypoint()`. Required for cyclic graphs. Accepts a node name or list/tuple of node names. See [Entrypoints](#with_entrypointnode_names---graph) below.
- `name` (str | None): Optional graph name. Required if using `as_node()` for composition.
- `strict_types` (bool): If True, validate type compatibility between connected nodes at construction time. Default: False.
- `shared` (list[str] | None): Parameter names that are shared state. Shared params are excluded from auto-wiring — multiple producers are allowed, and nodes read the latest value from run state. The user provides ordering via `edges` or `emit/wait_for`. Shared params are required at `run()` time unless bound. See [Shared State](#shared-state) below.

**Raises:**
- `GraphConfigError` - If duplicate node names exist
- `GraphConfigError` - If multiple nodes produce the same output name (in auto-inference mode without ordering)
- `GraphConfigError` - If `strict_types=True` and types are incompatible or missing

## Properties

### `name: str | None`

The graph's name. Used for identification and required for nesting via `as_node()`.

```python
g = Graph([process], name="my_graph")
print(g.name)  # "my_graph"

g2 = Graph([process])
print(g2.name)  # None
```

### `strict_types: bool`

Whether type validation is enabled for this graph.

```python
g = Graph([producer, consumer], strict_types=True)
print(g.strict_types)  # True
```

### `nodes: dict[str, HyperNode]`

Map of node name → node object. Returns a copy to prevent mutation.

```python
g = Graph([double, add_one])
print(list(g.nodes.keys()))  # ['double', 'add_one']
print(g.nodes['double'])     # FunctionNode('double')
```

### `nx_graph: nx.DiGraph`

The underlying NetworkX directed graph. Useful for advanced graph analysis.

```python
g = Graph([double, add_one])
print(g.nx_graph.edges())  # [('double', 'add_one')]
print(g.nx_graph.has_edge('double', 'add_one'))  # True
```

### `inputs: InputSpec`

Specification of graph input parameters. See [InputSpec Reference](inputspec.md) for details.

```python
g = Graph([double, add_one])
print(g.inputs.required)  # ('x',)
print(g.inputs.optional)  # ()
```

### `outputs: tuple[str, ...]`

All output names produced by nodes in the graph.

```python
g = Graph([double, add_one])
print(g.outputs)  # ('doubled', 'result')
```

### `leaf_outputs: tuple[str, ...]`

Outputs from terminal nodes (nodes with no downstream consumers).

```python
g = Graph([double, add_one])
print(g.leaf_outputs)  # ('result',) - only add_one is a leaf
```

### `selected: tuple[str, ...] | None`

Default output selection set via `select()`, or `None` if all outputs are returned.

```python
g = Graph([double, add_one])
print(g.selected)  # None

g2 = g.select("result")
print(g2.selected)  # ('result',)
```

### `entrypoints_config: tuple[str, ...] | None`

Configured entry point node names set via `with_entrypoint()`, or `None` if all nodes are active.

```python
g = Graph([upstream, downstream])
print(g.entrypoints_config)  # None

g2 = g.with_entrypoint("downstream")
print(g2.entrypoints_config)  # ('downstream',)
```

### `default_event_processors: tuple[EventProcessor, ...]`

Event processors carried by this graph, set via `with_processors()`. Runners
merge them in front of any call-site processors on every run. Empty tuple by
default.

```python
instrumented = g.with_processors(OpenTelemetryProcessor())
print(instrumented.default_event_processors)  # (<OpenTelemetryProcessor ...>,)
```

### `has_cycles: bool`

True if the graph contains cycles.

```python
@node(output_name="x")
def feedback(x: int) -> int:
    return x + 1

g = Graph([feedback], entrypoint="feedback")
print(g.has_cycles)  # True - x feeds back to itself
```

### `has_async_nodes: bool`

True if any node in the graph is async.

```python
@node(output_name="result")
async def fetch(url: str) -> dict:
    return {}

g = Graph([fetch])
print(g.has_async_nodes)  # True
```

### `has_interrupts: bool`

True if any node in the graph is an interrupt node.

```python
from dataclasses import dataclass
from typing import ClassVar

from hypergraph import Graph, interrupt

@dataclass(frozen=True)
class Confirm:  # Stand-in for the companion question-vocabulary package.
    answer_type: ClassVar[object] = bool
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()

@interrupt(answer_name="decision")
def approval(draft: str) -> Confirm:
    return Confirm(prompt="Publish?", evidence=(draft,))

g = Graph([approval])
print(g.has_interrupts)  # True
```

### `interrupt_nodes: list[HyperNode]`

Ordered list of interrupt node instances in the graph.

### `definition_hash: str`

Merkle-tree style hash of graph structure. Used for cache invalidation.

```python
g = Graph([double, add_one])
print(len(g.definition_hash))  # 64 (SHA256 hex string)
```

The hash includes:
- Node names and their definition hashes
- Graph edges (data dependencies)

The hash excludes:
- Bound values (runtime values, not structure)
- Node order in constructor list (normalized by name)

## Methods

### `execution_plan() -> tuple[PlannedNode, ...]`

What this graph MAY do, in execution order, before it does any of it — a
topological ordering of the nodes, computed once and cached. Each
`PlannedNode` (see [events](events.md)) carries:

- `name` — the node's name, as its events will report it
- `certain` — `True` when nothing gates the node; `False` when a gate or
  route controls it (see `controlled_by`), meaning it may never run
- `fans_out` — `True` for a graph node configured with `map_over`

Every `RunStartEvent` carries this as `plan`, which is how the
[console](events.md#the-console) draws upcoming nodes before they start. A
cyclic graph has no topological order; its nodes still appear, in
construction order.

```python
for step in graph.execution_plan():
    print(step.name, "certain" if step.certain else "may run")
```

### `describe(*, show_types=True) -> str`

Return a multiline summary of the active graph scope.

Use `describe()` when you want one scan-friendly answer to:
- what inputs the graph expects
- which values are already bound
- which outputs the configured graph can produce
- which nodes are active in the current scope

Unlike `graph.outputs`, the summary respects scope-defining configuration such as `with_entrypoint()` and `select()`.

For a graph mapped with `map_over(..., identity=...)`, the inputs that each item supplies are left out, because nobody passes them.

By default, type hints are included for both inputs and outputs when available.

```python
@node(output_name="embedding")
def embed(text: str) -> list[float]:
    return [0.1, 0.2, 0.3]

@node(output_name="docs")
def retrieve(embedding: list[float], query: str, top_k: int = 5) -> list[str]:
    return ["doc1", "doc2"]

@node(output_name="answer")
def generate(docs: list[str]) -> str:
    return "done"

g = Graph([embed, retrieve, generate], name="rag")
print(g.describe())
```

```text
# rag
#   Inputs:
#     required: text (str), query (str)
#     optional: top_k (int)
#   Outputs: embedding (list[float]) → docs (list[str]) → answer (str)
#   Nodes: embed → retrieve → generate
```

When you slice the graph, the summary follows the active subgraph:

```python
partial = g.with_entrypoint("retrieve")
print(partial.describe())
```

```text
# rag
#   Inputs:
#     required: embedding (list[float]), query (str)
#     optional: top_k (int)
#   Outputs: docs (list[str]) → answer (str)
#   Nodes: retrieve → generate
```

Hide type hints when you only want names:

```python
print(g.describe(show_types=False))
```

### `bind(values=None, /, **kwargs) -> Graph`

Pre-fill input parameters with values. Returns a new Graph (immutable pattern).

```python
g = Graph([double, add_one])
print(g.inputs.required)  # ('x',)

bound = g.bind(x=5)
print(bound.inputs.required)  # ()
print(bound.inputs.bound)     # {'x': 5}

# Original unchanged
print(g.inputs.required)  # ('x',)
```

**Args:**
- `values` (dict, positional-only): Optional mapping of graph input names to values. Keys use the resolved parent-facing port addresses shown by `graph.inputs.all`.
- `**kwargs`: Named values to bind. Keys must be graph inputs in the current scope. Nested-dict values are accepted for currently namespaced `GraphNode` inputs.

**Returns:** New Graph with bindings applied

**Raises:**
- `ValueError` - If binding a name not recognized as a graph input in the current scope, or if the same key is provided in both the positional dict and as a kwarg.
- `GraphConfigError` - If a nested graph in the current scope already binds the same address, even to the same value, or if graph construction detects another invalid binding for the configured graph scope.

#### Addressing GraphNode inputs

By default, `Graph.as_node()` is flat: the wrapped graph's input names appear directly in the parent graph. Use `as_node(namespaced=True)` when sibling subgraphs need separate inputs with the same local name.

```python
@node(output_name="result")
def inner_func(x: int) -> int:
    return x * 2

inner = Graph([inner_func], name="inner")
outer = Graph([inner.as_node()], name="outer")

print(outer.inputs.required)  # ('x',)
outer.bind(x=5)
```

With a namespaced GraphNode, the parent-facing address is prefixed by the resolved GraphNode name. `bind()` accepts the resolved address, an equivalent nested dict, or a bind on the inner graph before composition:

```python
outer = Graph([inner.as_node(namespaced=True)], name="outer")

# 1. Positional dict, resolved address
outer.bind({"inner.x": 5})

# 2. Kwarg, nested-dict
outer.bind(inner={"x": 5})

# 3. Bind on the inner graph before composing
Graph([inner.bind(x=5).as_node(namespaced=True)], name="outer")
```

All three produce the same `outer.inputs.bound == {"inner.x": 5}`. Use one of them: one graph owns a binding, so binding `inner.x` on `outer` after form 3 raises `GraphConfigError`. To move a value from the inner graph to the outer one, call `inner.unbind("x")` before composing.

For multi-level namespaced nesting, addresses chain (`"middle.inner.x"`) and nested-dicts nest (`{"middle": {"inner": {"x": 5}}}`).

#### Shared flat inputs

Flat GraphNodes participate in the same parent flow as any other node. If a parent node and a nested GraphNode both consume `x`, one `x` value feeds both. This is often what you want for common parameters such as `query`.

```python
@node(output_name="result")
def inner_func(x: int) -> int:
    return x * 2

@node(output_name="final")
def outer_func(result: int, x: int) -> int:  # outer also consumes 'x'
    return result + x

inner = Graph([inner_func], name="inner").bind(x=5)
outer = Graph([inner.as_node(), outer_func], name="outer")

print(outer.inputs.bound)     # {'x': 5}
print(outer.inputs.required)  # ()
```

Use `as_node(namespaced=True)` when sibling GraphNodes need independent values for the same local input name. Use `.expose("x")` on a namespaced GraphNode to intentionally join a specific local port back into the parent flat flow.

#### Shared State and Non-Copyable Objects

Bound values are **intentionally shared** across runs, not deep-copied. This makes `.bind()` ideal for:
- **Stateful objects** (database connections, vector stores, embedders)
- **Non-copyable objects** (objects with thread locks, file handles, C extensions)
- **Dependency injection** (providing shared resources to multiple nodes)

`bind()` is not an override mechanism for active internal graph outputs. If a
value is still produced by an upstream node in the current graph scope, that
producer wins at runtime. To provide a formerly-intermediate value yourself,
first slice the graph so it becomes an input:

```python
scoped = graph.with_entrypoint("retrieve").bind(embedding=my_embedding)
```

```python
class Embedder:
    """Stateful embedder with internal connection pool."""
    def __init__(self):
        self._lock = threading.RLock()  # Non-copyable!
        self._cache = {}

    def embed(self, text: str) -> list[float]:
        with self._lock:
            if text not in self._cache:
                self._cache[text] = compute_embedding(text)
            return self._cache[text]

embedder = Embedder()

@node(output_name="embedding")
def embed_query(query: str, embedder: Embedder) -> list[float]:
    return embedder.embed(query)

# ✅ CORRECT: Use .bind() for shared resources
graph = Graph([embed_query]).bind(embedder=embedder)
```

**Why not use function defaults?**

Function signature defaults are deep-copied per run to prevent mutable default mutation:

```python
# ❌ WRONG: Non-copyable object as signature default
@node(output_name="embedding")
def embed_query(query: str, embedder: Embedder = Embedder()) -> list[float]:
    return embedder.embed(query)

graph = Graph([embed_query])
runner.run(graph, {"query": "test"})
# GraphConfigError: Parameter 'embedder' has a default value that cannot be safely copied.
#
# Solution:
#   Use .bind() to provide this value at the graph level instead:
#     graph = Graph([...]).bind(embedder=your_embedder_instance)
```

The error message explains why copying is needed for signature defaults and suggests using `.bind()` for shared state.

### `unbind(*names) -> Graph`

Remove specific bindings. Returns a new Graph.

```python
bound = g.bind(x=5, y=10)
print(bound.inputs.bound)  # {'x': 5, 'y': 10}

partial = bound.unbind('x')
print(partial.inputs.bound)  # {'y': 10}
```

**Args:**
- `*names`: Names to unbind

**Returns:** New Graph with specified bindings removed

### `add_nodes(*nodes) -> Graph`

Add nodes to the graph. Returns a new Graph (immutable pattern).

Equivalent to rebuilding the graph with the combined node list, then replaying the existing configuration: entrypoints, bindings, selection, and carried event processors are all preserved.

```python
@node(output_name="cleaned")
def clean(raw: str) -> str: return raw.strip()

@node(output_name="words")
def split(cleaned: str) -> list: return cleaned.split()

@node(output_name="count")
def count(words: list) -> int: return len(words)

g = Graph([clean, split]).with_entrypoint("split")
g2 = g.add_nodes(count)
print(g2.entrypoints_config)  # ('split',) — entrypoints preserved
```

**Args:**
- `*nodes`: Nodes to add.

**Returns:** New Graph containing the combined nodes with entrypoints, bindings, and selection replayed

**Raises:**
- `GraphConfigError` - If the graph was constructed with explicit edges, or if the rebuilt graph is structurally invalid (e.g., the added nodes create conflicting producers)
- `ValueError` - If an existing binding is no longer a valid graph input after adding nodes (call `unbind()` first)

### `select(*names) -> Graph`

Set a default output selection. Returns a new Graph (immutable pattern).

This controls which outputs are returned by `runner.run()` and which outputs are visible when the graph is used as a nested node via `as_node()`.

`select` also narrows `graph.inputs` to only the parameters needed to produce the selected outputs. Nodes that don't contribute to those outputs do not run and are excluded from input computation. The one widening: a needed gate keeps all of its targets, everything downstream of them, and whatever those nodes need, in scope, since the route is chosen at run time. Pruning is at this graph's node level: a needed nested graph runs its inner graph in full unless that graph has its own `select`.

```python
from hypergraph import node, Graph

@node(output_name="a_val")
def node_a(x: int) -> int:
    return x * 2

@node(output_name="b_val")
def node_b(y: int) -> int:
    return y + 1

g = Graph([node_a, node_b])
print(g.inputs.required)  # ('x', 'y')

# Select narrows inputs to what's actually needed
selected = g.select("a_val")
print(selected.inputs.required)  # ('x',) - y is not needed for a_val
```

`select` is scope-defining: it narrows what executes, what is required from the caller, and what is returned to the caller.

```python
g = Graph([embed, retrieve, generate])
print(g.outputs)  # ('embedding', 'docs', 'answer')

# Only return "answer" by default
g_selected = g.select("answer")
result = runner.run(g_selected, {"text": "hello", "query": "what?"})
print(result.values.keys())  # dict_keys(['answer'])
```

Runtime `select=` overrides are not supported. Use `graph.select(...)` to configure output scope before calling `run()`.

Because it is scope-defining, `select` is part of durable **Definition identity**: a selected graph and its unselected twin are different Definitions, and submitting one against the other is refused rather than silently running the served graph. `with_entrypoint` is the same. See [Definition Identity](host.md#definition-identity-and-accepts).

**Args:**
- `*names`: Output names to include. Must be valid graph outputs.

**Returns:** New Graph with default selection set

**Raises:**
- `ValueError` - If any name is not in `graph.outputs`
- `GraphConfigError` - If entrypoints are configured and every producer of a selected output is upstream of them (the output could never be produced)

#### Nested graph behavior

When a graph with `select` is used as a nested node, only the selected outputs are visible to the parent graph. Unselected outputs cannot be wired to downstream nodes.

```python
inner = Graph([embed, retrieve, generate], name="rag").select("answer")
gn = inner.as_node()
print(gn.outputs)  # ('answer',) — only "answer" is visible

# Parent graph can only use "answer" from the nested graph
outer = Graph([gn, postprocess])  # postprocess must consume "answer", not "docs"
```

If the parent graph needs an intermediate output, add it to the selection:

```python
inner = Graph([embed, retrieve, generate], name="rag").select("answer", "docs")
```

### `with_entrypoint(*node_names) -> Graph`

Set execution entry points. Returns a new Graph (immutable pattern, like `bind()` and `select()`).

Entry points define where execution starts. Upstream nodes are excluded from the active subgraph -- their outputs become direct user inputs instead of computed values.

```python
from hypergraph import node, Graph

@node(output_name="embedding")
def embed(text: str) -> list[float]:
    return [0.1, 0.2, 0.3]

@node(output_name="docs")
def retrieve(embedding: list[float], top_k: int = 5) -> list[str]:
    return ["doc1", "doc2"]

@node(output_name="answer")
def generate(docs: list[str], query: str) -> str:
    return f"Answer based on {len(docs)} docs"

g = Graph([embed, retrieve, generate])
print(g.inputs.required)  # ('text', 'query')

# Skip embed, start at retrieve
g2 = g.with_entrypoint("retrieve")
print(g2.inputs.required)  # ('embedding', 'query') - embedding is now a user input
```

`embed` is upstream of `retrieve`, so it is excluded from the active subgraph. Its output `embedding` is no longer produced by a node -- it becomes a required user input.

**Args:**
- `*node_names`: One or more node names to use as entry points.

**Returns:** New Graph with entry points configured

**Raises:**
- `GraphConfigError` - If any name is not a node in the graph
- `GraphConfigError` - If any name is a gate node (gates control routing, they cannot be entry points)
- `GraphConfigError` - If a previously selected output becomes unreachable from the configured entry points

#### Chainable

`with_entrypoint` merges with previous calls. Each call adds to the set:

```python
g2 = g.with_entrypoint("retrieve").with_entrypoint("generate")
print(g2.entrypoints_config)  # ('retrieve', 'generate')
```

#### Cycles

Cyclic graphs must be configured with constructor `entrypoint`:

```python
g = Graph([accumulate, generate, should_continue], entrypoint="accumulate")
```

`with_entrypoint(...)` remains useful for DAG slicing and for adding additional entrypoints to an already configured graph.

#### Composes with select and bind

All four dimensions compose -- `with_entrypoint` (start), `select` (end), `bind` (pre-fill), and function defaults (fallback):

```python
g = Graph([embed, retrieve, generate])

# Start at retrieve, only need "answer", pre-fill top_k
configured = (
    g.with_entrypoint("retrieve")
     .select("answer")
     .bind(top_k=10)
)
print(configured.inputs.required)  # ('embedding', 'query')
print(configured.inputs.optional)  # ('top_k',)
```

The combination must be able to produce the selection. If every producer of a selected output is upstream of the configured entrypoints, the graph raises `GraphConfigError` at configuration time (in whichever call completes the combination — the order of `select()` and `with_entrypoint()` does not matter):

```python
g.with_entrypoint("retrieve").select("embedding")
# GraphConfigError: Selected output(s) 'embedding' cannot be produced from entrypoint(s) 'retrieve'.
```

#### Active-set enforcement

`with_entrypoint` is not just input narrowing -- it prevents upstream nodes from executing at runtime. Even if you provide all of `embed`'s inputs, it will not run:

```python
g2 = g.with_entrypoint("retrieve")

# embed never runs, even if you provide 'text'
result = runner.run(g2, {"embedding": [0.1, 0.2], "query": "hello"})
# Only retrieve and generate execute
```

### `with_processors(*processors) -> Graph`

Attach default event processors. Returns a new Graph (immutable pattern).

Carried processors travel with the graph: every runner merges them in front
of any call-site processors — `[*graph.default_event_processors,
*event_processors]` — so carrying processors never replaces what a caller
passes, and vice versa. Accumulative and chainable. See
[Graph-Carried Processors](events.md#graph-carried-processors) for the full
contract.

```python
from hypergraph.events.otel import OpenTelemetryProcessor

instrumented = graph.with_processors(OpenTelemetryProcessor())
SyncRunner().run(instrumented, {"x": 1})  # spans exported, no call-site wiring
```

**Args:**
- `*processors`: `EventProcessor` instances to carry.

**Returns:** New Graph carrying `(*existing, *processors)`

**Raises:**
- `TypeError` - If an argument is not an `EventProcessor`.

### `with_provider_limit(provider_limit) -> Graph`

Cap how many of this graph's function nodes execute at once, process-wide.
Returns a new Graph (immutable pattern).

This is a **work budget** over a scarce, process-local resource (a GPU, a
local model, a subprocess pool, database connections) — never the durable
host's active-Run cap ([`RunHome.max_active_runs`](host.md#host-work-admission)),
and not an HTTP provider's API quota
([Not for HTTP provider quotas](nodes.md#not-for-http-provider-quotas)). The
limiter is a shared object, so two concurrent Runs of this graph draw on the
same permits; that is what a per-call runner budget cannot express.

```python
from hypergraph import ProcessLocalLimiter

budget = ProcessLocalLimiter(max_in_flight=4)
limited = graph.with_provider_limit(budget)
limited.provider_limit is budget          # True
limited.structural_hash == graph.structural_hash  # True — metadata only
```

The binding changes no structure, so `structural_hash` — and therefore
durable-host Definition identity — is untouched. Nested graphs **are**
covered: a graph run inside `as_node()` inherits this budget, and a budget
the nested graph declares itself composes as a narrower one on top. Moving a
node into a nested graph therefore never drops it out of the budget. Waiting
for a permit is neither a failure nor a retry attempt. See
[ProcessLocalLimiter](nodes.md#processlocallimiter).

**Args:**
- `provider_limit`: A `ProcessLocalLimiter`.

**Returns:** New Graph carrying the provider-resource budget

**Raises:**
- `TypeError` - If `provider_limit` is not a `ProcessLocalLimiter`.

### `with_trace_io(trace_io=True) -> Graph`

Set the graph-level default for attaching node inputs/outputs to their
observability spans. Returns a new Graph (immutable pattern). Also available
as the `Graph(..., trace_io=...)` constructor argument.

```python
traced = graph.with_trace_io()
traced.trace_io                              # True
traced.definition_hash == graph.definition_hash  # True — metadata only
```

A node's own `@node(trace_io=True/False)` always overrides this default; a
node that leaves it unset follows the graph. An exporter can refuse payloads
outright with `OpenTelemetryProcessor(redact_payloads=True)`. Payloads ride
spans only — no durable record changes shape or content. See
[Observe execution](../05-how-to/observe-execution.md#node-inputs-and-outputs-on-spans).

**Args:**
- `trace_io`: The default applied to nodes that do not declare one.

**Returns:** New Graph carrying the default

### `as_node(*, name=None, namespaced=False, runner=None, complete_on_stop=False) -> GraphNode`

Wrap graph as a node for composition. Returns a new GraphNode.

```python
inner = Graph([double], name="doubler")
gn = inner.as_node()

# Use in outer graph
outer = Graph([gn, add_one])
```

**Args:**
- `name` (str | None): Node name. If not provided, uses `graph.name`.
- `namespaced` (bool): When `False` (default), the GraphNode's inputs and outputs stay flat in the parent graph. When `True`, inputs and outputs are projected under the resolved GraphNode name, e.g. `retrieval.query` and `retrieval.docs`.
- `runner` (Runner | None): Optional runner instance used only for this nested graph. When omitted, the GraphNode inherits the parent runner.
- `complete_on_stop` (bool): When `True`, a stopped inner graph finishes remaining ready work before returning, so partial inner outputs can flow to downstream parent nodes. Default: False.

**Returns:** GraphNode wrapping this graph

**Raises:**
- `ValueError` - If `name` is None and `graph.name` is None

See [GraphNode section in Nodes Reference](nodes.md#graphnode) for more details.

## Type Validation (strict_types)

When `strict_types=True`, the Graph validates type compatibility between connected nodes at construction time.

### How It Works

For each edge (source_node → target_node):
1. Get the output type from source node
2. Get the input type from target node
3. Check if output type is compatible with input type
4. Raise `GraphConfigError` if incompatible or missing

### Compatible Types

```python
@node(output_name="value")
def producer() -> int:
    return 42

@node(output_name="result")
def consumer(value: int) -> int:
    return value * 2

# Types match - construction succeeds
g = Graph([producer, consumer], strict_types=True)
```

### Type Mismatch Error

```python
@node(output_name="value")
def producer() -> int:
    return 42

@node(output_name="result")
def consumer(value: str) -> str:  # Expects str, gets int
    return value.upper()

Graph([producer, consumer], strict_types=True)
# GraphConfigError: Type mismatch between nodes
#   -> Node 'producer' output 'value' has type: int
#   -> Node 'consumer' input 'value' expects type: str
#
# How to fix:
#   Either change the type annotation on one of the nodes, or add a
#   conversion node between them.
```

### Missing Annotation Error

```python
@node(output_name="value")
def producer():  # Missing return type
    return 42

@node(output_name="result")
def consumer(value: int) -> int:
    return value * 2

Graph([producer, consumer], strict_types=True)
# GraphConfigError: Missing type annotation in strict_types mode
#   -> Node 'producer' output 'value' has no type annotation
#
# How to fix:
#   Add type annotation: def producer(...) -> ReturnType
```

### Union Type Compatibility

A more specific type satisfies a broader union type:

```python
@node(output_name="value")
def producer() -> int:
    return 42

@node(output_name="result")
def consumer(value: int | str) -> str:  # Accepts int OR str
    return str(value)

# Works! int is compatible with int | str
g = Graph([producer, consumer], strict_types=True)
```

### When to Use strict_types

- **Development**: Enable it to catch wiring mistakes early
- **Production**: Enable it for safety in critical pipelines
- **Prototyping**: Disable it (default) for quick experiments

```python
# Quick prototype
g = Graph([node1, node2])  # strict_types=False by default

# Production code
g = Graph([node1, node2], strict_types=True)
```

## GraphConfigError

Raised when graph configuration is invalid.

### Common Causes

**Duplicate node names:**
```python
@node(output_name="x")
def process(a: int) -> int: return a

Graph([process, process])
# GraphConfigError: Duplicate node name: 'process'
```

**Multiple nodes produce same output:**
```python
@node(output_name="result")
def a(x: int) -> int: return x

@node(output_name="result")
def b(x: int) -> int: return x

Graph([a, b])
# GraphConfigError: Multiple nodes produce 'result'
```

Three ways to resolve this:
1. **`emit`/`wait_for`** — Prove ordering between the producers. See [Shared Outputs in a Cycle](../03-patterns/03-agentic-loops.md#shared-outputs-in-a-cycle).
2. **Explicit edges** — Declare the full topology manually via `edges=[...]`. See [Explicit Edges](#explicit-edges) below.
3. **Mutually exclusive gate branches** — Place producers in different branches of an `@ifelse` or `@route` gate.

**Invalid identifiers:**
```python
process.with_name("123-invalid")
# Node names must be valid Python identifiers
```

**Inconsistent defaults:**
```python
@node(output_name="x")
def a(value: int = 10) -> int: return value

@node(output_name="y")
def b(value: int) -> int: return value  # No default!

Graph([a, b])
# GraphConfigError: Inconsistent defaults for 'value'
```

## Explicit Edges

By default, `Graph` infers edges from matching output/input names. Pass `edges` to disable auto-inference and declare the graph topology manually.

```python
from hypergraph import Graph, node

@node(output_name="messages")
def add_query(messages: list, query: str) -> list:
    return [*messages, {"role": "user", "content": query}]

@node(output_name="response")
def generate(messages: list) -> str:
    return llm.chat(messages)

@node(output_name="messages")
def add_response(messages: list, response: str) -> list:
    return [*messages, {"role": "assistant", "content": response}]

chat = Graph(
    [add_query, generate, add_response],
    entrypoint="add_query",
    edges=[
        (add_query, generate),         # messages
        (generate, add_response),      # response
        (add_response, add_query),     # messages (cycle)
    ],
)
```

Both `add_query` and `add_response` produce `messages`. With auto-inference this would raise `GraphConfigError`. Explicit edges make the topology unambiguous.

### Edge Format

Each edge is a tuple of `(source, target)` or `(source, target, values)`:

| Format | Behavior |
|--------|----------|
| `(source, target)` | Values auto-detected from intersection of `source.outputs` and `target.inputs` |
| `(source, target, "name")` | Explicit single value |
| `(source, target, ["a", "b"])` | Explicit multiple values |

Source and target can be node objects or string names:

```python
# These are equivalent
Graph([load, save], edges=[(load, save)])
Graph([load, save], edges=[("load", "save")])
```

When a 2-tuple has no overlapping output/input names, it becomes an **ordering-only edge** — a structural dependency with no data flow.

### Restrictions

- `add_nodes()` raises `GraphConfigError` on a graph with explicit edges. Create a new `Graph` with the complete node and edge lists instead.
- Auto-inference and explicit edges don't mix. When `edges` is provided, only declared edges exist.
- Gate control edges and `emit`/`wait_for` ordering edges are still auto-wired in explicit mode. Don't declare edges from gate nodes to their targets — the explicit edge would override the auto-wired control edge type, affecting visualization.

## Shared State

When multiple nodes read and write the same value (e.g., `messages` in a chat loop), auto-wiring can't determine which producer feeds which consumer. Instead of requiring nested graphs or fully explicit edges, declare the param as **shared**:

```python
from hypergraph import Graph, node, route, END

@node(output_name="messages")
def add_user_message(messages: list, user_input: str) -> list:
    return [*messages, {"role": "user", "content": user_input}]

@node(output_name="response")
def generate(messages: list) -> str:
    return llm.chat(messages)

@node(output_name="messages")
def add_response(messages: list, response: str) -> list:
    return [*messages, {"role": "assistant", "content": response}]

@route(targets=["add_user_message", END])
def should_continue(messages: list) -> str:
    return "add_user_message" if len(messages) < 10 else END

graph = Graph(
    [add_user_message, generate, add_response, should_continue],
    shared=["messages"],
    entrypoint="add_user_message",
    edges=[
        (add_user_message, generate),
        (add_response, should_continue),
    ],
)
```

### How it works

1. **No data edges** are inferred for `messages` — it's excluded from auto-wiring
2. **Multiple producers** (`add_user_message`, `add_response`) are allowed without conflict
3. **Non-shared params** (`user_input`, `response`) are still auto-wired normally
4. **Ordering** must be provided via `edges` or `emit/wait_for` — the explicit edges above become ordering-only edges (since `messages` is shared, no data flows through them)
5. **Initial value** is required at `run()` time: `runner.run(graph, {"messages": [], ...})`

### Connectivity validation

If auto-wiring with shared params leaves the graph disconnected, construction fails with a helpful error showing which node groups need connecting:

```text
Graph is disconnected after auto-wiring with shared=['messages'].

These groups of nodes have no edges connecting them:

  [add_response, generate]
    generate -> add_response (response)

  [add_user_message, should_continue]
    should_continue -> add_user_message (control)

How to fix:
  Add edges=[(node_a, node_b), ...] or emit/wait_for to connect them.
```

### In the visualization

Shared params are omitted from the interactive input lane and from INPUT/INPUT_GROUP rendering, and are rendered as a `%% shared state: messages` comment in Mermaid output.

### `visualize(*, depth=0, theme="auto", show_types=True, separate_outputs=False, show_inputs=None, show_bounded_inputs=None, simplify=True, show_external_inputs=None, filepath=None, fit="readable")`

Render an interactive visualization of the graph.

```python
graph.visualize()                          # Display in notebook
graph.visualize(depth=1, show_types=True)  # Expand nested graphs, show types
graph.visualize(filepath="graph.html")     # Save standalone HTML
graph.visualize(filepath="graph.png")      # Save a picture of the whole graph
graph.visualize(fit="whole")               # Open on every step, however small
```

**Args:**
- `depth` (int): How many levels of nested graphs to expand. Default: 0 (all collapsed).
- `theme` (str): `"dark"`, `"light"`, or `"auto"` (detects from notebook environment). Default: `"auto"`.
- `show_types` (bool): Display type annotations on nodes. Default: True.
- `separate_outputs` (bool): Render outputs as separate DATA nodes instead of direct edges. Default: False.
- `show_inputs` (bool | None): Draw input boxes. `None` means False: the graph shows steps only, and hovering or tapping a step shows its inputs as ghost pills (graph inputs, bound tools, and values whose arrow `simplify` hides). Toggleable from the widget toolbar. Default: None (hidden).
- `show_bounded_inputs` (bool | None): Include bound inputs, faded and dashed, in the input boxes and the ghost pills. `None` means True; False leaves them out of both. Default: None (included).
- `simplify` (bool): Hide data edges a longer path already implies — with `A → B → C`, a direct `A → C` is dropped. Control, ordering, cycle and mutex-branch edges are never dropped. Toggleable from the widget toolbar. Default: True.
- `show_external_inputs` (bool | None): Deprecated alias for `show_inputs`.
- `filepath` (str | None): Save to HTML file instead of displaying inline. A path ending in `.png` saves a picture of the whole graph instead, cropped to it at 2x pixels, drawn in headless Chromium (needs `playwright` and `playwright install chromium`). Default: None.
- `fit` (`"readable"` | `"whole"`): How the view opens. `"readable"` fits the graph to its frame but never zooms below readable text, so a large graph opens on its first steps. `"whole"` always shows every step, however small: an overview embedded in a page or seen on a phone. Default: `"readable"`.

**Returns:** `ScrollablePipelineWidget` if `filepath=None`, otherwise `None` (saves the HTML or PNG file).

See [Visualize Graphs](../05-how-to/visualize-graphs.md) for the full usage guide.

## Complete Example

```python
from hypergraph import node, Graph

# Define nodes
@node(output_name="embedding")
def embed(text: str) -> list[float]:
    return [0.1, 0.2, 0.3]  # Simplified

@node(output_name="docs")
def retrieve(embedding: list[float], top_k: int = 5) -> list[str]:
    return ["doc1", "doc2"]  # Simplified

@node(output_name="answer")
def generate(docs: list[str], query: str) -> str:
    return f"Answer based on {len(docs)} docs"

# Build graph with type validation
g = Graph([embed, retrieve, generate], strict_types=True)

# Inspect graph
print(g.inputs.required)  # ('text', 'query')
print(g.inputs.optional)  # ('top_k',)
print(g.outputs)          # ('embedding', 'docs', 'answer')

# Bind default query
bound = g.bind(query="What is hypergraph?")
print(bound.inputs.required)  # ('text',)

# Create nested graph
g_named = Graph([embed, retrieve, generate], name="rag", strict_types=True)
rag_node = g_named.as_node()
print(rag_node.name)    # 'rag'
print(rag_node.inputs)  # ('text', 'top_k', 'query')
```
