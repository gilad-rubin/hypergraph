# Getting started with HyperTable

Use HyperTable when a graph derives durable columns for identified entities.
Two stores ship in the public package: `LanceDBStore` (vector search and named
indexes, from the `[materialization]` extra) and `SqliteTableStore` (stdlib
`sqlite3`, no search; it needs only the smaller `[batch]` extra).

```bash
uv add "hypergraph-py[materialization]"
# or
pip install "hypergraph-py[materialization]"
```

Then import the shipped stores:

```python
from hypergraph.materialization import LanceDBStore, SqliteTableStore
```

## Create a graph-backed table

```python
from hypergraph import Graph, node
from hypergraph.materialization import LanceDBStore, WriteOutcome


@node(output_name="clean_text")
def clean(text: str) -> str:
    return " ".join(text.lower().split())


@node(output_name="word_count")
def count_words(clean_text: str) -> int:
    return len(clean_text.split())


graph = Graph([clean, count_words], name="documents")
documents = graph.as_table(
    identity="document_id",
    store=LanceDBStore("./data/documents"),
)

first = documents.insert(document_id="d-1", text="  Hello table  ")
assert first.outcome is WriteOutcome.INSERTED
assert first.completed

same = documents.insert(document_id="d-1", text="  Hello table  ")
assert same.outcome is WriteOutcome.SKIPPED

changed = documents.update("d-1", text="Hello durable table")
assert changed.outcome is WriteOutcome.UPDATED
assert documents.get("d-1") == {
    "document_id": "d-1",
    "text": "Hello durable table",
    "clean_text": "hello durable table",
    "word_count": 3,
}
```

`SyncRunner()` is the default. Pass `runner=AsyncRunner()` when the graph is
asynchronous or contains interrupts; its write methods then return coroutines.

## Store a model or a dataclass

A node can return a Pydantic model or a dataclass, and a source can be one.
The table stores its fields and reads them back as plain data; a node that
declares the model gets the model again, also when it runs on stored values:

```python
from pydantic import BaseModel


class Section(BaseModel):
    heading: str
    page: int | None = None


class Outline(BaseModel):
    title: str
    sections: list[Section]


@node(output_name="outline")
def read_outline(text: str) -> Outline:
    title, *headings = text.split("|")
    return Outline(title=title, sections=[Section(heading=heading) for heading in headings])


@node(output_name="section_count")
def count_sections(outline: Outline) -> int:
    return len(outline.sections)


outlines = Graph([read_outline, count_sections], name="outlines").as_table(
    identity="document_id",
    store=LanceDBStore("./data/outlines"),
)

outlines.insert(document_id="d-1", text="Guide|Start|Finish")
assert outlines.get("d-1")["outline"] == {
    "title": "Guide",
    "sections": [{"heading": "Start", "page": None}, {"heading": "Finish", "page": None}],
}
```

[What a field can be](api-reference.md#declared-models-and-dataclasses) lists
the supported types.

## Give every component its settings

A table re-derives a row when its recipe changes: the node's code, a plain
bound value, or the configuration of a bound component. A component is any
object you `bind()`, such as an embedding model. The table knows which one it
is only if the object says so, through `_config()` or `cache_key()`:

```python
class Embedder:
    def __init__(self, model: str) -> None:
        self.model = model

    def _config(self) -> dict:
        return {"model": self.model}

    def embed(self, text: str) -> list[float]:
        return [float(len(text)), float(len(self.model))]


@node(output_name="vector")
def embed(text: str, embedder: Embedder) -> list[float]:
    return embedder.embed(text)


vectors = Graph([embed], name="vectors").bind(embedder=Embedder("small")).as_table(
    identity="document_id",
    store=LanceDBStore("./data/vectors"),
)
```

Return everything that changes the output (model name, dimensions, prompt)
and leave out what does not (an API key, a timeout).

A component that already defines `cache_key()`, with no arguments, for
[node caching](../03-patterns/08-caching.md) needs nothing more: the table
reads its settings from there. When an object has both, `_config()` is used.

**With neither, swapping the component is not noticed**: `status()` reports the
rows as fresh and the old vectors stay beside new ones. `as_table()` and
`attach()` warn about such a component and name it.

## Let a person override a derived value

A correction cannot go into the derived column itself: the next change to its
sources would derive it again and the correction would be gone. So `update()`
and `set()` refuse a column a node computes, with a `ValueError`. Give the
correction its own source column, and let one node choose:

```python
@node(output_name="suggested_title")
def suggest_title(text: str) -> str:
    return text.split(".")[0]


@node(output_name="title")
def choose_title(suggested_title: str, title_override: str) -> str:
    return title_override or suggested_title


articles = Graph([suggest_title, choose_title], name="articles").as_table(
    identity="article_id",
    store=LanceDBStore("./data/articles"),
)

articles.insert(article_id="a-1", text="First words. More.", title_override="")
articles.update("a-1", title_override="A better title")
articles.update("a-1", text="Rewritten. More.")
assert articles.get("a-1")["title"] == "A better title"
```

Read `title` everywhere. Set `title_override` back to `""` to return to the
suggestion. Writing `title` or `suggested_title` directly is refused:

```python
try:
    articles.update("a-1", title="Typed over the result")
except ValueError as refused:
    print(refused)  # names the column and suggests title_override
```

## Pause, inspect, and answer

The answer is an ordinary column. The question is the interrupt function's
return value.

```python
from dataclasses import dataclass
from typing import ClassVar

from hypergraph import AsyncRunner, Graph, interrupt, node
from hypergraph.materialization import LanceDBStore


@dataclass(frozen=True)
class Choice:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@node(output_name="prepared")
def prepare(text: str) -> str:
    return text.strip().lower()


@interrupt(answer_name="decision")
def review(prepared: str) -> Choice:
    return Choice(
        prompt=f"File {prepared}?",
        options=("publish", "archive"),
        evidence=({"preview": prepared},),
    )


@node(output_name="filed")
def apply(prepared: str, decision: str) -> str:
    return f"{decision}:{prepared}"


intake = Graph([prepare, review, apply], name="intake")
uploads = intake.as_table(
    identity="upload_id",
    store=LanceDBStore("./data/uploads"),
    runner=AsyncRunner(),
)

receipt = await uploads.insert(upload_id="u-41", text=" Draft ")
assert receipt.paused
assert receipt.pause.value.prompt == "File draft?"
assert receipt.pause.response_key == "decision"

waiting = uploads.waiting()[0]
assert waiting.id == "u-41"
assert waiting.provenance
assert waiting.pause.value.answer_type == "builtins.str"

receipt = await uploads.update(
    waiting.id,
    **{waiting.pause.response_key: "publish"},
)
assert receipt.completed
assert uploads.get("u-41")["filed"] == "publish:draft"
```

The in-process receipt carries the original question object. A later
`waiting()` read rebuilds a frozen structural view with `prompt`, `options`,
`evidence`, and a display-safe string for `answer_type`.

The complete executable version is
[`examples/cold-boot.py`](examples/cold-boot.py).

## Attach another recipe to the same rows

Use a Materialization Branch when a second complete graph should derive from
the table's current source rows without owning a second document lifecycle.

```python
candidate = documents.attach(
    "search-large",
    graph=large_search_recipe,
    outputs={"text": "chunk_text", "vector": "vector"},
)

receipt = candidate.sync()  # no source rows passed
query_spec = candidate.create_index("large")

assert candidate.status().is_fresh
assert query_spec["vector"] == candidate.output("vector").column
```

`attach()` persists the branch before it derives work. Matching columns and
child grains share their physical storage; the first changed grain or column
gets a stable namespace based on the attachment name. Root deletion finds all
registered branches from the store, even when no branch handle is open.

The complete executable example is
[`examples/materialization-branches.py`](examples/materialization-branches.py).

## Supply answers headlessly

CSV and batch callers may already know an answer. Supplying the answer on
insert skips the interrupt handler and drives downstream derivation:

```python
receipt = await uploads.insert(
    upload_id="u-42",
    text="Ready",
    decision="archive",
)
assert receipt.completed
assert uploads.get("u-42")["filed"] == "archive:ready"
```

## Batch convergence

```python
receipt = documents.sync(
    [
        {"document_id": "d-1", "text": "updated"},
        {"document_id": "d-2", "text": "new"},
    ]
)

print(receipt.inserted, receipt.updated, receipt.skipped, receipt.deleted)
for row_receipt in receipt.waiting:
    print(row_receipt.id, row_receipt.pause.value.prompt)
for row_receipt in receipt.errors:
    print(row_receipt.id, row_receipt.error)
```

`sync()` inserts new identities, converges changed ones, skips fresh ones,
and deletes identities absent from the incoming collection. An unchanged
parent whose child rows were damaged is self-repairing: `sync()` compares the
number of child rows each fan-out recorded against the child rows physically
present and reads their status, then runs the child graph only for the
children that are missing or stored as an error row, reporting the row as
`healed` instead of `skipped` (or as `updated`, when the retry failed again and
healed nothing). `insert()` repairs and reports the same way. When the fan-out
boundary also produces a stored parent column (it returns the item list and,
say, a `word_count`), the repair runs the parent's nodes once as well, because
that is the only way to regenerate the item list.

## Read only the columns you need

`rows(columns=[...])` reads and returns only the columns it names, so a list of
titles does not load every vector or file from storage:

```python
documents.rows(columns=["document_id", "word_count"])
documents.rows({"word_count": 3}, limit=20, columns=["document_id"])
```

It works on child tables and on a plain `Table` too.

## Stored errors

The default `on_error="raise"` is best for development. Opt into durable row
errors when sibling rows should continue:

```python
documents = graph.as_table(
    identity="document_id",
    store=LanceDBStore("./data/documents"),
    on_error="store",
)

receipt = documents.insert(document_id="bad", text="...")
if receipt.failed:
    print(receipt.error)

for failed in documents.errors():
    print(failed.id, failed.error, failed.row)
```

A stored error is a retry, not a verdict. Once the cause is fixed, the next
`insert()` of the same item re-runs exactly the failed row — root rows and
child rows alike — and no child that already succeeded is re-derived. When
the fan-out boundary also produces a stored parent column, the repair
re-derives the parent row too, as described above: a node whose output varies
between runs can store a different value, and the receipt then reports the
repair rather than a skip. `sync()` retries a failed child too.

## Child grains

A mapped child graph gets one named handle:

```python
pages = documents.child("page")
pages.rows(parent="d-1")
pages.rows(where={"reviewed": False})
pages.set({"reviewed": False}, reviewed=True)
pages.delete({"page_id": "p-9"})
pages.count()
```

Each public child row exposes the parent's named identity column. Predicates
may reference either child columns or parent columns.

A child row is keyed by its parent's identity plus its own, so the child
identity must be unique within one parent. Two mapped items that produce the
same `page_id` for one document would share one child row, so the write is
refused with `DuplicateChildIdentityError` before any child graph runs; under
`on_error="store"` the document is stored as an error row instead. An item
without a `page_id` counts as the empty identity, so two such items collide
too. Derive the identity from something unique per item, such as the loop
index, rather than from content that can repeat. Each child table is named
after its identity (`page_id` → `page`), so two fan-outs need two identities,
and a child identity must not resolve to the root table's name
(`document_id` → `document`) or to `recipe_journal`, the table the store keeps
its recipe journal in.

A value the child graph `bind()`s is recipe, not data, so it is not a child
column: it never appears in `rows()`, a mapped-item field of that name is
dropped rather than stored, and it cannot be used as an annotation column —
`set()` refuses it. Change it with `bind()` and re-derive. A value already
stored under that name before the graph grew the binding — an annotation, or a
column a child node declares — is real data: it keeps reading back in `rows()`,
it just cannot be edited under that name any more. A child input with a plain
default is different — it is fed from the mapped item, so it stays a normal
source column.

When the mapped node renames an input, the table and the mapped items use the
new name. The child column keeps the child graph's own name:

```python
@node(output_name="pages")
def split_pages(text: str) -> list[dict]:
    return [{"page_id": f"p-{i}", "page_text": part} for i, part in enumerate(text.split("|"))]

@node(output_name="title")
def write_title(text: str, style: str) -> str:
    return f"{style}: {text[:20]}"

@node(output_name="summary")
def summarize(body: str, style: str) -> str:
    return f"{style}: {body[:20]}"

pages = Graph([summarize], name="page").as_node().rename_inputs(body="page_text", style="page_style")
reports = Graph([split_pages, write_title, pages.map_over("pages", identity="page_id")]).bind(
    style="formal",
    page_style="short",
)
```

Each page runs with `page_style`. Changing it re-derives the pages; changing
`style` leaves them as they are.

## Re-derive one column

```python
documents.rederive("clean_text")
documents.rederive("word_count", missing_only=True)
```

The first form derives the selected column for every row. The second only
fills rows where that column is missing.

## Re-derive one row

`rederive_row()` runs every step of one row again, reusing nothing stored. Pass
new values for its sources to replace them in the same call:

```python
documents.insert(document_id="d-7", text="First draft")

documents.rederive_row("d-7")
documents.rederive_row("d-7", text="Second draft")
assert documents.get("d-7")["clean_text"] == "second draft"
```

Sources you do not pass, stored answers and metadata stay as they are.

## Keep the tables in object storage

`LanceDBStore` takes an `s3://`, `gs://` or `az://` address in place of a
folder. `storage_options` goes to LanceDB as it is: credentials, region,
endpoint. The names are in
[LanceDB's storage guide](https://docs.lancedb.com/storage/configuration).

```python
shared = LanceDBStore(
    "s3://my-bucket/documents",
    storage_options={"aws_region": "eu-central-1"},
)
```

**Let one writer at a time change a table there.** Any number of processes can
read it, but an object store has no lock two writers can share. So
`compare_and_set` raises `NotImplementedError` on it, and named indexes and
Materialization Branches, which need a local folder, are refused as well.

## Related guides

- [Batch processing](../05-how-to/batch-processing.md)
- [Visualize graphs](../05-how-to/visualize-graphs.md)
- [Test without the framework](../05-how-to/test-without-framework.md)
