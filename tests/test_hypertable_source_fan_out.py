"""A ``map_over`` dict that no step returns is brought by each row, and its child rows are where the table keeps it.

The dict passes the same checks as one a step returns. A write that leaves it out keeps the child rows, whatever else
that write does: a step that fails, a question that waits, a step that reads the whole dict.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import Counter
from dataclasses import dataclass
from typing import ClassVar

import numpy
import pytest
from pydantic import BaseModel

from hypergraph import AsyncRunner, ChildItemsError, Graph, GraphConfigError, SyncRunner, interrupt, node
from hypergraph.materialization import LanceDBStore, RowStatus, SqliteTableStore, WriteOutcome

RUNS: Counter[str] = Counter()
NO_INK: set[str] = set()


@dataclass
class Page:
    text: str


@dataclass
class Scan:
    text: str
    image: str


@node(output_name="drawing")
def draw_page(page_number: int, text: str) -> str:
    RUNS["draw"] += 1
    return f"{type(page_number).__name__} {page_number!r}: {text}"


@node(output_name="drawing")
def draw_again(page_number: int, text: str) -> str:
    RUNS["draw again"] += 1
    return f"again {page_number!r}: {text}"


@node(output_name="drawing")
def draw_named(page_name: str, text: str) -> str:
    RUNS["draw"] += 1
    return f"{type(page_name).__name__} {page_name!r}: {text}"


@node(output_name="named")
def name_page(page_number: str) -> str:
    return page_number


@node(output_name="size")
def measure(title: str) -> int:
    return len(title)


@node(output_name="heading")
def make_heading(title: str) -> str:
    RUNS["heading"] += 1
    if title == "bad":
        raise RuntimeError("bad title")
    return title.upper()


@node(output_name="cover")
def make_cover(title: str, pages: dict[int, Page]) -> str:
    RUNS["cover"] += 1
    return f"{title}: {'+'.join(page.text for page in pages.values())}"


def _map(*steps, over="pages", identity="page_number", **options):
    return Graph([*steps], name="page").as_node(name="draw_pages").map_over(over, identity=identity, **options)


DRAW = _map(draw_page)
NAMED = _map(draw_named, identity="page_name")


@pytest.fixture(params=["sqlite", "lance"])
def store(request, tmp_path):
    if request.param == "sqlite":
        opened = SqliteTableStore(tmp_path / "table.db")
        yield opened
        opened.close()
    else:
        yield LanceDBStore(tmp_path / "lance")


@pytest.fixture(params=[SyncRunner, AsyncRunner], ids=["sync", "async"])
def runner(request):
    return request.param


@pytest.fixture(autouse=True)
def _reset():
    RUNS.clear()
    NO_INK.clear()


def _settle(result):
    async def settle():
        return await result

    return asyncio.run(settle()) if inspect.isawaitable(result) else result


def _table(store, *steps, runner=SyncRunner, on_error="raise"):
    return Graph([*steps], name="doc").as_table(identity="doc_id", store=store, runner=runner(), on_error=on_error)


def _pages(table, identity="page_number"):
    return {row[identity]: row["drawing"] for row in table.child(identity).rows()}


def _stored(store, table):
    return sorted(store.read_rows(table), key=repr)


def _receipt(result):
    receipt = _settle(result)
    return receipt.receipts[0] if hasattr(receipt, "receipts") else receipt


@pytest.mark.parametrize(
    ("fan_out", "identity", "pages", "drawn"),
    [
        (DRAW, "page_number", {1: Page("one"), 2: {"text": "two"}}, {1: "int 1: one", 2: "int 2: two"}),
        (NAMED, "page_name", {"b": Page("one"), "a": {"text": "two"}}, {"b": "str 'b': one", "a": "str 'a': two"}),
    ],
    ids=["int-keys", "str-keys"],
)
@pytest.mark.parametrize("steps", [[], [make_heading]], ids=["alone", "beside-a-step"])
def test_a_row_brings_the_dict_that_its_child_rows_are_made_from(store, runner, fan_out, identity, pages, drawn, steps):
    table = _table(store, *steps, fan_out, runner=runner)
    row = {"doc_id": "d1", "pages": pages} | ({"title": "guide"} if steps else {})

    receipt = _receipt(table.insert(**row))

    assert (receipt.outcome, receipt.status) == (WriteOutcome.INSERTED, RowStatus.COMPLETE)
    assert _pages(table, identity) == drawn
    assert table.get("d1") == {"doc_id": "d1"} | ({"title": "guide", "heading": "GUIDE"} if steps else {})
    assert "pages" not in store.column_names("doc")
    assert table.status().is_fresh and all(child.is_fresh for child in table.status().children)

    RUNS.clear()
    children = _stored(store, identity)
    for write in (lambda: table.sync([row]), lambda: table.insert(**row), lambda: _table(store, *steps, fan_out, runner=runner).sync([row])):
        assert _receipt(write()).outcome is WriteOutcome.SKIPPED
    assert (RUNS, _stored(store, identity)) == ({}, children)


@pytest.mark.parametrize("write", ["sync", "update"])
@pytest.mark.parametrize("steps", [[], [make_heading], [make_cover]], ids=["alone", "beside-a-step", "read-by-a-step"])
def test_a_changed_dict_adds_changes_and_retires_child_rows_by_key(store, runner, write, steps):
    table = _table(store, *steps, DRAW, runner=runner)
    row = {"doc_id": "d1", "pages": {1: Page("one"), 2: Page("two"), 3: Page("three")}} | ({"title": "guide"} if steps else {})
    _settle(table.insert(**row))
    RUNS.clear()
    changed = {1: Page("one"), 2: Page("TWO"), 5: Page("five")}

    receipt = _receipt(table.sync([{**row, "pages": changed}]) if write == "sync" else table.update("d1", pages=changed))

    assert (receipt.outcome, receipt.status) == (WriteOutcome.UPDATED, RowStatus.COMPLETE)
    assert _pages(table) == {1: "int 1: one", 2: "int 2: TWO", 5: "int 5: five"}
    assert dict(RUNS) == {"draw": 2} | ({"cover": 1} if steps == [make_cover] else {})
    if steps == [make_cover]:
        assert table.get("d1")["cover"] == "guide: one+TWO+five"
    RUNS.clear()
    assert _receipt(table.sync([{**row, "pages": changed}])).outcome is WriteOutcome.SKIPPED
    assert RUNS == {} and table.status().is_fresh


def test_an_empty_dict_is_no_child_rows_until_a_write_brings_some_and_again_after(store, runner):
    table = _table(store, make_heading, DRAW, runner=runner)
    assert _receipt(table.insert(doc_id="d1", title="guide", pages={})).status is RowStatus.COMPLETE
    assert table.child("page_number").rows() == []

    _settle(table.update("d1", title="atlas"))
    _settle(table.rederive_row("d1"))
    assert (table.child("page_number").rows(), table.get("d1")["heading"]) == ([], "ATLAS")
    assert _receipt(table.sync([{"doc_id": "d1", "title": "atlas", "pages": {}}])).outcome is WriteOutcome.SKIPPED

    _settle(table.update("d1", pages={1: Page("one")}))
    assert _pages(table) == {1: "int 1: one"}
    _settle(table.update("d1", pages={}))
    assert (table.child("page_number").rows(), table.status().is_fresh) == ([], True)


def test_a_write_that_leaves_the_dict_out_does_not_touch_its_child_rows(store, runner):
    @node(output_name="drawing")
    def draw_scan(page_number: int, text: str, vector: list[float], size: int, caption: str = "none") -> str:
        RUNS["draw"] += 1
        return f"{text} {caption}"

    table = _table(store, make_heading, _map(draw_scan), runner=runner)
    pages = {number: {"text": f"page {number}", "vector": numpy.array([0.1, 0.2]), "size": numpy.int64(3)} for number in (2, 1)}
    _settle(table.insert(doc_id="d1", title="guide", pages=pages))
    children = _stored(store, "page_number")
    RUNS.clear()

    assert _receipt(table.update("d1", title="atlas")).outcome is WriteOutcome.UPDATED
    assert _receipt(table.update("d1", note="read")).outcome is WriteOutcome.UPDATED
    assert _receipt(table.sync([{"doc_id": "d1", "title": "map"}])).outcome is WriteOutcome.UPDATED
    assert _receipt(table.sync([{"doc_id": "d1", "title": "map"}])).outcome is WriteOutcome.SKIPPED
    _settle(table.rederive("heading"))

    assert (RUNS, _stored(store, "page_number")) == ({"heading": 3}, children)
    assert (table.get("d1")["heading"], table.status().is_fresh) == ("MAP", True)

    _settle(table.rederive_row("d1"))
    assert RUNS == {"heading": 4, "draw": 2}
    assert _pages(table) == {1: "page 1 none", 2: "page 2 none"}, "a field the item never had is not a None"


@pytest.mark.parametrize("made_by", ["the row", "a step"])
def test_a_field_that_a_changed_item_leaves_out_takes_the_default_and_not_its_last_value(store, runner, made_by):
    @node(output_name="drawing")
    def draw_captioned(page_number: int, text: str, caption: str = "none") -> str:
        return f"{text} {caption}"

    @node(output_name="pages")
    def split(raw: str) -> dict[int, dict]:
        return {1: dict(field.split("=") for field in raw.split())}

    from_step = made_by == "a step"
    table = _table(store, *[split] * from_step, _map(draw_captioned), runner=runner)
    first, second = ("text=one caption=old", "text=two") if from_step else ({1: {"text": "one", "caption": "old"}}, {1: {"text": "two"}})
    source = "raw" if from_step else "pages"
    _settle(table.insert(doc_id="d1", **{source: first}))

    _settle(table.update("d1", **{source: second}))

    (row,) = table.child("page_number").rows()
    assert (row["caption"], row["drawing"]) == (None, "two none")


def _draw_in(text, lang):
    RUNS["draw"] += 1
    if text in NO_INK:
        raise RuntimeError("no ink")
    return f"{text}/{lang}"


@node(output_name="drawing")
def draw_untyped(page_number: int, text: str, lang="en") -> str:
    return _draw_in(text, lang)


@node(output_name="drawing")
def redraw_untyped(page_number: int, text: str, lang="en") -> str:
    return "v2 " + _draw_in(text, lang)


@node(output_name="drawing")
def draw_typed(page_number: int, text: str, lang: str = "en") -> str:
    return _draw_in(text, lang)


@node(output_name="drawing")
def redraw_typed(page_number: int, text: str, lang: str = "en") -> str:
    return "v2 " + _draw_in(text, lang)


@node(output_name="drawing")
def draw_nullable(page_number: int, text: str, lang: str | None = "en") -> str:
    return _draw_in(text, lang)


@node(output_name="drawing")
def redraw_nullable(page_number: int, text: str, lang: str | None = "en") -> str:
    return "v2 " + _draw_in(text, lang)


def _shown(pages):
    return repr([(key, sorted(page.items())) for key, page in pages.items()])


@node(output_name="contents")
def show_pages(title: str, pages: dict) -> str:
    return _shown(pages)


def _nested(step):
    return Graph([step], name="inner").as_node(name="inner")


DEFAULTED = {
    "untyped": (draw_untyped, redraw_untyped),
    "typed": (draw_typed, redraw_typed),
    "nested": (_nested(draw_typed), _nested(redraw_typed)),
    "nullable": (draw_nullable, redraw_nullable),
}
LEFT_OUT = {1: {"text": "one"}}
MIXED = {3: {"text": "three", "lang": "fr"}, 1: {"text": "one"}, 2: {"text": "two", "lang": None}}


@pytest.mark.parametrize("later", ["rederive_row", "failed child", "changed step"])
@pytest.mark.parametrize(
    ("kind", "pages", "drawn"),
    [
        *((kind, LEFT_OUT, {1: "one/en"}) for kind in DEFAULTED),
        ("nullable", {1: {"text": "one", "lang": None}}, {1: "one/None"}),
        ("nullable", MIXED, {1: "one/en", 2: "two/None", 3: "three/fr"}),
    ],
    ids=[*DEFAULTED, "given-as-none", "mixed"],
)
def test_a_write_without_the_dict_tells_a_field_left_out_from_one_given_as_none(store, runner, kind, pages, drawn, later):
    first, changed = DEFAULTED[kind]
    if later == "failed child":
        NO_INK.add("one")
    table = _table(store, show_pages, _map(first), runner=runner, on_error="store")
    _settle(table.insert(doc_id="d1", title="guide", pages=pages))
    assert table.get("d1")["contents"] == _shown(pages)
    NO_INK.clear()
    if later == "changed step":
        table = _table(store, show_pages, _map(changed), runner=runner, on_error="store")
        drawn = {key: f"v2 {drawing}" for key, drawing in drawn.items()}

    _settle(table.rederive_row("d1") if later == "rederive_row" else table.update("d1", title="atlas"))

    assert (_pages(table), table.get("d1")["contents"]) == (drawn, _shown(pages))
    assert table.status().is_fresh and all(child.is_fresh for child in table.status().children)
    title = table.get("d1")["title"]
    assert _receipt(table.sync([{"doc_id": "d1", "title": title, "pages": pages}])).outcome is WriteOutcome.SKIPPED
    assert _pages(table) == drawn


@pytest.mark.parametrize("kind", DEFAULTED)
def test_a_field_that_a_child_step_reads_later_takes_its_default_in_stored_rows(store, runner, kind):
    row = {"doc_id": "d1", "title": "guide", "pages": LEFT_OUT}
    _settle(_table(store, make_heading, DRAW, runner=runner).insert(**row))
    table = _table(store, make_heading, _map(DEFAULTED[kind][0]), runner=runner)

    _settle(table.update("d1", title="atlas"))

    assert _pages(table) == {1: "one/en"}
    assert _receipt(table.sync([{**row, "title": "atlas"}])).outcome is WriteOutcome.SKIPPED


def test_an_update_from_a_field_left_out_to_none_and_back_reaches_every_child_table(store, runner):
    @node(output_name="copied")
    def copy_page(copy_number: int, lang: str | None = "en") -> str:
        return str(lang)

    copies = _map(copy_page, identity="copy_number").with_name("copy_pages")
    table = _table(store, make_heading, _map(draw_nullable), copies, runner=runner)
    _settle(table.insert(doc_id="d1", title="guide", pages=LEFT_OUT))

    for pages, lang in (({1: {"text": "one", "lang": None}}, "None"), (LEFT_OUT, "en")):
        assert _receipt(table.update("d1", pages=pages)).outcome is WriteOutcome.UPDATED
        _settle(table.update("d1", title=lang))
        _settle(table.rederive_row("d1"))
        assert (_pages(table), table.child("copy_number").rows()[0]["copied"]) == ({1: f"one/{lang}"}, lang)


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner], ids=["sync", "async"])
def test_a_branch_tells_a_field_left_out_from_one_given_as_none(tmp_path, runner):
    @node(output_name="label")
    def label_page(page_number: int, text: str, lang: str | None = "en") -> str:
        return f"{text} in {lang}"

    store = LanceDBStore(tmp_path / "lance")
    table = _table(store, _map(draw_nullable), runner=runner)
    _settle(table.insert(doc_id="d1", pages=MIXED))
    branch = table.attach("labels", graph=Graph([_map(label_page)], name="doc"), outputs={"text": "label"})

    _settle(branch.sync())

    label = branch.output("text")
    assert {row["page_number"]: row[label.column] for row in store.read_rows(label.table)} == {1: "one in en", 2: "two in None", 3: "three in fr"}


@pytest.mark.parametrize("again", ["rederive_row", "rederive", "update"])
def test_a_changed_child_step_runs_on_what_the_child_rows_hold(store, runner, again):
    row = {"doc_id": "d1", "title": "guide", "pages": {1: Page("one"), 2: Page("two")}}
    _settle(_table(store, make_heading, DRAW, runner=runner).insert(**row))
    table = _table(store, make_heading, _map(draw_again), runner=runner)
    assert [child.stale for child in table.status().children] == [2]

    if again == "rederive_row":
        _settle(table.rederive_row("d1"))
    else:
        _settle(table.rederive("heading") if again == "rederive" else table.update("d1", title="atlas"))

    assert (_pages(table), RUNS["draw again"]) == ({1: "again 1: one", 2: "again 2: two"}, 2)
    assert table.status().is_fresh and all(child.is_fresh for child in table.status().children)


def test_a_step_reads_the_whole_dict_when_a_write_leaves_it_out(store, runner):
    @node(output_name="cover")
    def list_pages(title: str, pages: dict[str, Page] | None = None) -> str:
        return f"{title}: {'+'.join(f'{key}={type(page).__name__}({page.text})' for key, page in (pages or {}).items())}"

    table = _table(store, list_pages, NAMED, runner=runner)
    _settle(table.insert(doc_id="d1", title="guide", pages={"p2": Page("one"), "p10": {"text": "two"}, "p1": Page("three")}))
    contents = "p2=Page(one)+p10=Page(two)+p1=Page(three)"
    assert table.get("d1")["cover"] == f"guide: {contents}"
    RUNS.clear()

    _settle(table.update("d1", title="atlas"))
    assert (table.get("d1")["cover"], RUNS) == (f"atlas: {contents}", {})
    _settle(table.update("d1", pages={"p2": Page("ONE"), "p10": Page("two"), "p1": Page("three")}))
    _settle(table.rederive("cover"))
    _settle(table.rederive_row("d1"))
    assert table.get("d1")["cover"] == "atlas: p2=Page(ONE)+p10=Page(two)+p1=Page(three)", "in the order it was given"


@pytest.mark.parametrize("lost", ["a field no child step reads", "a deleted child row"])
@pytest.mark.parametrize("on_error", ["raise", "store"])
def test_a_step_never_reads_part_of_a_dict_as_if_it_were_all_of_it(store, on_error, lost):
    @node(output_name="cover")
    def count_images(title: str, pages: dict[int, Scan]) -> str:
        return f"{title}: {[page.image for page in pages.values()]}"

    @node(output_name="cover")
    def count_pages(title: str, pages: dict) -> str:
        return f"{title}: {len(pages)}"

    reads_fields = lost == "a field no child step reads"
    table = _table(store, count_images if reads_fields else count_pages, DRAW, on_error=on_error)
    pages = {1: Scan("one", "1.png"), 2: Scan("two", "2.png")} if reads_fields else {1: Page("one"), 2: Page("two")}
    table.insert(doc_id="d1", title="guide", pages=pages)
    if not reads_fields:
        table.child("page_number").delete({"page_number": 2})
    children = _stored(store, "page_number")
    problem = "has no column for image of 'pages'" if reads_fields else "holds 1 of the 2 items of 'pages'"

    if on_error == "raise":
        with pytest.raises(ChildItemsError, match=problem):
            table.update("d1", title="atlas")
        assert table.get("d1")["title"] == "guide"
    else:
        assert problem in table.update("d1", title="atlas").error
    assert _stored(store, "page_number") == children

    assert table.update("d1", title="atlas", pages=pages).status is RowStatus.COMPLETE
    assert table.get("d1")["cover"] == ("atlas: ['1.png', '2.png']" if reads_fields else "atlas: 2")
    assert _pages(table) == {1: "int 1: one", 2: "int 2: two"}


@pytest.mark.parametrize("beside", [[], [measure]], ids=["error-row", "partial-row"])
def test_a_failed_step_does_not_lose_the_dict(store, runner, beside):
    table = _table(store, *beside, make_heading, DRAW, runner=runner, on_error="store")
    receipt = _receipt(table.insert(doc_id="d1", title="bad", pages={1: Page("one"), 2: Page("two")}))
    assert receipt.status is (RowStatus.PARTIAL if beside else RowStatus.ERROR)
    assert _receipt(table.update("d1", pages={2: Page("TWO"), 3: Page("three")})).status is receipt.status
    RUNS.clear()

    assert _receipt(table.update("d1", title="good")).status is RowStatus.COMPLETE

    assert (_pages(table), RUNS) == ({2: "int 2: TWO", 3: "int 3: three"}, {"heading": 1})
    assert table.status().is_fresh
    assert _receipt(table.sync([{"doc_id": "d1", "title": "good", "pages": {2: Page("TWO"), 3: Page("three")}}])).outcome is WriteOutcome.SKIPPED


@dataclass(frozen=True)
class Approval:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@interrupt(answer_name="answer")
def ask(title: str) -> Approval:
    return Approval(prompt=title)


@node(output_name="decision")
def decide(answer: str, pages: dict[int, Page]) -> str:
    return f"{answer}: {'+'.join(page.text for page in pages.values())}"


@pytest.mark.parametrize("on_error", ["raise", "store"])
def test_a_row_that_waits_for_an_answer_keeps_the_dict_it_came_with(store, on_error):
    table = _table(store, ask, decide, DRAW, runner=AsyncRunner, on_error=on_error)
    assert _receipt(table.insert(doc_id="d1", title="ok?", pages={1: Page("one"), 2: Page("two")})).status is RowStatus.WAITING
    assert _receipt(table.update("d1", title="really?")).status is RowStatus.WAITING
    assert _receipt(table.update("d1", pages={2: Page("two"), 3: Page("three")})).status is RowStatus.WAITING

    assert _receipt(table.update("d1", answer="yes")).status is RowStatus.COMPLETE

    assert table.get("d1")["decision"] == "yes: two+three"
    assert (_pages(table), RUNS) == ({2: "int 2: two", 3: "int 3: three"}, {"draw": 3})
    assert table.status().is_fresh


class NumberedPage(BaseModel):
    page_number: int | str
    text: str


REFUSED = {
    "list": ([{"page_number": 1, "text": "a"}], "got a list, not a dict, as 'pages'"),
    "empty-list": ([], "got a list, not a dict, as 'pages'"),
    "iterator": (iter([(1, Page("a"))]), "not a dict, as 'pages'"),
    "none": (None, "got a NoneType, not a dict, as 'pages'"),
    "none-key": ({1: Page("a"), None: Page("b")}, "got the key None, which names no row"),
    "empty-key": ({1: Page("a"), "": Page("b")}, "got the key '', which names no row"),
    "str-key": ({"1": Page("a")}, "got the str key '1' for page_number, a column of int"),
    "one-text-twice": ({1: Page("a"), "1": Page("b")}, "got two items with page_number='1'"),
    "other-identity": ({1: NumberedPage(page_number=2, text="a")}, "got an item whose page_number is 2 under the key 1"),
    "empty-str-item": ({1: ""}, "got a str as the item of page_number=1"),
    "empty-list-item": ({1: []}, "got a list as the item of page_number=1"),
    "pairs-item": ({1: ["ab"]}, "got a list as the item of page_number=1"),
    "unnamed-field": ({1: {2: "a"}}, "got a dict as the item of page_number=1"),
}


@pytest.mark.parametrize("on_error", ["raise", "store"])
@pytest.mark.parametrize("case", REFUSED)
def test_a_dict_that_cannot_become_child_rows_is_refused_before_anything_runs(store, runner, on_error, case):
    bad, problem = REFUSED[case]
    table = _table(store, make_heading, DRAW, runner=runner, on_error=on_error)
    _settle(table.insert(doc_id="d1", title="guide", pages={1: Page("one"), 2: Page("two")}))
    children = _stored(store, "page_number")
    RUNS.clear()

    for write in (
        lambda: table.update("d1", pages=bad),
        lambda: table.sync([{"doc_id": "d1", "title": "guide", "pages": bad}]),
        lambda: table.rederive_row("d1", pages=bad),
        lambda: table.insert([{"doc_id": "d1", "title": "guide", "pages": bad}]),
    ):
        if on_error == "raise":
            with pytest.raises(ChildItemsError) as caught:
                _settle(write())
            message = str(caught.value)
        else:
            receipt = _receipt(write())
            assert receipt.status is RowStatus.ERROR
            message = receipt.error
        assert problem in message and "How to fix:" in message and "from the step" not in message
        assert (RUNS, _stored(store, "page_number")) == ({}, children)

    if on_error == "store":
        assert "got no 'pages'" in _receipt(table.update("d1", title="atlas")).error, "the row never got the dict it was last given"
        assert "got no 'pages'" in _receipt(table.rederive("heading")).error
        assert (RUNS, _stored(store, "page_number")) == ({}, children)
    assert _receipt(table.update("d1", pages={1: Page("one"), 3: Page("three")})).status is RowStatus.COMPLETE
    assert _pages(table) == {1: "int 1: one", 3: "int 3: three"}


@pytest.mark.parametrize("on_error", ["raise", "store"])
def test_a_new_row_without_the_dict_is_not_a_row_without_child_rows(store, runner, on_error):
    table = _table(store, DRAW, runner=runner, on_error=on_error)
    for write in (lambda: table.insert(doc_id="d1"), lambda: table.sync([{"doc_id": "d1"}])):
        if on_error == "raise":
            with pytest.raises(ChildItemsError, match="got no 'pages', which no step returns"):
                _settle(write())
            assert table.rows() == []
        else:
            assert "got no 'pages', which no step returns" in _receipt(write()).error


def test_a_refused_step_fan_out_leaves_the_brought_one_untouched(store, runner):
    @node(output_name="parts")
    def split(title: str) -> dict[str, dict]:
        return {} if title != "bad" else [title]

    @node(output_name="part")
    def keep(part_id: str) -> str:
        return part_id

    table = _table(store, split, DRAW, _map(keep, over="parts", identity="part_id").with_name("keep_parts"), runner=runner, on_error="store")
    _settle(table.insert(doc_id="d1", title="guide", pages={1: Page("one")}))
    children = _stored(store, "page_number")
    RUNS.clear()

    assert _receipt(table.update("d1", title="bad", pages={2: Page("two")})).status is RowStatus.ERROR
    assert (RUNS, _stored(store, "page_number")) == ({}, children)
    assert "got no 'pages'" in _receipt(table.update("d1", title="good")).error
    assert _receipt(table.update("d1", title="good", pages={2: Page("two")})).status is RowStatus.COMPLETE
    assert _receipt(table.update("d1", title="bad")).status is RowStatus.ERROR
    assert _receipt(table.update("d1", title="good")).status is RowStatus.COMPLETE, "that write did not bring pages, so none were lost"
    assert _pages(table) == {2: "int 2: two"}


@pytest.mark.parametrize(
    ("steps", "bound", "problem"),
    [
        ([DRAW, _map(draw_named, over="drawing", identity="copy_id").with_name("copy")], {}, "Only step 'draw_pages' makes 'drawing'"),
        ([_map(draw_page, over="doc_id")], {}, "'doc_id' is the identity of the table's own rows"),
        ([make_cover, DRAW], {"pages": {1: Page("one")}}, "'pages' is bound on the graph"),
        ([_map(draw_page, name_page)], {}, "cannot give the keys of 'pages' one type"),
        ([make_cover, NAMED], {}, "cannot give the keys of 'pages' one type"),
    ],
    ids=["made-per-child-row", "root-identity", "bound", "two-key-types-in-a-child", "another-key-type-in-a-reader"],
)
def test_as_table_refuses_a_dict_that_no_row_can_bring(store, steps, bound, problem):
    graph = Graph(steps, name="doc")
    with pytest.raises(GraphConfigError) as caught:
        (graph.bind(**bound) if bound else graph).as_table(identity="doc_id", store=store).count()
    assert problem in str(caught.value) and "How to fix:" in str(caught.value)


def test_a_sync_repairs_child_rows_from_the_dict_it_brings(store, runner):
    broken = {"two"}

    @node(output_name="drawing")
    def draw_or_fail(page_number: int, text: str) -> str:
        RUNS["draw"] += 1
        if text in broken:
            raise RuntimeError("no ink")
        return text

    table = _table(store, _map(draw_or_fail), runner=runner, on_error="store")
    row = {"doc_id": "d1", "pages": {1: Page("one"), 2: Page("two"), 3: Page("three")}}
    _settle(table.insert(**row))
    assert [child.errored for child in table.status().children] == [1]
    table.child("page_number").delete({"page_number": 3})
    broken.clear()
    RUNS.clear()

    assert _receipt(table.sync([row])).outcome is WriteOutcome.HEALED
    assert (_pages(table), RUNS) == ({1: "one", 2: "two", 3: "three"}, {"draw": 2})
    assert _receipt(table.sync([row])).outcome is WriteOutcome.SKIPPED


def test_two_child_tables_over_one_dict_and_a_new_version_that_continues_the_old_rows(store, runner):
    @node(output_name="copied")
    def copy_page(copy_number: int, text: str) -> str:
        RUNS["copy"] += 1
        return f"{copy_number} {text}"

    @node(output_name="cover")
    def cover(guide: str) -> str:
        return guide

    draw = _map(draw_page, cover, lineage=("guide", "page_number"))
    table = _table(store, draw, _map(copy_page, identity="copy_number").with_name("copy_pages"), runner=runner)
    _settle(table.insert(doc_id="v1", pages={1: {"text": "one", "guide": "g"}, 2: {"text": "two", "guide": "g"}}))
    RUNS.clear()

    _settle(table.insert(doc_id="v2", pages={1: {"text": "one", "guide": "g"}, 2: {"text": "TWO", "guide": "g"}}))

    assert RUNS == {"draw": 1, "copy": 2}, "page 1 of v2 continues page 1 of v1"
    assert table.child("page_number").get("v2", 1)["drawing"] == "int 1: one"
    _settle(table.update("v2", pages={1: {"text": "one", "guide": "g"}}))
    assert [table.child(name).count() for name in table.child_table_names] == [3, 3]


def test_a_table_node_takes_the_dict_as_an_input(store, runner):
    @node(output_name="pages")
    def split(text: str) -> dict[int, Page]:
        return {number: Page(part) for number, part in enumerate(text.split("|"), start=1)}

    save = _table(store, make_heading, DRAW, runner=runner).as_node(name="save")
    assert save.inputs == ("doc_id", "title", "pages")
    values = {"doc_id": "d1", "title": "guide"}
    first = _settle(runner().run(Graph([save]), {**values, "pages": {1: Page("one")}}))
    second = _settle(runner().run(Graph([split, save]), {**values, "text": "one|two"}))

    assert (first["receipt"].status, second["receipt"].outcome) == (RowStatus.COMPLETE, WriteOutcome.UPDATED)
    assert (_pages(save.table), RUNS["draw"]) == ({1: "int 1: one", 2: "int 2: two"}, 2)


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner], ids=["sync", "async"])
def test_a_branch_derives_from_the_child_rows_of_a_dict_no_step_returns(tmp_path, runner):
    store = LanceDBStore(tmp_path / "lance")

    @node(output_name="vector")
    def embed(page_number: int, text: str, scale: float) -> list[float]:
        RUNS["embed"] += 1
        return [scale * page_number, float(len(text))]

    @node(output_name="cover")
    def loud_cover(title: str, pages: dict[int, Page]) -> str:
        return f"{title.upper()}: {'+'.join(page.text for page in pages.values())}"

    def recipe(scale, cover):
        return Graph([cover, _map(embed)], name="doc").bind(scale=scale)

    table = recipe(1.0, make_cover).as_table(identity="doc_id", store=store, runner=runner())
    _settle(table.insert(doc_id="d1", title="guide", pages={1: Page("one"), 2: Page("four")}))
    _settle(table.insert(doc_id="d2", title="x", pages={}))
    branch = table.attach("wide", graph=recipe(2.0, loud_cover), outputs={"vector": "vector", "cover": "cover"})
    assert not branch.status().is_fresh
    RUNS.clear()

    _settle(branch.sync())

    vector, cover = branch.output("vector"), branch.output("cover")
    assert {row["page_number"]: row[vector.column] for row in store.read_rows(vector.table)} == {1: [2.0, 3.0], 2: [4.0, 4.0]}
    assert {row["doc_id"]: row[cover.column] for row in store.read_rows(cover.table)} == {"d1": "GUIDE: one+four", "d2": "X: "}
    assert (branch.status().is_fresh, RUNS) == (True, {"embed": 2})
    assert {receipt.outcome for receipt in _settle(branch.sync()).receipts} == {WriteOutcome.SKIPPED}

    _settle(table.update("d1", pages={2: Page("four"), 3: Page("three")}))
    assert not branch.status().is_fresh
    _settle(branch.sync())
    assert {row["page_number"] for row in store.read_rows(vector.table)} == {2, 3} and branch.status().is_fresh


@pytest.mark.parametrize("missing", ["identity", "field"])
def test_a_branch_whose_items_the_child_rows_do_not_hold_is_refused(tmp_path, missing):
    @node(output_name="drawing")
    def draw_image(page_number: int, text: str, image: str) -> str:
        return image

    table = _table(LanceDBStore(tmp_path / "lance"), DRAW)
    table.insert(doc_id="d1", pages={1: Scan("one", "1.png")})
    other = NAMED if missing == "identity" else _map(draw_image)
    with pytest.raises(GraphConfigError, match="has no stored items for map_over\\('pages'"):
        table.attach("other", graph=Graph([other], name="doc"), outputs={"text": "drawing"})


def test_the_dict_is_shown_as_an_input_and_cannot_be_set_as_metadata(store):
    graph = Graph([make_heading, DRAW], name="doc")
    assert "required: title (str), pages\n" in graph.describe()
    assert "required: title (str), pages (dict[int, Page])\n" in Graph([make_cover, DRAW], name="doc").describe()
    table = graph.as_table(identity="doc_id", store=store)
    table.insert(doc_id="d1", title="guide", pages={1: Page("one")})
    table.visualize()
    with pytest.raises(ValueError, match="cannot update content-key fields"):
        table.set({"doc_id": "d1"}, pages={})


def test_a_write_reads_its_own_child_rows_however_many_the_table_holds(tmp_path):
    class CountingStore(SqliteTableStore):
        read = 0

        def read_rows(self, table_name, where=None, *, limit=None, columns=None):
            rows = super().read_rows(table_name, where, limit=limit, columns=columns)
            type(self).read += len(rows)
            return rows

    costs = []
    for size in (500, 5_000):
        store = CountingStore(tmp_path / f"{size}.db")
        table = _table(store, make_heading, DRAW)
        table.insert(doc_id="d1", title="guide", pages={1: Page("one"), 2: Page("two")})
        (row, _) = store.read_rows("page_number")
        store.write_rows("page_number", [{**row, "_parent_id": f"other {number}"} for number in range(size)])
        CountingStore.read = 0
        reopened = _table(store, make_heading, DRAW)
        reopened.update("d1", title="atlas")
        reopened.update("d1", pages={1: Page("one"), 2: Page("TWO")})
        costs.append(CountingStore.read)
        store.close()
    assert costs[0] == costs[1]
