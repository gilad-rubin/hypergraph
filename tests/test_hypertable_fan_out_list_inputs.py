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
def decide(answer: str) -> str:
    CALLS["decide"] += 1
    return answer


@pytest.mark.parametrize("otherwise", [END, "label"], ids=["end", "another step"])
async def test_an_answer_leaves_a_list_that_a_gate_turned_off_alone(store, otherwise):
    @ifelse(when_true="produce_items", when_false=otherwise)
    def is_enabled(enabled: bool) -> bool:
        return enabled

    @node(output_name="decision")
    def decide_on_items(answer: str, items: list = ()) -> str:
        return f"{answer}:{len(items)}"

    table = _table(store, is_enabled, produce_items, SHOUTS, ask, decide_on_items, label, runner=AsyncRunner())
    receipt = await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north", enabled=False)
    assert receipt.status is RowStatus.WAITING

    await table.update("d1", answer="yes")

    assert (table.get("d1")["decision"], CALLS["produce"], _loud(table)) == ("yes:0", 0, {})


@pytest.mark.parametrize("gated", [True, False])
async def test_an_answer_keeps_what_its_question_showed_when_that_step_also_returns_the_list(store, gated):
    @ifelse(when_true="analyse", when_false=END)
    def is_enabled(enabled: bool) -> bool:
        return enabled

    @node(output_name=("items", "summary"))
    def analyse(text: str) -> tuple[list[dict], str]:
        CALLS["analyse"] += 1
        version = f"v{CALLS['analyse']}"
        return [{"item_id": "i0", "body": f"{text} {version}"}], f"summary {version}"

    @interrupt(answer_name="approval")
    def approve(summary: str) -> Approval:
        return Approval(prompt=summary)

    @node(output_name="published")
    def publish(summary: str, approval: str) -> str:
        return f"{summary}: {approval}"

    table = _table(store, *[is_enabled] * gated, analyse, SHOUTS, approve, publish, runner=AsyncRunner())
    receipt = await table.insert(doc_id="d1", text="alpha", **{"enabled": True} if gated else {})
    assert receipt.pause.value.prompt == "summary v1"

    await table.update("d1", approval="yes")

    assert (table.get("d1")["summary"], table.get("d1")["published"], CALLS["analyse"]) == ("summary v1", "summary v1: yes", 1)


async def test_a_new_answer_of_a_complete_row_keeps_the_child_rows_beside_it(store):
    table = _table(store, produce_items, SHOUTS, ask, decide, take_opening, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north", answer="yes")
    CALLS.clear()

    assert (await table.update("d1", answer="no")).status is RowStatus.COMPLETE

    assert not CALLS.keys() & {"produce", "opening", "shout", "label"}
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}
    CALLS.clear()

    assert (await table.update("d1", station="south")).status is RowStatus.COMPLETE

    assert CALLS == {"label": 1}
    row = table.get("d1")
    assert (row["answer"], row["decision"], row["opening"], row["label"]) == ("no", "no", "alpha", "SOUTH")
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}


async def test_a_list_made_from_the_answer_is_replaced_by_a_new_answer_and_then_left_alone(store):
    @node(output_name="items")
    def split_answer(answer: str) -> list[dict]:
        CALLS["produce"] += 1
        return [{"item_id": f"i{i}", "body": part} for i, part in enumerate(answer.split("|"))]

    table = _table(store, ask, split_answer, SHOUTS, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", metadata="ok?", station="north", answer="alpha|beta")

    await table.update("d1", answer="gamma")
    assert _loud(table) == {"i0": "GAMMA"}
    CALLS.clear()

    await table.update("d1", station="south")

    assert (CALLS, table.get("d1")["answer"], _loud(table)) == ({"label": 1}, "gamma", {"i0": "GAMMA"})


async def test_a_list_that_a_question_kept_from_running_is_made_by_the_next_write_after_the_answer(store):
    table = _table(store, produce_items, SHOUTS, ask, decide, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north")
    await table.update("d1", answer="yes")

    await table.update("d1", station="south")

    assert (table.get("d1")["answer"], table.get("d1")["decision"], table.get("d1")["label"]) == ("yes", "yes", "SOUTH")
    assert _loud(table) == {"i0": "ALPHA", "i1": "BETA"}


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
