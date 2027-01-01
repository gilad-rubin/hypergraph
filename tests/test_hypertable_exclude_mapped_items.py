"""Mapped-item fields that a child table does not store: ``as_table(exclude=["page_picture"])``, and root steps that read the dict.

The step behind the dict runs again once per document, and only for a child step that reads the field or a root step that reads
the dict. What it returns has to be what the child rows were made from.
"""

from __future__ import annotations

import inspect
import random
from collections import Counter
from dataclasses import dataclass
from enum import Enum
from functools import partial
from itertools import count
from typing import TypedDict

import numpy as np
import pytest
from pydantic import BaseModel

from hypergraph import END, FunctionNode, Graph, GraphConfigError, ReplayMismatchError, interrupt, node, route
from hypergraph.materialization import RowStatus, WriteOutcome, _provenance
from hypergraph.materialization._fingerprint import NONE_DIGEST, OMITTED_DIGEST, ColumnStamp, digest_value
from tests._interrupt_questions import StringQuestion
from tests.test_hypertable_exclude import RUNNERS, TableFactory, resolve

runs: Counter[str] = Counter()
failing: set[str] = set()
draws: dict[str, object] = {}
DEFAULT = b"blank"


@pytest.fixture(autouse=True)
def _a_clean_start():
    runs.clear()
    failing.clear()
    draws.clear()


@pytest.fixture(params=[f"{kind}-{runner}" for kind in ("sqlite", "history", "lancedb") for runner in RUNNERS])
def factory(request, tmp_path) -> TableFactory:
    kind, runner = request.param.split("-")
    return TableFactory(kind, RUNNERS[runner], tmp_path)


@pytest.fixture(params=[f"{kind}-{runner}" for kind in ("sqlite", "lancedb") for runner in RUNNERS])
def error_factory(request, tmp_path) -> TableFactory:
    """A factory for ``on_error="store"``, which a table with history refuses."""
    kind, runner = request.param.split("-")
    return TableFactory(kind, RUNNERS[runner], tmp_path)


@pytest.fixture(params=RUNNERS)
def branch_factory(request, tmp_path) -> TableFactory:
    """A factory for branches, which only LanceDB stores."""
    return TableFactory("lancedb", RUNNERS[request.param], tmp_path)


def record_run(step: str) -> None:
    runs[step] += 1
    if step in failing:
        raise ValueError(f"{step} is down")


async def count_runs(write) -> dict[str, int]:
    runs.clear()
    await resolve(write())
    return dict(runs)


class Page(TypedDict, total=False):
    page_text: str
    page_picture: bytes | None
    page_note: str


def picture_of(word: str) -> bytes:
    return b"picture of " + word.encode()


@node(output_name="pages")
def draw(body: str) -> dict[str, Page]:
    """Every word is a page. ``draws`` says what comes out differently: a page's item by its key, or the whole dict."""
    record_run("draw")
    if "dict" in draws:
        return draws["dict"]  # type: ignore[return-value]
    pages = {str(index): Page(page_text=word, page_picture=picture_of(word)) for index, word in enumerate(body.split())}
    return {**pages, **{key: {**pages.get(key, {}), **item} for key, item in draws.items() if isinstance(item, dict)}}  # type: ignore[dict-item]


@node(output_name="scan")
def read_page(page_text: str) -> str:
    record_run("read_page")
    return page_text.upper()


@node(output_name="caption")
def describe(page_picture: bytes | None) -> str:
    record_run("describe")
    return "no picture" if page_picture is None else page_picture.decode()


@node(output_name="caption")
def describe_or_default(page_picture: bytes | None = DEFAULT) -> str:
    record_run("describe")
    return "no picture" if page_picture is None else page_picture.decode()


@node(output_name="page_title")
def title_page(scan: str) -> str:
    record_run("title_page")
    return f"Title {scan}"


@node(output_name="heading")
def head(tag: str) -> str:
    record_run("head")
    return tag.upper()


def changed(step: FunctionNode, version: int = 2, suffix: str = "!") -> FunctionNode:
    """``step`` with other code: what it returns has a ``suffix``."""

    def again(**given: object) -> str:
        return f"{step.func(**given)}{suffix}"

    again.__signature__ = inspect.signature(step.func)  # type: ignore[attr-defined]
    again.__annotations__ = step.func.__annotations__
    return FunctionNode(again, name=step.name, output_name=step.data_outputs[0], version=version, wait_for=step.wait_for or None)


def map_pages(*steps, identity: str = "page_id", **options):
    name = identity.removesuffix("_id")
    return Graph([*steps], name=name).as_node(name=f"{name}_step").map_over("pages", identity=identity, **options)


def by_id(table, name: str = "page", column: str = "caption") -> dict[str, object]:
    return {row[f"{name}_id"]: row[column] for row in table.child(name).rows()}


def stored_rows(table, name: str = "page") -> list[dict[str, object]]:
    return sorted(table.store.read_rows(name), key=lambda row: str(row.get(f"{name}_id")))


def digest_kinds(table, column: str = "page_picture") -> dict[str, str]:
    stamps = {row["page_id"]: ColumnStamp.parse(row[f"_provenance_{column}"]) for row in table.store.read_rows("page")}
    return {key: stamp.digest.kind for key, stamp in stamps.items()}


DOC = {"doc_id": "d", "body": "a b c", "tag": "t"}
STEPS = [draw, head, map_pages(read_page, title_page, describe)]
CAPTIONS = {"0": "picture of a", "1": "picture of b", "2": "picture of c"}


async def test_the_field_reaches_its_step_and_no_row(factory):
    table = factory.open(STEPS, exclude=["page_picture"])
    assert await count_runs(lambda: table.insert(**DOC)) == {"draw": 1, "head": 1, "read_page": 3, "title_page": 3, "describe": 3}

    assert by_id(table) == CAPTIONS
    assert all("page_picture" not in row for row in table.child("page").rows())
    assert "page_picture" not in table.store.column_names("page")
    for row in table.store.read_rows("page"):
        stamp = ColumnStamp.parse(row["_provenance_page_picture"])
        assert stamp.digest == digest_value(picture_of("abc"[int(row["page_id"])]))
    assert table.status().is_fresh

    assert await count_runs(lambda: table.insert(**DOC)) == {}
    assert await count_runs(lambda: table.update("d", tag="u")) == {"head": 1}
    assert await count_runs(lambda: table.update("d", body="a b z")) == {"draw": 1, "read_page": 1, "title_page": 1, "describe": 1}
    assert by_id(table) == {**CAPTIONS, "2": "picture of z"}


@pytest.mark.parametrize("name", ["page_picture", "page.page_picture"])
async def test_a_changed_step_that_does_not_read_the_field_replays_nothing(factory, name):
    await resolve(factory.open(STEPS, exclude=[name]).insert(**DOC))
    table = factory.open([draw, head, map_pages(changed(read_page), title_page, describe)], exclude=[name])

    assert await count_runs(lambda: table.insert(**DOC)) == {"read_page": 3, "title_page": 3}

    assert by_id(table, column="scan") == {"0": "A!", "1": "B!", "2": "C!"}
    assert by_id(table) == CAPTIONS
    assert digest_kinds(table) == dict.fromkeys("012", "value")
    assert await count_runs(lambda: table.insert(**DOC)) == {}


async def test_a_changed_step_that_reads_the_field_replays_the_dict_once(factory):
    await resolve(factory.open(STEPS, exclude=["page_picture"]).insert([DOC, {**DOC, "doc_id": "e", "body": "x y"}]))
    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"])

    assert await count_runs(lambda: table.insert(**DOC)) == {"draw": 1, "describe": 3}
    assert await count_runs(lambda: table.insert(**{**DOC, "doc_id": "e", "body": "x y"})) == {"draw": 1, "describe": 2}

    captions = {(row["doc_id"], row["page_id"]): row["caption"] for row in table.child("page").rows()}
    assert captions == {**{("d", key): f"{text}!" for key, text in CAPTIONS.items()}, ("e", "0"): "picture of x!", ("e", "1"): "picture of y!"}
    assert await count_runs(lambda: table.insert(**DOC)) == {}
    assert "page_picture" not in table.store.column_names("page")


async def test_a_step_behind_another_value_left_out_gets_the_field_too(factory):
    @node(output_name="outline")
    def outline(page_picture: bytes) -> str:
        record_run("outline")
        return page_picture.decode().title()

    @node(output_name="label")
    def label(outline: str) -> str:
        record_run("label")
        return f"<{outline}>"

    exclude = ["page_picture", "outline"]
    await resolve(factory.open([draw, map_pages(outline, label, read_page)], exclude=exclude).insert(doc_id="d", body="a b"))
    table = factory.open([draw, map_pages(outline, changed(label), read_page)], exclude=exclude)

    assert await count_runs(lambda: table.insert(doc_id="d", body="a b")) == {"draw": 1, "outline": 2, "label": 2}
    assert by_id(table, column="label") == {"0": "<Picture Of A>!", "1": "<Picture Of B>!"}


@node(output_name="log", emit="logged")
def log_it(page_text: str) -> str:
    record_run("log_it")
    return page_text


@node(output_name="late", wait_for="logged")
def come_late(page_text: str) -> str:
    record_run("come_late")
    return page_text


async def test_a_child_row_whose_whole_graph_runs_gets_every_field(factory):
    """A step with ``wait_for`` cannot run alone, so the child's whole graph runs, also the step that reads the picture."""
    await resolve(factory.open([draw, map_pages(log_it, come_late, describe)], exclude=["page_picture"]).insert(doc_id="d", body="a b"))
    table = factory.open([draw, map_pages(log_it, changed(come_late), describe)], exclude=["page_picture"])

    assert await count_runs(lambda: table.insert(doc_id="d", body="a b")) == {"draw": 1, "log_it": 2, "come_late": 2, "describe": 2}
    assert by_id(table, column="late") == {"0": "a!", "1": "b!"}
    assert by_id(table) == {"0": "picture of a", "1": "picture of b"}


async def test_a_child_row_whose_step_returns_less_than_it_can_gets_every_field(factory):
    """What a gate inside a step turns off is known only once the step ran, and then the child's whole graph runs."""

    @route(targets=["expand", END])
    def is_long(page_text: str) -> str:
        return "expand" if len(page_text) > 3 else END

    @node(output_name="expanded")
    def expand(page_text: str) -> str:
        return page_text * 2

    @node(output_name="wrapped")
    def wrap(expanded: str) -> str:
        return f"[{expanded}]"

    def steps(*more):
        return [draw, map_pages(Graph([is_long, expand, *more], name="inner").as_node(), wrap, describe)]

    await resolve(factory.open(steps(), exclude=["page_picture"]).insert(doc_id="d", body="a long"))
    table = factory.open(steps(read_page), exclude=["page_picture"])

    step_runs = await count_runs(lambda: table.insert(doc_id="d", body="a long"))

    assert (step_runs["draw"], by_id(table)) == (1, {"0": "picture of a", "1": "picture of long"})
    assert by_id(table, column="wrapped") == {"0": None, "1": "[longlong]"}


@node(output_name="remark")
def note_page(page_note: str | None = None) -> str:
    record_run("note_page")
    return f"note: {page_note}"


@node(output_name="pages")
def draw_noted(body: str) -> dict[str, Page]:
    return {key: {**page, "page_note": f"about {page['page_text']}"} for key, page in draw.func(body).items()}


async def test_a_child_graph_that_starts_to_read_the_field_gets_it(factory):
    """No row tells of the field, so the rest of the item has to be the same."""
    await resolve(factory.open([draw, map_pages(read_page)]).insert(doc_id="d", body="a b"))
    table = factory.open([draw, map_pages(read_page, describe)], exclude=["page_picture"])
    draws["1"] = {"page_text": "x"}
    with pytest.raises(ReplayMismatchError, match="Row '1' of table 'page' .* the item '1' of 'pages' has another 'page_text'"):
        await resolve(table.insert(doc_id="d", body="a b"))

    draws.clear()
    step_runs = await count_runs(lambda: table.insert(doc_id="d", body="a b"))

    assert (step_runs["draw"], step_runs["describe"]) == (1, 2)
    assert (by_id(table), digest_kinds(table)) == ({"0": "picture of a", "1": "picture of b"}, {"0": "value", "1": "value"})


async def test_a_root_step_and_a_child_graph_that_starts_to_read_a_field_take_one_whole_run(factory):
    """The NULL of the new column is no value that the dict could differ from."""
    await resolve(factory.open([digest_pages, draw_noted, map_pages(read_page)]).insert(doc_id="d", body="a b", style="plain"))
    table = factory.open([digest_pages, draw_noted, map_pages(read_page, note_page)])

    step_runs = await count_runs(lambda: table.update("d", style="bold"))

    assert (step_runs["draw"], step_runs["digest_pages"], step_runs["note_page"]) == (1, 1, 2)
    assert by_id(table, column="remark") == {"0": "note: about a", "1": "note: about b"}


@pytest.mark.parametrize("exclude", [["page_picture"], ["page_picture", "summary"]], ids=["column stored", "column left out"])
async def test_a_step_that_makes_the_dict_and_a_column_runs_once(factory, exclude):
    @node(output_name=("pages", "summary"))
    def draw_and_sum(body: str) -> tuple[dict[str, Page], str]:
        return draw.func(body), body[:1]

    await resolve(factory.open([draw_and_sum, head, digest_pages, map_pages(describe)], exclude=exclude).insert(**DOC, style="plain"))
    table = factory.open([draw_and_sum, head, digest_pages, map_pages(changed(describe))], exclude=exclude)

    step_runs = await count_runs(lambda: table.insert(**DOC, style="plain"))

    whole_run = {"head": 1, "digest_pages": 1} if "summary" not in exclude else {}
    assert step_runs == {"draw": 1, "describe": 3, **whole_run}
    assert by_id(table) == {key: f"{text}!" for key, text in CAPTIONS.items()}


async def test_an_error_row_gets_every_field_and_its_siblings_stay(error_factory):
    picky = {"b"}

    @node(output_name="scan")
    def read_or_fail(page_text: str) -> str:
        record_run("read_or_fail")
        if page_text in picky:
            raise ValueError("cannot read it")
        return page_text.upper()

    table = error_factory.open([draw, map_pages(read_or_fail, describe)], exclude=["page_picture"], on_error="store")
    await resolve(table.insert(doc_id="d", body="a b c"))
    assert [row.id for row in table.child("page").errors()] == ["1"]
    assert digest_kinds(table) == dict.fromkeys("012", "value")

    picky.clear()
    runs.clear()
    receipt = await resolve(table.sync([{"doc_id": "d", "body": "a b c"}]))

    assert dict(runs) == {"draw": 1, "read_or_fail": 1, "describe": 1}
    assert (receipt.receipts[0].outcome, table.child("page").errors()) == (WriteOutcome.HEALED, ())
    assert (by_id(table), by_id(table, column="scan")) == (CAPTIONS, {"0": "A", "1": "B", "2": "C"})


PAGES = {str(index): Page(page_text=word, page_picture=picture_of(word)) for index, word in enumerate("abc")}
WRONG_DICTS = {
    "key gone": ({key: PAGES[key] for key in "02"}, "'pages' holds no item '1'"),
    "key of another type": ({"0": PAGES["0"], 1: PAGES["1"], "2": PAGES["2"]}, "'pages' holds the int key 1, not '1'"),
    "field gone": ({**PAGES, "1": Page(page_text="b")}, "the item '1' of 'pages' has no 'page_picture'"),
    "another value": ({**PAGES, "1": Page(page_text="b", page_picture=b"other")}, "it came out differently"),
    "now None": ({**PAGES, "1": Page(page_text="b", page_picture=None)}, "it came out differently"),
    "no fields": ({**PAGES, "1": "text"}, "the item '1' of 'pages' is a str, which has no named fields"),
    "another name": ({**PAGES, "1": {**PAGES["1"], "page_id": "7"}}, "the item '1' of 'pages' names itself '7'"),
}


@pytest.mark.parametrize("case", WRONG_DICTS)
async def test_a_dict_that_comes_out_differently_stops_the_write_before_any_child_step(factory, case):
    await resolve(factory.open(STEPS, exclude=["page_picture"]).insert(**DOC))
    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"])
    stored = [stored_rows(table, "doc"), stored_rows(table)]
    draws["dict"], problem = WRONG_DICTS[case]

    runs.clear()
    with pytest.raises(ReplayMismatchError) as refused:
        await resolve(table.insert(**DOC))

    assert str(refused.value) == (
        f"Row '1' of table 'page' needs 'page_picture' again, and this time {problem}. What else the row holds came from the earlier "
        "item. No step of this row ran.\nHow to fix: call rederive_row('d') for its parent row, or store 'page_picture'."
    )
    assert (refused.value.table, refused.value.id, refused.value.column) == ("page", "1", "page_picture")
    assert dict(runs) == {"draw": 1}
    assert [stored_rows(table, "doc"), stored_rows(table)] == stored

    draws.clear()
    await resolve(table.rederive_row("d"))
    assert by_id(table) == {key: f"{text}!" for key, text in CAPTIONS.items()}


@pytest.mark.parametrize("case", WRONG_DICTS)
async def test_only_the_child_row_whose_field_came_out_differently_becomes_an_error_row(error_factory, case):
    await resolve(error_factory.open(STEPS, exclude=["page_picture"], on_error="store").insert(**DOC))
    table = error_factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"], on_error="store")
    table.child("page").set({"page_id": "1"}, remark="mine")
    parent = stored_rows(table, "doc")
    draws["dict"], problem = WRONG_DICTS[case]

    runs.clear()
    receipt = await resolve(table.insert(**DOC))

    assert (receipt.outcome, receipt.status) == (WriteOutcome.UPDATED, RowStatus.COMPLETE)
    assert dict(runs) == {"draw": 1, "describe": 2}
    (errored,) = table.child("page").errors()
    assert (errored.id, errored.row["remark"]) == ("1", "mine")
    assert errored.error.startswith("ReplayMismatchError: Row '1' of table 'page'") and problem in errored.error
    assert by_id(table) == {"0": "picture of a!", "1": None, "2": "picture of c!"}
    assert stored_rows(table, "doc") == parent
    assert digest_kinds(table) == dict.fromkeys("012", "value")

    draws.clear()
    assert await count_runs(lambda: table.sync([DOC])) == {"draw": 1, "read_page": 1, "title_page": 1, "describe": 1}
    assert by_id(table) == {key: f"{text}!" for key, text in CAPTIONS.items()}
    assert (table.child("page").errors(), table.child("page").get("d", "1")["remark"]) == ((), "mine")


@pytest.mark.parametrize("returned", [None, [], "text"])
async def test_a_value_that_is_no_dict_leaves_the_parent_row_alone(error_factory, returned):
    await resolve(error_factory.open(STEPS, exclude=["page_picture"], on_error="store").insert(**DOC))
    table = error_factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"], on_error="store")
    parent = stored_rows(table, "doc")
    draws["dict"] = returned

    assert await count_runs(lambda: table.insert(**DOC)) == {"draw": 1}

    assert sorted(row.id for row in table.child("page").errors()) == ["0", "1", "2"]
    assert all(f"'pages' is a {type(returned).__name__}, not a dict" in row.error for row in table.child("page").errors())
    assert stored_rows(table, "doc") == parent


async def test_a_step_that_fails_when_it_runs_again_fails_only_the_child_rows_that_need_it(error_factory):
    await resolve(error_factory.open(STEPS, exclude=["page_picture"], on_error="store").insert(**DOC))
    table = error_factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"], on_error="store")
    failing.add("draw")

    receipt = await resolve(table.update("d", tag="u"))

    assert (receipt.status, table.get("d")["heading"], table.partial()) == (RowStatus.COMPLETE, "U", ())
    assert {row.id: row.error for row in table.child("page").errors()} == dict.fromkeys("012", "ValueError: draw is down")
    failing.clear()
    assert (await count_runs(lambda: table.sync([{**DOC, "tag": "u"}])))["draw"] == 1
    assert by_id(table) == {key: f"{text}!" for key, text in CAPTIONS.items()}


async def test_a_step_that_fails_when_it_runs_again_raises_and_writes_nothing(factory):
    await resolve(factory.open(STEPS, exclude=["page_picture"]).insert(**DOC))
    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"])
    stored = [stored_rows(table, "doc"), stored_rows(table)]
    failing.add("draw")

    with pytest.raises(ValueError, match="draw is down"):
        await resolve(table.update("d", tag="u"))

    assert [stored_rows(table, "doc"), stored_rows(table)] == stored


class Handle:
    """Holds no content that two of them could be compared by."""


async def test_a_field_nothing_can_compare_is_refused_before_the_dict_is_made_again(factory):
    @node(output_name="pages")
    def draw_handles(body: str) -> dict[str, dict[str, object]]:
        record_run("draw_handles")
        return {str(index): {"page_text": word, "page_picture": Handle()} for index, word in enumerate(body.split())}

    @node(output_name="caption")
    def describe_handle(page_picture: Handle) -> str:
        record_run("describe")
        return type(page_picture).__name__

    await resolve(factory.open([draw_handles, map_pages(read_page, describe_handle)], exclude=["page_picture"]).insert(doc_id="d", body="a b"))
    unread = factory.open([draw_handles, map_pages(changed(read_page), describe_handle)], exclude=["page_picture"])
    assert await count_runs(lambda: unread.insert(doc_id="d", body="a b")) == {"read_page": 2}

    table = factory.open([draw_handles, map_pages(changed(read_page), changed(describe_handle))], exclude=["page_picture"])
    runs.clear()
    with pytest.raises(ReplayMismatchError, match="its type cannot be compared. .*\n.*rederive_row\\('d'\\) for its parent row"):
        await resolve(table.insert(doc_id="d", body="a b"))
    assert dict(runs) == {}


NONE_AND_OMITTED = {"1": {"page_picture": None}, "2": {"page_text": "c"}}
DEFAULT_CAPTIONS = {"0": "picture of a", "1": "no picture", "2": "blank"}


@node(output_name="pages")
def draw_some(body: str) -> dict[str, Page]:
    """A page with a picture, one whose picture is ``None`` and one that leaves it out."""
    record_run("draw")
    return {"0": Page(page_text="a", page_picture=picture_of("a")), "1": Page(page_text="b", page_picture=None), "2": Page(page_text="c")}


async def test_a_field_left_out_and_none_stay_two_things(factory):
    steps = [draw_some, map_pages(read_page, describe_or_default)]
    table = factory.open(steps, exclude=["page_picture"])
    await resolve(table.insert(doc_id="d", body="a"))
    kinds = {"0": "value", "1": "none", "2": "omitted"}
    assert (by_id(table), digest_kinds(table)) == (DEFAULT_CAPTIONS, kinds)
    assert await count_runs(lambda: table.insert(doc_id="d", body="a")) == {}

    for version in (2, 3):
        table = factory.open([draw_some, map_pages(read_page, changed(describe_or_default, version))], exclude=["page_picture"])
        assert await count_runs(lambda table=table: table.insert(doc_id="d", body="a")) == {"draw": 1, "describe": 3}
        assert by_id(table) == {key: f"{text}!" for key, text in DEFAULT_CAPTIONS.items()}
        assert digest_kinds(table) == kinds


async def test_none_and_a_field_left_out_need_no_replay(factory):
    @node(output_name="pages")
    def draw_none(body: str) -> dict[str, Page]:
        record_run("draw")
        return {"1": Page(page_text="b", page_picture=None), "2": Page(page_text="c")}

    await resolve(factory.open([draw_none, map_pages(describe_or_default)], exclude=["page_picture"]).insert(doc_id="d", body="a"))
    table = factory.open([draw_none, map_pages(changed(describe_or_default))], exclude=["page_picture"])

    assert await count_runs(lambda: table.insert(doc_id="d", body="a")) == {"describe": 2}
    assert by_id(table) == {"1": "no picture!", "2": "blank!"}
    stamps = {row["page_id"]: ColumnStamp.parse(row["_provenance_page_picture"]).digest for row in table.store.read_rows("page")}
    assert stamps == {"1": NONE_DIGEST, "2": OMITTED_DIGEST}


@pytest.mark.parametrize("then_exclude", [False, True], ids=["stored again", "stored before"])
async def test_a_field_left_out_and_none_stay_two_things_across_a_change_of_exclude(factory, then_exclude):
    """A NULL alone could be either. The stamps that the row's steps left tell which."""
    steps = [draw_some, map_pages(read_page, describe_or_default)]
    first, second = ([], ["page_picture"]) if then_exclude else (["page_picture"], [])
    await resolve(factory.open(steps, exclude=first).insert(doc_id="d", body="a"))

    table = factory.open(steps, exclude=second)
    assert await count_runs(lambda: table.insert(doc_id="d", body="a")) == {}
    table = factory.open([draw_some, map_pages(changed(read_page), describe_or_default)], exclude=second)
    assert await count_runs(lambda: table.insert(doc_id="d", body="a")) == {"read_page": 3}
    assert by_id(table) == DEFAULT_CAPTIONS

    table = factory.open([draw_some, map_pages(changed(read_page), changed(describe_or_default))], exclude=second)
    assert await count_runs(lambda: table.insert(doc_id="d", body="a")) == {"draw": 1, "describe": 3}
    assert by_id(table) == {key: f"{text}!" for key, text in DEFAULT_CAPTIONS.items()}


POLICIES = [("sqlite", "raise"), ("sqlite", "store"), ("history", "raise"), ("lancedb", "raise"), ("lancedb", "store")]


@pytest.fixture(params=[f"{kind}-{on_error}-{runner}" for kind, on_error in POLICIES for runner in RUNNERS])
def open_table(request, tmp_path):
    """Opens a table on every store with each ``on_error`` that it takes."""
    kind, on_error, runner = request.param.split("-")
    return partial(TableFactory(kind, RUNNERS[runner], tmp_path).open, on_error=on_error)


@node(output_name="size_label")
def label_size(page_size: int) -> str:
    record_run("label_size")
    return f"{page_size} bytes"


@node(output_name="grade")
def grade_page(page_score: float | None = 1.0) -> str:
    record_run("grade_page")
    return f"grade {page_score}"


NULL_FIELDS = {"left out": {}, "None": {"page_picture": None, "page_score": None}, "NaN": {"page_picture": None, "page_score": float("nan")}}
SCORED = {"page_picture": b"a", "page_score": 0.5}


async def _store_nulls(open_table, fields: dict[str, object]) -> None:
    """Page ``1`` has ``fields``, and a changed step that reads none of them rewrote its row from the NULLs in it."""
    pages = {"0": {"page_text": "a", "page_size": 1, **SCORED}, "1": {"page_text": "b", "page_size": 2, **fields}}
    draws["dict"] = pages
    for version in (1, 2):
        table = open_table([digest_pages, draw, map_pages(changed(read_page, version), describe_or_default, grade_page)])
        await resolve(table.insert(doc_id="d", body="a", style="plain"))


@pytest.mark.parametrize("fields", NULL_FIELDS)
async def test_a_root_step_gets_the_dict_whose_field_a_rewritten_row_holds_as_null(open_table, fields):
    await _store_nulls(open_table, NULL_FIELDS[fields])

    for version, style in ((2, "bold"), (3, "thin"), (3, "wide")):
        steps = [digest_pages, draw, map_pages(changed(read_page, version), describe_or_default, grade_page)]
        table = open_table(steps, exclude=["page_picture", "page_score"])
        receipt = await resolve(table.update("d", style=style))

        assert (receipt.outcome, receipt.status) == (WriteOutcome.UPDATED, RowStatus.COMPLETE)
        assert table.get("d")["digest"] == f"{style}: 0=a/1 1=b/0"
        assert table.status().is_fresh


@pytest.mark.parametrize("fields", NULL_FIELDS)
async def test_a_child_step_gets_a_new_field_beside_one_a_rewritten_row_holds_as_null(open_table, fields):
    await _store_nulls(open_table, NULL_FIELDS[fields])
    captions = by_id(open_table([digest_pages, draw, map_pages(changed(read_page), describe_or_default, grade_page)]))

    steps = [digest_pages, draw, map_pages(changed(read_page), describe_or_default, grade_page, label_size)]
    table = open_table(steps, exclude=["page_picture", "page_score", "page_size"])
    assert await count_runs(lambda: table.insert(doc_id="d", body="a", style="plain")) == {"draw": 1, "label_size": 2}

    assert {row["page_id"]: RowStatus.of_stored(row) for row in stored_rows(table)} == dict.fromkeys("01", RowStatus.COMPLETE)
    assert by_id(table) == captions
    assert by_id(table, column="size_label") == {"0": "1 bytes", "1": "2 bytes"}
    assert await count_runs(lambda: table.insert(doc_id="d", body="a", style="plain")) == {}


async def test_a_value_where_a_rewritten_row_holds_null_is_another_one(factory):
    await _store_nulls(factory.open, NULL_FIELDS["None"])
    table = factory.open([digest_pages, draw, map_pages(changed(read_page), describe_or_default, grade_page)], exclude=["page_picture", "page_score"])
    pages = draws["dict"]
    for field, value in (("page_picture", b"x"), ("page_score", 0.0)):
        draws["dict"] = {**pages, "1": {**pages["1"], field: value}}
        with pytest.raises(ReplayMismatchError, match=f"the item '1' of 'pages' has another '{field}'"):
            await resolve(table.update("d", style="bold"))


@pytest.mark.parametrize("is_rewritten", [False, True], ids=["first row", "rewritten row"])
@pytest.mark.parametrize(
    "before, after",
    [({}, {"page_picture": None}), ({"page_picture": None}, {}), ({"page_picture": b"a"}, {"page_picture": b"b"})],
    ids=["omitted to None", "None to omitted", "another value"],
)
async def test_a_field_left_out_from_the_start_tells_none_from_omitted(factory, before, after, is_rewritten):
    draws["dict"] = {"1": {"page_text": "b", **before}}
    for version in (1, 2) if is_rewritten else (2,):
        table = factory.open([digest_pages, draw, map_pages(changed(read_page, version), describe_or_default)], exclude=["page_picture"])
        await resolve(table.insert(doc_id="d", body="a", style="plain"))

    draws["dict"] = {"1": {"page_text": "b", **after}}
    table = factory.open([digest_pages, draw, map_pages(changed(read_page), describe_or_default)], exclude=["page_picture"])
    with pytest.raises(ReplayMismatchError, match="the item '1' of 'pages' has another 'page_picture'"):
        await resolve(table.update("d", style="bold"))


async def test_notes_on_child_rows_survive_a_replay(factory):
    table = factory.open(STEPS, exclude=["page_picture"])
    await resolve(table.insert(**DOC))
    for key in "012":
        table.child("page").set({"page_id": key}, remark=f"note {key}")

    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"])
    await resolve(table.insert(**DOC))

    assert by_id(table, column="remark") == {"0": "note 0", "1": "note 1", "2": "note 2"}
    assert by_id(table) == {key: f"{text}!" for key, text in CAPTIONS.items()}


@pytest.mark.parametrize("exclude", [["page_picture"], ["page_picture", "scan"]], ids=["field", "field and column"])
async def test_a_new_version_of_a_document_continues_the_rows_of_the_last_one(factory, exclude):
    """A new page with the picture of an earlier one takes its caption. The field is compared by its digest, with no replay."""
    steps = [draw, map_pages(read_page, title_page, describe, lineage=("page_text",))]
    table = factory.open(steps, exclude=exclude)
    await resolve(table.insert(doc_id="v1", body="a b"))

    assert await count_runs(lambda: table.insert(doc_id="v2", body="b c a")) == {"draw": 1, "read_page": 1, "title_page": 1, "describe": 1}
    draws["1"] = {"page_picture": b"redrawn"}
    assert await count_runs(lambda: table.insert(doc_id="v3", body="a b")) == {"draw": 1, "describe": 1}

    captions = {(row["doc_id"], row["page_id"]): row["caption"] for row in table.child("page").rows()}
    assert {key[1]: text for key, text in captions.items() if key[0] == "v2"} == {"0": "picture of b", "1": "picture of c", "2": "picture of a"}
    assert (captions["v3", "0"], captions["v3", "1"]) == ("picture of a", "redrawn")


async def test_two_child_tables_over_one_dict_share_one_replay(factory):
    @node(output_name="size")
    def weigh(page_picture: bytes) -> str:
        record_run("weigh")
        return str(len(page_picture))

    exclude = ["page.page_picture", "sheet.page_picture"]
    steps = [draw, map_pages(describe), map_pages(weigh, identity="sheet_id")]
    await resolve(factory.open(steps, exclude=exclude).insert(doc_id="d", body="a b"))
    table = factory.open([draw, map_pages(changed(describe)), map_pages(changed(weigh), identity="sheet_id")], exclude=exclude)

    assert await count_runs(lambda: table.insert(doc_id="d", body="a b")) == {"draw": 1, "describe": 2, "weigh": 2}
    assert by_id(table) == {"0": "picture of a!", "1": "picture of b!"}
    assert table.child("sheet").count() == 2


@pytest.mark.parametrize("damaged", ["page", "sheet"])
async def test_a_damaged_child_table_and_one_that_needs_the_field_share_one_run(factory, damaged):
    exclude = ["page.page_picture", "sheet.page_picture"]
    steps = [draw, map_pages(describe), map_pages(describe, identity="sheet_id")]
    await resolve(factory.open(steps, exclude=exclude).insert(doc_id="d", body="a b"))
    table = factory.open([draw, map_pages(changed(describe)), map_pages(changed(describe), identity="sheet_id")], exclude=exclude)
    table.child(damaged).delete({f"{damaged}_id": "1"})

    assert await count_runs(lambda: table.insert(doc_id="d", body="a b")) == {"draw": 1, "describe": 4}
    expected = {"0": "picture of a!", "1": "picture of b!"}
    assert by_id(table) == by_id(table, "sheet") == expected


@node(output_name="digest")
def digest_pages(pages: dict[str, Page], style: str) -> str:
    record_run("digest_pages")
    return f"{style}: " + " ".join(f"{key}={item['page_text']}/{len(item.get('page_picture') or b'')}" for key, item in pages.items())


@pytest.mark.parametrize("exclude", [[], ["page_picture"]], ids=["stored", "excluded"])
async def test_a_root_step_that_reads_the_dict_gets_it_from_one_replay(factory, exclude):
    table = factory.open([digest_pages, head, draw, map_pages(read_page, describe)], exclude=exclude)
    await resolve(table.insert(**DOC, style="plain"))
    children = stored_rows(table)

    assert await count_runs(lambda: table.update("d", tag="u")) == {"head": 1}
    assert await count_runs(lambda: table.update("d", style="bold")) == {"draw": 1, "digest_pages": 1}
    assert await count_runs(lambda: table.rederive("digest")) == {"draw": 1, "digest_pages": 1}

    assert table.get("d")["digest"] == "bold: 0=a/12 1=b/12 2=c/12"
    assert stored_rows(table) == children
    assert table.status().is_fresh


CHANGED_DICTS = {
    "key gone": ({key: PAGES[key] for key in "02"}, "'pages' holds no item '1'"),
    "key added": ({**PAGES, "3": PAGES["0"]}, "'pages' holds 4 items, not 3"),
    "stored field": ({**PAGES, "1": Page(page_text="x", page_picture=picture_of("b"))}, "the item '1' of 'pages' has another 'page_text'"),
    "field left out": ({**PAGES, "1": Page(page_text="b", page_picture=b"other")}, "the item '1' of 'pages' has another 'page_picture'"),
    "a list": (list(PAGES.values()), "'pages' is a list, not a dict"),
}


@pytest.mark.parametrize("exclude", [[], ["page_picture"]], ids=["stored", "excluded"])
@pytest.mark.parametrize("case", CHANGED_DICTS)
async def test_a_root_step_gets_no_dict_that_the_child_rows_did_not_come_from(factory, case, exclude):
    table = factory.open([digest_pages, head, draw, map_pages(read_page, describe)], exclude=exclude)
    await resolve(table.insert(**DOC, style="plain"))
    stored = [stored_rows(table, "doc"), stored_rows(table)]
    draws["dict"], problem = CHANGED_DICTS[case]

    runs.clear()
    with pytest.raises(ReplayMismatchError) as refused:
        await resolve(table.update("d", style="bold"))

    assert str(refused.value) == (
        f"Row 'd' of table 'doc' needs 'pages' again, and this time {problem}. The rows of table 'page' were made from the earlier one "
        "and stay, so 'digest' would not match them. Nothing of this row was written.\nHow to fix: call rederive_row('d')."
    )
    assert dict(runs) == {"draw": 1}
    assert [stored_rows(table, "doc"), stored_rows(table)] == stored


@pytest.mark.parametrize("is_deep", [False, True], ids=["one step", "two steps"])
async def test_a_value_left_out_that_was_made_from_the_dict_gets_the_same_dict(factory, is_deep):
    """Every step that reads the value runs, so another value could take its place, but not one of other pages."""

    @node(output_name="overview")
    def look_over(pages: dict[str, Page]) -> str:
        record_run("look_over")
        return " ".join(item["page_text"] for item in pages.values())

    @node(output_name="gist")
    def shorten(overview: str) -> str:
        record_run("shorten")
        return overview[:5]

    @node(output_name="label")
    def label(gist: str, style: str) -> str:
        record_run("label")
        return f"{style}: {gist}"

    first = [look_over, shorten] if is_deep else [FunctionNode(look_over.func, name="look_over", output_name="gist")]
    table = factory.open([*first, label, draw, map_pages(read_page)], exclude=["overview", "gist"] if is_deep else ["gist"])
    await resolve(table.insert(doc_id="d", body="a b", style="plain"))

    replayed = {"draw": 1, "look_over": 1, **({"shorten": 1} if is_deep else {}), "label": 1}
    assert await count_runs(lambda: table.update("d", style="bold")) == replayed
    draws["1"] = {"page_text": "other"}
    runs.clear()
    with pytest.raises(ReplayMismatchError, match="Row 'd' of table 'doc' needs 'pages' again, .* has another 'page_text'"):
        await resolve(table.update("d", style="thin"))
    assert (dict(runs), table.get("d")["label"]) == ({"draw": 1}, "bold: a b")


class Facts(BaseModel):
    size: int
    ratio: float


class Mode(str, Enum):
    FAST = "fast"


@dataclass
class TypedPage:
    text: str
    picture: bytes
    vector: list[float]
    score: float
    facts: Facts
    notes: list[Facts]
    tags: list[str]
    mode: Mode
    scan: bytes | None = None


async def test_an_item_made_again_is_the_same_whatever_its_fields_hold(factory):
    """A store gives back a vector in fewer digits, a model as a dict, a tuple as a list."""

    @node(output_name="pages")
    def draw_typed(body: str) -> dict[int, TypedPage]:
        record_run("draw")
        facts = Facts(size=1, ratio=2)
        page = TypedPage(body, bytearray(b"x\xff"), np.array([0.1, 1 / 3]), 3, facts, [facts], ("a", "b"), Mode.FAST)  # type: ignore[arg-type]
        return {7: page, 11: page}

    @node(output_name="joined")
    def join_page(
        text: str, picture: bytes, vector: list[float], score: float, facts: Facts, notes: list[Facts], tags: list[str], mode: str, scan: bytes | None
    ) -> str:
        record_run("join_page")
        return f"{text} {bytes(picture)!r} {len(vector)} {score:g} {facts.size} {notes[0].ratio:g} {len(tags)} {mode[:1]} {scan}"

    @node(output_name="total")
    def total(pages: dict[int, TypedPage], style: str) -> str:
        record_run("total")
        return f"{style}{sum(page.score for page in pages.values()):g}"

    for exclude in ([], ["facts"], ["vector", "picture", "notes"]):
        table = factory.open([draw_typed, total, map_pages(join_page)], exclude=exclude)
        doc = f"d{len(exclude)}"
        await resolve(table.insert(doc_id=doc, body="a", style="s"))
        assert await count_runs(lambda table=table, doc=doc: table.update(doc, style="t")) == {"draw": 1, "total": 1}
        assert table.get(doc)["total"] == "t6"

        changed_table = factory.open([draw_typed, total, map_pages(changed(join_page))], exclude=exclude)
        step_runs = await count_runs(lambda table=changed_table, doc=doc: table.insert(doc_id=doc, body="a", style="t"))
        assert step_runs == {**({"draw": 1} if exclude else {}), "join_page": 2}
        joined = {row["page_id"]: row["joined"] for row in changed_table.child("page").rows({"_parent_id": doc})}
        assert joined == dict.fromkeys((7, 11), "a b'x\\xff' 2 3 1 2 2 f None!")


async def test_the_work_for_one_page_does_not_grow_with_the_pages(tmp_path, monkeypatch):
    calls: Counter[int] = Counter()
    table = TableFactory("sqlite", RUNNERS["sync"], tmp_path).open([digest_pages, draw, map_pages(describe)], exclude=["page_picture"])
    for pages in (30, 300):
        table.insert(doc_id=str(pages), body=" ".join(map(str, range(pages))), style="plain")

    table = TableFactory("sqlite", RUNNERS["sync"], tmp_path).open([digest_pages, draw, map_pages(changed(describe))], exclude=["page_picture"])
    normalize = _provenance.normalize_value
    for pages in (30, 300):
        monkeypatch.setattr(_provenance, "normalize_value", lambda value, pages=pages: (calls.update([pages]), normalize(value))[1])
        table.update(str(pages), style="bold")

    assert calls[30] > 0 and calls[300] <= 10 * calls[30]


async def test_a_root_step_without_its_dict_leaves_a_stored_row_as_it_was(error_factory):
    table = error_factory.open([digest_pages, draw, map_pages(read_page, describe)], exclude=["page_picture"], on_error="store")
    row = {"doc_id": "d", "body": "a b c", "style": "plain"}
    await resolve(table.insert(**row))
    stored = [stored_rows(table, "doc"), stored_rows(table)]
    draws["dict"] = {**PAGES, "1": Page(page_text="b", page_picture=b"other")}

    receipt = await resolve(table.update("d", style="bold"))

    assert (receipt.outcome, receipt.status) == (WriteOutcome.SKIPPED, RowStatus.ERROR)
    assert receipt.error.startswith("ReplayMismatchError: Row 'd' of table 'doc' needs 'pages' again")
    assert [stored_rows(table, "doc"), stored_rows(table)] == stored


async def test_a_root_step_and_the_child_rows_share_one_replay(factory):
    steps = [digest_pages, draw, map_pages(read_page, describe)]
    await resolve(factory.open(steps, exclude=["page_picture"]).insert(doc_id="d", body="a b", style="plain"))
    table = factory.open([digest_pages, draw, map_pages(read_page, changed(describe))], exclude=["page_picture"])

    assert await count_runs(lambda: table.update("d", style="bold")) == {"draw": 1, "digest_pages": 1, "describe": 2}
    assert (table.get("d")["digest"], by_id(table)) == ("bold: 0=a/12 1=b/12", {"0": "picture of a!", "1": "picture of b!"})


@node(output_name="raw")
def fetch(body: str) -> str:
    record_run("fetch")
    return str(draws.get("raw", body))


@node(output_name="pages")
def draw_raw(raw: str) -> dict[str, Page]:
    record_run("draw")
    return {str(index): Page(page_text=word, page_picture=picture_of(word), page_note=raw) for index, word in enumerate(raw.split("|")[0].split())}


@node(output_name="words")
def count_words(raw: str) -> int:
    record_run("count_words")
    return len(raw.split())


async def test_a_dict_made_from_a_value_left_out_is_made_again_from_the_start(factory):
    steps = [digest_pages, fetch, draw_raw, count_words, map_pages(read_page, describe)]
    exclude = ["raw", "page_picture"]
    await resolve(factory.open(steps, exclude=exclude).insert(doc_id="d", body="a b", style="plain"))
    table = factory.open([digest_pages, fetch, draw_raw, count_words, map_pages(read_page, changed(describe))], exclude=exclude)

    assert await count_runs(lambda: table.insert(doc_id="d", body="a b", style="plain")) == {"fetch": 1, "draw": 1, "describe": 2}
    assert await count_runs(lambda: table.update("d", style="bold")) == {"fetch": 1, "draw": 1, "digest_pages": 1}

    draws["raw"] = "a b|again"
    with pytest.raises(ReplayMismatchError, match="no row tells whether 'page_note' of its items is the same"):
        await resolve(table.update("d", style="thin"))


@node(output_name="pages", wait_for="logged")
def draw_late(body: str) -> dict[str, Page]:
    record_run("draw")
    return {str(index): Page(page_text=word, page_picture=picture_of(word)) for index, word in enumerate(body.split())}


@node(output_name="note", emit="logged")
def log_body(body: str) -> str:
    record_run("log_body")
    return body


async def test_a_dict_whose_step_cannot_run_alone_takes_one_whole_run(factory):
    """That is decided before the first step runs, so none runs twice."""
    steps = [log_body, draw_late, head, digest_pages, map_pages(read_page, describe)]
    await resolve(factory.open(steps, exclude=["page_picture"]).insert(**DOC, style="plain"))
    table = factory.open([*steps[:4], map_pages(read_page, changed(describe))], exclude=["page_picture"])

    runs_of_a_write = await count_runs(lambda: table.update("d", tag="u"))

    assert runs_of_a_write == {"log_body": 1, "draw": 1, "head": 1, "digest_pages": 1, "describe": 3}
    assert by_id(table) == {key: f"{text}!" for key, text in CAPTIONS.items()}
    with pytest.raises(RuntimeError, match="rederive_row"):
        await resolve(table.rederive("digest"))


async def test_a_row_that_still_holds_the_field_hands_it_on_without_a_replay(factory):
    await resolve(factory.open(STEPS).insert(**DOC))

    table = factory.open(STEPS, exclude=["page_picture"])
    stored = stored_rows(table)
    assert await count_runs(lambda: table.insert(**DOC)) == {}
    assert await count_runs(lambda: table.update("d", tag="u")) == {"head": 1}
    assert [{name: row[name] for name in before} for row, before in zip(stored_rows(table), stored, strict=True)] == stored
    assert all("page_picture" not in row for row in table.child("page").rows())
    assert table.status().is_fresh

    row = {**DOC, "tag": "u"}
    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe))], exclude=["page_picture"])
    assert await count_runs(lambda: table.insert(**row)) == {"describe": 3}
    assert [child["page_picture"] for child in stored_rows(table)] == [None, None, None]
    assert digest_kinds(table) == dict.fromkeys("012", "value")
    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe, 3))], exclude=["page_picture"])
    assert await count_runs(lambda: table.insert(**row)) == {"draw": 1, "describe": 3}


async def test_an_unchanged_page_stays_when_its_field_was_stored_before(factory):
    await resolve(factory.open(STEPS).insert(**DOC))
    table = factory.open(STEPS, exclude=["page_picture"])

    assert await count_runs(lambda: table.update("d", body="a b z")) == {"draw": 1, "read_page": 1, "title_page": 1, "describe": 1}
    assert [child["page_picture"] for child in stored_rows(table)] == [picture_of("a"), picture_of("b"), None]


async def test_rows_without_a_recipe_stamp_are_stamped_where_they_are(error_factory):
    table = error_factory.open(STEPS)
    await resolve(table.insert(**DOC))
    for name, parent in (("doc", "doc_id"), ("page", "_parent_id")):
        rows = table.store.read_rows(name)
        table.store.delete_rows(name, [(parent, "eq", "d")])
        table.store.write_rows(name, [{**row, "_recipe_fingerprint": None} for row in rows])

    table = error_factory.open(STEPS, exclude=["page_picture"])
    assert await count_runs(lambda: table.sync([DOC])) == {}

    drift = table.recipe_drift()
    assert (drift.current, drift.children[0].current, drift.children[0].unknown) == (1, 3, 0)
    assert [row["page_picture"] for row in stored_rows(table)] == [picture_of(word) for word in "abc"]


async def test_history_keeps_the_field_that_leaving_it_out_clears(tmp_path):
    for name, runner in RUNNERS.items():
        (tmp_path / name).mkdir()
        factory = TableFactory("history", runner, tmp_path / name)
        await resolve(factory.open(STEPS).insert(**DOC))
        later = [draw, head, map_pages(read_page, title_page, changed(describe))]
        table = factory.open(later, exclude=["page_picture"])
        await resolve(table.insert(**DOC))

        assert table.last_version == 2
        assert "page_picture" not in table.child("page").get("d", "1", as_of=1)
        with pytest.raises(ValueError, match="does not store"):
            table.child("page").versions(columns=["page_picture"])

        again = factory.open(later)
        pictures = [again.child("page").get("d", "1", as_of=version)["page_picture"] for version in (1, 2)]
        assert pictures == [picture_of("b"), None]
        assert again.child("page").get("d", "1", as_of=1)["caption"] == "picture of b"


async def test_a_field_stored_again_is_filled_when_its_row_is_derived(factory):
    await resolve(factory.open(STEPS, exclude=["page_picture"]).insert(**DOC))
    table = factory.open(STEPS)

    assert by_id(table, column="page_picture") == dict.fromkeys("012")
    assert await count_runs(lambda: table.insert(**DOC)) == {}
    assert table.status().is_fresh

    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe))])
    assert await count_runs(lambda: table.insert(**DOC)) == {"draw": 1, "describe": 3}
    assert by_id(table, column="page_picture") == {key: picture_of(word) for key, word in zip("012", "abc", strict=True)}
    table = factory.open([draw, head, map_pages(read_page, title_page, changed(describe, 3))])
    assert await count_runs(lambda: table.insert(**DOC)) == {"describe": 3}
    await resolve(table.update("d", body="a b z"))
    assert by_id(table, column="page_picture")["2"] == picture_of("z")
    assert await count_runs(lambda: table.insert(**{**DOC, "body": "a b z"})) == {}


async def test_a_call_that_names_a_field_left_out_is_refused(factory):
    table = factory.open([draw, map_pages(read_page)], exclude=["page_picture", "page.page_note"])
    await resolve(table.insert(doc_id="d", body="a"))
    page = table.child("page")
    calls = [
        lambda: page.rows(columns=["page_picture"]),
        lambda: page.rows({"page_picture": b"x"}),
        lambda: page.rows({"page_note": "x"}),
        lambda: page.set({"page_picture": b"x"}, remark="n"),
        lambda: page.set({"page_id": "0"}, page_picture=b"x"),
        lambda: page.set({"page_id": "0"}, page_note="x"),
        lambda: page.delete({"page_picture": b"x"}),
    ]
    if factory.kind == "history":
        calls += [lambda: page.rows({"page_picture": b"x"}, as_of=1), lambda: page.versions(columns=["page_picture"])]
    if factory.kind == "lancedb":
        calls += [lambda: table.create_index("i", on="page", vector="page_picture"), lambda: table.create_index("i", on="page", vector="page_note")]
    for call in calls:
        with pytest.raises(ValueError, match="does not store"):
            await resolve(call())


async def test_a_saved_index_on_a_field_left_out_later_stops_writes(branch_factory):
    @node(output_name="pages")
    def embed_pages(body: str) -> dict[str, dict[str, object]]:
        return {"1": {"page_text": body, "page_vector": [1.0, 0.0]}}

    @node(output_name="size")
    def size_vector(page_vector: list[float]) -> str:
        return str(len(page_vector))

    steps = [embed_pages, map_pages(read_page, size_vector)]
    table = branch_factory.open(steps)
    await resolve(table.insert(doc_id="d", body="a"))
    table.create_index("near", on="page", vector="page_vector")
    assert len(table.search([1.0, 0.0], index="near")) == 1

    table = branch_factory.open(steps, exclude=["page_vector"])
    with pytest.raises(ValueError, match="does not store"):
        table.search([1.0, 0.0], index="near")
    with pytest.raises(ValueError, match="while index 'near' uses a column it does not store"):
        await resolve(table.update("d", body="b"))
    table.drop_index("near")
    await resolve(table.update("d", body="b"))
    assert by_id(table, column="size") == {"1": "2"}


def _branch(*steps, **outputs):
    return {"graph": Graph([draw_some, map_pages(read_page, *steps)]), "outputs": outputs}


@node(output_name="size")
def measure(page_picture: bytes | None = DEFAULT) -> int:
    record_run("measure")
    return -1 if page_picture is None else len(page_picture)


async def test_a_branch_and_a_field_left_out_refuse_each_other(branch_factory):
    steps = [draw_some, map_pages(read_page, describe_or_default)]
    table = branch_factory.open(steps)
    await resolve(table.insert(doc_id="d", body="a"))
    await resolve(table.attach("sized", **_branch(measure, size="size")).sync())

    table = branch_factory.open(steps, exclude=["page_picture"])
    with pytest.raises(GraphConfigError, match="cannot use table 'doc', which leaves out 'page_picture'"):
        table.attach("other", **_branch(measure, size="size"))
    with pytest.raises(ValueError, match="while branch 'sized' uses a column it does not store"):
        table.update("d", body="b")


async def test_a_branch_fills_a_field_that_was_left_out_before(branch_factory):
    steps = [draw_some, map_pages(read_page, describe_or_default)]
    await resolve(branch_factory.open(steps, exclude=["page_picture"]).insert(doc_id="d", body="a"))
    table = branch_factory.open(steps)
    same = table.attach("same", **_branch(describe_or_default, text="caption"))
    assert same.status().is_fresh and await count_runs(same.sync) == {}

    branch = table.attach("sized", **_branch(measure, size="size"))
    assert dict(branch.status().children[0].stale_columns) == {"size": 3}
    assert await count_runs(branch.sync) == {"draw": 1, "measure": 3}

    size = branch.output("size").column
    rows = {row["page_id"]: row for row in table.store.read_rows("page")}
    assert {key: row[size] for key, row in rows.items()} == {"0": 12, "1": -1, "2": len(DEFAULT)}
    assert {key: row["page_picture"] for key, row in rows.items()} == {"0": picture_of("a"), "1": None, "2": None}
    assert digest_kinds(table) == {"0": "value", "1": "none", "2": "omitted"}
    assert branch.status().is_fresh and await count_runs(branch.sync) == {}
    assert table.status().is_fresh and await count_runs(lambda: table.insert(doc_id="d", body="a")) == {}


@pytest.mark.parametrize("on_error", ["raise", "store"])
async def test_a_branch_refuses_a_field_that_comes_out_differently(branch_factory, on_error):
    steps = [draw, map_pages(read_page, describe)]
    await resolve(branch_factory.open(steps, exclude=["page_picture"]).insert(doc_id="d", body="a b"))
    table = branch_factory.open(steps, on_error=on_error)
    branch = table.attach("sized", graph=Graph([draw, map_pages(read_page, measure)]), outputs={"size": "size"})
    stored = stored_rows(table)
    draws["1"] = {"page_picture": b"other"}

    runs.clear()
    if on_error == "raise":
        with pytest.raises(ReplayMismatchError, match="Row '1' of table 'page' needs 'page_picture' again"):
            await resolve(branch.sync())
    else:
        (receipt,) = (await resolve(branch.sync())).receipts
        assert (receipt.outcome, receipt.status) == (WriteOutcome.SKIPPED, RowStatus.ERROR)

    assert dict(runs) == {"draw": 1}
    assert [{name: row[name] for name in before} for row, before in zip(stored_rows(table), stored, strict=True)] == stored


@interrupt(answer_name="reply")
def ask_page(page_text: str) -> StringQuestion:
    return StringQuestion(prompt=page_text)


@node(output_name="verdict")
def judge_page(reply: str, page_picture: bytes) -> str:
    return reply


ASKING = Graph([ask_page], name="asking").as_node()
REFUSALS = {
    "a step reads it after the answer": (
        [draw, map_pages(ASKING, judge_page)],
        ["page_picture"],
        "The mapped item brings it before the question 'asking', and step 'judge_page' reads it after the answer.",
    ),
    "a question reads it": (
        [draw, map_pages(ASKING)],
        ["page_text"],
        "The mapped item brings it before the question 'asking', and step 'asking' reads it to ask.",
    ),
    "the child identity": ([draw, map_pages(read_page)], ["page_id"], "'page_id' is the identity, which names the rows."),
    "the parent link": ([draw, map_pages(read_page)], ["_parent_id"], "The table keeps that column for itself"),
    "a lineage field": (
        [draw, map_pages(read_page, describe, lineage=("page_text",))],
        ["page_text"],
        "map_over(lineage=...) finds the row an item continues by its 'page_text'.",
    ),
    "a dict the row brings": (
        [head, map_pages(read_page, describe)],
        ["page_picture"],
        "'page_picture' is a field of the items of 'pages', which each row brings. Only the child rows hold that dict, so no step can make "
        "the field again.",
    ),
    "a typo": ([draw, map_pages(read_page, describe)], ["page_pictur"], "How to fix: did you mean 'page_picture'?"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_a_field_that_cannot_be_made_again_is_refused_when_the_table_is_made(tmp_path, case):
    steps, exclude, reason = REFUSALS[case]
    with pytest.raises(GraphConfigError) as refused:
        TableFactory("sqlite", RUNNERS["sync"], tmp_path).open(steps, exclude=exclude)
    assert reason in str(refused.value)


def test_a_name_bound_on_the_child_graph_is_no_field(tmp_path):
    bound = Graph([describe, read_page], name="page").bind(page_picture=b"x").as_node(name="pages_step").map_over("pages", identity="page_id")
    with pytest.raises(GraphConfigError, match="cannot leave out 'page_picture' of table 'page'"):
        TableFactory("sqlite", RUNNERS["sync"], tmp_path).open([draw, bound], exclude=["page_picture"])


def _child_step(name: str, reads: list[str], version: int) -> FunctionNode:
    def work(**given: str) -> str:
        runs[name] += 1
        return f"{name}{version}({','.join(given.values())})"

    work.__signature__ = inspect.Signature([inspect.Parameter(read, inspect.Parameter.POSITIONAL_OR_KEYWORD) for read in reads])  # type: ignore[attr-defined]
    return FunctionNode(work, name=name, output_name=name, version=f"{name}-{reads}-{version}")


@pytest.mark.parametrize("seed", range(16))
async def test_random_changes_leave_what_a_table_that_stores_everything_has(factory, tmp_path_factory, seed):
    """Child steps, what they read, what is left out and what changes are random. Each child step runs at most once per page, and
    the dict is made at most once per write."""
    rng = random.Random(seed)
    fields, sequence = ["f0", "f1", "f2"], count(2)
    names = [f"c{index}" for index in range(rng.randint(2, 5))]
    reads = {name: rng.sample([*fields, *names[:index]], k=rng.randint(1, min(3, 3 + index))) for index, name in enumerate(names)}
    versions = dict.fromkeys(names, 1)
    choices = [*names, *(field for field in fields if any(field in read for read in reads.values()))]

    @node(output_name="pages")
    def split(body: str) -> dict[str, dict[str, str]]:
        runs["split"] += 1
        return {str(index): {field: f"{field}{letter}" for field in fields} for index, letter in enumerate(body)}

    @node(output_name="total")
    def total(pages: dict, style: str) -> str:
        runs["total"] += 1
        return style + "".join(item["f0"] for item in pages.values())

    def open_table(target: TableFactory, exclude: list[str]):
        return target.open([split, total, map_pages(*(_child_step(name, reads[name], versions[name]) for name in names))], exclude=exclude)

    everything = TableFactory("sqlite", factory.runner, tmp_path_factory.mktemp("stored"))
    row = {"doc_id": "d", "body": "abc", "style": "s"}
    exclude = rng.sample(choices, k=rng.randint(1, len(choices)))
    for _ in range(7):
        full, table = open_table(everything, []), open_table(factory, exclude)
        await resolve(full.insert(**row))
        step_runs = await count_runs(partial(table.insert, **row))

        assert step_runs.get("split", 0) <= 1 and step_runs.get("total", 0) <= 1
        assert all(step_runs.get(name, 0) <= len(row["body"]) for name in names), step_runs
        known = {page["page_id"]: {name: value for name, value in page.items() if name not in exclude} for page in full.child("page").rows()}
        shown = {page["page_id"]: page for page in table.child("page").rows()}
        assert shown.keys() == known.keys()
        for key, page in known.items():
            assert all(shown[key][name] in (value, None) for name, value in page.items()), (key, page, shown[key])
        assert table.get("d")["total"] == full.get("d")["total"]
        assert await count_runs(partial(table.insert, **row)) == {}

        change = rng.choice(["step", "step", "step", "body", "style", "exclude"])
        if change == "step":
            versions[rng.choice(names)] = next(sequence)
        elif change == "exclude":
            exclude = rng.sample(choices, k=rng.randint(0, len(choices)))
        else:
            row[change] = "".join(rng.sample("abcdef", k=rng.randint(1, 4)))
