"""A root step may read the list a ``map_over`` fans out, though no row stores that list."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import ClassVar

import pytest

from hypergraph import END, Graph, ifelse, interrupt, node
from hypergraph.materialization import RowStatus, SqliteTableStore, WriteOutcome
from hypergraph.materialization._lancedb_store import LanceDBStore
from hypergraph.runners import AsyncRunner, SyncRunner

CALLS: Counter[str] = Counter()


@node(output_name="title")
def make_title(text: str) -> str:
    CALLS["title"] += 1
    return text.title()


@node(output_name="items")
def produce_items(text: str) -> list[dict]:
    CALLS["produce"] += 1
    return [{"item_id": f"i{i}", "body": part} for i, part in enumerate(text.split("|"))]


@node(output_name="items")
def produce_reversed(text: str) -> list[dict]:
    CALLS["produce"] += 1
    return [{"item_id": f"i{i}", "body": part} for i, part in enumerate(reversed(text.split("|")))]


@node(output_name="opening")
def take_opening(items: list) -> str:
    CALLS["opening"] += 1
    return items[0]["body"]


@node(output_name="opening")
def take_loud_opening(items: list) -> str:
    CALLS["opening"] += 1
    return items[0]["body"].upper()


@node(output_name="opening")
def take_opening_defaulted(items: list = ()) -> str:
    CALLS["opening"] += 1
    return items[0]["body"] if items else "no items"


@node(output_name="summary")
def summarize_doc(metadata: str, opening: str) -> str:
    CALLS["summary"] += 1
    return f"{metadata}/{opening}"


@node(output_name="summary")
def summarize_items(metadata: str, items: list) -> str:
    CALLS["summary"] += 1
    return f"{metadata}/{len(items)}"


@node(output_name="label")
def label(station: str) -> str:
    CALLS["label"] += 1
    return station.upper()


@node(output_name="loud")
def shout(body: str) -> str:
    CALLS["shout"] += 1
    return body.upper()


@node(output_name="quiet")
def whisper(body: str) -> str:
    CALLS["whisper"] += 1
    return body.lower()


SHOUTS = Graph([shout], name="shouts").as_node().map_over("items", identity="item_id")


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


async def _call(result):
    return await result if hasattr(result, "__await__") else result


def _table(store, *nodes, runner=None):
    return Graph([*nodes]).as_table(identity="doc_id", store=store, runner=runner or SyncRunner())


def _loud(table):
    return {row["item_id"]: row["loud"] for row in table.child("item").rows()}


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("opening", [take_opening, take_opening_defaulted])
async def test_an_unrelated_source_runs_only_the_steps_that_read_it(store, opening, runner):
    table = _table(store, make_title, produce_items, SHOUTS, opening, summarize_doc, runner=runner())
    await _call(table.insert(doc_id="d1", text="alpha|beta", metadata="m1"))
    assert table.status().is_fresh
    CALLS.clear()

    unchanged = await _call(table.insert(doc_id="d1", text="alpha|beta", metadata="m1"))
    assert (unchanged.outcome, CALLS) == (WriteOutcome.SKIPPED, {})

    await _call(table.update("d1", metadata="m2"))

    assert CALLS == {"summary": 1}
    assert table.get("d1")["summary"] == "m2/alpha"
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}


@pytest.mark.parametrize("opening", [take_opening, take_opening_defaulted])
def test_the_source_of_the_list_runs_every_step_after_it_once(store, opening):
    table = _table(store, make_title, produce_items, SHOUTS, opening, summarize_doc)
    table.insert(doc_id="d1", text="alpha|beta", metadata="m1")
    CALLS.clear()

    table.update("d1", text="gamma|delta")

    assert CALLS == {"title": 1, "produce": 1, "opening": 1, "summary": 1, "shout": 2}
    assert (table.get("d1")["opening"], table.get("d1")["summary"]) == ("gamma", "m1/gamma")
    assert _loud(table) == {"i0": "GAMMA", "i1": "DELTA"}
    assert table.status().is_fresh


@pytest.mark.parametrize("with_headline", [True, False])
def test_a_list_made_from_a_computed_column_is_followed_whatever_the_order_of_the_steps(store, with_headline):
    @node(output_name="text")
    def clean(raw: str) -> str:
        CALLS["clean"] += 1
        return raw.strip()

    @node(output_name="headline")
    def headline(title: str, items: list) -> str:
        CALLS["headline"] += 1
        return f"{title}:{len(items)}"

    readers = [headline, take_opening] if with_headline else [take_opening]
    table = _table(store, summarize_doc, *readers, make_title, SHOUTS, produce_items, clean)
    table.insert(doc_id="d1", raw=" alpha|beta", metadata="m1")
    CALLS.clear()

    table.update("d1", metadata="m2")
    assert CALLS == {"summary": 1}

    CALLS.clear()
    table.update("d1", raw=" gamma")
    row = table.get("d1")
    assert (row["opening"], row["summary"], row.get("headline")) == ("gamma", "m2/gamma", "Gamma:1" if with_headline else None)
    assert _loud(table) == {"i0": "GAMMA"}
    ran = {"clean": 1, "title": 1, "produce": 1, "opening": 1, "summary": 1, "shout": 1}
    assert ran | ({"headline": 1} if with_headline else {}) == CALLS
    assert table.status().is_fresh


@pytest.mark.parametrize(("produce", "opening", "expected"), [(produce_items, take_loud_opening, "ALPHA"), (produce_reversed, take_opening, "beta")])
def test_a_changed_step_or_list_step_is_derived_again(store, produce, opening, expected):
    _table(store, produce_items, SHOUTS, take_opening, summarize_doc).insert(doc_id="d1", text="alpha|beta", metadata="m1")

    table = _table(store, produce, SHOUTS, opening, summarize_doc)
    table.sync([{"doc_id": "d1", "text": "alpha|beta", "metadata": "m1"}])

    assert (table.get("d1")["opening"], table.get("d1")["summary"]) == (expected, f"m1/{expected}")
    assert table.status().is_fresh


def test_a_step_that_reads_the_list_and_a_source_itself(store):
    table = _table(store, produce_items, SHOUTS, summarize_items, label)
    table.insert(doc_id="d1", text="alpha|beta", metadata="m1", station="north")
    CALLS.clear()

    table.update("d1", station="south")
    assert CALLS == {"label": 1}

    CALLS.clear()
    table.update("d1", metadata="m2")
    assert table.get("d1")["summary"] == "m2/2"
    assert (CALLS["summary"], CALLS["shout"]) == (1, 0)


def test_several_child_tables_and_a_list_made_from_another_list(store):
    @node(output_name="parts")
    def split_items(items: list) -> list[dict]:
        CALLS["parts"] += 1
        return [{"part_id": f"{item['item_id']}_{letter}", "body": letter} for item in items for letter in item["body"]]

    @node(output_name="part_count")
    def count_parts(parts: list) -> int:
        CALLS["part_count"] += 1
        return len(parts)

    parts = Graph([whisper], name="whispers").as_node().map_over("parts", identity="part_id")
    copies = Graph([whisper], name="copies").as_node().map_over("items", identity="copy_id")

    @node(output_name="items")
    def produce(text: str) -> list[dict]:
        CALLS["produce"] += 1
        return [{"item_id": f"i{i}", "copy_id": f"c{i}", "body": part} for i, part in enumerate(text.split("|"))]

    table = _table(store, produce, split_items, SHOUTS, parts, copies, take_opening, count_parts, summarize_doc)
    table.insert(doc_id="d1", text="ab|c", metadata="m1")
    CALLS.clear()

    table.update("d1", metadata="m2")
    assert CALLS == {"summary": 1}

    CALLS.clear()
    table.update("d1", text="ab|cd")
    assert (CALLS["produce"], CALLS["parts"], CALLS["part_count"], CALLS["shout"]) == (1, 1, 1, 1)
    assert table.get("d1")["part_count"] == 4
    assert {name: table.child(name).count() for name in table.child_table_names} == {"item": 2, "part": 4, "copy": 2}
    assert table.status().is_fresh


def test_a_list_whose_step_a_gate_chooses_follows_the_gate_and_the_chosen_step(store):
    @ifelse(when_true="produce_noted", when_false="produce_items")
    def is_noted(noted: bool) -> bool:
        return noted

    @node(output_name="items")
    def produce_noted(note: str) -> list[dict]:
        return [{"item_id": "i0", "body": note}]

    table = _table(store, is_noted, produce_items, produce_noted, SHOUTS, take_opening, summarize_doc)
    table.insert(doc_id="d1", text="alpha|beta", note="gamma", metadata="m1", noted=False)
    assert (table.get("d1")["opening"], _loud(table)) == ("alpha", {"i0": "ALPHA", "i1": "BETA"})

    table.update("d1", noted=True)
    assert (table.get("d1")["summary"], _loud(table)) == ("m1/gamma", {"i0": "GAMMA"})

    table.update("d1", note="delta")
    assert (table.get("d1")["summary"], _loud(table)) == ("m1/delta", {"i0": "DELTA"})


@pytest.mark.parametrize("gated", ["take_opening", "produce_items"])
def test_a_gate_that_turns_the_list_or_its_reader_off_clears_the_column(store, gated):
    @ifelse(when_true=gated, when_false="label")
    def is_on(on: bool) -> bool:
        return on

    table = _table(store, take_opening, is_on, produce_items, SHOUTS, label)
    table.insert(doc_id="d1", text="alpha|beta", station="north", on=True)
    assert table.get("d1")["opening"] == "alpha"

    table.update("d1", on=False)

    assert (table.get("d1")["opening"], table.get("d1")["label"]) == (None, "NORTH")


@pytest.mark.parametrize("write", ["update", "repair"])
@pytest.mark.parametrize("gated", [True, False])
def test_a_list_step_that_runs_again_reaches_its_readers_and_its_child_rows_alike(store, write, gated):
    @ifelse(when_true="produce_counted", when_false="label")
    def is_on(on: bool) -> bool:
        return on

    @node(output_name="items")
    def produce_counted(text: str) -> list[dict]:
        CALLS["produce"] += 1
        return [{"item_id": f"i{i}", "body": f"{text}{CALLS['produce']}"} for i in range(2)]

    table = _table(store, *[is_on] * gated, label, produce_counted, SHOUTS, take_opening, summarize_doc)
    table.insert(doc_id="d1", text="alpha", metadata="m1", station="north", **{"on": True} if gated else {})
    if write == "repair":
        table.child("item").delete({"item_id": "i1"})
        table.insert(doc_id="d1", text="alpha", metadata="m1", station="north", **{"on": True} if gated else {})
    else:
        table.update("d1", metadata="m2")

    opening = table.get("d1")["opening"].upper()
    assert _loud(table) == {"i0": opening, "i1": opening}


@pytest.mark.parametrize("opening", [take_opening, take_opening_defaulted])
def test_a_step_behind_a_gate_reads_the_list(store, opening):
    @ifelse(when_true=opening.name, when_false="label")
    def is_opened(opened: bool) -> bool:
        return opened

    table = _table(store, is_opened, produce_items, SHOUTS, opening, label)
    table.insert(doc_id="d1", text="alpha|beta", station="north", opened=False)

    table.update("d1", opened=True)

    assert table.get("d1")["opening"] == "alpha"


def test_a_step_with_no_column_behind_a_gate_reads_the_list(store):
    seen: list[int] = []

    @ifelse(when_true="notify", when_false="label")
    def is_on(on: bool) -> bool:
        return on

    @node
    def notify(items: list) -> None:
        seen.append(len(items))

    table = _table(store, is_on, produce_items, SHOUTS, notify, label)
    table.insert(doc_id="d1", text="alpha|beta", station="north", on=False)

    table.update("d1", on=True)

    assert seen == [2]


@dataclass(frozen=True)
class Approval:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@interrupt(answer_name="answer")
def ask(metadata: str) -> Approval:
    CALLS["ask"] += 1
    return Approval(prompt=metadata)


@node(output_name="decision")
def decide(answer: str, items: list) -> str:
    CALLS["decide"] += 1
    return f"{answer}:{len(items)}"


@node(output_name="decision")
def decide_defaulted(answer: str, items: list = ()) -> str:
    CALLS["decide"] += 1
    return f"{answer}:{len(items)}"


@node(output_name="decision")
def decide_alone(answer: str) -> str:
    CALLS["decide"] += 1
    return answer


@interrupt(answer_name="answer")
def ask_about_title(title: str) -> Approval:
    CALLS["ask"] += 1
    return Approval(prompt=title)


@interrupt(answer_name="answer")
def ask_about_opening(opening: str) -> Approval:
    CALLS["ask"] += 1
    return Approval(prompt=opening)


@interrupt(answer_name="confirmation")
def confirm(answer: str) -> Approval:
    CALLS["confirm"] += 1
    return Approval(prompt=f"Sure about {answer}?")


@node(output_name="filed")
def file_answer(answer: str, confirmation: str) -> str:
    CALLS["filed"] += 1
    return f"{answer}, {confirmation}"


@interrupt(answer_name="layout")
def ask_layout(text: str) -> Approval:
    CALLS["ask_layout"] += 1
    return Approval(prompt=text)


SOURCES = {"doc_id": "d1", "text": "alpha|beta", "metadata": "ok?", "station": "north"}


@pytest.mark.parametrize("decide", [decide, decide_defaulted])
async def test_a_step_behind_an_answer_reads_the_list(store, decide):
    table = _table(store, produce_items, SHOUTS, ask, decide, make_title, runner=AsyncRunner())
    assert (await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?")).status is RowStatus.WAITING

    await table.update("d1", answer="yes")

    assert (table.get("d1")["decision"], table.get("d1")["title"]) == ("yes:2", "Alpha|Beta")
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}
    assert CALLS == {"ask": 1, "title": 1, "produce": 1, "decide": 1, "shout": 2}


@pytest.mark.parametrize("asked", [ask, ask_about_title], ids=["before the gate decided", "after"])
@pytest.mark.parametrize("otherwise", [END, "label"], ids=["end", "another step"])
@pytest.mark.parametrize(("decide", "expected"), [(decide, None), (decide_defaulted, "yes:0")])
async def test_an_answer_leaves_a_list_that_its_gate_turned_off_alone(store, decide, expected, otherwise, asked):
    @ifelse(when_true="produce_items", when_false=otherwise)
    def is_on(on: bool) -> bool:
        return on

    steps = [is_on, make_title, produce_items, SHOUTS, asked, decide, label]
    table = _table(store, *steps, runner=AsyncRunner())
    assert (await table.insert(**SOURCES, on=False)).status is RowStatus.WAITING

    assert (await table.update("d1", answer="yes")).status is RowStatus.COMPLETE

    assert (CALLS["produce"], CALLS["shout"], _loud(table)) == (0, 0, {})
    assert (table.get("d1")["decision"], table.get("d1")["label"]) == (expected, "NORTH")

    at_once = _table(SqliteTableStore(), *steps, runner=AsyncRunner())
    await at_once.insert(**SOURCES, on=False, answer="yes")
    assert at_once.get("d1") == table.get("d1"), "an answer given later makes the row an answer given at once makes"


@pytest.mark.parametrize("asked", [ask, ask_about_title], ids=["before the gate decided", "after"])
@pytest.mark.parametrize("otherwise", [END, "label"], ids=["end", "another step"])
@pytest.mark.parametrize("decide", [decide, decide_defaulted, decide_alone])
async def test_an_answer_runs_a_list_step_that_its_gate_left_on(store, decide, otherwise, asked):
    @ifelse(when_true="produce_items", when_false=otherwise)
    def is_on(on: bool) -> bool:
        return on

    table = _table(store, is_on, make_title, produce_items, SHOUTS, asked, decide, label, runner=AsyncRunner())
    await table.insert(**SOURCES, on=True)

    assert (await table.update("d1", answer="yes")).status is RowStatus.COMPLETE

    assert (CALLS["produce"], CALLS["shout"], CALLS["decide"]) == (1, 2, 1)
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}
    assert table.get("d1")["decision"] == ("yes" if decide is decide_alone else "yes:2")


@pytest.mark.parametrize("asked", [ask, ask_about_title], ids=["before the gate decided", "after"])
@pytest.mark.parametrize(("noted", "count", "loud"), [(True, 1, {"i0": "GAMMA"}), (False, 2, {"i0": "ALPHA", "i1": "BETA"})])
@pytest.mark.parametrize("decide", [decide, decide_defaulted])
async def test_an_answer_reads_the_list_of_the_step_its_gate_chose(store, decide, noted, count, loud, asked):
    @ifelse(when_true="produce_noted", when_false="produce_items")
    def is_noted(noted: bool) -> bool:
        return noted

    @node(output_name="items")
    def produce_noted(note: str) -> list[dict]:
        CALLS["produce"] += 1
        return [{"item_id": "i0", "body": note}]

    table = _table(store, is_noted, make_title, produce_items, produce_noted, SHOUTS, asked, decide, label, runner=AsyncRunner())
    await table.insert(**SOURCES, note="gamma", noted=noted)

    await table.update("d1", answer="yes")

    assert (table.get("d1")["decision"], _loud(table), CALLS["produce"]) == (f"yes:{count}", loud, 1)


async def test_an_answer_leaves_a_step_alone_that_waits_for_a_list_no_step_can_make(store):
    @ifelse(when_true="write_draft", when_false=END)
    def is_on(on: bool) -> bool:
        return on

    @node(output_name="draft")
    def write_draft(title: str) -> str:
        return title

    @node(output_name="items")
    def produce_from_draft(draft: str) -> list[dict]:
        CALLS["produce"] += 1
        return [{"item_id": "i0", "body": draft}]

    steps = [is_on, make_title, write_draft, produce_from_draft, SHOUTS, ask_about_title, decide_alone, take_opening_defaulted]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha", on=False)
    await table.update("d1", answer="yes")

    at_once = _table(SqliteTableStore(), *steps, runner=AsyncRunner())
    await at_once.insert(doc_id="d1", text="alpha", on=False, answer="yes")
    assert at_once.get("d1") == table.get("d1")
    assert (table.get("d1")["decision"], table.get("d1")["opening"], CALLS["produce"]) == ("yes", None, 0)


async def test_a_second_question_reads_a_list_that_is_off_before_the_steps_behind_the_list_have_run(store):
    @ifelse(when_true="produce_from_draft", when_false=END)
    def is_on(on: bool) -> bool:
        return on

    @node(output_name="draft")
    def write_draft(title: str) -> str:
        return f"{title}|end"

    @node(output_name="items")
    def produce_from_draft(draft: str) -> list[dict]:
        CALLS["produce"] += 1
        return [{"item_id": "i0", "body": draft}]

    @interrupt(answer_name="layout")
    def ask_layout_of(items: list = ()) -> Approval:
        return Approval(prompt=f"{len(items)} items")

    table = _table(store, is_on, make_title, write_draft, produce_from_draft, SHOUTS, ask_about_title, ask_layout_of, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha", on=False)

    assert (await table.update("d1", answer="yes")).pause.value.prompt == "0 items"
    assert (await table.update("d1", layout="wide")).status is RowStatus.COMPLETE

    row = table.get("d1")
    assert (row["answer"], row["layout"], row["draft"], CALLS["produce"], _loud(table)) == ("yes", "wide", "Alpha|end", 0, {})


@pytest.mark.parametrize("asked", [ask, ask_about_title], ids=["before the gate decided", "after"])
async def test_an_answer_takes_a_branch_beside_a_reader_of_a_list_that_is_off(store, asked):
    @ifelse(when_true="produce_items", when_false=END)
    def is_on(on: bool) -> bool:
        return on

    @ifelse(when_true="take_opening", when_false="decide_alone")
    def wants_opening(answer: str) -> bool:
        return answer == "open"

    table = _table(store, is_on, make_title, produce_items, SHOUTS, asked, wants_opening, take_opening, decide_alone, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", on=False)

    assert (await table.update("d1", answer="yes")).status is RowStatus.COMPLETE

    assert (table.get("d1")["decision"], table.get("d1")["opening"], _loud(table)) == ("yes", None, {})


async def test_an_answer_leaves_a_step_after_it_that_an_earlier_gate_turned_off_alone(store):
    @ifelse(when_true="decide_alone", when_false="label")
    def is_on(on: bool) -> bool:
        return on

    for on, decision in ((False, None), (True, "yes")):
        table = _table(store, is_on, make_title, ask_about_title, decide_alone, label, runner=AsyncRunner())
        await table.insert(**{**SOURCES, "doc_id": str(on)}, on=on)
        await table.update(str(on), answer="yes")
        assert table.get(str(on))["decision"] == decision


@pytest.mark.parametrize("asked", [ask, ask_about_title, ask_about_opening])
@pytest.mark.parametrize("decide", [decide_alone, decide, decide_defaulted])
async def test_an_unrelated_update_of_an_answered_row_runs_only_its_own_step(store, decide, asked):
    opening = take_opening_defaulted if decide is decide_defaulted else take_opening
    table = _table(store, make_title, produce_items, SHOUTS, asked, decide, opening, label, runner=AsyncRunner())
    await table.insert(**SOURCES)
    await table.update("d1", answer="yes")
    answered = table.get("d1")
    assert (CALLS["ask"], CALLS["opening"], CALLS["label"]) == (1, 1, 1)

    for station in ("south", "east"):
        CALLS.clear()
        assert (await table.update("d1", station=station)).status is RowStatus.COMPLETE
        assert CALLS == {"label": 1}
        assert table.get("d1") == {**answered, "station": station, "label": station.upper()}
        assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}
    assert table.status().is_fresh


async def test_an_unrelated_update_after_a_second_question_runs_only_its_own_step(store):
    table = _table(store, produce_items, SHOUTS, ask, confirm, file_answer, take_opening, label, runner=AsyncRunner())
    await table.insert(**SOURCES)
    assert (await table.update("d1", answer="yes")).status is RowStatus.WAITING
    assert (await table.update("d1", confirmation="sure")).status is RowStatus.COMPLETE
    CALLS.clear()

    await table.update("d1", station="south")

    row = table.get("d1")
    assert CALLS == {"label": 1}
    assert (row["answer"], row["confirmation"], row["filed"], row["opening"]) == ("yes", "sure", "yes, sure", "alpha")
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}


@pytest.mark.parametrize("changed", [{"answer": "no"}, {"metadata": "really?"}], ids=["another answer", "another question"])
async def test_child_rows_stay_while_a_question_beside_them_is_answered_again(store, changed):
    table = _table(store, produce_items, SHOUTS, ask, confirm, file_answer, take_opening, label, runner=AsyncRunner())
    await table.insert(**SOURCES, answer="yes", confirmation="sure")
    CALLS.clear()

    assert (await table.update("d1", **changed)).status is RowStatus.WAITING
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}
    if "metadata" in changed:
        await table.update("d1", answer="no")
    assert (await table.update("d1", confirmation="certain")).status is RowStatus.COMPLETE

    assert not CALLS.keys() & {"produce", "shout", "opening", "label"}
    assert (table.get("d1")["filed"], table.get("d1")["opening"], table.get("d1")["label"]) == ("no, certain", "alpha", "NORTH")
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}
    CALLS.clear()
    await table.update("d1", station="south")
    assert CALLS == {"label": 1}


@pytest.mark.parametrize("opening", [[], [take_opening]], ids=["no reader", "a reader"])
async def test_the_source_of_the_list_reaches_an_answered_row_and_keeps_its_answer(store, opening):
    table = _table(store, produce_items, SHOUTS, ask, decide_alone, *opening, label, runner=AsyncRunner())
    await table.insert(**SOURCES)
    await table.update("d1", answer="yes")
    CALLS.clear()

    assert (await table.update("d1", text="gamma")).status is RowStatus.COMPLETE

    assert (CALLS["produce"], CALLS["shout"], CALLS["ask"]) == (1, 1, 0)
    assert (table.get("d1")["answer"], table.get("d1")["decision"], table.get("d1").get("opening")) == ("yes", "yes", "gamma" if opening else None)
    assert _loud(table) == {"i0": "GAMMA"}


async def test_a_question_about_the_list_is_asked_again_when_its_source_changes(store):
    table = _table(store, produce_items, SHOUTS, take_opening, ask_about_opening, decide_alone, label, runner=AsyncRunner())
    await table.insert(**SOURCES)
    await table.update("d1", answer="yes")

    receipt = await table.update("d1", text="gamma")

    assert (receipt.status, receipt.pause.value.prompt) == (RowStatus.WAITING, "gamma")
    assert (table.get("d1")["answer"], table.get("d1")["decision"]) == (None, None)
    await table.update("d1", answer="no")
    assert (table.get("d1")["decision"], _loud(table)) == ("no", {"i0": "GAMMA"})


async def test_repairing_child_rows_keeps_the_answer_of_their_row(store):
    table = _table(store, produce_items, SHOUTS, ask, decide_alone, take_opening, label, runner=AsyncRunner())
    await table.insert(**SOURCES)
    await table.update("d1", answer="yes")
    table.child("item").delete({"item_id": "i1"})

    await table.insert(**SOURCES)

    assert (table.get("d1")["answer"], table.get("d1")["decision"]) == ("yes", "yes")
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}


async def test_the_source_of_one_question_leaves_the_answer_to_another(store):
    table = _table(store, ask, ask_layout, decide_alone, produce_items, SHOUTS, take_opening, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?")
    await table.update("d1", answer="yes")
    assert (await table.update("d1", layout="wide")).status is RowStatus.COMPLETE

    assert (await table.update("d1", metadata="really?")).status is RowStatus.WAITING
    assert table.get("d1")["layout"] == "wide"
    assert (await table.update("d1", answer="no")).status is RowStatus.COMPLETE

    assert (table.get("d1")["layout"], table.get("d1")["decision"]) == ("wide", "no")
    assert CALLS["ask_layout"] == 1


@pytest.mark.parametrize("chosen", ["count", "loud_title"])
def test_a_step_whose_gate_may_choose_a_reader_of_the_list_runs_everything_once(store, chosen):
    @node(output_name="loud_title")
    def loud_title(title: str) -> str:
        CALLS["loud_title"] += 1
        return title.upper()

    @node(output_name="count")
    def count(items: list) -> int:
        CALLS["count"] += 1
        return len(items)

    @ifelse(when_true="count", when_false="loud_title")
    def is_counted(counted: bool) -> bool:
        return counted

    @node(output_name="title")
    def title_of(metadata: str) -> str:
        CALLS["title"] += 1
        return metadata.title()

    table = _table(store, title_of, is_counted, loud_title, count, produce_items, SHOUTS)
    table.insert(doc_id="d1", text="alpha|beta", metadata="one", counted=chosen == "count")
    CALLS.clear()

    table.update("d1", metadata="two")

    assert (CALLS["title"], CALLS["produce"], CALLS[chosen]) == (1, 1, 1)
    assert (table.get("d1")["title"], table.get("d1")[chosen]) == ("Two", 2 if chosen == "count" else "TWO")


def test_rederive_reaches_the_other_columns_and_refuses_the_one_it_cannot_run(store):
    table = _table(store, produce_items, SHOUTS, take_opening, summarize_doc)
    table.insert(doc_id="d1", text="alpha|beta", metadata="m1")
    CALLS.clear()

    table.rederive("summary")
    assert CALLS == {"summary": 1}

    with pytest.raises(RuntimeError, match="rederive_row"):
        table.rederive("opening")
    table.rederive_row("d1")
    assert (CALLS["opening"], table.get("d1")["opening"]) == (1, "alpha")


def test_a_branch_reuses_a_step_that_reads_the_list_and_refuses_to_run_one(tmp_path):
    store = LanceDBStore(str(tmp_path / "store"))
    table = _table(store, produce_items, SHOUTS, take_opening)
    table.insert(doc_id="d1", text="alpha|beta")
    CALLS.clear()

    same = table.attach("same", graph=Graph([produce_items, SHOUTS, take_opening]), outputs={"text": "opening"})
    same.sync()
    assert (same.status().is_fresh, CALLS) == (True, {})

    changed = table.attach("changed", graph=Graph([produce_items, SHOUTS, take_loud_opening]), outputs={"text": "opening"})
    with pytest.raises(RuntimeError, match="cannot derive a column from the stored lineage"):
        changed.sync()
