"""Public acceptance tests for persisted Materialization Branches.

These tests stay at the public materialization seam and use the real LanceDB
store. They pin the six Slice A1 cases from Superposition PRD 0019.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TypedDict

import pytest

from hypergraph import AsyncRunner, DuplicateChildIdentityError, Graph, GraphConfigError, node
from hypergraph.materialization import (
    LanceDBStore,
    MaterializationBranch,
    MaterializedArtifact,
)
from hypergraph.runners import SyncRunner
from tests.test_hypertable_child_identity_refusal import by_content
from tests.test_hypertable_partial_rows import StopControl

CALLS: defaultdict[str, int] = defaultdict(int)


class Chunk(TypedDict):
    chunk_text: str


class Chunker:
    def __init__(self, mode: str) -> None:
        self.mode = mode

    def _config(self) -> dict[str, str]:
        return {"mode": self.mode}

    def split(self, text: str) -> list[str]:
        CALLS[f"chunk:{self.mode}"] += 1
        if self.mode == "words":
            return text.replace("|", " ").split()
        if self.mode == "segments":
            return text.split("|")
        return list(text.replace("|", ""))


class Embedder:
    def __init__(self, model: str) -> None:
        self.model = model

    def _config(self) -> dict[str, str]:
        return {"model": self.model}

    def embed(self, text: str) -> list[float]:
        CALLS[f"embed:{self.model}"] += 1
        return [float(len(self.model)), float(len(text))]


class Finalizer:
    def __init__(self, version: str) -> None:
        self.version = version

    def _config(self) -> dict[str, str]:
        return {"version": self.version}

    def finish(self, vector: list[float]) -> list[float]:
        CALLS[f"finalize:{self.version}"] += 1
        return [*vector, float(len(self.version))]


@node(output_name="pages_text")
def parse_pages(text: str) -> str:
    CALLS["parse"] += 1
    return text.strip().lower()


@node(output_name="chunks")
def chunk_pages(pages_text: str, chunker: Chunker) -> dict[str, Chunk]:
    return {f"c-{index}": Chunk(chunk_text=part) for index, part in enumerate(chunker.split(pages_text))}


@node(output_name="normalized")
def normalize_chunk(chunk_text: str) -> str:
    CALLS["normalize"] += 1
    return chunk_text.strip().lower()


@node(output_name="vector")
def embed_chunk(normalized: str, embedder: Embedder) -> list[float]:
    return embedder.embed(normalized)


@node(output_name="search_vector")
def finalize_vector(vector: list[float], finalizer: Finalizer) -> list[float]:
    return finalizer.finish(vector)


DOCUMENTS = [
    {"doc_id": "d-1", "text": "Alpha beta|Gamma"},
    {"doc_id": "d-2", "text": "Delta epsilon|Zeta"},
]


def search_recipe(
    *,
    chunker: str = "words",
    embedder: str = "embed-a",
    finalizer: str | None = None,
) -> Graph:
    child_nodes = [normalize_chunk, embed_chunk]
    bindings: dict[str, object] = {
        "chunker": Chunker(chunker),
        "embedder": Embedder(embedder),
    }
    if finalizer is not None:
        child_nodes.append(finalize_vector)
        bindings["finalizer"] = Finalizer(finalizer)
    child = Graph(child_nodes, name="prepare_chunk")
    mapped = child.as_node(name="prepared_chunks").map_over("chunks", identity="chunk_id")
    return Graph([parse_pages, chunk_pages, mapped], name="search_index_recipe").bind(**bindings)


def content_table(store: LanceDBStore, *, with_finalizer: bool = False, runner=None):
    graph = search_recipe(finalizer="final-a" if with_finalizer else None)
    return graph.as_table(
        identity="doc_id",
        store=store,
        runner=runner or SyncRunner(),
        name="documents",
    )


def attach(
    table,
    attachment_id: str,
    graph: Graph,
    *,
    vector: str = "vector",
) -> MaterializationBranch:
    branch = table.attach(
        name=attachment_id,
        graph=graph,
        outputs={"text": "chunk_text", "vector": vector},
    )
    assert isinstance(branch, MaterializationBranch)
    assert isinstance(branch.output("vector"), MaterializedArtifact)
    return branch


@pytest.fixture(autouse=True)
def reset_calls() -> None:
    CALLS.clear()


@pytest.fixture
def store_path(tmp_path) -> str:
    return str(tmp_path / "branch_store")


@pytest.fixture
def store(store_path) -> LanceDBStore:
    return LanceDBStore(store_path)


def test_embedder_only_change_reuses_documents_pages_and_chunks(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    baseline = attach(table, "baseline", search_recipe())
    before = dict(CALLS)

    candidate = attach(table, "embed-experiment", search_recipe(embedder="embed-b"))
    receipt = candidate.sync()

    assert receipt.updated == len(DOCUMENTS)
    assert CALLS["parse"] == before["parse"]
    assert CALLS["chunk:words"] == before["chunk:words"]
    assert CALLS["normalize"] == before["normalize"]
    assert CALLS["embed:embed-b"] == 6
    assert candidate.output("text").table == baseline.output("text").table
    assert candidate.output("text").column == baseline.output("text").column
    assert candidate.output("vector").table == baseline.output("vector").table
    assert candidate.output("vector").column != baseline.output("vector").column
    assert candidate.status().is_fresh
    index_spec = candidate.create_index("embed-experiment")
    assert index_spec["on"] == candidate.output("vector").table
    assert index_spec["text"] == candidate.output("text").column
    assert index_spec["vector"] == candidate.output("vector").column
    assert table.list_indexes()[0]["current"] is True
    hit = table.search([7.0, 5.0], index="embed-experiment", limit=1)[0]
    assert hit["doc_id"] in {"d-1", "d-2"}
    assert hit["chunk_text"] in {"alpha", "beta", "gamma", "delta", "epsilon", "zeta"}


def test_chunker_change_forks_at_the_chunk_grain(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    baseline = attach(table, "baseline", search_recipe())
    before = dict(CALLS)

    candidate = attach(table, "segment-experiment", search_recipe(chunker="segments"))
    receipt = candidate.sync()

    assert receipt.updated == len(DOCUMENTS)
    assert CALLS["parse"] == before["parse"]
    assert CALLS["chunk:words"] == before["chunk:words"]
    assert CALLS["chunk:segments"] == len(DOCUMENTS)
    assert CALLS["normalize"] == before["normalize"] + 4
    assert CALLS["embed:embed-a"] == before["embed:embed-a"] + 4
    assert candidate.output("vector").table != baseline.output("vector").table
    child_table = next(artifact for artifact in candidate.artifacts() if artifact.column is None)
    assert child_table.table == candidate.output("vector").table
    assert child_table.shared is False
    assert candidate.status().is_fresh


def test_last_step_only_change_derives_exactly_one_column(store: LanceDBStore) -> None:
    table = content_table(store, with_finalizer=True)
    table.insert(DOCUMENTS)
    baseline = attach(table, "baseline", search_recipe(finalizer="final-a"), vector="search_vector")
    before = dict(CALLS)

    candidate = attach(
        table,
        "final-experiment",
        search_recipe(finalizer="final-b"),
        vector="search_vector",
    )
    candidate.sync()

    assert CALLS["parse"] == before["parse"]
    assert CALLS["chunk:words"] == before["chunk:words"]
    assert CALLS["normalize"] == before["normalize"]
    assert CALLS["embed:embed-a"] == before["embed:embed-a"]
    assert CALLS["finalize:final-b"] == 6
    assert candidate.output("vector").table == baseline.output("vector").table
    assert candidate.output("vector").column != baseline.output("vector").column
    assert candidate.status().is_fresh


def test_identical_full_recipe_derives_nothing(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    first = attach(table, "first-reference", search_recipe())
    before = dict(CALLS)

    identical = attach(table, "second-reference", search_recipe())
    receipt = identical.sync()

    assert receipt.skipped == len(DOCUMENTS)
    assert dict(CALLS) == before
    assert identical.output("text").table == first.output("text").table
    assert identical.output("text").column == first.output("text").column
    assert identical.output("vector").table == first.output("vector").table
    assert identical.output("vector").column == first.output("vector").column
    assert first.output("vector").shared
    assert identical.output("vector").shared


@node(output_name="chunks")
def chunk_pages_by_content(pages_text: str, chunker: Chunker) -> dict[str, Chunk]:
    return by_content(chunker.split(pages_text), lambda text: Chunk(chunk_text=text))


def content_id_recipe() -> Graph:
    child = Graph([normalize_chunk, embed_chunk], name="prepare_chunk")
    mapped = child.as_node(name="prepared_chunks").map_over("chunks", identity="chunk_id")
    return Graph([parse_pages, chunk_pages_by_content, mapped], name="search_index_recipe").bind(
        chunker=Chunker("words"),
        embedder=Embedder("embed-a"),
    )


def test_a_branch_recipe_names_a_component_that_reports_no_settings(store: LanceDBStore) -> None:
    class SilentEmbedder:
        def embed(self, text: str) -> list[float]:
            return [float(len(text))]

    table = content_table(store)
    table.insert(DOCUMENTS)

    with pytest.warns(UserWarning, match="'embedder' \\(SilentEmbedder\\) does not report its settings"):
        attach(table, "silent", search_recipe().bind(embedder=SilentEmbedder()))


def test_a_repeated_chunk_identity_is_refused_by_the_branch(store: LanceDBStore) -> None:
    """A chunk identity taken from the chunk text repeats when the text does.
    The two repeats would share one chunk row and one chunk's derived values
    would be lost, so the branch refuses the write before any chunk graph runs
    and before any chunk row is written (#499). Before that the branch folded
    both into one row and settled (#470)."""

    table = content_table(store)
    table.insert([{"doc_id": "d-1", "text": "Alpha beta|alpha"}])
    candidate = attach(table, "content-ids", content_id_recipe())
    before = dict(CALLS)

    with pytest.raises(DuplicateChildIdentityError) as caught:
        candidate.sync()

    error = caught.value
    assert (error.table, error.identity, error.value, error.parent) == ("chunk", "chunk_id", "alpha", "d-1")
    assert dict(CALLS) == {**before, "chunk:words": before["chunk:words"] + 1}, "only the chunk boundary ran"
    assert candidate.status().children[0].total == 0, "no chunk row was written"
    assert not candidate.status().is_fresh


class Token(TypedDict):
    token_text: str


@node(output_name="tokens")
def tokens_by_content(pages_text: str) -> dict[str, Token]:
    return by_content(pages_text.replace("|", " ").split(), lambda text: Token(token_text=text))


@node(output_name="token_label")
def label_token(token_text: str) -> str:
    CALLS["label"] += 1
    return token_text.upper()


def test_a_collision_in_one_branch_grain_leaves_every_grain_untouched(store: LanceDBStore) -> None:
    """Every child grain's item list is checked before the first child write:
    the chunk grain (positional ids, a new embedder) comes first and would
    derive new vectors, the token grain (content ids) collides. The refusal
    leaves the chunk rows exactly as they were — no chunk graph ran."""

    chunks = Graph([normalize_chunk, embed_chunk], name="prepare_chunk").as_node(name="prepared_chunks").map_over("chunks", identity="chunk_id")
    tokens = Graph([label_token], name="label_tokens").as_node(name="labelled_tokens").map_over("tokens", identity="token_id")
    recipe = Graph([parse_pages, chunk_pages, tokens_by_content, chunks, tokens], name="search_index_recipe").bind(
        chunker=Chunker("words"),
        embedder=Embedder("embed-b"),
    )
    table = content_table(store)
    table.insert([{"doc_id": "d-1", "text": "Alpha beta|alpha"}])
    candidate = attach(table, "two-grains", recipe)
    chunk_table = candidate.output("vector").table
    generations = sorted(row["_write_gen"] for row in store.read_rows(chunk_table))

    with pytest.raises(DuplicateChildIdentityError, match="Child table 'token'"):
        candidate.sync()

    assert CALLS["embed:embed-b"] == 0 and CALLS["label"] == 0, "no child graph of either grain ran"
    rows = store.read_rows(chunk_table)
    assert sorted(row["_write_gen"] for row in rows) == generations, "no chunk row was rewritten"
    assert all(row.get(candidate.output("vector").column) is None for row in rows), "no branch vector was written"


def test_root_delete_converges_every_registered_branch_without_open_handles(
    store: LanceDBStore,
    store_path: str,
) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    attach(table, "embed-experiment", search_recipe(embedder="embed-b")).sync()
    attach(table, "segment-experiment", search_recipe(chunker="segments")).sync()

    fresh_store = LanceDBStore(store_path)
    fresh_root = content_table(fresh_store)
    fresh_root.delete("d-1")

    reopened_embed = attach(fresh_root, "embed-experiment", search_recipe(embedder="embed-b"))
    reopened_segments = attach(fresh_root, "segment-experiment", search_recipe(chunker="segments"))
    assert reopened_embed.status().total == 1
    assert reopened_embed.status().children[0].total == 3
    assert reopened_segments.status().total == 1
    assert reopened_segments.status().children[0].total == 2
    assert reopened_embed.status().is_fresh
    assert reopened_segments.status().is_fresh


def test_two_same_grain_branches_get_distinct_physical_namespaces(store: LanceDBStore, store_path: str) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)

    segments = attach(table, "segments-id", search_recipe(chunker="segments"))
    characters = attach(table, "characters-id", search_recipe(chunker="characters"))
    segments.sync()
    characters.sync()

    assert segments.output("vector").table != characters.output("vector").table
    assert segments.output("text").table != characters.output("text").table
    fresh_root = content_table(LanceDBStore(store_path))
    reopened_segments = attach(fresh_root, "segments-id", search_recipe(chunker="segments"))
    reopened_characters = attach(fresh_root, "characters-id", search_recipe(chunker="characters"))
    assert reopened_segments.output("vector").table == segments.output("vector").table
    assert reopened_characters.output("vector").table == characters.output("vector").table
    assert reopened_segments.status().is_fresh
    assert reopened_characters.status().is_fresh


async def test_materialization_branch_preserves_async_runner_contract(store: LanceDBStore) -> None:
    table = content_table(store, runner=AsyncRunner())
    await table.insert(DOCUMENTS)
    candidate = attach(table, "async-embed", search_recipe(embedder="embed-b"))

    receipt = await candidate.sync()

    assert receipt.updated == len(DOCUMENTS)
    assert candidate.status().is_fresh


def test_attach_rejects_reusing_an_id_for_a_different_recipe(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    attach(table, "stable-id", search_recipe())

    with pytest.raises(GraphConfigError, match="different recipe"):
        attach(table, "stable-id", search_recipe(embedder="embed-b"))


def test_attach_validates_stable_id_and_outputs(store: LanceDBStore) -> None:
    table = content_table(store)

    with pytest.raises(GraphConfigError, match="stable attachment name"):
        table.attach("", graph=search_recipe(), outputs={"vector": "vector"})
    with pytest.raises(GraphConfigError, match="requires terminal outputs"):
        table.attach("stable-id", graph=search_recipe(), outputs={})


def test_create_index_rejects_outputs_from_different_grains(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    branch = table.attach(
        "split-output-id",
        graph=search_recipe(),
        outputs={"text": "pages_text", "vector": "vector"},
    )

    with pytest.raises(GraphConfigError, match="different grains"):
        branch.create_index("invalid")


def test_a_branch_sync_replaces_rows_with_an_unset_generation(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    candidate = attach(table, "embed-experiment", search_recipe(embedder="embed-b"))
    candidate.sync()
    vector = candidate.output("vector")
    for name, column in (("documents", "pages_text"), (vector.table, vector.column)):
        rows = store.read_rows(name)
        store.delete_rows(name, [("_write_gen", "gte", 0)])
        store.write_rows(name, [{**row, "_write_gen": None, f"_provenance_{column}": "older recipe"} for row in rows])
    stored = {name: store.count(name) for name in ("documents", vector.table)}

    candidate.sync()

    assert {name: store.count(name) for name in stored} == stored, "each older row was replaced, not joined"
    assert candidate.status().is_fresh


def test_a_branch_search_answers_from_the_newest_generation(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    candidate = attach(table, "segments", search_recipe(chunker="segments"))
    candidate.sync()
    candidate.create_index("segments")
    vector = candidate.output("vector")
    row = store.read_rows(vector.table)[0]
    store.write_rows(vector.table, [{**row, "_write_gen": 0, candidate.output("text").column: "superseded"}])

    hits = table.search(list(row[vector.column]), index="segments", limit=20)

    assert len(hits) == store.count(vector.table) - 1
    assert "superseded" not in {hit["chunk_text"] for hit in hits}


def test_a_branch_sync_counts_a_deleted_row_once(store: LanceDBStore) -> None:
    table = content_table(store)
    table.insert(DOCUMENTS)
    candidate = attach(table, "segments", search_recipe(chunker="segments"))
    candidate.sync()
    chunks = candidate.output("vector").table
    row = store.read_rows(chunks)[0]
    store.write_rows(chunks, [{**row, "chunk_id": "gone", "_write_gen": generation} for generation in (1, 2)])

    assert candidate.sync().deleted == 1


def _stoppable_recipe(control: StopControl, *, separator: str = " ", model: str = "a") -> Graph:
    @node(output_name="body")
    def parse(text: str) -> str:
        return text.strip()

    @node(output_name="chunks")
    def split(body: str, separator: str) -> dict[str, Chunk]:
        return {f"c-{index}": Chunk(chunk_text=part) for index, part in enumerate(body.split(separator))}

    @node(output_name="normalized")
    def normalize(chunk_text: str) -> str:
        return chunk_text.lower()

    @node(output_name="vector")
    def embed(normalized: str, model: str) -> list[float]:
        control.step(f"embed {model}")
        return [float(len(model)), float(len(normalized))]

    chunks = Graph([normalize, embed], name="chunk_steps").as_node(name="chunk_steps").map_over("chunks", identity="chunk_id")
    return Graph([parse, split, chunks], name="recipe").bind(separator=separator, model=model)


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_a_stopped_branch_sync_is_finished_by_the_next_one(store: LanceDBStore, kind: str) -> None:
    control = StopControl(kind)
    table = _stoppable_recipe(control).as_table(identity="doc_id", store=store, runner=control.table_runner(), on_error="store", name="documents")
    control.call(lambda: table.insert(DOCUMENTS))
    candidate = attach(table, "candidate", _stoppable_recipe(control, model="bb"))

    receipt = control.stop("embed bb", candidate.sync)

    assert not receipt.completed
    assert not candidate.status().is_fresh

    receipt = control.call(candidate.sync)

    assert receipt.completed
    assert candidate.status().is_fresh
    vector = candidate.output("vector")
    assert all(row[vector.column] is not None for row in store.read_rows(vector.table))


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_a_branch_sync_stopped_before_its_fan_out_deletes_no_child_row(store: LanceDBStore, kind: str) -> None:
    control = StopControl(kind)
    table = _stoppable_recipe(control).as_table(identity="doc_id", store=store, runner=control.table_runner(), on_error="store", name="documents")
    control.call(lambda: table.insert(DOCUMENTS))
    candidate = attach(table, "segments", _stoppable_recipe(control, separator="|"))
    control.call(candidate.sync)
    control.call(lambda: table.update("d-1", text="one|two|three"))
    chunks = candidate.output("text").table

    def chunk_ids() -> list[tuple[str, str]]:
        return sorted((row["_parent_id"], row["chunk_id"]) for row in store.read_rows(chunks))

    before = chunk_ids()

    receipt = control.stop("start", candidate.sync)

    assert chunk_ids() == before
    assert receipt.deleted == 0
    assert not candidate.status().is_fresh

    control.call(candidate.sync)

    assert chunk_ids() == [("d-1", "c-0"), ("d-1", "c-1"), ("d-1", "c-2"), ("d-2", "c-0"), ("d-2", "c-1")]
    assert candidate.status().is_fresh


@pytest.mark.parametrize("kind", ["sync", "async"])
@pytest.mark.parametrize(("changed", "at"), [({"model": "bb"}, "embed bb"), ({"separator": "|"}, "embed a"), ({"separator": "|"}, "start")])
def test_under_raise_a_stopped_branch_sync_saves_nothing_of_the_row_it_cut_short(store: LanceDBStore, kind: str, changed, at) -> None:
    control = StopControl(kind)
    table = _stoppable_recipe(control).as_table(identity="doc_id", store=store, runner=control.table_runner(), on_error="raise", name="documents")
    control.call(lambda: table.insert(DOCUMENTS))
    candidate = attach(table, "candidate", _stoppable_recipe(control, **changed))
    chunks = candidate.output("vector").table

    def stored() -> list[list[str]]:
        rows = (store.read_rows(name) for name in ("documents", chunks))
        return [sorted(repr(sorted((key, value) for key, value in row.items() if value is not None)) for row in table_rows) for table_rows in rows]

    before = stored()

    receipt = control.stop(at, candidate.sync)

    assert not receipt.completed
    assert receipt.skipped == len(receipt.receipts)
    assert stored() == before

    assert control.call(candidate.sync).completed
    assert candidate.status().is_fresh
