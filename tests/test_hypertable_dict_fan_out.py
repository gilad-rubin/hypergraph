"""A HyperTable fan-out takes a dict: each key is a child row's identity, each value its item.

The key goes into the identity column with the type the step's annotation gives
it, so a child step reads the same ``int`` or ``str`` when the row is new and
when it is derived again. Whatever cannot become child rows is refused before
any child graph runs, and the child rows a parent already has stay as they are:
a value that is no dict, a key that names no row or has another type, two keys
that name one row, an item whose own identity field says something else.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel

from hypergraph import AsyncRunner, Graph, GraphConfigError, SyncRunner, ifelse, node
from hypergraph.materialization import LanceDBStore, RowStatus, SqliteTableStore, Table, WriteOutcome

RUNS: Counter[str] = Counter()
DRAWN: list[object] = []


@dataclass
class Page:
    text: str


@node(output_name="drawing")
def draw_page(page_number: int, text: str) -> str:
    RUNS["draw"] += 1
    DRAWN.append(page_number)
    return f"{type(page_number).__name__} {page_number!r}: {text}"


@node(output_name="loud")
def shout(text: str) -> str:
    RUNS["shout"] += 1
    return text.upper()


@node(output_name="pages")
def number_pages(text: str) -> dict[int, Page]:
    RUNS["split"] += 1
    return {number: Page(text=part) for number, part in enumerate(text.split("|"), start=1) if part}


@node(output_name="pages")
def name_pages(text: str) -> Mapping[str, Page]:
    RUNS["split"] += 1
    return {f"p{number}": Page(text=part) for number, part in enumerate(text.split("|"), start=1) if part}


DRAW = Graph([draw_page, shout], name="page").as_node(name="draw_pages").map_over("pages", identity="page_number")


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
    DRAWN.clear()


def _settle(result: Any) -> Any:
    return asyncio.run(result) if inspect.isawaitable(result) else result


def _table(store, *nodes, runner=SyncRunner, on_error="raise", fan_out=DRAW):
    return Graph([*nodes, fan_out], name="doc").as_table(identity="doc_id", store=store, runner=runner(), on_error=on_error)


def _pages(table) -> dict[object, str]:
    return {row["page_number"]: row["drawing"] for row in table.child("page_number").rows()}


def _stored(store, table: str) -> list[dict[str, Any]]:
    return sorted(store.read_rows(table), key=repr)


# --- the key is the identity ---------------------------------------------------


@pytest.mark.parametrize(("split", "keys"), [(number_pages, [1, 2]), (name_pages, ["p1", "p2"])])
def test_a_key_keeps_its_type_when_the_row_is_new_and_when_it_is_derived_again(store, runner, split, keys):
    table = _table(store, split, runner=runner)
    assert _settle(table.insert(doc_id="d1", text="one|two")).status is RowStatus.COMPLETE

    kind = type(keys[0]).__name__
    assert _pages(table) == {keys[0]: f"{kind} {keys[0]!r}: one", keys[1]: f"{kind} {keys[1]!r}: two"}
    if runner is SyncRunner:
        assert [row["page_number"] for row in table.child("page_number").rows()] == keys, "in the dict's order"
    assert table.child("page_number").get("d1", keys[1])["loud"] == "TWO"
    assert table.status().is_fresh and all(child.is_fresh for child in table.status().children)

    RUNS.clear()
    assert _settle(table.sync([{"doc_id": "d1", "text": "one|two"}])).receipts[0].outcome is WriteOutcome.SKIPPED
    assert RUNS == {}

    @node(output_name="drawing")
    def draw_again(page_number: int, text: str) -> str:
        DRAWN.append(page_number)
        return f"again {page_number!r}"

    DRAWN.clear()
    again = Graph([draw_again, shout], name="page").as_node(name="draw_pages").map_over("pages", identity="page_number")
    replayed = _table(store, split, runner=runner, fan_out=again)
    replayed.child("page_number").delete({"page_number": keys[0]})
    _settle(replayed.sync([{"doc_id": "d1", "text": "one|two"}]))
    _settle(replayed.rederive_row("d1"))
    assert _pages(replayed) == {key: f"again {key!r}" for key in keys}
    assert {type(key) for key in DRAWN} == {type(keys[0])}


def test_an_update_adds_changes_and_retires_child_rows_by_key(store, runner):
    table = _table(store, number_pages, runner=runner)
    _settle(table.insert(doc_id="d1", text="one|two|three"))
    RUNS.clear()

    _settle(table.update("d1", text="one|TWO|||five"))

    assert _pages(table) == {1: "int 1: one", 2: "int 2: TWO", 5: "int 5: five"}
    assert RUNS == {"split": 1, "draw": 2, "shout": 2}, "page 1 did not change"
    RUNS.clear()
    assert _settle(table.sync([{"doc_id": "d1", "text": "one|TWO|||five"}])).receipts[0].outcome is WriteOutcome.SKIPPED
    assert RUNS == {}


def test_an_empty_dict_is_no_child_rows_and_retires_the_earlier_ones(store, runner):
    table = _table(store, number_pages, runner=runner)
    assert _settle(table.insert(doc_id="d0", text="")).status is RowStatus.COMPLETE
    _settle(table.insert(doc_id="d1", text="one|two"))

    assert _settle(table.update("d1", text="")).status is RowStatus.COMPLETE

    assert table.child("page_number").rows() == []
    assert table.status().is_fresh
    assert {receipt.outcome for receipt in _settle(table.sync([{"doc_id": "d0", "text": ""}, {"doc_id": "d1", "text": ""}])).receipts} == {
        WriteOutcome.SKIPPED
    }


def test_a_step_a_gate_turned_off_has_no_items_and_is_not_a_wrong_value(store, runner):
    @ifelse(when_true="number_pages", when_false="note")
    def has_pages(paged: bool) -> bool:
        return paged

    @node(output_name="note")
    def note(text: str) -> str:
        return f"no pages in {text}"

    table = _table(store, has_pages, note, number_pages, runner=runner)
    assert _settle(table.insert(doc_id="d1", text="one|two", paged=False)).status is RowStatus.COMPLETE
    assert table.child("page_number").rows() == []

    _settle(table.update("d1", text="three|four", paged=True))
    assert _pages(table) == {1: "int 1: three", 2: "int 2: four"}

    assert _settle(table.update("d1", text="five", paged=False)).status is RowStatus.COMPLETE
    assert table.child("page_number").rows() == []


def test_numpy_keys_are_stored_as_the_plain_type(store):
    numpy = pytest.importorskip("numpy")

    @node(output_name="pages")
    def split(text: str) -> dict[int, Page]:
        return {numpy.int64(number): Page(text=part) for number, part in enumerate(text.split("|"))}

    table = _table(store, split)
    table.insert(doc_id="d1", text="one|two")
    assert _pages(table) == {0: "int 0: one", 1: "int 1: two"}


def test_numpy_text_keys_are_stored_as_the_plain_type(store):
    numpy = pytest.importorskip("numpy")

    @node(output_name="pages")
    def split(text: str) -> dict[str, Page]:
        return {numpy.str_(f"p{number}"): Page(text=part) for number, part in enumerate(text.split("|"))}

    table = _table(store, split)
    table.insert(doc_id="d1", text="one|two")
    assert _pages(table) == {"p0": "str 'p0': one", "p1": "str 'p1': two"}


def test_an_item_may_repeat_its_key(store):
    class NumberedPage(BaseModel):
        page_number: int
        text: str

    @node(output_name="pages")
    def split(text: str):
        return {number: NumberedPage(page_number=number, text=part) for number, part in enumerate(text.split("|"))}

    split.func.__annotations__["return"] = dict[int, NumberedPage]
    table = _table(store, node(output_name="pages")(split.func))
    table.insert(doc_id="d1", text="one|two")
    assert _pages(table) == {0: "int 0: one", 1: "int 1: two"}


def test_a_new_version_continues_the_rows_that_share_its_key(store):
    @dataclass
    class VersionedPage:
        document: str
        text: str

    @node(output_name="pages")
    def split(document: str, text: str):
        return {number: VersionedPage(document=document, text=part) for number, part in enumerate(text.split("|"))}

    split.func.__annotations__["return"] = dict[int, VersionedPage]

    @node(output_name="cover")
    def cover(document: str) -> str:
        return document.upper()

    fan_out = (
        Graph([draw_page, shout, cover], name="page")
        .as_node(name="draw_pages")
        .map_over("pages", identity="page_number", lineage=("document", "page_number"))
    )
    table = _table(store, node(output_name="pages")(split.func), fan_out=fan_out)
    table.insert(doc_id="v1", document="guide", text="one|two")
    RUNS.clear()

    table.insert(doc_id="v2", document="guide", text="one|TWO")

    assert (RUNS["draw"], RUNS["shout"]) == (1, 1), "page 0 continues v1's page 0"
    assert table.child("page_number").get("v2", 0)["drawing"] == "int 0: one"


def test_a_branch_reads_the_same_keys(tmp_path):
    store = LanceDBStore(tmp_path / "lance")

    @node(output_name="vector")
    def embed(page_number: int, text: str, scale: float) -> list[float]:
        DRAWN.append(page_number)
        return [scale * page_number, float(len(text))]

    def recipe(scale: float) -> Graph:
        pages = Graph([embed], name="page").as_node(name="embed_pages").map_over("pages", identity="page_number")
        return Graph([number_pages, pages], name="doc").bind(scale=scale)

    table = recipe(1.0).as_table(identity="doc_id", store=store)
    table.insert(doc_id="d1", text="one|two")
    branch = table.attach("wide", graph=recipe(2.0), outputs={"vector": "vector"})
    DRAWN.clear()

    branch.sync()

    assert DRAWN == [1, 2] and {type(key) for key in DRAWN} == {int}
    vector = branch.output("vector")
    assert {row["page_number"]: row[vector.column] for row in store.read_rows(vector.table)} == {1: [2.0, 3.0], 2: [4.0, 3.0]}
    assert branch.status().is_fresh


# --- what cannot become child rows is refused ----------------------------------


class NumberedPage(BaseModel):
    page_number: int | str | None
    text: str


def _refused(value: object):
    """A fan-out step that returns good pages until ``text`` says "bad", and then ``value``."""

    @node(output_name="pages")
    def split(text: str) -> dict[int, Page]:
        RUNS["split"] += 1
        return value if text == "bad" else {number: Page(text=part) for number, part in enumerate(text.split("|"), start=1)}

    return split


REFUSED = [
    pytest.param([{"page_number": 1, "text": "a"}], "got a list, not a dict, from the step that returns 'pages'", id="list"),
    pytest.param([], "got a list, not a dict", id="empty-list"),
    pytest.param(({"page_number": 1, "text": "a"},), "got a tuple, not a dict", id="tuple"),
    pytest.param({"a", "b"}, "got a set, not a dict", id="set"),
    pytest.param("text", "got a str, not a dict", id="str"),
    pytest.param(None, "got a NoneType, not a dict", id="none"),
    pytest.param({1: Page("a"), None: Page("b")}, "got the key None, which names no row", id="none-key"),
    pytest.param({1: Page("a"), "": Page("b")}, "got the key '', which names no row", id="empty-key"),
    pytest.param({1: Page("a"), "1": Page("b")}, "got two items with page_number='1'", id="keys-with-one-text"),
    pytest.param({True: Page("a")} | {1: Page("b")}, "got the bool key True for page_number, a column of int", id="bool-over-int"),
    pytest.param({1: Page("a"), "2": Page("b")}, "got the str key '2' for page_number, a column of int", id="str-key"),
    pytest.param({1: Page("a"), 2: NumberedPage(page_number=3, text="b")}, "got an item whose page_number is 3 under the key 2", id="other-number"),
    pytest.param({1: NumberedPage(page_number="1", text="a")}, "got an item whose page_number is '1' under the key 1", id="other-type"),
    pytest.param({1: {"page_number": None, "text": "a"}}, "got an item whose page_number is None under the key 1", id="no-number"),
    pytest.param({1: Page("a"), 2: "b"}, "got a str as the item of page_number=2", id="item-without-fields"),
    pytest.param({1: Page("a"), 2: ""}, "got a str as the item of page_number=2", id="empty-str-item"),
    pytest.param({1: Page("a"), 2: []}, "got a list as the item of page_number=2", id="empty-list-item"),
    pytest.param({1: Page("a"), 2: ()}, "got a tuple as the item of page_number=2", id="empty-tuple-item"),
    pytest.param({1: Page("a"), 2: ["ab"]}, "got a list as the item of page_number=2", id="list-item-read-as-pairs"),
]


@pytest.mark.parametrize("on_error", ["raise", "store"])
@pytest.mark.parametrize(("value", "problem"), REFUSED)
def test_a_value_that_cannot_become_child_rows_is_refused_before_any_child_runs(store, on_error, value, problem):
    table = _table(store, _refused(value), on_error=on_error)
    table.insert(doc_id="d1", text="one|two")
    children = _stored(store, "page_number")
    RUNS.clear()

    for write in (
        lambda: table.update("d1", text="bad"),
        lambda: table.insert(doc_id="d2", text="bad"),
        lambda: table.sync([{"doc_id": "d1", "text": "bad"}]),
    ):
        if on_error == "raise":
            with pytest.raises(ValueError) as caught:
                write()
            message = str(caught.value)
        else:
            receipt = write()
            receipt = receipt.receipts[0] if hasattr(receipt, "receipts") else receipt
            assert receipt.status is RowStatus.ERROR
            message = receipt.error
        assert problem in message
        assert "How to fix:" in message
        assert set(RUNS) == {"split"}, "no child graph ran"
        assert _stored(store, "page_number") == children, "the child rows stay as they were"

    if on_error == "raise":
        assert table.get("d1")["text"] == "one|two" and table.get("d2") is None
    assert _settle(table.update("d1", text="one|three")).status is RowStatus.COMPLETE
    assert _pages(table) == {1: "int 1: one", 2: "int 2: three"}


@pytest.mark.parametrize("bad", [[{"page_number": 1, "text": "a"}], {1: Page("a"), "1": Page("b")}], ids=["list", "keys-with-one-text"])
def test_a_complete_parent_whose_step_starts_to_return_a_wrong_value_keeps_its_child_rows(store, runner, bad):
    """The parent's own inputs did not change, so only the child damage sends this write back to the step."""
    returned = {"pages": {1: Page("one"), 2: Page("two")}}

    @node(output_name="pages", version=1)
    def split(text: str) -> dict[int, Page]:
        return returned["pages"]

    table = _table(store, split, runner=runner, on_error="store")
    _settle(table.insert(doc_id="d1", text="x"))
    table.child("page_number").delete({"page_number": 2})
    children = _stored(store, "page_number")
    returned["pages"] = bad

    receipt = _settle(table.sync([{"doc_id": "d1", "text": "x"}])).receipts[0]

    assert receipt.status is RowStatus.ERROR
    assert _stored(store, "page_number") == children


def test_a_branch_refuses_a_wrong_value_too(tmp_path):
    store = LanceDBStore(tmp_path / "lance")

    table = _table(store, number_pages)
    table.insert(doc_id="d1", text="one|two")
    children = _stored(store, "page_number")
    branch = table.attach("lists", graph=Graph([_refused([{"page_number": 1, "text": "a"}]), DRAW], name="doc"), outputs={"drawing": "drawing"})
    table.insert(doc_id="d2", text="bad")
    RUNS.clear()

    with pytest.raises(ValueError, match="got a list, not a dict"):
        branch.sync()

    assert not [row for row in store.read_rows(branch.output("drawing").table) if row["_parent_id"] == "d2"]
    assert [row for row in _stored(store, "page_number") if row["_parent_id"] == "d1"] == children


def test_a_child_table_of_text_identities_refuses_int_keys_instead_of_mixing_them(store):
    """SQLite finds the stored "1" for the key 1, and would hand the text to a step that takes an int."""

    @node(output_name="pages")
    def split_as_text(text: str) -> dict[str, Page]:
        return {str(number): Page(text=part) for number, part in enumerate(text.split("|"), start=1)}

    _table(store, split_as_text).insert(doc_id="d1", text="one|two")
    children = _stored(store, "page_number")
    RUNS.clear()

    with pytest.raises(ValueError, match="stores page_number as str, and the step returns int keys"):
        _table(store, number_pages).insert(doc_id="d2", text="three")

    assert RUNS["draw"] == 0
    assert _stored(store, "page_number") == children


@pytest.mark.parametrize("on_error", ["raise", "store"])
@pytest.mark.parametrize("emptied_by", ["a document without pages", "delete", "update"])
def test_a_text_child_table_without_rows_refuses_int_keys_before_a_child_runs(store, runner, on_error, emptied_by):
    first = _table(store, name_pages, runner=runner)
    _settle(first.insert(doc_id="d1", text="" if emptied_by == "a document without pages" else "one|two"))
    if emptied_by == "delete":
        first.child("page_number").delete(None)
    elif emptied_by == "update":
        _settle(first.update("d1", text=""))
    assert store.count("page_number") == 0
    RUNS.clear()

    table = _table(store, number_pages, runner=runner, on_error=on_error)
    for write in (lambda: table.insert([{"doc_id": "d2", "text": "three"}]), lambda: table.sync([{"doc_id": "d1", "text": "four"}])):
        if on_error == "raise":
            with pytest.raises(ValueError, match="stores page_number as str, and the step returns int keys"):
                _settle(write())
        else:
            receipt = _settle(write()).receipts[0]
            assert receipt.status is RowStatus.ERROR
            assert "stores page_number as str, and the step returns int keys" in receipt.error
    assert (RUNS["draw"], RUNS["shout"], store.count("page_number")) == (0, 0, 0)


@pytest.mark.parametrize(("split", "keys"), [(number_pages, {1, 2}), (name_pages, {"p1", "p2"})])
def test_a_child_table_without_rows_still_takes_the_keys_it_was_made_for(store, runner, split, keys):
    _settle(_table(store, split, runner=runner).insert(doc_id="d1", text=""))
    assert _settle(_table(store, split, runner=runner).insert(doc_id="d2", text="one|two")).status is RowStatus.COMPLETE
    assert _pages(_table(store, split, runner=runner)).keys() == keys


def test_a_stored_empty_identity_stays_readable(store):
    """A row an earlier version stored for an item with no identity field."""
    table = _table(store, name_pages)
    table.insert(doc_id="d1", text="one")
    (row,) = store.read_rows("page_number")
    store.write_rows("page_number", [{**row, "page_number": ""}])
    store.delete_rows("page_number", [("page_number", "eq", "p1")])

    reopened = _table(store, name_pages)
    assert [(row["page_number"], row["loud"]) for row in reopened.child("page_number").rows()] == [("", "ONE")]
    assert reopened.child("page_number").get("d1", "")["loud"] == "ONE"
    assert reopened.sync([{"doc_id": "d1", "text": "one"}]).receipts[0].outcome is WriteOutcome.SKIPPED


# --- plain map_over is unchanged -----------------------------------------------


def test_map_over_outside_a_table_still_takes_lists():
    mapped = Graph([shout], name="each").as_node().map_over("text")
    assert SyncRunner().run(Graph([mapped]), {"text": ["a", "b"]})["loud"] == ["A", "B"]


# --- as_table() refuses a map_over that makes no child table --------------------


@node(output_name="titles")
def list_titles(text: str) -> dict[int, Page]:
    return {1: Page(text=text)}


@pytest.mark.parametrize(
    ("fan_out", "problem"),
    [
        pytest.param(lambda child: child.map_over("text"), "HyperTable needs identity= in map_over('text')", id="no-identity"),
        pytest.param(lambda child: child.map_over("text", schema=Page), "HyperTable needs identity= in map_over('text')", id="schema-only"),
        pytest.param(
            lambda child: child.map_over("pages", "titles", identity="page_number"),
            "HyperTable cannot make one child table from map_over('pages', 'titles')",
            id="two-names",
        ),
        pytest.param(
            lambda child: child.map_over("doc_id", identity="page_number"),
            "'doc_id' is the identity of the table's own rows",
            id="the-root-identity",
        ),
        pytest.param(
            lambda child: child.map_over("loud", identity="page_number"),
            "Only step 'shout_pages' makes 'loud'",
            id="made-per-child-row",
        ),
    ],
)
def test_as_table_refuses_a_map_over_that_makes_no_child_table(store, fan_out, problem):
    child = fan_out(Graph([shout], name="page").as_node(name="shout_pages"))
    with pytest.raises(GraphConfigError) as caught:
        Graph([number_pages, list_titles, child], name="doc").as_table(identity="doc_id", store=store)
    assert problem in str(caught.value) and "How to fix:" in str(caught.value)


def test_a_map_and_its_reduce_in_one_mounted_graph_need_no_identity(store):
    @node(output_name="text")
    def words(line: str) -> list[str]:
        return line.split()

    @node(output_name="joined")
    def join(loud: list[str]) -> str:
        return "+".join(loud)

    each = Graph([shout], name="each").as_node(name="each").map_over("text")
    stage = Graph([words, each, join], name="stage").select("joined").as_node(name="stage")
    table = Graph([stage], name="doc").as_table(identity="doc_id", store=store)
    table.insert(doc_id="d1", line="a b c")
    assert table.get("d1")["joined"] == "A+B+C"


# --- a row needs its identity ---------------------------------------------------


@pytest.mark.parametrize("missing", [{}, {"doc_id": None}], ids=["left-out", "none"])
def test_a_row_without_its_identity_is_refused_by_name(store, runner, missing):
    table = _table(store, number_pages, runner=runner)
    good = {"doc_id": "d1", "text": "one"}
    for write in (
        lambda: table.insert(**missing, text="two"),
        lambda: table.insert([good, {**missing, "text": "two"}]),
        lambda: table.sync([good, {**missing, "text": "two"}]),
    ):
        with pytest.raises(ValueError, match="needs 'doc_id' for each row"):
            _settle(write())
    assert table.rows() == [] and RUNS == {}


@pytest.mark.parametrize("missing", [{}, {"item_id": None}], ids=["left-out", "none"])
def test_a_plain_table_row_without_its_identity_is_refused_by_name(store, missing):
    table = Table(identity="item_id", store=store)
    for write in (lambda: table.append(**missing, note="b"), lambda: table.append([{"item_id": "i1", "note": "a"}, {**missing, "note": "b"}])):
        with pytest.raises(ValueError, match=r"Table.append\(\) needs 'item_id' for each row"):
            write()
    assert table.rows() == []


@pytest.mark.parametrize("identity", ["d9", None])
def test_an_update_of_a_row_that_is_not_stored_names_it(store, identity):
    table = _table(store, number_pages)
    for write in (lambda: table.update(identity, text="x"), lambda: table.rederive_row(identity)):
        with pytest.raises(KeyError, match=f"doc_id={identity!r}"):
            write()


ITERATORS = [pytest.param(lambda rows: (row for row in rows), id="generator"), pytest.param(lambda rows: map(dict, rows), id="map")]


@pytest.mark.parametrize("as_iterator", ITERATORS)
def test_a_sync_of_an_iterator_is_the_sync_of_its_rows(store, runner, as_iterator):
    table = _table(store, number_pages, runner=runner)
    rows = [{"doc_id": "d1", "text": "one"}, {"doc_id": "d2", "text": "two"}]
    _settle(table.insert(rows))

    receipt = _settle(table.sync(as_iterator(rows)))
    assert ([one.outcome for one in receipt.receipts], receipt.deleted) == ([WriteOutcome.SKIPPED, WriteOutcome.SKIPPED], 0)

    receipt = _settle(table.sync(as_iterator([{"doc_id": "d1", "text": "ONE"}, {"doc_id": "d3", "text": "three"}])))
    assert ([one.outcome for one in receipt.receipts], receipt.deleted) == ([WriteOutcome.UPDATED, WriteOutcome.INSERTED], 1)
    assert sorted(row["text"] for row in table.rows()) == ["ONE", "three"]

    with pytest.raises(ValueError, match="needs 'doc_id' for each row"):
        _settle(table.sync(as_iterator([{"doc_id": "d1", "text": "ONE"}, {"text": "four"}])))
    assert table.count() == 2


@pytest.mark.parametrize("as_iterator", ITERATORS)
def test_insert_and_append_still_take_a_list_and_refuse_an_iterator(store, runner, as_iterator):
    table = _table(store, number_pages, runner=runner)
    facts = Table(identity="item_id", store=store)
    with pytest.raises(ValueError, match="requires one keyword row or a list of row dictionaries"):
        _settle(table.insert(as_iterator([{"doc_id": "d1", "text": "one"}])))
    with pytest.raises(ValueError, match="requires one keyword row or a list of row dictionaries"):
        facts.append(as_iterator([{"item_id": "i1"}]))
    assert len(_settle(table.insert([{"doc_id": "d1", "text": "one"}, {"doc_id": "d2", "text": "two"}])).receipts) == 2
    assert len(facts.append([{"item_id": "i1"}, {"item_id": "i2"}]).receipts) == 2


def test_an_iterator_of_column_names_is_read_once(store):
    table, facts = _table(store, number_pages), Table(identity="item_id", store=store)
    table.insert(doc_id="d1", text="one")
    facts.append(item_id="i1", note="a")
    assert table.rows(columns=iter(["text"])) == [{"text": "one"}]
    assert table.child("page_number").rows(columns=iter(["text"])) == [{"text": "one"}]
    assert facts.rows(columns=iter(["note"])) == [{"note": "a"}]


# --- a value of another type than its column ------------------------------------

TYPED = [
    pytest.param("one", 2, id="str-to-int"),
    pytest.param(1, "two", id="int-to-str"),
    pytest.param(1.5, True, id="float-to-bool"),
    pytest.param(True, "yes", id="bool-to-str"),
    pytest.param("one", b"two", id="str-to-bytes"),
    pytest.param(b"one", "two", id="bytes-to-str"),
    pytest.param("one", ["two"], id="str-to-list"),
    pytest.param("one", {"two": 2}, id="str-to-dict"),
    pytest.param(1, 2**70, id="int-too-large"),
]


@pytest.mark.parametrize(("first", "second"), TYPED)
def test_a_value_of_another_type_names_the_column_and_both_types(store, first, second):
    table = Table(identity="item_id", store=store)
    table.append(item_id="i1", value=first)
    for write in (
        lambda: table.append(item_id="i2", value=second),
        lambda: table.update("i1", value=second),
        lambda: table.compare_and_set("i1", None, value=second),
    ):
        with pytest.raises(TypeError) as caught:
            write()
        message = str(caught.value)
        assert f"cannot store {type(second).__name__}" in message and "in column 'value' of table 'item'" in message
        assert "nothing from this call was written" in message.lower() and "How to fix:" in message
    assert table.rows() == [{"item_id": "i1", "value": first}]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (["one"], "two"),
        (["one"], [2]),
        ([1, 2], "two"),
        ([1.0, 2.0], "ab"),
        ([1.0, 2.0], [1.0, 2.0, 3.0]),
        ([1.0, 2.0], 3),
        ([1.5, 2.0], [True, 1.0]),
    ],
    ids=["list-to-str", "strs-to-ints", "ints-to-str", "vector-to-str", "longer-vector", "vector-to-int", "vector-with-a-bool"],
)
def test_lancedb_refuses_a_value_that_does_not_fit_a_list_column(tmp_path, first, second):
    """Arrow alone would store the text "ab" in a list column as its characters."""
    table = Table(identity="item_id", store=LanceDBStore(tmp_path / "lance"))
    table.append(item_id="i1", value=first)
    with pytest.raises(TypeError, match=f"cannot store {type(second).__name__} .* in column 'value' of table 'item'"):
        table.append(item_id="i2", value=second)
    assert table.rows() == [{"item_id": "i1", "value": first}]


def test_a_step_whose_output_changes_type_names_the_column(store):
    @node(output_name="size")
    def count(text: str) -> str:
        return str(len(text))

    Graph([count], name="doc").as_table(identity="doc_id", store=store).insert(doc_id="d1", text="abc")

    @node(output_name="size")
    def count(text: str) -> int:
        return len(text)

    table = Graph([count], name="doc").as_table(identity="doc_id", store=store)
    with pytest.raises(TypeError, match="cannot store int 3 in column 'size' of table 'doc'"):
        table.insert(doc_id="d1", text="abc")
    assert store.read_one("doc", "doc_id", "d1")["size"] == "3"


def test_values_of_the_column_type_still_store(store):
    table = Table(identity="item_id", store=store)
    table.append(item_id="i1", text="a", count=1, score=1.5, flag=True, blob=b"a", tags=["x"], vector=[1.0, 2.0])
    table.append(item_id="i2", text="b", count=2, score=2, flag=False, blob=b"b", tags=[], vector=[3, 4])
    table.append(item_id="i3", text=None, count=None, score=None, flag=None, blob=None, tags=None, vector=None)
    assert table.get("i2") == {"item_id": "i2", "text": "b", "count": 2, "score": 2.0, "flag": False, "blob": b"b", "tags": [], "vector": [3.0, 4.0]}
    assert set(table.get("i3").values()) == {"i3", None}


def test_a_filter_of_another_type_names_the_column(tmp_path):
    table = Table(identity="item_id", store=LanceDBStore(tmp_path / "lance"))
    table.append(item_id="i1", count=1)
    with pytest.raises(TypeError, match="cannot filter column 'count' of table 'item' with 'eq' on str 'x'"):
        table.rows({"count": "x"})
