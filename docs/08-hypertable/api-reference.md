# HyperTable API reference

## Construction

### `Graph.as_table(...)`

```python
table = graph.as_table(
    identity="upload_id",
    store=LanceDBStore("./data"),
    runner=AsyncRunner(),
    page_max_concurrency=16,
    on_error="store",
    name="uploads",
)
```

Parameters:

- `identity: str` — public entity-key column. A step may take it as an input,
  and a child graph's step may take the `map_over(identity=...)` field.
- `store: TableStore` — opened lazily on first use.
- `runner` — execution policy. Defaults to `SyncRunner()`. A runner with no
  `checkpointer` records nothing when you drive the table yourself, but
  inherits the Run Home when the table is derived inside a durable Run, so
  the recipe's per-node cost lands under the Host Run that drove it (see
  [`node_timings`](../06-api-reference/host.md#what-did-the-work-cost)). Pass
  `checkpointer=` to decide that yourself; the table's own runner always wins.
- `page_max_concurrency: int` — maximum independent child-page graphs in
  flight for one parent mutation. Defaults to `16`; synchronous runners
  preserve the same results but execute child pages serially.
- `on_error: Literal["raise", "store"]` — raise immediately or persist a
  typed row error. Defaults to `"raise"`.
- `name: str | None` — physical root table name. The default derives from the
  identity.
- `keep_history: bool` — keep every version of every row, child rows included.
  Defaults to `False`. See [History](#history).
- `exclude: Collection[str]` — step outputs, and fields of mapped items, the
  table does not store. Defaults to none. See
  [Leaving out a step's output](#leaving-out-a-steps-output).

A bound component tells the table its settings through `_config()`, or through
a `cache_key()` that takes no arguments; `_config()` is used when it has both.
Those settings are part of every fingerprint, so changing them re-derives what
the component feeds. `as_table()` and `attach()` warn with the name of each
bound component that has neither: its changes cannot be seen.

Graphs containing interrupts require `AsyncRunner`. Using the default runner
fails on first derivation with `IncompatibleRunnerError` and names the fix.

The returned object is a `HyperTable`. Its `graph` property exposes the graph
artifact, `table_name` exposes the physical root name, and `store` exposes the
analyzed `TableStore` boundary for application-owned catalog or maintenance
operations. Accessing `store` opens the table schema first; callers do not need
to invoke private analysis methods.

Every `map_over` step of the graph itself makes a child table, so `as_table()`
refuses, with a `GraphConfigError`, one that cannot: it has no `identity=`, it
maps over more than one name, or no row can bring the name it maps over (see
[A dict that each row brings](#a-dict-that-each-row-brings)). To keep
only what a later step makes of the mapped results, put the map and that step in
one graph and add it with `as_node()`; a `map_over` inside such a graph needs no
identity.

### Leaving out a step's output

Every step output becomes a column. When one is only a means to the next step,
such as a raw model response or a page image, leave it out. Mark the step, or
name the output when you make the table:

```python
@node(output_name="raw_response", ephemeral=True)
def ask_model(question: str) -> dict: ...

table = graph.as_table(identity="doc_id", store=store, exclude=["raw_response", "page.scan"])
```

The two add up. `exclude` takes `column`, or `table.column` for a name that more
than one table has. `ephemeral=True` leaves out every output of the step, also
where the step sits in a graph you add with `as_node()` and rename. Use
`exclude=["a"]` to leave out one output of several.

The row keeps a fingerprint of the value instead of the value:

- A write that changes nothing the step reads runs nothing.
- A step that reads the value again has it made again, once per write. Steps
  that do not need it stay as they are.
- `rederive("raw_response")` runs its step once, and the steps that read it only
  when the value changed.

Making the value again runs its step alone. When that is not possible the whole
graph runs once instead, decided before any step runs. That is so when the step
is in a loop, has `wait_for`, or is one of two steps that return the same name.
`rederive()` of a step that needs such a value raises `RuntimeError`, and
`rederive_row()` runs it.

No row holds the value, so a call that names the column raises `ValueError`:
`rows()`, `versions()`, every filter, `insert()`, `sync()`, `update()`, `set()`,
`create_index()` and `search()`.

#### A field of the mapped items

The items of a `map_over` often carry something big that one child step reads,
such as the picture of a page. When a step returns the dict, name the field:

```python
from typing import TypedDict

class DrawnPage(TypedDict):
    page_text: str
    page_picture: bytes

@node(output_name="pages")
def draw_pages(pdf: str) -> dict[str, DrawnPage]: ...

@node(output_name="summary")
def summarize_page(page_text: str) -> str: ...

@node(output_name="caption")
def describe_picture(page_picture: bytes) -> str: ...

page = Graph([summarize_page, describe_picture], name="page").as_node().map_over("pages", identity="page_id")
table = Graph([draw_pages, page]).as_table(identity="doc_id", store=store, exclude=["page_picture"])
```

`page.page_picture` names it too. Each child row keeps the field's fingerprint:

- A changed child step that does not read `page_picture` runs without
  `draw_pages`.
- A changed child step that reads it has `draw_pages` run once for the document,
  however many pages and child tables need it. So does a child row that is stored
  as an error.
- A page that leaves the field out and a page that gives `None` stay two things:
  the first takes the child step's default, and neither needs `draw_pages`.
- Child rows that stay are not written again, and what you set on a child row
  stays on it.

The child rows keep everything else from the earlier item, so the field has to
come out the same. Before any child step runs, the write checks that the dict
still has the page under the same key, with the same value in the field. If not:

- `on_error="raise"` raises `ReplayMismatchError` and writes nothing.
- `on_error="store"` makes an `ERROR` row of each page that differs. The other
  pages are derived, and the document's own row stays as it is.

```text
Row '1' of table 'page' needs 'page_picture' again, and this time it came out differently. What else the row
holds came from the earlier item. No step of this row ran.
How to fix: call rederive_row('d') for its parent row, or store 'page_picture'.
```

#### A step that reads the whole dict

A step of the table's own graph may read the dict that another step returns for
`map_over`, also when nothing is left out. No row stores the dict, so when such a
step has to run, the step behind the dict runs again once. Its keys, and every
field that the child rows hold or keep a fingerprint of, have to be the same.
Otherwise the write raises `ReplayMismatchError`, or under `on_error="store"`
leaves the row as it was. Child rows are never written from that dict. A field
that no child step reads is in no row, so a change in it goes unnoticed.

The whole graph runs instead, decided before any step runs, when the dict itself
can change in this write, a child row is missing, a gate turned its step off, or
a field cannot be compared.

#### When the value comes out differently

A model can answer differently the second time. If every step that reads the
value runs in this write, and the row stores nothing else from that step, the new
value is taken. Otherwise the row would keep a column that was made from another
value than the one beside it, so the write raises
[`ReplayMismatchError`](../06-api-reference/errors.md#replaymismatcherror) and
changes nothing:

```text
Row 'd' of table 'doc' needs 'raw' again, and this time it came out differently. 'words' was made from the
earlier one and stays, so 'title' would not match it. Nothing of this row was written.
How to fix: call rederive_row('d'), or rederive('raw') for every row, or store 'raw'.
```

Plain data, bytes, NumPy arrays, dataclasses and Pydantic models are compared by
type and content. Any other type cannot be compared, so if a column made from it
would stay, the write raises before the step that makes it runs again. In a
`rederive()` other steps can have run by then, and still nothing of the row is
written. Under `on_error="store"` the root row stays as it was, and its receipt
says `SKIPPED` with status `ERROR`. A child row becomes an `ERROR` row.

#### What cannot be left out

`as_table()` raises `GraphConfigError` for:

- an input of the graph and the identity;
- a field of the mapped items when each row brings the dict, since only the child
  rows hold it, and a field that `map_over(lineage=...)` names;
- a gate's decision, a person's answer, and an output of a nested graph that asks
  a question;
- a value made before a question, or a field of the mapped item, that is read at
  the question or after it: the answer can come days later, in another write.

The dict that a step returns for `map_over` is never a column, so naming it
changes nothing: name its fields. A table that leaves anything out takes no branch: `attach()`
raises when either graph does.

#### Changing your mind

Leaving out a column that older rows hold runs nothing. A row keeps its old value,
hidden, until the next write derives the row, which clears it. With
`keep_history=True` that is a new version, and `as_of=` still reads the old value
once the column is stored again. A NULL in an older child row can stand for `None`,
a NaN or a field the page left out: unless the row still tells which, the step
behind the dict may return any of them. A saved index or branch that uses the column
makes every write raise until you `drop_index()` it or store the column again.

`exclude=` changes no fingerprint. `ephemeral=True` is part of the decorator, so
adding it to a step without `version=` changes the step's source, and every row
derives again.

To store the column again, take it out of `exclude=`. Rows that were derived
without it show `None`, and `status()` and `sync()` treat them as up to date.
Fill them with `rederive("raw_response", missing_only=True)`: it runs the step
once for each such row, and the steps that read it only where the value changed.
A branch's `sync()` fills them too, but only with the same value. Where the value
comes out differently it raises `ReplayMismatchError` and leaves the row as it
was, so fill those rows with `rederive()` first.

A field of the mapped items is filled when its child row is derived again, and
by a branch whose steps read it. `rederive_row()` fills it in every child row of a
document. Until then the row still knows a field that its item left out from one
that was `None`.

### When the graph gains a step

Open a stored table with a graph that has one more step, and the first write to
the table adds the step's column, with `None` in the rows already there. A
fan-out the graph gained gets its child table from its first write too. Fill in
the older rows with `rederive(column, missing_only=True)`.

Reading never changes a stored table. Before that first write, `get()` and
`rows()` show the new column as `None`, also when you name it in `columns`, so a
reader that is not allowed to write to a `LanceDBStore` can use the newer graph.

## Declared models and dataclasses

A source, a node output, an answer or a mapped-item field declared as a
Pydantic model or a dataclass, or as a `list` of them, is stored field by
field: a struct column on `LanceDBStore`, JSON text on `SqliteTableStore`. Each
may be `| None`.

- **What a field can be:** `str`, `int`, `float`, `bool`, a `Literal` whose
  values are all one of those, another model or dataclass, a `list` of any of
  these, and any of them `| None`. In a `Literal`, members of a string enum
  (`StrEnum`, or `class Mode(str, Enum)`) count as `str`. Any other type, a
  `Literal` of several types or of other enum members, a field with
  `exclude=True`, a model that contains itself, a `RootModel` and a model with
  `extra="allow"` raise `TypeError` on the table's first use, before the store
  is opened. The message names the field by its path, such as
  `Outline.sections[].created`.
- **What is stored:** the declared fields and their values. An alias, a custom
  serializer and a computed field change nothing.
- **What reads return:** plain dicts and lists.
- **What a node receives:** the model or dataclass its parameter declares, also
  when the value comes from a stored row. A parameter with no such annotation
  receives the plain data. A stored value the model no longer accepts raises
  `ValueError`, or is stored as the row's error under `on_error="store"`.
- **When a field changes:** the nodes that read the model run again. A model, an
  equal dict and the stored value count as the same value.

A column of its own declared as a `Literal` is stored as the type its values
share, so a new `Literal[1, 2]` column holds integers. A column that already
exists keeps the type it was created with. `None` may stand among the values.
Members of a string enum are stored as their text and read back as plain `str`.
A `Literal` of several types, or of members of a plain `Enum` or an `IntEnum`,
raises `TypeError` on the table's first use.

A LanceDB column keeps the fields the model had when the column was created.
After you add a field, a write that holds it raises `ValueError` instead of
dropping it: return the new field from a column of its own, or build the table
under another `name=`.

## Materialization Branches

### `HyperTable.attach(name, *, graph, outputs) -> MaterializationBranch`

Persist another complete derivation recipe over this table's current root
rows. `name` is the stable attachment id. `outputs` maps query roles to logical
terminal columns.

Before, a caller had to build one superset graph, invent output names, and feed
the source collection through that table again:

```python
extended.sync(source_rows)
extended.rederive("vector_v2", missing_only=True)
extended.create_index("candidate", vector="vector_v2")
```

After, the recipe remains complete and the branch reads the existing root:

```python
branch = documents.attach(
    "search-large",
    graph=configured_recipe,
    outputs={"text": "chunk_text", "vector": "vector"},
)
receipt = branch.sync()
query_spec = branch.create_index("candidate")
```

`attach()` writes the branch registration and lineage plan before any
derivation. Reopening the same name with the same recipe returns the persisted
branch; reusing the name for a different recipe raises `GraphConfigError`.

Lineage matching requires both the producing recipe and all upstream lineage.
Matching columns and child grains share physical storage. A changed same-grain
step gets a new column; a changed fan-out step gets a new child table. New
physical names use the stable attachment id, not a display label.

### `MaterializationBranch.sync() -> TableReceipt`

Derive only missing or stale branch artifacts from all current root rows. Do
not pass source rows. With an `AsyncRunner`, await the returned coroutine.

### `MaterializationBranch.status() -> TableStatus`

Project readiness and stale columns without running the graph.

### `MaterializationBranch.output(name) -> MaterializedArtifact`

Resolve a declared output alias to `table`, `column`, and opaque `lineage`.
`references` and `shared` derive from every persisted branch reference plus the
base table; no artifact stores an owner.

### `MaterializationBranch.artifacts() -> tuple[MaterializedArtifact, ...]`

Project every reachable column and child-table artifact for plan inspection.
A child-table artifact has `column=None`; a column artifact names both its
physical `table` and `column`. This read-only reachability view runs no graph
work.

### `MaterializationBranch.create_index(name, *, rows=None) -> dict`

Delegate to the existing named query-spec policy using the branch's declared
`text` and `vector` outputs. Both outputs must resolve to the same grain.

Root `delete()` and collection `sync()` cascade through every registered child
grain, including branches that have not been reopened in the current process.

## Write receipts

```python
class RowStatus(Enum):
    COMPLETE = "complete"
    WAITING = "waiting"
    ERROR = "error"
    PARTIAL = "partial"


class WriteOutcome(Enum):
    INSERTED = "inserted"
    UPDATED = "updated"
    SKIPPED = "skipped"
    HEALED = "healed"
```

`HEALED` is reported by `sync()` or `insert()` when an unchanged parent row
had damaged child rows rebuilt — rows physically missing, stored in error
under `on_error="store"`, or extra rows left behind by an interrupted write —
and everything the repair derived landed healthy. A repair whose retry failed
again healed nothing, so it reports `UPDATED` and the child stays in error for
the next attempt to find. One exception: when the fan-out boundary also
produces a stored parent column, retiring an extra row derives no new row, so
that pass reports `SKIPPED`, as described next, unless re-running the
parent's nodes stored a different value.

`SKIPPED` is a claim about derivation, not about bytes: it means no row was
derived. A pass over an
unchanged parent leaves its unchanged child rows where they are, at their own
write generation (a row that predates the recipe stamp is re-stamped), and
retires the rows whose items are gone; that is bookkeeping, and such a pass
reports `SKIPPED`. Nor does it mean nothing executed: when the fan-out boundary also
produces a stored parent column, the pass runs the graph to establish that the
stored row still stands, derives no new row from it, and reports `SKIPPED`.
Mapped items that share a child identity never settle as `SKIPPED` or
`HEALED`: the write is refused before any child row is written (see
[Child tables](#child-tables)), and under `on_error="store"` the parent is
stored as an `ERROR` row naming the collision. The one exception is a row an
earlier build already stored over colliding items with a recorded count that
matches its present child rows: nothing re-runs its boundary, so it stays
`SKIPPED` until something does.

`PARTIAL` is reported under `on_error="store"` when one node failed and the
other derived columns were produced anyway: those columns are stored, the
failed ones are null, and the row records why (see `partial()`, which also
names the two derivation paths that still write the whole-row shape). A partial
row names every node of its graph that failed. When the failed node is a
fan-out boundary, the row still keeps the columns that succeeded; its change
entry names the `map_over` input rather than a stored column, the child rows
derived earlier stay as they are, and the next `sync()` re-runs only the
boundary — unless the boundary also produces a stored parent column, in which
case the whole graph runs again for the row, as it does for such a boundary
under `SKIPPED` above.
Three failures stay `ERROR`, so a row never claims column granularity the run
cannot support: one the runner cannot blame on a node (a missing input, a
plan-level error), one that leaves no derived column standing, and one on a
top-level node of this table's graph that owns no stored column and is not a
fan-out boundary (a node with no output), which no change entry could name and
no column-scoped heal would run again. A node with no output that fails inside
a mounted graph leaves a partial row, because the heal re-runs that mounted
graph whole.

#### When a run is stopped

`on_error` also decides what a [stopped](../05-how-to/control-background-execution.md)
run saves of a row it did not finish. Rows that were finished before the stop are
saved either way.

With the default `on_error="raise"`, nothing of the row is saved. A new row is not
stored, and a stored row and its child rows stay exactly as they were. The receipt
is `SKIPPED` and not `completed`, and its `error` says the run was stopped.
Nothing is raised, so the outer run ends as stopped, not failed. The next write of
the row derives all of it, and an answer given to the stopped write has to be
given again.

With `on_error="store"`, the row is saved as `PARTIAL`. The steps that finished
keep their values, the others are `NOT_RUN` in `partial()`, and the next
`insert()` or `sync()` of the row runs only what is left. The row is `ERROR`
instead when no step had finished, or when a step with no output was left. In
detail:

- A step the stop overlapped is kept only if it could not see the stop. One that
  takes a `NodeContext`, and a mounted graph, may have returned early, so it runs
  again.
- A child row the stop cut short is an `ERROR` row, and its parent is `PARTIAL`
  with an entry for the `map_over` input. The next write derives those child rows
  without running the fan-out step again.
- `update()` keeps the old value of each column it did not reach until the next
  write replaces it.
- `rederive()` leaves the rows it did not reach as they were, and reports them
  `SKIPPED`.

Under either policy, resuming the stopped workflow runs an `as_node()` step again
when its row was left unfinished. A table step inside a mounted graph is not run again
by a resume; the next write of the row finishes it.

### `RowReceipt`

```python
@dataclass(frozen=True)
class RowReceipt:
    id: str
    outcome: WriteOutcome
    status: RowStatus
    pause: PauseInfo | None = None
    error: str | None = None

    @property
    def paused(self) -> bool: ...

    @property
    def completed(self) -> bool: ...

    @property
    def failed(self) -> bool: ...
```

`pause` is present only for `WAITING`; `error` is present for `ERROR` and for
`PARTIAL`, where it carries the first failure the run could attribute, or says
that the run was stopped.
The three boolean properties deliberately match `RunResult` serving code.

### `MaterializationReceipt`

`HyperTable.as_node()` emits the frozen Pydantic counterpart of `RowReceipt`.
Its enum fields and normalized pause question survive the default JSON
checkpointer and restore as typed values.

### `TableReceipt`

```python
@dataclass(frozen=True)
class TableReceipt:
    receipts: tuple[RowReceipt, ...]
    deleted: int = 0

    @property
    def inserted(self) -> int: ...

    @property
    def updated(self) -> int: ...

    @property
    def skipped(self) -> int: ...

    @property
    def healed(self) -> int: ...

    @property
    def waiting(self) -> tuple[RowReceipt, ...]: ...

    @property
    def errors(self) -> tuple[RowReceipt, ...]: ...

    @property
    def partial(self) -> tuple[RowReceipt, ...]: ...

    @property
    def paused(self) -> bool: ...

    @property
    def completed(self) -> bool: ...

    @property
    def failed(self) -> bool: ...
```

## Writes

When the table uses `AsyncRunner`, each write returns the documented value
through a coroutine.

### `as_node(*, name=None, output_name="receipt") -> HyperNode`

Return a graph node that inserts and derives one row. Its named inputs are the
table identity followed by the recipe's source columns in table-spec order;
the adapter never generates identity. Ordinary graph wiring supplies upstream
values, and constants use the enclosing graph's existing binding surface:

```python
workflow = Graph([
    resolve_version,
    protocols.as_node(
        name="materialize_protocol",
        output_name="materialization",
    ),
    publish_protocol,
]).bind(active=False)
```

The single output is a checkpoint-safe `MaterializationReceipt`. Recipe and
child-grain events propagate through the enclosing Run's event processors.

The mounted node **visualizes as a container**, not as one opaque function
box: it reports `node_type == "GRAPH"` and exposes the table's recipe as its
`nested_graph`, so `visualize(depth=2)` (or expanding the node in the widget)
draws the derivation pipeline inside it. This is structure for the diagram
only — execution still runs the table's own insert-and-derive path, and no
durable record changes, because step and boundary records store the node's
class name rather than this property.

### `insert(**row) -> RowReceipt`

Derive and persist one row. An existing identity converges under current
source values, graph code, configuration, and answers.

```python
receipt = await uploads.insert(upload_id="u-1", path="/in/a.pdf")
```

### `insert(rows: list[dict]) -> TableReceipt`

Derive a list without deleting identities not present in that list.

Every row names its identity. A row that leaves it out, or gives `None`, is
refused with a `ValueError` that names the column, before anything from the call
is written. `sync()` and `Table.append()` do the same.

### `update(id, **changes) -> RowReceipt`

- source changes re-derive affected downstream columns;
- answer changes answer an interrupt and continue downstream;
- a row that is not stored raises `KeyError`;
- metadata-only changes persist without derivation and report `UPDATED`
  (the row is rewritten, so the receipt does not claim a skip);
- a column a node computes is refused with `ValueError`, and nothing is
  written. To correct one, keep the correction in a source column and
  [let one node choose](getting-started.md#let-a-person-override-a-derived-value);
- the identity and internal columns such as `_status` are refused with
  `ValueError` too, here and in `set()`.

If a source upstream of an old answer changes, the answer's provenance no
longer matches. The row becomes `WAITING` with a fresh question and fresh
provenance.

When an `update()` with an answer and another change runs the whole graph, and
that makes again what the stored question is about, the answer does not count:
the row becomes `WAITING` and asks about the new value.

### `sync(items: list[dict]) -> TableReceipt`

Converge a complete collection: insert new identities, update changed ones,
skip fresh ones, and delete missing ones.

Unchanged parents are also self-repairing: a successful parent must not make
child damage permanent, so `sync()` rebuilds child rows that are physically
missing or stored as an error row (`on_error="store"`) and reports the row as
`HEALED`. To detect damage, `sync()` inspects each child table once per
unchanged parent row — it compares the number of distinct child identities
the fan-out produced, recorded on the parent row, against the deduplicated
child rows physically present, and reads their `_status` so a stored failure
never counts as a healthy child (one child-table read per parent; no writes).
When the recorded count matches the child rows present and every one is
complete, the row is a zero-execution, zero-write `SKIPPED`; when a child is
damaged, only that child runs the child graph — present children and parent
derived columns are not re-derived, and present child rows stay where they are,
at their own write generation. A physically missing row leaves nothing to rebuild its
item from, so the fan-out boundary re-runs once to return the items again; a stored
error row still carries its own item, so the stored items are reused and the
boundary does not re-run. A stale recorded count, or a boundary that now
produces a different number of child identities, leaves a count that disagrees
with the healthy children present; that is damage too. The boundary re-runs,
the parent records the count it produced, and the repair reports `HEALED`
because the item list was rebuilt. Once the recorded count matches the child
rows written, the next `sync()` is a zero-execution skip again. A row an
earlier version stored over repeated child identities recorded the raw item
count, so this is where it surfaces: the re-run item list still collides, the
write is refused (see [Child tables](#child-tables)), and under
`on_error="store"` the row becomes an `ERROR` row.
When the fan-out boundary also produces a stored parent column, every repair
runs the parent's nodes once to regenerate the item list, while the child graph
still runs only for the damaged child. The parent row is rewritten only when
one of its recorded stamps moved or is missing — the boundary's recorded count,
a derived column's provenance, or the recipe stamp — and this is the same cost
`insert()` pays to repair that shape. A rewrite that changes the recorded count
or a stored value (a node whose output varies between runs can answer
differently) is a rebuild and reports the repair; one that only moves stamps
over identical values is bookkeeping and reports `SKIPPED`. Values are compared
at the column's declared type, and a `list[float]` column is declared float32,
so on either store a difference below float32 precision is not reported. On
`LanceDBStore`, which stores that column as float32, a vector read back rounded
is not a change and NaN counts as the same value as NaN. `SqliteTableStore`
keeps the float64 values and stores a NaN as NULL (see
[Shipped stores](implementing-a-store.md#shipped-stores)), so there a rewrite
over a stored NaN counts as a changed value and reports the repair. A retry
that fails again leaves the child in error and reports `UPDATED` rather than
`HEALED`, and the next `sync()` tries it again.

### `delete(id) -> None`

Delete one root row and its child rows.

### `set(where, **fields) -> int`

Bulk-update metadata. Content-key fields are rejected because changing them
without derivation would make the row untruthful. A column a node computes is
rejected too, because the next derivation would overwrite the value.
`ChildTable.set()` rejects both as well.

### `rederive(column, *, missing_only=False) -> TableReceipt`

Derive one column across every row, or only rows whose value is missing. For a step
that reads the dict another step returns for a `map_over`, that step runs again too
([how](#a-step-that-reads-the-whole-dict)). A dict that each row brings is read back from
the child rows instead. A step behind a gate runs with that gate and everything the gate leads to, together with any
other gate that has a say in what those steps store: one that chooses one of the same steps, one that turned one of them
off, or one that leads to another step that returns the same column. Steps outside these gates keep their values.

A step with no gate can return `draft`, and a step behind a gate can replace it. The row then records one stamp for
`draft` that covers both steps. While what they read, their code and the gate stay the same, `draft` is up to date: a
write to anything else runs neither of them, and a step that only reads `draft` runs alone. A step that runs alone takes
its default for an input that only turned-off steps return, as in a run of the whole graph. A `None` that a step returned
is a value, and is passed on.

`rederive()` raises the same `RuntimeError`, and only `rederive_row()` can run the step, when:

- the step reads a dict for `map_over` whose step cannot run again alone, or whose child rows are not all there;
- such a gate leads into a loop, or to a step with `wait_for` on a step the gate does not lead to;
- the step has `wait_for` and no gate leads to it. A later step with `wait_for` that reads the column is no reason: it
  runs when the column comes out different, after the steps it waits for;
- a `draft` like the one above has to be made again. `rederive()` of a step before it raises only when that step returns
  something else, which makes `draft` out of date; nothing is stored then.

A row stored by an earlier version has the stamp of one step only. Its `draft` counts as out of date until the next
`update()`, `sync()` with a change, or `rederive_row()` stores the row again, and until then `rederive()` of its other
columns can raise too.

### `rederive_row(identity_value, **sources) -> RowReceipt`

Run one row's whole derivation again, its child rows' too, from its stored
sources and answers. Nothing stored is reused: no step is skipped because its
inputs match, and no child row reconciles against its own row or a lineage
row. Use it when a step's answer should be asked again with no input change (a
model answered badly), or, with `sources`, to replace some of the row's sources
and derive everything from the new values:

```python
documents.rederive_row("d-1")
documents.rederive_row("d-1", text="A corrected scan")
```

`sources` names source columns only; an answer, metadata, a computed column or
the identity raises `ValueError`. A source you leave out keeps its stored value,
`None` included, and one you pass as `None` becomes `None`. The row's other
columns, and what `ChildTable.set()` wrote on its child rows, are kept. A cache
inside a component still answers; turn it off (or refresh it) around the call to
ask the model again. Reports `UPDATED`; a row that is not stored raises
`KeyError`.

The root row is written once, after everything is derived. With the default
`on_error="raise"`, a step that fails leaves the root row as it was. Child rows
are written before it, so the ones already derived stay when a later step fails.

## Reads

### `get(id, *, as_of=None) -> dict | None`

Return one newest public row. Public reads never expose internal columns.
`as_of` reads the row [as an earlier version left it](#history).

### `rows(where=None, *, limit=None, columns=None, as_of=None) -> list[dict]`

Read public rows. `where` may be a mapping for equality predicates or a list
of `(column, operator, value)` tuples. Operators are `eq`, `ne`, `lt`, `lte`,
`gt`, `gte`, and `in`. A row is returned when its newest generation matches
`where`, and `limit` counts those rows: an older generation that an interrupted
write left behind is never returned and never takes a row's place.

`columns` names the public columns to read. The others are neither returned nor
fetched, on a store that [can project](implementing-a-store.md#schema-evolution).

- `None` returns every column, and `[]` returns one empty dict per row.
- The identity is returned only when it is named.
- `where` may use a column that `columns` leaves out.
- A name the table does not have raises `KeyError` on the shipped stores.
- A bare string raises `TypeError`, and an internal column such as `_status`
  raises `ValueError`.

### `waiting() -> tuple[WaitingRow, ...]`

```python
@dataclass(frozen=True)
class WaitingRow:
    id: str
    pause: PauseInfo
    row: dict[str, Any]
    provenance: str
```

`pause.value` exposes `prompt`, `options`, `evidence`, and `answer_type`.
In-process receipts retain the original question object. Persisted questions
rebuild a frozen structural view; `answer_type` is a stable display string,
not an imported Python object. `provenance` is opaque and stable for the same
question inputs.

Question evidence must be JSON-serializable. Persistence fails loudly and
identifies the first invalid evidence item.

### `errors() -> tuple[ErroredRow, ...]`

```python
@dataclass(frozen=True)
class ErroredRow:
    id: str
    error: str
    row: dict[str, Any]
```

### `partial() -> tuple[PartialRow, ...]`

```python
@dataclass(frozen=True)
class PartialRow:
    id: str
    changes: tuple[ColumnChange, ...]
    row: dict[str, Any]


@dataclass(frozen=True)
class ColumnChange:
    column: str
    reason: ChangeReason
    node: str
    error: str | None = None


class ChangeReason(Enum):
    NODE_ERROR = "node_error"
    UPSTREAM_ERROR = "upstream_error"
    NOT_RUN = "not_run"
```

Rows that kept some derived columns and nulled the rest, after a step failed or
the run was stopped under `on_error="store"`. One `ColumnChange` per nulled
column, plus one per fan-out whose boundary raised or that a stop cut short, and
the reason is the true one:

- `NODE_ERROR` — this column's own producer raised; `error` carries its text.
- `UPSTREAM_ERROR` — a failed node reaches this producer through the graph, so
  its inputs never arrived.
- `NOT_RUN` — nothing on this column's own path failed; the run ended, by a
  failure elsewhere or a stop, before its producer finished. Retrying may well
  derive it.

A column whose producer ran and returned `None` gets no entry at all: that is a
value, not a failure, and it is stored with its provenance like any other.

A fan-out entry names the `map_over` input (`"words"` for
`map_over("words", ...)`), not a stored column, so it is not a key of `row`.
There is one per input, however many child tables map over it. Its reason is
`NODE_ERROR`, or `NOT_RUN` after a stop, and `node` names the boundary (`stage/split`
when the one that raised sits inside a mounted graph). The next `sync()` re-runs only
that boundary and rebuilds the child rows from it; a boundary that also
produces a stored parent column makes the whole graph run again for the row.

A partial row stays queryable and counts as stale in `status()`, never fresh.
The next `sync()` re-derives exactly the null columns: the surviving columns
keep their provenance stamps, so the column-scoped reconcile path reuses them
and the expensive earlier stages are not paid twice. A retry that fails again
keeps the columns the first attempt saved.

A row left partial by a failure, or by a stop before its fan-out, does not touch
its child rows: the fan-out is not run, and child rows written by an earlier generation are left exactly as they are — neither
re-derived nor deleted, so a child table can read fresh under a parent that is
not. The heal that completes the parent converges them.

Two failures under `on_error="store"` still write the whole-row `ERROR` shape
rather than a partial row: one raised by a routed (gate-selected) branch, and
one raised while deriving the columns that follow an answered interrupt.

### `count() -> int`

Return the logical root-row count.

## Child tables

### `child(name) -> ChildTable`

Address a named mapped grain. The handle supports:

```python
child.get(parent_id, child_id, as_of=None)
child.rows(where=None, parent=None, limit=None, columns=None, as_of=None)
child.versions(parent_id=None, child_id=None, since=0, limit=None, columns=None)
child.waiting()
child.errors()
child.set(where, **fields)
child.delete(where)
child.count()
```

Child rows expose the parent's public identity name rather than the physical
link column, and `columns` names it the same way. A value `set()` wrote on a child row (any column that is not one
of the child graph's sources or outputs) stays on it when the row re-derives
from a changed item, as `update()` keeps a root row's metadata; a column the
row holds no value for takes the item's. A `where` predicate may reference parent columns; the handle
joins matching parent identities before reading child rows.

#### The step returns a dict

The step a table fans out over returns a dict. Each key becomes the identity of
one child row, and each value is that row's item: a dict, a dataclass or a
Pydantic model whose fields the child graph reads.

```python
from dataclasses import dataclass

from hypergraph import Graph, node
from hypergraph.materialization import SqliteTableStore


@dataclass
class Page:
    text: str


@node(output_name="pages")
def split_pages(text: str) -> dict[int, Page]:
    return {number: Page(text=page) for number, page in enumerate(text.split("|"), start=1)}


@node(output_name="heading")
def draw_page(page_number: int, text: str) -> str:
    return f"Page {page_number}: {text}"


draw_pages = Graph([draw_page], name="page").as_node().map_over("pages", identity="page_number")
documents = Graph([split_pages, draw_pages]).as_table(identity="doc_id", store=SqliteTableStore())
documents.insert(doc_id="d1", text="Intro|Results")

page = documents.child("page_number").get("d1", 2)
assert page == {"page_number": 2, "text": "Results", "heading": "Page 2: Results", "doc_id": "d1"}
```

- The item needs no field for the identity. A child step that takes
  `page_number` gets the key, both when the row is new and when it is derived
  again.
- The key's type in the annotation is the column's type: `dict[int, Page]`
  stores integers and `dict[str, Page]` text. A step without such an annotation
  has text keys.
- `{}` means the parent has no child rows, and retires the ones it had. A step
  that a gate turned off has none either.
- A dict holds one item per key, so two items given the same key are one before
  the table sees them. Take the key from something unique per item — the loop
  index, a primary key — not from content that can repeat.
- A `map_over` in a graph that is not a table still takes lists.

#### A dict that each row brings

When no step returns the name that `map_over` maps over, it is a source of the
table: each row brings the dict, and everything above holds for it too.

```python
scans = Graph([draw_pages]).as_table(identity="doc_id", store=SqliteTableStore())
scans.insert(doc_id="d1", pages={1: Page("Intro"), 2: Page("Results")})
scans.update("d1", pages={1: Page("Intro"), 3: Page("Notes")})

assert [(page["page_number"], page["heading"]) for page in scans.child("page_number").rows()] == [
    (1, "Page 1: Intro"),
    (3, "Page 3: Notes"),
]
```

- The dict is kept in the child rows. The document's own row has no `pages`
  column, only an internal fingerprint of the dict, so an unchanged `sync()` runs nothing.
- `update("d1", pages=...)` adds, changes and retires child rows by key. A write
  that leaves `pages` out keeps them: `update("d1", title=...)`, `rederive_row("d1")`,
  the answer to a question. `pages={}` retires them all. A new row without `pages`
  is refused, because that is not the same as no pages.
- An item field left out takes the child step's default (`lang: str | None = "en"`),
  and `None` is a value of its own. A write that leaves `pages` out keeps that difference.
- The key type is the one the child graph declares for the identity
  (`page_number: int`), or a step of the table's own graph for the dict
  (`pages: dict[int, Page]`), and text when neither says. When they disagree,
  the table is refused with a `GraphConfigError`.
- A step of the table's own graph may read the dict. When a write leaves it out,
  the step gets it back from the child rows, which hold only the item fields the
  child graph reads. If the items had other fields, or a child row was deleted,
  the write is refused with `ChildItemsError`: pass `pages` again.
- Its child rows are derived also when a step of the document fails under
  `on_error="store"`, or asks a question, because nothing else keeps the dict.
- `as_node()` takes the dict as an input. `attach()` works when the branch graph
  maps over the same name with the same identity and reads only item fields that
  the table's own child graph reads.
- The name cannot be the table's identity, a value bound on the graph, or
  something that another `map_over` makes.

#### What is refused

Anything that cannot become child rows is refused with a `ChildItemsError`, a
`ValueError` exported from `hypergraph` that carries `table`, `identity` and
`parent`:

- a value that is no dict, such as a list, or `None` from a step that ran;
- a key that is `None` or `""`, or of another type than the identity column;
- an item without named fields, such as a plain `str` or a list, empty ones included;
- an item that has the identity field itself, with another value than its key;
- two keys with the same text, such as `1` and `"1"`: a child row is keyed by
  the text of its identity, so they would share one row. This one is a
  `DuplicateChildIdentityError`, a `ChildItemsError` that also carries `value`;
- keys of another type than the child table's identity column, also when the table has no rows;
- a new row that leaves out a dict it has to bring.

It is raised before any child graph runs and before any child row of that parent
is written, restamped or retired, and every child table of the row is checked
together, so a refusal in one leaves the others untouched. Under
`on_error="raise"` the write raises and nothing for that row is written. Under
`on_error="store"` the row is stored as an `ERROR` row whose `error` names the
problem, `errors()` lists it, and the other rows of the same call proceed. Every
write that runs the step refuses it — `insert()`, `update()`, `sync()`,
`rederive()`, answering a waiting row, and a Materialization Branch's `sync()`
(which raises). A row that an earlier version stored under the empty identity
stays readable.

A row stored by an earlier version over colliding items keeps its one child row
until a write re-runs its fan-out boundary; that write meets the refusal, so
under `on_error="store"` the row becomes an `ERROR` row rather than a `SKIPPED`
or `HEALED` one. Two exceptions apply to such a row. If its recorded count
already matches its present child rows, nothing re-runs the boundary and it
stays `SKIPPED`. If it also predates the recipe stamp, `sync()` refreshes that
stamp before it probes the children, which re-stamps the stored child rows and
retires an older duplicate copy of one; only then does the refusal store the
`ERROR` row, so on that path child rows are restamped and retired after all.

#### Continuing the rows of an earlier version

A new parent row makes all-new child rows: every step of every child runs, even
when the parent is a new version of a document whose pages barely changed.
`map_over(..., lineage=("document_id", "page_number"))` names the fields a
new child row shares with the row it continues under another parent. A child
row with no stored row of its own reconciles against the newest complete child
row holding the same values in those fields, under any parent, so each node
whose inputs did not change is reused instead of run, exactly as when a row
re-derives against its own last derivation. A lineage field must be the child
identity or a source field of the items (a child graph input, or a field of the `schema=` type),
or analysis raises `GraphConfigError`; a field the store keeps no column for
matches nothing, so no row is reused.

```python
pages = page_graph.as_node().map_over("pages", identity="page_id", schema=Page, lineage=("document_id", "page_number"))
```

Each child table is named after its child identity (`word_id` → `word`), so two
fan-outs whose identities resolve to one table name are refused when the table
is first analyzed, with a `GraphConfigError` naming both fan-outs, and so is a
fan-out whose child table would take the root table's own name (`doc_id` →
`doc`, or the `name=` you passed) — its child rows would land among the root
rows. The name `recipe_journal` is reserved for the store's recipe journal, so
a root or child table that resolves to it (`recipe_journal_id`, or
`name="recipe_journal"`) is refused the same way. So are names that start with
`_history_` or end with `__history` or `__head`, which a store keeps for the
[history](#history) of its tables. Give each child graph its own identity.

## History

A table normally holds only the newest row. With `keep_history=True` it also
answers what a row was, and what changed since you last looked:

```python
from hypergraph import Graph, node
from hypergraph.materialization import SqliteTableStore

@node(output_name="title")
def title(text: str) -> str:
    return text.split(".")[0]

docs = Graph([title]).as_table(identity="doc_id", store=SqliteTableStore("docs.db"), keep_history=True)

docs.insert(doc_id="d1", text="Draft. Ask Dana.")
docs.update("d1", text="Final. Approved.")
docs.delete("d1")

docs.get("d1", as_of=1)["title"]                                      # "Draft"
[(v.version, v.row and v.row["title"]) for v in docs.versions("d1")]  # [(1, "Draft"), (2, "Final"), (3, None)]
docs.last_version                                                     # 3
```

A version is one number for the whole table. One root row and its child rows
make one version, also inside `insert([...])` and `sync()`, and one `set()`
makes one version for all the rows it matches. A version is made only when a
reader would see a difference: a value, a `RowStatus`, a new or a deleted row. A
write that changes none of these, such as a `sync()` of unchanged rows or a new
recipe that derives the same values, makes none.

### `last_version -> int`

The newest version, `0` before the first write. It is a property.

### Reading the past with `as_of`

`get()` and `rows()`, on the table and on `child(...)`, take `as_of`, a version
from `0` to `last_version`; anything else raises `ValueError`. Rows come in key
order. `get()` returns `None` for a row that did not exist at that version. A
child filter on a parent column reads the parent at the same version. A column
added later is `None` in an older version.

### `versions(id=None, *, since=0, limit=None, columns=None) -> list[RowVersion]`

Every version of the rows after `since`, oldest first, deletions included.
`child(...).versions(parent_id=None, child_id=None, ...)` does the same for child
rows.

```python
@dataclass(frozen=True)
class RowVersion:
    id: str | int
    parent_id: str | int | None       # None on the root table
    version: int
    status: RowStatus | None          # None when this version deleted the row
    row: dict[str, object] | None     # None when this version deleted the row
```

To follow a table, keep the last version you read and pass it as `since`:

```python
cursor = 0
while changes := docs.versions(since=cursor, limit=100):
    for change in changes:
        ...                            # change.row is None: drop change.id
    cursor = changes[-1].version
```

`limit` counts versions, not rows, and every matching row of a version comes with
it, so the cursor never skips one. The table and each child table have a feed of
their own; keep a cursor for each.

### Two writers at once

A write notes where the table stands before it reads a row, and commits the row
with its child rows only if nothing else committed to them meanwhile. Otherwise it
raises [`StaleRowError`](../06-api-reference/errors.md#stalerowerror) and writes
nothing of that row; make the same call again. Writes of different rows never
hold each other up. A step that fails, a run that is stopped and a process that
dies leave the row and its child rows exactly as they were.

### What it needs

- A store that keeps history. `SqliteTableStore` does; `LanceDBStore` does not
  yet, and is refused.
- A new table. One that already holds rows without history is refused: open a new
  file and insert the rows there. An empty table is taken over.
- `keep_history=True` on every later open. Opening the table without it, or
  writing it through the store's own methods, is refused.
- `on_error="raise"`, the default. With `on_error="store"` the rows of failed
  steps would become versions, so the two are refused together.
- No `attach()`.
- The same identity column name, in the root table and in each child table. A
  renamed identity is refused before any step runs.
- The same column types. A column declared with another type than the stored one is
  refused before any step runs. New columns and new child tables are added by the
  first write; until then reading changes nothing in the file.

## Diagnostics and retrieval

```python
table.status()                       # TableStatus
table.recipe_drift()                 # RecipeDrift
table.explain(identity_value)        # current column recipes
table.resolve_provenance(stamp)      # journal lookup
table.journal_rows()                 # raw recipe journal

table.create_index(...)
table.list_indexes()
table.drop_index(name)
table.search(...)
table.visualize()
```

### `recipe_drift() -> RecipeDrift`

Count the rows derived under another recipe than today's, without reading their
content. `children` holds one report per child table.

```python
@dataclass(frozen=True)
class RecipeDrift:
    table: str
    total: int
    current: int
    drifted: int
    unknown: int
    children: tuple[RecipeDrift, ...] = ()
    rows: tuple[str | tuple[str, str], ...] = ()

    @property
    def stale_total(self) -> int: ...
```

`rows` names the drifted rows: identities on the root table, and
`(parent identity, child identity)` pairs on a child table. A row with no
recorded recipe counts as `unknown` and is not named. To refresh what drifted:

```python
for document_id in documents.recipe_drift().rows:
    documents.rederive_row(document_id)
```

## Serving a table pause

The same pause-reading lines work for a runner result and a table receipt:

```python
if result.paused:
    ask = result.pause.value
    answer_key = result.pause.response_key
```

A minimal FastAPI surface is three endpoints:

```python
from fastapi import FastAPI, HTTPException

app = FastAPI()


@app.post("/uploads")
async def upload(upload_id: str, path: str):
    receipt = await uploads.insert(upload_id=upload_id, path=path)
    if receipt.paused:
        return {
            "state": "waiting",
            "prompt": receipt.pause.value.prompt,
            "options": receipt.pause.value.options,
            "answer_key": receipt.pause.response_key,
        }
    if receipt.failed:
        raise HTTPException(422, receipt.error)
    return {"state": "complete", "row": uploads.get(upload_id)}


@app.get("/questions")
def questions():
    return [
        {
            "upload_id": waiting.id,
            "prompt": waiting.pause.value.prompt,
            "options": waiting.pause.value.options,
            "answer_key": waiting.pause.response_key,
            "provenance": waiting.provenance,
        }
        for waiting in uploads.waiting()
    ]


@app.post("/answers")
async def answer(upload_id: str, answer_key: str, value: str):
    receipt = await uploads.update(upload_id, **{answer_key: value})
    return {"state": receipt.status.value, "row": uploads.get(upload_id)}
```

## Plain `Table`

`Table(identity=..., store=...)` is the non-deriving companion.
Use `append()` to store rows, plus `update()`, `update_many()`, `delete()`,
`get()`, `rows()`, and `count()`. It returns the same receipt vocabulary but
never runs a graph. `rows()` takes `where`, `limit` and `columns`, as on a
`HyperTable`.

```python
from hypergraph.materialization import SqliteTableStore, Table

store = SqliteTableStore("./data/host.db")  # stdlib sqlite3, no lancedb
quota = Table(identity="user_id", store=store)
quota.append(user_id="u1", used=0)

row = quota.get("u1")
won = quota.compare_and_set("u1", expected={"used": row["used"]}, used=row["used"] + 1)
store.close()
```

`update(id, **changes)` changes one stored row, and
`update_many({id: changes})` changes many in one write:

```python
from hypergraph.materialization import SqliteTableStore, Table

jobs = Table(identity="job_id", store=SqliteTableStore())
jobs.append([{"job_id": "j1", "state": "queued", "note": "first"}, {"job_id": "j2", "state": "queued", "note": "second"}])

receipt = jobs.update_many({"j2": {"state": "done"}, "j1": {"note": None, "owner": "ann"}})
assert [row.id for row in receipt.receipts] == ["j2", "j1"]
assert jobs.get("j1") == {"job_id": "j1", "state": "queued", "note": None, "owner": "ann"}
assert jobs.get("j2") == {"job_id": "j2", "state": "done", "note": "second", "owner": None}
```

- a column a row leaves out keeps its value, and `None` clears it;
- a column the table lacks is added, and holds `None` in the other rows;
- an identity that is not stored raises `KeyError`. It names every missing one,
  and nothing is written;
- naming the identity or an internal column raises `ValueError`. To store a row
  under another identity, append it there and delete the old one.

`compare_and_set(id, expected=..., **changes)` applies `changes` only when the
stored row still holds every `expected` value, and returns whether it did. The
store makes the comparison and the write one step, across threads and
processes. A `LanceDBStore` on an object store cannot, and raises
`NotImplementedError`.
