# HyperTable — Design Context

HyperTable is a persistent, incremental table built on Hypergraph graphs.

A Hypergraph graph defines stateless compute — nodes, edges, runners. It runs once, produces output, and forgets. HyperTable adds persistence, identity, and incrementality: run the graph, store the results, and on the next change only recompute what's affected.

The tagline: **a Hypergraph graph where each node's output is a stored column, and a content-key check decides whether to re-run.**


## Glossary

**HyperTable** — the top-level object. Wraps a Hypergraph graph + a store + an identity declaration. Owns materialization operations such as insert/update/delete/sync. Orchestrates runners and sinks.

**Source column** — a column you provide at insert time. Either feeds a node (content key) or doesn't (metadata). Not computed — stored directly.

**Derived column** — a column produced by a node. Stored alongside source columns on the same row. Recomputed when its input column's content key changes.

**Content key** — any source column that feeds a node. Inferred from the graph structure, not annotated. Changing a content key triggers re-derivation of downstream columns. Changing a metadata column (one that feeds no node) does not.

**Column provenance** — per-derived-column state that tracks what produced the current stored value. For each derived column on each row, stored as: `hash(upstream input values + producer node definition hash + relevant component config hashes)`. This enables scoped recompute — swapping an embedder only invalidates columns whose provenance includes that embedder's config, not the whole row. Replaces the single-`_content_key`-per-row model from DerivedTable.

**Routed reconcile** — the exception to settling one derived column at a time. When the node a reconcile reaches is routed by a gate, it cannot be run on its own: which branch runs is the gate's decision, not the planner's. The planner runs the gate's whole slice — the gate and everything downstream of it — in one go, and settles every node that slice covers from that single run, without asking the runner again. A node the gate routed away from did not run and keeps what the row already had; where its column has several producers (a union column), the stamp already recorded for that column wins, rather than restamping it with a branch that produced nothing — except, today, for the very node the reconcile was reached for, which is settled with its own provenance and can be restamped with a branch that did not run (a pinned defect, tracked in #481). The slice is cut from the graph the row belongs to, so a gate inside a `map_over` child graph reconciles a child row from the child's graph, not the root's.

**Row fingerprint** — a row-level hash `hash(all source content-key values + all node definition hashes + all bound-value payloads)`. Used as a fast path: if unchanged, no per-column provenance checks are needed. Incorporates the full derivation plan — source values, node code, component configs, and bound plain values — so swapping a component invalidates the fingerprint even when source values are unchanged. Bound values count **at every depth**: a value bound on a graph mounted as a `GraphNode`, or on a graph nested inside that one, parameterizes derivation exactly like a root binding and moves the fingerprint the same way. **One graph owns a binding**: `bind()` refuses a second one at the same address, so a name bound at more than one depth is bound at that many addresses, and every one of those values both runs and counts as recipe. The mirror of that rule on the input side: a name bound anywhere in a node's subgraph is never a run value for that node, and therefore never a stored source column either — a child table builds no column for a name its child graph binds. (A store written before that rule keeps its dead column on disk; the read and rebuild paths ignore it, so no migration is needed and the child fingerprint does not depend on how the row was produced. "Ignore" is narrow on purpose: only a name that is bound, that the spec declares no column for, and whose stored value is NULL. A column the spec declares, or a user annotation written under that name before the graph grew the binding, holds real data and still reads back — it just cannot be written under that name any more.) Parent and child rows each have their own fingerprint scoped to their respective graph; the parent's additionally carries the mounted child graphs' bound-value payloads, so a child-only recipe change cannot leave the parent row skipped while its children need re-deriving.

**Child fingerprint** — a row fingerprint scoped to the child graph, not the parent graph. Computed from the child's source column values (from the child's item), the child graph's node definition hashes, and the bound-value hashes filtered to the child graph's inputs — the child graph's OWN bindings first, then the root's for the names it leaves open, as the run path does when it binds root components onto the child. This makes child rows skippable on re-insert — if the child's source inputs, graph definition and bound values haven't changed, the child is skipped. A `_compute_child_fingerprint` method handles this separately from the parent fingerprint.

**Identity** — the stable, user-facing key for a row. Declared explicitly on the table (`identity="video_id"`) and at each grain boundary (`map_over(..., identity="utterance_id")`). Used for update, delete, sync matching, and parent-child links. Always explicit — no naming-convention magic. The step a grain fans out over returns a dict: each key is one child row's identity, stored with the key type the step's annotation declares (`dict[int, Page]` → `int`, otherwise `str`), and each value is the row's item. The child key is `(parent identity, child identity)`, compared as text. A value that cannot become child rows — not a dict, a `None` or empty key, a key of another type, two keys with one text (`DuplicateChildIdentityError`), an item whose own identity field differs from its key — is REFUSED with `ChildItemsError` before any child graph runs and before any child row of that parent is written, every child table of the row checked together; under `on_error="store"` the parent becomes an error row. An empty dict, or a step a gate turned off, means no child rows. No new row gets an empty identity; one that an earlier version stored stays readable. A child table is named after its child identity, so two `map_over` boundaries whose identities resolve to one table name, or one that resolves to the root table's name, are refused at table analysis with `GraphConfigError`; so is a root or child table that resolves to the recipe journal's reserved table name (`recipe_journal`).

**Grain** — the unit of identity for a table's rows. A video-grain table has one row per video. An utterance-grain table has one row per utterance. A new grain starts at a `map_over` boundary.

**Grain boundary** — the point where a 1:N expansion creates a new collection of rows with its own identity. In the graph, this is a `map_over` node. Before the boundary: parent-grain rows. After: child-grain rows. No special `explode` primitive needed — `map_over` is standard Hypergraph.

**Derived table** — the child-grain table created at a grain boundary. Has its own identity, its own derived columns, and a parent link back to the root table. Example: the utterance table is derived from the video table via `split_utterances` + `map_over`.

**Parent link** — auto-stamped on each child row. Records which parent row produced it (e.g., `_parent_id="v1"` on every utterance from video v1). Used for cascade delete and scoped re-derivation. The child table's primary key is the composite `(_parent_id, child_identity)` — child identities are scoped by parent, not globally unique. Two parents can both emit `utterance_id="u0"` without collision.

**Write generation (`_write_gen`)** — a monotonic counter per table, incremented on each mutating operation. Stored as an internal column on every row. Used for crash-safe upserts: new rows are written with the current generation, old rows are deleted by `(logical_key) AND _write_gen < current`. On recovery, duplicates (same logical key, different generation) are resolved by keeping the highest generation. Skipped children (fingerprint match) get their `_write_gen` bumped to survive cleanup.

**History (`keep_history=True`)** — every version of every row of a root table and its child tables. The live table holds only the newest rows; `<table>__history` holds each version that ended, with the version that ended it (`_history_end`), and one entry for each removal (`_history_removed`).

**Version (`_history_version`)** — a counter per root table that moves once per commit, and only when a public value or a `RowStatus` changed. It is the number in `as_of=`, `versions()` and `last_version`. One root row with its child rows is one commit; one `set()` is one commit.

**Revision** — the other counter per root table. It moves on every commit, one that only stamps a new recipe included, and is written to `_write_gen`. A write notes the revision before its first read of a row and commits only if nothing touched that row or its child rows since; otherwise `StaleRowError`. It never leaves the store.

**Row status (`_status`)** — an internal column on every row: `"complete"` (derivation succeeded), `"waiting"` (blocked on a human answer), `"error"` (derivation failed under `on_error="store"`), or `"partial"` (some derived columns succeeded, others were nulled by an attributable node failure). Rows with `_status=None` are treated as `"complete"` for migration safety — pre-upgrade rows lack this column and must not be re-processed.

**Error message (`_error`)** — an internal column storing `None` (success) or `"{ExceptionType}: {message}"` (failure). Only populated when `on_error="store"` and derivation fails — on an error row it is the failure that ended the row, on a partial row the first failure the run could attribute to a node.

**Error policy (`on_error`)** — a HyperTable constructor parameter controlling failure behavior. `"raise"` (default) propagates exceptions as before. `"store"` writes an error row with source columns preserved, derived columns as `None`, `_status="error"`, and the exception recorded in `_error`. Error rows with matching fingerprints are retried (not skipped) on the next insert/sync. The policy propagates through `bind()` and `with_runner()`.

**Error row** — a row written under `on_error="store"` when derivation fails. Contains: identity column, source columns (preserved from input), derived columns (`None`), `_row_fingerprint` (computed normally), `_status="error"`, `_error` (exception string), `_write_gen` (current), provenance columns (`None`). On retry, the fingerprint matches but `_status="error"` prevents skipping, so the graph re-runs.

**Partial row** — a row written under `on_error="store"` when the runner could blame the failure on a node: the derived columns the run produced are stored with their provenance stamps, every column the run did not produce is `None` with a recorded reason, and `_status="partial"`. It counts as stale in `status()`, never fresh, and the next `sync()` re-derives exactly the null columns through the column-scoped reconcile path — the columns it kept are not paid for twice. A partial row names every node of its graph that failed with a `node_error` change. A failed fan-out boundary also leaves a partial row: the parent stores no column for the mapped items, so the columns that succeeded stand, the earlier child rows stay as they are, and the next `sync()` re-runs only the boundary — unless the boundary also produces a stored parent column, in which case the whole graph runs again for the row. A failure the runner cannot attribute to a node, one that leaves no derived column standing, or one on a top-level node of this table's graph that owns no stored column and is not a fan-out boundary (nothing a column change could name, nothing a column-scoped heal would run again) is an error row instead: a row never claims column granularity the run cannot support. A stopped run leaves partial rows too: it blames no node, so every column and fan-out it did not finish is `not_run`, and a child row it cut short is an error row. Under `on_error="raise"` a stopped run stores nothing of a row it did not finish: a new row stays absent, and a stored row and its child rows stay as they were.

**Column change (`_changes`)** — an internal column on a partial row: one JSON entry per nulled column recording the column, the node, and a reason code. `node_error` means that column's own producer raised (the entry carries its message); `upstream_error` means a failed node reaches that producer through the graph, so its inputs never arrived; `not_run` means nothing on the column's own path failed and the run, by a failure elsewhere or a stop, simply ended before its producer finished. A column whose producer ran and returned `None` gets no entry — that is a value, not a failure. A failed fan-out boundary gets one `node_error` entry per `map_over` input, however many child tables map over it, naming that input instead of a stored column (so the name is not a key of the row), with the boundary as the node. Read as typed `ColumnChange` values through `table.partial()`.

**Reserved names** — column names that collide with internal columns are rejected at graph analysis time: `_status`, `_error`, `_changes`, `_row_fingerprint`, `_write_gen`, `_parent_id`, `_history_version`, `_history_end`, `_history_removed`, and any name starting with `_provenance_`. This applies to identity and source columns. A table name that starts with `_history_` or ends with `__history` or `__head` is rejected too. Derived column names with a `_` prefix are already rejected by the Graph layer's output name validation.

**`include_status`** — a parameter on `get()`, `children()`, `filter()`, and `filter_children()` that includes `_status` and `_error` in returned rows. Without it, these fields are stripped for backward compatibility.

**`SyncResult.errors`** — a `tuple[ErrorRow, ...]` field on `SyncResult` populated when `on_error="store"`. Each `ErrorRow` contains `identity` (dict), `error_type` (str), and `error_msg` (str) for programmatic inspection of which items failed during `sync()`.

**Sink** — writes results to the store as they're ready. The `Sink` protocol + `LanceSink` are already built (on `feat/materialization-streaming`). Supports write-as-ready streaming — no buffering the whole batch.

**Pin / Override** (v2) — manually set a derived column's value, skipping its node. The pinned value survives re-derivation from upstream (e.g., a pinned transcription isn't overwritten when re-syncing). Downstream columns still cascade from the pinned value. Deferred to v2 pending a full state-machine spec (allowed columns, unpin behavior, content-key updates, recompute/sync/delete rules).

**Recompute** — re-run a node for all rows, triggered by a component change (e.g., swapping the embedder model). Only the affected column and its downstream columns recompute. Unrelated columns are untouched.

**Schema evolution** — what happens when you change the graph and reopen an existing table. Safe changes (add column, change logic) happen automatically. Destructive changes (drop column, rename, backfill) require an explicit call. The principle: no silent data loss, no unbounded surprise compute.

**Query graph** — a normal Hypergraph graph that reads from a populated store at query time (e.g., hybrid search with BM25 + vector + reranking). It is agnostic to HyperTable: HyperTable may have produced the stored rows, but query-time retrieval does not bind or call the HyperTable object.

**Excluded column** — a column that no row stores: a step's output, or a field of the mapped items that a step returns. `as_table(exclude=...)` names it, or an `@node(ephemeral=True)` step makes it (an *ephemeral output*). Its value is a **Left-out value**. Later steps read it, and the row keeps only its `_provenance_<column>` stamp, which holds a digest of the value. A mapped-item field that the item did not give is *omitted*, which is not the same as `None`: an omitted field takes the child step's default.

**Replay** — one more run of a step, only to get back a value that no row stores: a Left-out value, or the dict behind a `map_over`, for a child step that reads an excluded field of it or a root step that reads the dict. The value is handed on and not stored. It has to match what the rows that stay were made from: a step's output matches its digest, unless everything made from it runs in the same write, and a dict matches the child rows.

**Schema mismatch** — what HyperTable detects when the graph's derived columns don't match the stored table's columns. Each mismatch type has a specific resolution: auto for safe changes, error-with-guidance for destructive changes.


## How Construction Works (Graph Analysis)

When you write `HyperTable([nodes], identity=..., store=...)`, the constructor analyzes the graph to build the table schema. No magic — it reads the structure Hypergraph already exposes.

```python
# Hypergraph already provides all of this:
graph.inputs.required    # → {"path"}               unbound inputs = source columns
graph.inputs.bound       # → {"model", "embedder"}  bound values = components (not stored)
node.data_inputs         # → ["path"]               what a node consumes
node.data_outputs        # → ["audio_path"]          what a node produces = derived column
nx.topological_sort(g)   # → execution order
map_over_node.map_config # → {map_over="utterances", identity="utterance_id"}
map_over_node.inner_graph # → the subgraph (process_utterance)
```

The construction logic walks the graph in topological order:

1. **Identity column** — from the explicit `identity=` parameter.
2. **Source columns** — from `graph.inputs.required` (unbound graph inputs). Each is a content key because it feeds a node.
3. **Metadata columns** — discovered at first insert. Extra kwargs that don't match any graph input are stored but don't trigger re-derivation.
4. **Derived columns** — for each non-map_over node, its `data_outputs` become derived columns on the current table.
5. **Grain boundary** — when a `map_over` node is encountered, a child table is created. The child's identity column is named by `map_over(..., identity=...)` and holds the keys of the dict the step returned, or that each row brings when no step returns it (then the child rows are the only place the dict is kept, and the parent row holds its fingerprint). The child's source columns come from the child graph's inputs (required plus defaulted), minus the identity, the bound components, and any name the child graph itself binds at any depth — a bound name is recipe, not data. The child's derived columns come from the subgraph's nodes (analyzed recursively).
6. **Parent link** — auto-added on the child table. Named `_parent_id`, equals the parent's identity value.

This produces a `TableSpec` per grain — the column names, roles (identity/source/derived/parent_link), which node produces each derived column, and the parent-child relationship.

**Deferred analysis:** Graph analysis and store open happen lazily at first use (first read or write operation), NOT in the constructor. This ensures `.bind()` has already been called, so `graph.inputs.bound` correctly reflects components. The constructor only validates the node list structure (types, wiring).


## Core Design Decisions

### 1. A HyperTable is a Graph with persistence

The declaration looks like `Graph([nodes])` but with a store and identity:

```python
footage = HyperTable(
    [extract_audio, transcribe, to_markdown,
     split_utterances,
     process_utterance.as_node().map_over("utterances", identity="utterance_id")],
    identity="video_id",
    store="lancedb://./data",
    on_error="store",  # write error rows for failed children instead of raising
).bind(model=Whisper(), embedder=Embedder()).with_runner(SyncRunner())
```

Nodes are standard `@node` from Hypergraph. Auto-wiring by name works the same way. `.bind()` works the same way. `.visualize()` works because it IS a graph.

### 2. Nodes are derived columns, not derived tables

Each node adds a column to the table via the equivalent of `df.with_column()`. The DaftRunner already does this — `execute_plan` chains `op.apply(df)` for each node. V1 uses SyncRunner and achieves the same per-row via `map_iter`.

Within a single grain, there is one table with source columns + derived columns. No intermediate tables, no intermediate dataclasses.

### 3. Grain boundaries are map_over, not a new primitive

The 1:N expansion (e.g., split a video into utterances) uses standard Hypergraph `map_over`. No `explode` method needed. Write logic for ONE item (the `process_utterance` subgraph), scale with `map_over`.

The subgraph is a regular Hypergraph `Graph` — testable on its own, has its own `.visualize()`.

### 4. Content keys are inferred from the graph

Any source column consumed by a node is a content key. Any source column NOT consumed is metadata. The graph structure determines this — no `ContentKey` annotation needed.

- `path` feeds `extract_audio` → content key (change triggers re-derivation)
- `title` feeds no node → metadata (change is stored, no re-derivation)

### 5. Identity is always explicit

No naming-convention inference. Two declarations: one on the table, one per grain boundary.

```python
HyperTable([...], identity="video_id")
process_utterance.as_node().map_over("utterances", identity="utterance_id")
```

**Prerequisite:** `GraphNode.map_over(..., identity=..., schema=...)` is a new Hypergraph core API addition. Current `map_over` does not accept `identity=` or `schema=`. Both must be added:
- `identity=` names the child table's identity column, which holds the dict's keys.
- `schema=` declares the child item type (TypedDict or dataclass) so HyperTable can resolve child table columns at construction without executing user code.

If `schema=` is omitted, HyperTable infers it from the split node's typed return annotation (e.g., `dict[str, Utterance]`). If neither is available, construction raises `SchemaError`. Values are stored in `map_config` and exposed via `map_over_node.map_config["identity"]` and `map_over_node.map_config["schema"]`.

### 6. Functions are simple and portable

Node functions take a value and return a value. No framework types, no dataclasses, no HyperTable imports. Components are injected by argument name via `.bind()`.

```python
def extract_audio(path: str) -> str: ...
def transcribe(audio_path: str, model: WhisperModel) -> str: ...
def clean_text(text: str) -> str: ...
def embed(clean_text: str, embedder: Embedder) -> list[float]: ...
```

Testable directly: `assert embed("hello", my_embedder) == [0.1, 0.2, ...]`.

### 6a. Columns store whatever the node returns — including multimodal data

HyperTable doesn't care about column types. A node that returns `str` produces a string column. A node that returns `bytes` produces a binary column. A node that returns `list[float]` produces a vector column.

LanceDB is a multimodal database — it stores text, vectors, images, audio, and video natively. HyperTable leverages this: a node can return actual audio bytes, image data, or any binary payload, and the column stores it directly in LanceDB.

```python
@node(output_name="audio")
def extract_audio(path: str) -> bytes:        # returns actual audio data, not a file path
    with open(path, "rb") as f:
        return f.read()

@node(output_name="json_data")
def transcribe(audio: bytes, model: WhisperModel) -> str:  # takes audio bytes directly
    return model.transcribe(audio)

@node(output_name="thumbnail")
def extract_thumbnail(path: str) -> bytes:    # returns image bytes
    return ffmpeg_extract_frame(path, t=0)
```

The root table stores the video file, extracted audio, and thumbnail as binary columns alongside text columns like `json_data` and `markdown`. All queryable, all incrementally maintained.

This matters for streaming writes: when columns contain large binary data (a 500MB video), write-as-ready via the sink avoids buffering the whole batch in memory.

**Physical schema mapping** (node return type → PyArrow/LanceDB column type):
- `str` → `pa.utf8()`
- `int` → `pa.int64()`
- `float` → `pa.float64()`
- `bool` → `pa.bool_()`
- `bytes` → `pa.large_binary()`
- `list[float]` → `pa.list_(pa.float32())` (LanceDB vector column, enables ANN search)
- `dict` / complex → `pa.utf8()` (JSON-serialized)

Type annotation on the node function determines the physical column type at construction. Missing annotations default to `pa.utf8()` (store as string).

### 7. Runner is separate from the table — set via `.with_runner()`

The runner is not part of the constructor. It's set once via `.with_runner()` and can be overridden per-call. Read-only operations (search, filter, count) don't need a runner at all.

HyperTable supports both `SyncRunner` and `AsyncRunner`. DaftRunner support is future work. With `AsyncRunner`, write operations (`insert`, `sync`, `update`) return coroutines.

```python
# Construction — no runner
footage = HyperTable(
    [extract_audio, transcribe, ...],
    identity="video_id",
    store="lancedb://./data",
).bind(model=Whisper(), embedder=Embedder())

# Set a default runner (returns a new instance)
footage = footage.with_runner(SyncRunner())

# Now write operations use SyncRunner by default
footage.insert(video_id="v1", path="/data/meeting.mp4")

# Read operations never need a runner
footage.get("v1")
footage.count()

# Async variant
footage_async = footage.with_runner(AsyncRunner())
await footage_async.insert(video_id="v2", path="/data/talk.mp4")
```

### 8. Dataclasses are optional, not required

No intermediate dataclasses for each stage. The schema is inferred from:
- Graph inputs → source columns
- Node outputs → derived columns
- Insert kwargs → metadata columns
- `identity=` → identity column

You only need a dataclass if YOU want one (e.g., for type checking the return of `split_utterances`).

### 9. No new library — lives inside Hypergraph

`from hypergraph.materialization import HyperTable`. Same repo, same ecosystem. HyperTable uses Hypergraph's runners, nodes, graphs, and auto-wiring. Hypergraph never knows HyperTable exists — the dependency is one-directional.

### 10. Schema evolution — safe changes auto, destructive changes explicit

When you change the graph and reopen an existing table, HyperTable detects the difference between the new graph schema and the stored table schema. Safe changes apply automatically. Destructive changes require an explicit call.

**Safe (automatic):**
- **Add a column** — a new node in the graph. The first write to the table adds the column, with NULL for existing rows. Reading never changes the store: until that write, a reader sees the column as NULL. A child table the graph gained is created the same way, by its first write. Backfill happens on next sync/recompute if desired.
- **Change node logic** — the content key includes a definition hash of the node function. If the function body changes, existing rows' content keys mismatch → re-derivation on next sync.
- **Change a component config** — swap `Embedder("v1")` for `Embedder("v2")`. The content key includes the component config hash → affected columns recompute on next sync.

**Destructive (explicit call required):**
- **Drop a column** — `footage.drop_column("markdown")`. Removes the column from the table and the node from the derivation plan. No silent data loss.
- **Rename a column** — `footage.rename_column("markdown", "md")`. Preserves data, updates the schema.
- **Backfill** — `footage.backfill("new_column")`. Runs the new node for all existing rows.
- **Full recompute** — `footage.recompute("vector", components={"embedder": Embedder("v2")})`. Re-derives a column for every row with the new component.

The principle: if you can lose data or trigger unbounded compute, you say so explicitly. If it's safe and bounded, it happens automatically.

### 11. Query-time graphs read the store directly

HyperTable materializes rows into a store. Retrieval is a separate Hypergraph graph that opens or receives the queryable store/table directly. The retrieval graph is not attached to HyperTable and does not call HyperTable methods.

```python
@node(output_name="bm25_hits")
def bm25_search(query: str, lance_table) -> list[dict]:
    return lance_table.search(query, query_type="fts").limit(20).to_list()

@node(output_name="query_vector")
def embed_query(query: str, embedder: Embedder) -> list[float]:
    return embedder.embed(query)

@node(output_name="vector_hits")
def vector_search(query_vector: list[float], lance_table) -> list[dict]:
    return lance_table.search(query_vector, vector_column_name="vector").limit(20).to_list()

@node(output_name="merged")
def rrf_merge(bm25_hits: list[dict], vector_hits: list[dict]) -> list[dict]: ...

@node(output_name="results")
def rerank(merged: list[dict], query: str, reranker: CrossEncoder) -> list[dict]: ...

hybrid_search = Graph([embed_query, bm25_search, vector_search, rrf_merge, rerank])

results = SyncRunner().run(
    hybrid_search,
    query="quarterly revenue",
    lance_table=db.open_table("documents"),
    embedder=Embedder(),
    reranker=CrossEncoder(),
)
```

**Why this separation matters:**
- The materialization graph (insert/update) and the query graph are different graphs with different purposes. The materialization graph writes; the query graph reads.
- Query graphs work over any LanceDB table with the expected columns, including tables not produced by HyperTable.
- The query graph is a normal Hypergraph graph — testable, visualizable, composable. Not a special HyperTable concept.

### 12. Excluded columns — values that aren't stored

By default, every node output becomes a stored column. A value that only the next node needs is left out with `@node(ephemeral=True)`, or from outside the graph with `as_table(exclude=["raw_response"])`:

```python
@node(output_name="raw_response", ephemeral=True)
def call_llm(prompt: str, llm: LLM) -> dict:
    return llm.generate(prompt)   # {"answer": "...", "usage": {"tokens": 150, "cost": 0.003}}

@node(output_name="answer")
def extract_answer(raw_response: dict) -> str:
    return raw_response["answer"]
```

If nothing else in the graph needs the value, the simpler answer is to keep it inside the node.

A field of the mapped items that a step returns is left out the same way, with `as_table(exclude=["page_picture"])` or `exclude=["page.page_picture"]`. Fields of a dict that each row brings are refused, since no step can make them again.

**What a row keeps.** The stamp of an excluded column is `u1.<provenance>.<kind>.<fingerprint>`. The kinds are `value` (a fingerprint of type and content), `none` (it was `None`), `omitted` (the mapped item did not give the field), `null` (the row was made from a stored NULL, see "Older rows"), `opaque` (a type nothing can compare, with a random fingerprint) and `skipped` (a gate turned the step off). A column that reads it hashes the digest instead of the value, so freshness is decided without the value.

**When it is needed again.** The step is replayed alone when its stamp is current, no other step makes the name, it is not in a loop and it has no `wait_for`. Otherwise the whole graph runs. Either way the plan is made before any step runs, so no step runs twice in one write.

The step behind a `map_over` dict is replayed once per document, for the child rows whose steps read an excluded field and for a root step that reads the dict (`pages`), also when nothing is excluded.

**Why a mismatch is an error.** A row whose columns were made from two different model answers looks right and is not. So a replay that comes out differently is taken only when everything made from it runs again, and refused otherwise. A replayed dict is compared with the child rows before any step that reads it runs: a root step gets it only when every child row still matches, and under `on_error="store"` only the child rows that differ become error rows.

**Older rows.** Each stamp says which form its readers hashed: a plain stamp, the value; a `u1` stamp, the digest. A row stored before the column was excluded is read as if it had been derived without it, one column at a time, so its fresh columns stay fresh. A NULL in such a row can stand for `None`, a NaN (SQLite stores it as NULL) or an omitted field. When the row's fingerprints show that the field was omitted, it is stamped `omitted`. When they show that its steps read `None`, it is stamped `null`, and a replay may bring any of the three. A column that is stored again keeps its `u1` stamp until the row is derived whole.

### 13. Schema mismatch — every edge case has a specific resolution

When you change the graph and connect to an existing table, HyperTable compares the new graph schema to the stored schema. Every type of mismatch has a defined behavior:

| What changed | What happens | Auto or explicit? |
|---|---|---|
| **Node body edited** | Definition hash changes → content key mismatch → re-derive on next sync | Auto |
| **Component config changed** | Config hash changes → same mechanism as node body | Auto |
| **New node added** | New column added with NULL for existing rows | Auto |
| **Node removed** | Stored column has no producer → error: "column X has no producing node — call `drop_column('X')`" | Explicit |
| **Output type changed** (str → bytes) | Schema type mismatch → error: "column X type changed — call `rebuild_column('X')`" | Explicit |
| **Node renamed** (output_name) | Old column orphaned + new column added → error for orphan (see "node removed"), auto-add for new | Explicit + Auto |
| **Node input wiring changed** | Content key changes (different inputs) → re-derive on next sync | Auto |
| **External table modification** | Not supported — HyperTable owns the schema | N/A |

The principle: safe and bounded → automatic. Ambiguous or lossy → error with a message telling you exactly what explicit call to make.


## What's NOT HyperTable's Job

- **Stateless compute** — that's Hypergraph (graphs, runners, visualization, tracing)
- **Component caching** — that's Hypercache (inside components, cross-id dedup)
- **Config construction** — that's Hypster (factories, `hp.select`, presets)
- **Studio/CLI/product layer** — that's Superposition `sp`

HyperTable only owns: persistent storage, identity tracking, content-key incrementality, cascade, and CRUD operations.


## Open Design Questions

1. **Pin/override semantics** — how does a pinned derived value interact with sync? Current intent: re-derivation from upstream skips pinned rows. Needs a concrete spec.

2. **Multi-column nodes** — a node with multiple outputs (Hypergraph supports this via multi-output packing). How do these map to table columns? The DaftRunner already handles this with `_pack_`/`_unpack_` — same pattern applies.

3. **Fan-in at the table level** — a node that takes inputs from two different sources (e.g., utterance text + video metadata). Within a single grain, auto-wiring handles this. Across grains (child needs parent data), the parent link provides the join key, but the execution model needs to support it.

4. ~~**Error rows**~~ — Resolved in PRD 0005. `on_error="store"` writes error rows with `_status="error"`, source columns preserved, derived columns `None`. Error rows are retried on next insert/sync. `include_status=True` exposes `_status`/`_error` on read methods. `SyncResult.errors` provides programmatic access. See the error policy and error row glossary entries above.

5. **Progress/tracing during materialization** — the `event_processors` gap from the DerivedTable work. SyncRunner/AsyncRunner support events; DaftRunner does not yet.

6. **Lineage visualization** — rendering the full table DAG (source columns → derived columns → grain boundaries → child tables). The graph's `.visualize()` shows compute; HyperTable needs a storage-aware view.

7. **`on_error` for `update()`** — Currently `update()` always raises on failure. Unlike `insert()`, an update operates on an existing good row — writing an error row would destroy valid derived data. Pixeltable's `update()` is also always-raise (atomic rollback via PostgreSQL). The right semantics may be "leave existing row untouched, report failure" rather than "write error row." Deferred pending a concrete use case.


## Relationship to Existing Work

The `feat/materialization-streaming` branch in hypergraph built the foundations:

- **`map_iter`** on SyncRunner/AsyncRunner — streaming execution (Step 1, built)
- **`Sink` protocol + `LanceSink`** — write-as-ready to LanceDB (Steps 2-3, built)
- **`DerivedTable`** — content-key incrementality, cascade, CRUD (built, 92 tests green)
- **DaftRunner `map_dataframe`** — graph-to-columnar translation (built, on main)

HyperTable is the evolution of DerivedTable. It replaces the explicit chain-of-tables API with graph-native composition, replaces per-stage dataclasses with inferred column schemas, and uses standard Hypergraph `map_over` instead of a custom `explode` concept.
