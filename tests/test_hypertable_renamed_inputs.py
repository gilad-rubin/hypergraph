"""A table reads a node's inputs by the names the graph gives them, not by the function's own.

``clean.rename_inputs(text="raw")`` reads the column ``raw``. The provenance
half of ``HyperTable`` still looked for ``text``: it never found it, so a
renamed node's columns carried no stamp, re-ran on every write, missed a value
bound under the new name and could not be re-derived on their own.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections import Counter

import pytest

from hypergraph import AsyncRunner, Graph, NodeContext, SyncRunner, ifelse, node
from hypergraph.materialization import SqliteTableStore
from hypergraph.materialization._lancedb_store import LanceDBStore

CALLS: Counter = Counter()


@node(output_name="clean_text")
def clean(text: str) -> str:
    CALLS["clean"] += 1
    return text.strip().lower()


@node(output_name="title")
def make_title(text: str, limit: int = 3) -> str:
    CALLS["title"] += 1
    return text[:limit]


@node(output_name="label")
def make_label(tag: str) -> str:
    CALLS["label"] += 1
    return tag.upper()


@node(output_name="short_tag")
def shorten(tag: str, limit: int) -> str:
    CALLS["shorten"] += 1
    return tag[:limit]


@node(output_name="logged")
def log(text: str, ctx: NodeContext) -> str:
    CALLS["log"] += 1
    return text.upper()


@node(output_name="joined")
def join(left: str, right: str = "-") -> str:
    CALLS["join"] += 1
    return left + right


@node(output_name="doubled")
def double(n: int) -> int:
    CALLS["double"] += 1
    return n * 2


@node(output_name="pages")
def split_pages(text: str) -> list[dict]:
    CALLS["split"] += 1
    return [{"page_id": f"p{i}", "page_text": part} for i, part in enumerate(text.split("|"))]


@node(output_name="summary")
def summarize(body: str) -> str:
    CALLS["summarize"] += 1
    return body.upper()


@node(output_name="grade")
def grade_page(page_text: str, m: str) -> str:
    CALLS["grade_page"] += 1
    return f"{m}:{page_text}"


@node(output_name="doc_grade")
def grade_document(text: str, m: str) -> str:
    CALLS["grade_document"] += 1
    return f"{m}:{text}"


@pytest.fixture(params=["lance", "sqlite"])
def store(request, tmp_path):
    if request.param == "sqlite":
        s = SqliteTableStore()
        yield s
        s.close()
    else:
        yield LanceDBStore(str(tmp_path / "store"))


@pytest.fixture(autouse=True)
def _reset():
    CALLS.clear()


def _table(store, *nodes, runner=None, **bound):
    return Graph(list(nodes)).bind(**bound).as_table(identity="doc_id", store=store, runner=runner or SyncRunner())


def _document_table(store, runner=None):
    """``title`` reads the renamed ``clean_text``, and is listed before the node that makes it."""
    return _table(store, make_title.rename_inputs(text="clean_text"), clean.rename_inputs(text="raw"), make_label, runner=runner)


async def _calls(write) -> dict[str, int]:
    """The nodes one write ran, and how often."""
    CALLS.clear()
    outcome = write()
    if inspect.isawaitable(outcome):
        await outcome
    return dict(CALLS)


def _stamps(store, table: str, *columns: str) -> list[str | None]:
    return [row[f"_provenance_{column}"] for row in store.read_rows(table) for column in columns]


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
async def test_a_write_runs_exactly_the_nodes_whose_renamed_inputs_changed(store, runner) -> None:
    table = _document_table(store, runner())
    row = {"doc_id": "d1", "raw": " Alpha ", "tag": "a"}

    assert await _calls(lambda: table.insert(**row)) == {"clean": 1, "title": 1, "label": 1}
    assert all(_stamps(store, "doc", "clean_text", "title", "label"))
    assert await _calls(lambda: table.sync([row])) == {}
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", raw="Beta")) == {"clean": 1, "title": 1}
    assert await _calls(lambda: table.update("d1", raw=" BETA ")) == {"clean": 1}

    stored = table.get("d1")
    assert (stored["clean_text"], stored["title"], stored["label"]) == ("beta", "bet", "B")
    assert table.status().is_fresh


async def test_rederiving_a_column_hands_the_node_its_renamed_input(store) -> None:
    table = _document_table(store)
    table.insert(doc_id="d1", raw=" Alpha ", tag="a")

    assert await _calls(lambda: table.rederive("clean_text")) == {"clean": 1}
    assert await _calls(lambda: table.rederive("title")) == {"title": 1}
    assert await _calls(lambda: table.rederive_row("d1", raw="Gamma")) == {"clean": 1, "title": 1, "label": 1}
    assert (table.get("d1")["clean_text"], table.get("d1")["title"]) == ("gamma", "gam")


async def test_a_twice_renamed_input_is_read_by_its_last_name(store) -> None:
    table = _table(store, clean.rename_inputs(text="raw").rename_inputs(raw="body"), make_label)
    table.insert(doc_id="d1", body=" Alpha ", tag="a")

    assert all(_stamps(store, "doc", "clean_text"))
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", body="Beta")) == {"clean": 1}
    assert table.get("d1")["clean_text"] == "beta"


async def test_two_inputs_that_swap_names_keep_their_own_defaults(store) -> None:
    table = _table(store, join.rename_inputs(left="right", right="left"), make_label)
    table.insert(doc_id="d1", right="R", tag="a")

    assert table.get("d1")["joined"] == "R-"
    assert all(_stamps(store, "doc", "joined"))
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", right="S")) == {"join": 1}
    assert table.get("d1")["joined"] == "S-"


async def test_a_value_bound_under_the_new_name_is_part_of_that_column_only(store) -> None:
    def build(**bound):
        return _table(store, make_title.rename_inputs(text="raw", limit="max_len"), shorten, limit=1, **bound)

    row = {"doc_id": "d1", "raw": "abcdef", "tag": "xyz"}
    build().insert(**row)
    assert build().get("d1")["title"] == "abc"
    assert all(_stamps(store, "doc", "title", "short_tag"))

    for max_len, title in ((2, "ab"), (4, "abcd")):
        table = build(max_len=max_len)
        assert table.status().stale_columns == (("title", 1),)
        assert await _calls(lambda table=table: table.sync([row])) == {"title": 1}
        assert (table.get("d1")["title"], table.get("d1")["short_tag"]) == (title, "x")
        assert table.status().is_fresh


async def test_a_value_bound_to_another_nodes_input_of_the_original_name_is_not_this_nodes(store) -> None:
    def build(limit: int):
        return _table(store, make_title.rename_inputs(text="raw", limit="max_len"), shorten, limit=limit)

    row = {"doc_id": "d1", "raw": "abcdef", "tag": "xyz"}
    build(1).insert(**row)

    assert await _calls(lambda: build(2).sync([row])) == {"shorten": 1}
    assert (build(2).get("d1")["title"], build(2).get("d1")["short_tag"]) == ("abc", "xy")


async def test_an_injected_context_is_no_input_a_row_can_miss(store) -> None:
    table = _table(store, log.rename_inputs(text="raw"), make_label)
    table.insert(doc_id="d1", raw="a", tag="a")

    assert all(_stamps(store, "doc", "logged"))
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", raw="b")) == {"log": 1}


async def test_a_renamed_input_inside_a_child_table_reruns_only_the_changed_page(store) -> None:
    pages = Graph([summarize.rename_inputs(body="page_text")], name="page").as_node().map_over("pages", identity="page_id")
    table = _table(store, split_pages.rename_inputs(text="raw"), pages, make_label)
    table.insert(doc_id="d1", raw="alpha|beta", tag="a")

    assert all(_stamps(store, "page", "summary"))
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", raw="alpha|gamma")) == {"split": 1, "summarize": 1}
    assert {row["page_id"]: row["summary"] for row in table.child("page").rows()} == {"p0": "ALPHA", "p1": "GAMMA"}


async def test_an_input_renamed_at_a_graph_boundary_is_read_by_its_outer_name(store) -> None:
    cleaner = Graph([clean.rename_inputs(text="body")], name="cleaner").as_node().rename_inputs(body="raw")
    table = _table(store, cleaner, make_label)
    table.insert(doc_id="d1", raw=" Alpha ", tag="a")

    assert all(_stamps(store, "doc", "clean_text"))
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", raw="Beta")) == {"clean": 1}


def test_a_renamed_source_keeps_the_type_of_the_input_it_feeds(store) -> None:
    table = _table(store, double.rename_inputs(n="count"))
    table.insert(doc_id="d1", count=2)

    assert (table.get("d1")["count"], table.get("d1")["doubled"]) == (2, 4)


def test_a_required_input_with_no_value_leaves_no_stamp(store) -> None:
    renamed = clean.rename_inputs(text="raw")
    table = _table(store, renamed, make_label)
    table._ensure_analyzed()
    provenance = table._provenance_policy.node_provenance

    assert provenance(renamed, {"text": "a", "tag": "a"}) is None
    assert provenance(renamed, {"raw": "a"}) is not None
    assert provenance(make_label, {}) is None


@pytest.mark.parametrize("rename", [{}, {"text": "raw"}], ids=["own-names", "renamed"])
def test_a_stamp_hashes_the_definition_the_inputs_and_the_bound_values(store, rename) -> None:
    """The first case is the stamp every stored row already carries: it must not move."""
    title = make_title.rename_inputs(**rename) if rename else make_title
    table = _table(store, title, limit=2)
    table._ensure_analyzed()
    address = rename.get("text", "text")
    payload = {"node": title.definition_hash, "inputs": {address: "str:abc"}, "components": {"limit": "int:2"}}

    stamp = table._provenance_policy.node_provenance(title, {address: "abc"})

    assert stamp == hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _graded_table(store, *nodes, runner=None, **bound):
    """The pages' own ``m`` is ``pm`` to the table; a root node may read another ``m``."""
    pages = Graph([grade_page], name="per_page").as_node(name="pages").rename_inputs(m="pm").map_over("pages", identity="page_id")
    return _table(store, split_pages, *nodes, pages, runner=runner, **bound)


def _grades(store) -> dict[str, str]:
    return {row["page_id"]: row["grade"] for row in store.read_rows("page")}


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
async def test_a_child_reads_the_value_bound_under_the_name_its_boundary_gives(store, runner) -> None:
    row = {"doc_id": "d1", "text": "alpha|beta"}
    table = _graded_table(store, grade_document, runner=runner(), m="R", pm="P")

    assert await _calls(lambda: table.insert(**row)) == {"split": 1, "grade_document": 1, "grade_page": 2}
    assert _grades(store) == {"p0": "P:alpha", "p1": "P:beta"}
    assert table.get("d1")["doc_grade"] == "R:alpha|beta"
    assert await _calls(lambda: table.sync([row])) == {}
    assert table.status().is_fresh
    assert table.recipe_drift().stale_total == 0


async def test_a_child_reads_a_value_bound_under_its_boundary_name_alone(store) -> None:
    table = _graded_table(store, pm="P")
    table.insert(doc_id="d1", text="alpha|beta")

    assert _grades(store) == {"p0": "P:alpha", "p1": "P:beta"}
    assert "m" not in table.child("page").rows()[0]


async def test_a_new_value_under_the_boundary_name_rederives_the_child_rows(store) -> None:
    row = {"doc_id": "d1", "text": "alpha|beta"}
    _graded_table(store, grade_document, m="R", pm="P1").insert(**row)
    stamps = _stamps(store, "page", "grade")

    table = _graded_table(store, grade_document, m="R", pm="P2")
    assert table.status().children[0].stale == 2
    assert table.recipe_drift().children[0].drifted == 2
    assert await _calls(lambda: table.sync([row])) == {"grade_page": 2}

    assert _grades(store) == {"p0": "P2:alpha", "p1": "P2:beta"}
    assert not set(stamps) & set(_stamps(store, "page", "grade"))
    assert table.status().is_fresh
    assert table.recipe_drift().stale_total == 0


async def test_another_inputs_value_under_the_childs_own_name_leaves_the_child_rows_alone(store) -> None:
    row = {"doc_id": "d1", "text": "alpha|beta"}
    _graded_table(store, grade_document, m="R1", pm="P").insert(**row)
    before = sorted(store.read_rows("page"), key=lambda page: page["page_id"])

    table = _graded_table(store, grade_document, m="R2", pm="P")
    assert table.status().children[0].stale == 0
    assert table.recipe_drift().children[0].drifted == 0
    assert await _calls(lambda: table.sync([row])) == {"grade_document": 1}

    assert table.get("d1")["doc_grade"] == "R2:alpha|beta"
    assert sorted(store.read_rows("page"), key=lambda page: page["page_id"]) == before


async def test_two_child_inputs_that_swap_names_at_the_boundary_read_each_others_value(store) -> None:
    @node(output_name="grade")
    def grade_twice(page_text: str, m: str, pm: str) -> str:
        CALLS["grade_twice"] += 1
        return f"{m}{pm}:{page_text}"

    def build(**bound):
        pages = Graph([grade_twice], name="per_page").as_node(name="pages").rename_inputs(m="pm", pm="m")
        return _table(store, split_pages, pages.map_over("pages", identity="page_id"), **bound)

    row = {"doc_id": "d1", "text": "alpha"}
    build(m="R", pm="P").insert(**row)
    assert _grades(store) == {"p0": "PR:alpha"}
    assert await _calls(lambda: build(m="R", pm="P").sync([row])) == {}
    assert await _calls(lambda: build(m="P", pm="R").sync([row])) == {"grade_twice": 1}
    assert _grades(store) == {"p0": "RP:alpha"}


async def test_rederiving_a_row_hands_its_children_the_value_under_the_boundary_name(store) -> None:
    table = _graded_table(store, grade_document, m="R", pm="P")
    table.insert(doc_id="d1", text="alpha|beta")

    assert await _calls(lambda: table.rederive("doc_grade")) == {"grade_document": 1}
    assert await _calls(lambda: table.rederive_row("d1")) == {"split": 1, "grade_document": 1, "grade_page": 2}
    assert _grades(store) == {"p0": "P:alpha", "p1": "P:beta"}
    assert await _calls(lambda: table.rederive_row("d1", text="gamma")) == {"split": 1, "grade_document": 1, "grade_page": 1}
    assert _grades(store) == {"p0": "P:gamma"}


async def test_a_gate_in_a_child_graph_runs_its_branch_with_the_value_under_the_boundary_name(store) -> None:
    @ifelse(when_true="grade_page", when_false="skip_page")
    def has_text(page_text: str) -> bool:
        return bool(page_text)

    @node(output_name="skipped")
    def skip_page(page_text: str) -> str:
        return "no text"

    def build(value: str):
        pages = Graph([has_text, grade_page, skip_page], name="per_page").as_node(name="pages").rename_inputs(m="pm")
        return _table(store, split_pages, grade_document, pages.map_over("pages", identity="page_id"), m="R", pm=value)

    row = {"doc_id": "d1", "text": "alpha|"}
    build("P1").insert(**row)
    build("P2").sync([row])

    assert _grades(store) == {"p0": "P2:alpha", "p1": None}
    assert build("P2").recipe_drift().stale_total == 0


@node(output_name="pages")
def split_bodies(text: str) -> list[dict]:
    CALLS["split"] += 1
    return [{"page_id": f"p{i}", "body": part} for i, part in enumerate(text.split("|"))]


@pytest.mark.parametrize("split", [split_pages, split_bodies], ids=["the-boundary-name", "the-childs-own-name"])
async def test_an_item_field_reaches_a_child_input_renamed_at_the_boundary(store, split) -> None:
    pages = Graph([summarize], name="page").as_node().rename_inputs(body="page_text").map_over("pages", identity="page_id")
    table = _table(store, split, pages, make_label)
    table.insert(doc_id="d1", text="alpha|beta", tag="a")

    assert {page["page_id"]: page["summary"] for page in table.child("page").rows()} == {"p0": "ALPHA", "p1": "BETA"}
    assert await _calls(lambda: table.update("d1", tag="b")) == {"label": 1}
    assert await _calls(lambda: table.update("d1", text="alpha|gamma")) == {"split": 1, "summarize": 1}
    assert await _calls(lambda: table.rederive_row("d1")) == {"split": 1, "label": 1, "summarize": 2}
    assert table.status().is_fresh


@pytest.mark.parametrize("bound", [{"m": "R"}, {"m": "R", "limit": 2}], ids=["one-value", "beside-another-nodes"])
def test_the_stamps_of_a_child_renamed_nowhere_do_not_move(store, bound) -> None:
    """The three hashes every stored child row already carries, written out from what they hash."""
    pages = Graph([grade_page], name="per_page").as_node(name="pages").map_over("pages", identity="page_id")
    table = _table(store, split_pages, shorten, pages, **bound)
    table.insert(doc_id="d1", text="alpha", tag="xyz", **({} if "limit" in bound else {"limit": 2}))

    def digest(payload: dict) -> str:
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    components = {"m": "str:'R'"}
    inputs = {"page_text": "str:alpha"}
    (row,) = store.read_rows("page")
    assert row["_provenance_grade"] == digest({"node": grade_page.definition_hash, "inputs": inputs, "components": components})
    assert row["_row_fingerprint"] == digest({"nodes": [grade_page.definition_hash], "inputs": inputs, "components": components})
    assert row["_recipe_fingerprint"] == digest({"nodes": [grade_page.definition_hash], "inputs": {}, "components": components})
