"""A root step may read the dict a ``map_over`` fans out, though no row stores that dict."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import ClassVar

import pytest

from hypergraph import END, Graph, ifelse, interrupt, node, route
from hypergraph.graph.validation import GraphConfigError
from hypergraph.materialization import RowStatus, SqliteTableStore, WriteOutcome
from hypergraph.materialization._lancedb_store import LanceDBStore
from hypergraph.runners import AsyncRunner, SyncRunner

CALLS: Counter[str] = Counter()


@node(output_name="title")
def make_title(text: str) -> str:
    CALLS["title"] += 1
    return text.title()


@node(output_name="items")
def produce_items(text: str) -> dict[str, dict]:
    CALLS["produce"] += 1
    return {f"i{i}": {"body": part} for i, part in enumerate(text.split("|"))}


@node(output_name="items")
def produce_reversed(text: str) -> dict[str, dict]:
    CALLS["produce"] += 1
    return {f"i{i}": {"body": part} for i, part in enumerate(reversed(text.split("|")))}


@node(output_name="opening")
def take_opening(items: dict) -> str:
    CALLS["opening"] += 1
    return items["i0"]["body"]


@node(output_name="opening")
def take_loud_opening(items: dict) -> str:
    CALLS["opening"] += 1
    return items["i0"]["body"].upper()


@node(output_name="opening")
def take_opening_defaulted(items: dict | None = None) -> str:
    CALLS["opening"] += 1
    return items["i0"]["body"] if items else "no items"


@node(output_name="summary")
def summarize_doc(metadata: str, opening: str) -> str:
    CALLS["summary"] += 1
    return f"{metadata}/{opening}"


@node(output_name="summary")
def summarize_items(metadata: str, items: dict) -> str:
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


def _table(store, *nodes, runner=None, entrypoint=None):
    return Graph([*nodes], entrypoint=entrypoint).as_table(identity="doc_id", store=store, runner=runner or SyncRunner())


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
    def headline(title: str, items: dict) -> str:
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
    def split_items(items: dict) -> dict[str, dict]:
        CALLS["parts"] += 1
        return {f"{item_id}_{letter}": {"body": letter} for item_id, item in items.items() for letter in item["body"]}

    @node(output_name="part_count")
    def count_parts(parts: dict) -> int:
        CALLS["part_count"] += 1
        return len(parts)

    parts = Graph([whisper], name="whispers").as_node().map_over("parts", identity="part_id")
    copies = Graph([whisper], name="copies").as_node().map_over("items", identity="copy_id")

    @node(output_name="items")
    def produce(text: str) -> dict[str, dict]:
        CALLS["produce"] += 1
        return {f"i{i}": {"body": part} for i, part in enumerate(text.split("|"))}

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
    def produce_noted(note: str) -> dict[str, dict]:
        return {"i0": {"body": note}}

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
    def produce_counted(text: str) -> dict[str, dict]:
        CALLS["produce"] += 1
        return {f"i{i}": {"body": f"{text}{CALLS['produce']}"} for i in range(2)}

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
    def notify(items: dict) -> None:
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
    def decide_on_items(answer: str, items: dict | None = None) -> str:
        return f"{answer}:{len(items or ())}"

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
    def analyse(text: str) -> tuple[dict[str, dict], str]:
        CALLS["analyse"] += 1
        version = f"v{CALLS['analyse']}"
        return {"i0": {"body": f"{text} {version}"}}, f"summary {version}"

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
    def split_answer(answer: str) -> dict[str, dict]:
        CALLS["produce"] += 1
        return {f"i{i}": {"body": part} for i, part in enumerate(answer.split("|"))}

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


@node(output_name="decision")
def decide_counted(answer: str, items: dict | None = None) -> str:
    CALLS["decide"] += 1
    return f"{answer}:{len(items or ())}"


@node(output_name="draft")
def write_draft(text: str) -> str:
    CALLS["draft"] += 1
    return f"draft v{CALLS['draft']}"


@interrupt(answer_name="approval")
def approve_draft(draft: str) -> Approval:
    CALLS["approve"] += 1
    return Approval(prompt=draft)


@node(output_name="published")
def publish_counted(draft: str, approval: str, items: dict | None = None) -> str:
    return f"{draft}: {approval}: {len(items or ())}"


def _gate(when_true, when_false):
    @ifelse(when_true=when_true, when_false=when_false)
    def is_enabled(enabled: bool) -> bool:
        return enabled

    return is_enabled


@pytest.mark.parametrize("write", ["update", "insert"])
@pytest.mark.parametrize("otherwise", [None, END, "label"], ids=["list made", "list off", "another step instead"])
async def test_an_unrelated_write_keeps_the_answer_a_row_waited_for(store, write, otherwise):
    gates = [] if otherwise is None else [_gate("produce_items", otherwise)]
    row = {"doc_id": "d1", "text": "alpha|beta", "metadata": "ok?", "station": "north"} | ({"enabled": False} if gates else {})
    table = _table(store, *gates, produce_items, SHOUTS, ask, decide_counted, label, runner=AsyncRunner())
    await table.insert(**row)
    await table.update("d1", answer="yes")

    decision, loud = ("yes:0", {}) if gates else ("yes:2", {"i0": "ALPHA", "i1": "BETA"})
    for station in ("south", "east"):
        CALLS.clear()
        receipt = await (table.update("d1", station=station) if write == "update" else table.insert(**{**row, "station": station}))

        stored = table.get("d1")
        assert (receipt.status, stored["answer"], stored["decision"], stored["label"]) == (RowStatus.COMPLETE, "yes", decision, station.upper())
        assert (_loud(table), CALLS["ask"]) == (loud, 0)
    assert {"label": 1} | ({"decide": 1} if otherwise == "label" else {}) == CALLS

    await table.rederive_row("d1")
    assert (table.get("d1")["answer"], table.get("d1")["decision"], CALLS["ask"]) == ("yes", decision, 0)


@pytest.mark.parametrize("together", [True, False], ids=["with the answer", "after the answer"])
@pytest.mark.parametrize("otherwise", [None, END, "label"], ids=["no gate", "draft or end", "draft or another step"])
async def test_an_approval_never_moves_to_a_draft_it_was_not_given_for(store, together, otherwise):
    gates = [] if otherwise is None else [_gate("write_draft", otherwise)]
    table = _table(store, *gates, write_draft, produce_items, SHOUTS, approve_draft, publish_counted, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", station="north", **({"enabled": True} if gates else {}))

    if together:
        await table.update("d1", approval="yes", station="south")
    else:
        await table.update("d1", approval="yes")
        await table.update("d1", station="south")

    row = table.get("d1")
    if otherwise == "label":
        assert (row["draft"], row["approval"], table.waiting()[0].pause.value.prompt) == ("draft v2", None, "draft v2")
    else:
        assert (row["draft"], row["approval"], row["published"], row["label"]) == ("draft v1", "yes", "draft v1: yes: 2", "SOUTH")
        assert (CALLS["draft"], CALLS["approve"], _loud(table)) == (1, 1, {"i0": "ALPHA", "i1": "BETA"})
        await table.update("d1", text="gamma")
        assert (table.get("d1")["approval"], table.waiting()[0].pause.value.prompt) == (None, "draft v2")


async def test_an_approval_with_another_source_asks_again_when_the_list_step_also_makes_what_it_was_about(store):
    @node(output_name=("items", "draft"))
    def analyse(text: str) -> tuple[dict[str, dict], str]:
        CALLS["draft"] += 1
        return {"i0": {"body": text}}, f"draft v{CALLS['draft']}"

    @node(output_name="published")
    def publish(draft: str, approval: str) -> str:
        return f"{draft}: {approval}"

    table = _table(store, analyse, SHOUTS, approve_draft, publish, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha", station="north")

    receipt = await table.update("d1", approval="yes", station="south")

    assert (receipt.status, receipt.pause.value.prompt, table.get("d1")["approval"]) == (RowStatus.WAITING, "draft v2", None)


@pytest.mark.parametrize("answered", [{}, {"answer": "no"}], ids=["asks again", "answered in the same write"])
async def test_a_question_whose_source_changed_does_not_keep_its_answer(store, answered):
    table = _table(store, produce_items, SHOUTS, ask, decide_counted, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north")
    await table.update("d1", answer="yes")

    receipt = await table.update("d1", metadata="really?", **answered)

    row = table.get("d1")
    assert (row["answer"], row["decision"]) == (("no", "no:2") if answered else (None, None))
    assert (receipt.pause.value.prompt if receipt.paused else None) == (None if answered else "really?")


async def test_an_unrelated_write_keeps_the_answers_of_a_chain_of_questions(store):
    @interrupt(answer_name="second")
    def ask_second(answer: str) -> Approval:
        return Approval(prompt=f"after {answer}")

    @node(output_name="decision")
    def decide_both(answer: str, second: str, items: dict | None = None) -> str:
        return f"{answer}/{second}:{len(items or ())}"

    table = _table(store, produce_items, SHOUTS, ask, ask_second, decide_both, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north")
    await table.update("d1", answer="yes")

    receipt = await table.update("d1", station="south")
    assert (receipt.pause.value.prompt, table.get("d1")["answer"]) == ("after yes", "yes")

    await table.update("d1", second="sure")
    await table.update("d1", station="east")
    row = table.get("d1")
    assert (row["answer"], row["second"], row["decision"], CALLS["ask"]) == ("yes", "sure", "yes/sure:2", 1)

    assert (await table.update("d1", metadata="really?")).pause.value.prompt == "really?"
    assert (table.get("d1")["answer"], table.get("d1")["second"]) == (None, None)


@pytest.mark.parametrize("reader", [decide_counted, decide])
@pytest.mark.parametrize("otherwise", [END, "label"], ids=["end", "another step"])
async def test_an_answer_behind_a_gate_counts_while_the_gate_still_chooses_its_question(store, otherwise, reader):
    table = _table(store, _gate("ask", otherwise), produce_items, SHOUTS, ask, reader, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north", enabled=True)
    await table.update("d1", answer="yes")
    decision = "yes:2" if reader is decide_counted else "yes"

    await table.update("d1", station="south")
    assert (table.get("d1")["answer"], table.get("d1")["decision"], CALLS["ask"]) == ("yes", decision, 1)

    await table.update("d1", enabled=False)
    await table.update("d1", station="east")
    assert (table.get("d1")["decision"], table.waiting()) == (None, ())

    assert (await table.update("d1", enabled=True)).status is RowStatus.WAITING


@node(output_name="draft")
def rewrite_draft(text: str) -> str:
    CALLS["draft"] += 1
    return f"rewritten draft v{CALLS['draft']}"


@node(output_name="published")
def publish(draft: str, approval: str) -> str:
    return f"{draft}: {approval}"


@route(targets=["approve_draft", "label"], multi_target=True)
def choose_both(enabled: bool) -> list[str]:
    return ["approve_draft", "label"]


@node(output_name="cleaned")
def clean_text(text: str) -> str:
    return text.strip()


@node(output_name="draft")
def write_cleaned_draft(cleaned: str) -> str:
    CALLS["draft"] += 1
    return f"draft v{CALLS['draft']}"


@ifelse(when_true="write_draft", when_false=END)
def is_drafted(drafted: bool) -> bool:
    return drafted


@node(output_name="note")
def note_label(label: str) -> str:
    return label


@ifelse(when_true="write_draft", when_false="note_label")
def is_written(drafted: bool) -> bool:
    return drafted


DRAFTING = {
    "one step": [write_draft],
    "two steps": [clean_text, write_cleaned_draft],
    "behind another gate": [is_drafted, write_draft],
    "behind a gate that reads the first one's slice": [note_label, is_written, write_draft],
}
CHOOSING = {"ifelse": _gate("approve_draft", "label"), "route": choose_both}


def _approval_steps(choosing, order, drafting):
    others = [*drafting, approve_draft, publish]
    return [CHOOSING[choosing], *([label, *others] if order == "label first" else [*others, label])]


def _approval_row(steps, **changes):
    names = {name for step in steps for name in step.inputs}
    return {"doc_id": "d1", "text": "alpha", "station": "north", "enabled": True} | ({"drafted": True} if "drafted" in names else {}) | changes


@pytest.mark.parametrize("drafting", DRAFTING)
@pytest.mark.parametrize("choosing", CHOOSING)
@pytest.mark.parametrize("order", ["label first", "label last"])
@pytest.mark.parametrize("change", ["text", "text and station", "text with the answer", "synced text"])
async def test_a_gate_asks_about_the_draft_that_a_changed_source_makes(store, change, order, choosing, drafting):
    steps = _approval_steps(choosing, order, DRAFTING[drafting])
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))

    if change == "text with the answer":
        await table.update("d1", approval="yes", text="beta")
    else:
        await table.update("d1", approval="yes")
        assert table.get("d1")["published"] == "draft v1: yes"
        if change == "synced text":
            await table.sync([_approval_row(steps, text="beta")])
        else:
            await table.update("d1", text="beta", **({"station": "south"} if change == "text and station" else {}))

    row = table.get("d1")
    assert (row["draft"], row["approval"], row["published"]) == ("draft v2", None, None)
    assert [waiting.pause.value.prompt for waiting in table.waiting()] == ["draft v2"]

    await table.update("d1", approval="sure")
    assert (table.get("d1")["published"], table.waiting(), table.status().is_fresh) == ("draft v2: sure", (), True)


@pytest.mark.parametrize("choosing", CHOOSING)
@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_a_gate_asks_about_the_draft_that_a_changed_step_makes(store, order, choosing):
    table = _table(store, *_approval_steps(choosing, order, [write_draft]), runner=AsyncRunner())
    row = _approval_row([])
    await table.insert(**row)
    await table.update("d1", approval="yes")

    table = _table(store, *_approval_steps(choosing, order, [rewrite_draft.with_name("write_draft")]), runner=AsyncRunner())
    await table.sync([row])

    assert [table.get("d1")[name] for name in ("draft", "approval", "published")] == ["rewritten draft v2", None, None]
    assert [waiting.pause.value.prompt for waiting in table.waiting()] == ["rewritten draft v2"]


@pytest.mark.parametrize(
    ("drafting", "together"),
    [(drafting, together) for drafting in ("one step", "two steps", "behind another gate") for together in (True, False)],
)
@pytest.mark.parametrize("choosing", CHOOSING)
@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_an_unrelated_write_keeps_an_approval_whatever_makes_the_draft(store, order, choosing, drafting, together):
    steps = _approval_steps(choosing, order, DRAFTING[drafting])
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))

    if together:
        await table.update("d1", approval="yes", station="south")
    else:
        await table.update("d1", approval="yes")
        await table.update("d1", station="south")
    await table.update("d1", station="east")

    row = table.get("d1")
    assert (row["draft"], row["approval"], row["published"]) == ("draft v1", "yes", "draft v1: yes")
    assert (row["label"], table.waiting()) == ("EAST" if choosing == "route" else None, ())
    assert (CALLS["draft"], CALLS["approve"]) == (1, 1)


@pytest.mark.parametrize("drafting", ["one step", "two steps", "behind another gate"])
@pytest.mark.parametrize("choosing", CHOOSING)
@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_a_waiting_row_keeps_the_draft_it_asks_about(store, order, choosing, drafting):
    steps = _approval_steps(choosing, order, DRAFTING[drafting])
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))

    await table.update("d1", station="south")
    assert (table.get("d1")["draft"], table.waiting()[0].pause.value.prompt) == ("draft v1", "draft v1")

    await table.update("d1", approval="yes")
    assert table.get("d1")["published"] == "draft v1: yes"


@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_a_new_draft_does_not_ask_a_question_that_another_gate_turned_off(store, order):
    steps = _approval_steps("ifelse", order, DRAFTING["behind another gate"])
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, enabled=False))

    receipt = await table.update("d1", text="beta")

    row = table.get("d1")
    assert (receipt.status, row["label"], row["published"], table.waiting()) == (RowStatus.COMPLETE, "NORTH", None, ())
    assert (row["draft"] != "draft v1", CALLS["approve"]) == (True, 0)

    await table.update("d1", enabled=True)
    assert [waiting.pause.value.prompt for waiting in table.waiting()] == [table.get("d1")["draft"]]


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("choosing", CHOOSING)
@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_a_draft_that_a_gate_turned_off_is_neither_published_nor_asked_about(store, order, choosing, answered):
    steps = _approval_steps(choosing, order, DRAFTING["behind another gate"])
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))
    if answered:
        await table.update("d1", approval="yes")

    for change in ({"drafted": False}, {"station": "south"}):
        receipt = await table.update("d1", **change)
        row = table.get("d1")
        assert (receipt.status, row["draft"], row["published"], table.waiting()) == (RowStatus.COMPLETE, None, None, ())

    await table.update("d1", drafted=True)
    assert [waiting.pause.value.prompt for waiting in table.waiting()] == [table.get("d1")["draft"]]


@node(output_name="polished")
def polish_draft(draft: str) -> str:
    CALLS["polish"] += 1
    return f"polished {draft}"


@node(output_name="published")
def publish_draft(draft: str) -> str:
    CALLS["publish"] += 1
    return f"published {draft}"


@node(output_name="published")
def publish_polished(polished: str) -> str:
    CALLS["publish"] += 1
    return f"published {polished}"


@ifelse(when_true="write_draft", when_false="rewrite_draft")
def is_first_version(drafted: bool) -> bool:
    return drafted


def _publish_and_label(publisher):
    @route(targets=[publisher, "label"], multi_target=True)
    def choose_publisher(enabled: bool) -> list[str]:
        return [publisher, "label"]

    return choose_publisher


TWO_GATES = {
    "two writers": [is_first_version, write_draft, rewrite_draft, publish_draft, label, _publish_and_label("publish_draft")],
    "one writer": [is_drafted, write_draft, polish_draft, publish_polished, label, _publish_and_label("publish_polished")],
}


@pytest.mark.parametrize("order", ["012345", "012435", "012543", "501243", "134502", "415320"])
@pytest.mark.parametrize("changed", [{"text": "beta", "station": "south"}, {"text": "beta"}, {"station": "south"}], ids=["both", "text", "station"])
@pytest.mark.parametrize("gates", TWO_GATES)
async def test_a_write_that_two_gates_decide_runs_each_step_once_and_stores_what_it_ran(store, gates, changed, order):
    steps = [TWO_GATES[gates][int(place)] for place in order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))
    before = CALLS.copy()

    receipt = await table.update("d1", **changed)

    row, calls = table.get("d1"), CALLS - before
    source = f"polished {row['draft']}" if gates == "one writer" else row["draft"]
    assert (receipt.status, row["published"], table.status().is_fresh) == (RowStatus.COMPLETE, f"published {source}", True)
    assert row.get("polished", source) == source
    assert row["label"] == changed.get("station", "north").upper()
    assert max(calls.values()) == 1
    assert calls["draft"] == 1 or "text" not in changed


@node(output_name="report")
def report_metadata(metadata: str) -> str:
    CALLS["report"] += 1
    return f"report {metadata}"


def _in_order(steps, order):
    return [steps[int(place)] for place in order]


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["0123456", "6012345", "6543210", "5012643", "4165320"])
@pytest.mark.parametrize("changed", [{"text": "beta", "station": "south"}, {"station": "south"}], ids=["both", "station"])
@pytest.mark.parametrize("gates", TWO_GATES)
async def test_a_write_that_two_gates_decide_leaves_a_step_outside_both_alone(store, gates, changed, order, runner):
    steps = _in_order([*TWO_GATES[gates], report_metadata], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, metadata="m1")))
    before = CALLS.copy()

    await _call(table.update("d1", **changed))

    row, calls = table.get("d1"), CALLS - before
    assert row["published"] == f"published {row.get('polished', row['draft'])}"
    assert (row["report"], row["label"], table.status().is_fresh) == ("report m1", "SOUTH", True)
    assert (calls["report"], max(calls.values())) == (0, 1)


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["0123456", "6012345", "6543210", "5012643", "4165320"])
@pytest.mark.parametrize("column", ["draft", "published", "label"])
@pytest.mark.parametrize("gates", TWO_GATES)
async def test_rederive_runs_a_column_that_two_gates_decide(store, gates, column, order, runner):
    steps = _in_order([*TWO_GATES[gates], report_metadata], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, metadata="m1")))
    before = CALLS.copy()

    receipt = await _call(table.rederive(column))

    row, calls = table.get("d1"), CALLS - before
    assert [one.status for one in receipt.receipts] == [RowStatus.COMPLETE]
    assert row["published"] == f"published {row.get('polished', row['draft'])}"
    assert (row["label"], calls["publish" if column == "published" else column], calls["report"]) == ("NORTH", 1, 0)
    assert (max(calls.values()), table.status().is_fresh) == (1, True)


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["0123456", "6543210", "3605142"])
@pytest.mark.parametrize("waits", [True, False], ids=["waits for it", "reads it"])
@pytest.mark.parametrize("gates", TWO_GATES)
async def test_a_gated_step_still_gets_what_a_step_outside_both_gates_makes(store, gates, waits, order, runner):
    source = "polished" if gates == "one writer" else "draft"

    @node(output_name="published")
    def publish_reported(source: str, report: str | None = None) -> str:
        CALLS["publish"] += 1
        return f"published {source} with {report}"

    @node(output_name="published", wait_for="report")
    def publish_after_report(source: str) -> str:
        CALLS["publish"] += 1
        return f"published {source} with report m1"

    publisher = (publish_after_report if waits else publish_reported).rename_inputs(source=source)
    names = {"publish_draft", "publish_polished"}
    steps = [publisher.with_name(step.name) if step.name in names else step for step in TWO_GATES[gates]]
    table = _table(store, *_in_order([*steps, report_metadata], order), runner=runner())
    await _call(table.insert(**_approval_row(steps, metadata="m1")))

    for change in ({"station": "south"}, {"text": "beta", "station": "east"}):
        before = CALLS.copy()
        await _call(table.update("d1", **change))

        row = table.get("d1")
        assert row["published"] == f"published {row[source]} with report m1"
        assert (row["label"], max((CALLS - before).values())) == (change["station"].upper(), 1)


@node(output_name="items")
def split_items(draft: str) -> dict[str, dict]:
    CALLS["items"] += 1
    return {"i0": {"body": draft}}


@node(output_name="parts")
def split_parts(draft: str) -> dict[str, dict]:
    CALLS["parts"] += 1
    return {"p0": {"body": draft}}


@node(output_name="parts")
def split_placed_parts(draft: str, station: str) -> dict[str, dict]:
    CALLS["parts"] += 1
    return {"p0": {"body": draft}}


WHISPERS = Graph([whisper], name="whispers").as_node().map_over("parts", identity="part_id")
COPIES = Graph([whisper], name="copies").as_node().map_over("items", identity="copy_id")
FAN_OUTS = {
    "two dicts": ([split_items, split_parts, SHOUTS, WHISPERS], ["item", "part"]),
    "a dict that two child tables share": ([split_items, publish_draft, SHOUTS, COPIES], ["item", "copy"]),
    "a dict that also reads the station": ([split_items, split_placed_parts, SHOUTS, WHISPERS], ["item", "part"]),
}


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["012345", "543210", "231054", "340512"])
@pytest.mark.parametrize("fan_out", FAN_OUTS)
async def test_every_child_table_behind_one_gate_follows_the_one_draft_it_wrote(store, fan_out, order, runner):
    others, child_tables = FAN_OUTS[fan_out]
    steps = _in_order([is_drafted, write_draft, *others], order)
    table = _table(store, *steps, runner=runner())
    placed = fan_out.endswith("station")
    await _call(table.insert(doc_id="d1", text="alpha", drafted=True, **({"station": "north"} if placed else {})))

    for change in ({"text": "beta"}, *[{"station": "south"}] * placed, {"drafted": False}, {"drafted": True}):
        before = CALLS.copy()
        await _call(table.update("d1", **change))

        draft, calls = table.get("d1")["draft"], CALLS - before
        assert (draft is None) == (change == {"drafted": False})
        assert {name: [child["body"] for child in table.child(name).rows()] for name in child_tables} == {
            name: [draft] if draft else [] for name in child_tables
        }
        assert all(calls[step] <= 1 for step in ("draft", "items", "parts", "publish"))


@ifelse(when_true="label", when_false=END)
def is_labelled(labelled: bool) -> bool:
    return labelled


@pytest.mark.parametrize("order", ["012345", "013452", "041352", "354120", "501342"])
@pytest.mark.parametrize("approved", [True, False])
async def test_a_draft_turned_off_beside_another_gates_step_is_cleared(store, approved, order):
    steps = _in_order([is_drafted, write_draft, publish if approved else publish_draft, is_labelled, label, approve_draft], order)
    steps = steps if approved else [step for step in steps if step is not approve_draft]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, labelled=True))
    if approved:
        await table.update("d1", approval="yes")

    receipt = await table.update("d1", drafted=False, station="south")

    row = table.get("d1")
    assert (receipt.status, row["draft"], row["published"], row["label"]) == (RowStatus.COMPLETE, None, None, "SOUTH")


@pytest.mark.parametrize("order", ["01234", "10324", "43210", "23014"])
async def test_a_step_that_ran_without_a_turned_off_draft_is_not_recorded_as_made_from_it(store, order):
    @node(output_name="published")
    def publish_any(draft: str | None = None) -> str:
        return f"published {draft}"

    steps = _in_order([is_drafted, write_draft, publish_any, is_labelled, label], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, labelled=True))

    stamps = []
    for change in ({"drafted": False, "station": "south"}, {"station": "east"}):
        await table.update("d1", **change)
        assert (table.get("d1")["draft"], table.get("d1")["published"]) == (None, "published None")
        stamps.append([row["_provenance_published"] for row in store.read_rows(table.table_name)])

    assert stamps[0] == stamps[1]


@node(output_name="published")
def publish_placed(draft: str, station: str) -> str:
    CALLS["publish"] += 1
    return f"{draft} at {station}, print {CALLS['publish']}"


@node(output_name="summary")
def summarize_published(published: str) -> str:
    CALLS["summary"] += 1
    return f"summary of {published}"


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["012345", "402513", "120534", "543210", "241503"])
async def test_the_steps_of_two_separate_gates_each_run_once(store, order, runner):
    steps = _in_order([is_drafted, write_draft, publish_placed, summarize_published, is_labelled, label], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, labelled=True)))

    for change in ({"station": "south"}, {"station": "east", "text": "beta"}):
        before = CALLS.copy()
        await _call(table.update("d1", **change))

        row = table.get("d1")
        assert row["published"].startswith(f"{row['draft']} at {change['station']}")
        assert (row["summary"], row["label"]) == (f"summary of {row['published']}", change["station"].upper())
        assert max((CALLS - before).values()) == 1


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["0123456", "6543210", "3605142"])
@pytest.mark.parametrize("is_read", [True, False])
async def test_a_dict_the_row_brings_stays_beside_two_gates(store, is_read, order, runner):
    @node(output_name="label")
    def label_opening(station: str, items: dict) -> str:
        CALLS["label"] += 1
        return f"{station} {items['i0']['body']}"

    steps = _in_order([*TWO_GATES["two writers"], SHOUTS], order)
    steps = [label_opening.with_name("label") if is_read and step is label else step for step in steps]
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, items={"i0": {"body": "alpha"}})))

    for change, body in (({"station": "south"}, "alpha"), ({"text": "beta", "items": {"i0": {"body": "gamma"}}}, "gamma")):
        before = CALLS.copy()
        await _call(table.update("d1", **change))

        stored, calls = table.get("d1"), CALLS - before
        assert stored["published"] == f"published {stored['draft']}"
        assert (stored["label"], _loud(table)) == (f"south {body}" if is_read else "SOUTH", {"i0": body.upper()})
        assert (calls["shout"], calls["draft"], max(calls.values())) == (1 if "items" in change else 0, 1, 1)


@route(targets=["publish_draft", "label"], multi_target=True)
def choose_when_enabled(enabled: bool) -> list[str]:
    return ["publish_draft", "label"] if enabled else ["label"]


@ifelse(when_true="publish_draft", when_false=END)
def is_urgent(urgent: bool) -> bool:
    return urgent


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["0123456", "6543210", "5162034", "3506142"])
@pytest.mark.parametrize(("enabled", "urgent"), [(False, True), (True, False), (True, True), (False, False)])
@pytest.mark.parametrize("change", [{"text": "beta"}, {"drafted": False}, {"station": "south"}, "published", "draft", "label"], ids=str)
async def test_a_step_that_one_of_its_two_gates_chooses_runs(store, change, enabled, urgent, order, runner):
    steps = _in_order([*TWO_GATES["two writers"][:5], choose_when_enabled, is_urgent], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, enabled=enabled, urgent=urgent)))
    before = CALLS.copy()

    await _call(table.rederive(change) if isinstance(change, str) else table.update("d1", **change))

    row, calls = table.get("d1"), CALLS - before
    assert row["published"] == (f"published {row['draft']}" if enabled or urgent else None)
    assert row["draft"].startswith("rewritten") == (change == {"drafted": False})
    assert (row["label"], max(calls.values())) == ("SOUTH" if change == {"station": "south"} else "NORTH", 1)


@node(output_name="published")
def publish_title(title: str) -> str:
    CALLS["publish"] += 1
    return f"published title {title}"


@ifelse(when_true="publish_title", when_false="publish_draft")
def is_titled(titled: bool) -> bool:
    return titled


@node(output_name="summary")
def summarize_draft(draft: str, label: str) -> str:
    CALLS["summary"] += 1
    return f"{draft} at {label}"


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["01234567", "76543210", "41203756", "24716035"])
@pytest.mark.parametrize("beside", [[], [is_labelled, label, summarize_draft]], ids=["alone", "beside a turned-off gate"])
async def test_a_column_that_another_gates_step_also_makes_follows_a_turned_off_draft(store, beside, order, runner):
    steps = [is_drafted, write_draft, is_titled, publish_title, publish_draft, *beside]
    steps = [steps[int(place)] for place in order if int(place) < len(steps)]
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, titled=False, title="t1", labelled=False)))

    for change in ({"drafted": False}, {"titled": True}, {"title": "t2"}, {"titled": False}, {"drafted": True}, {"text": "beta"}):
        before = CALLS.copy()
        await _call(table.update("d1", **change))

        row, calls = table.get("d1"), CALLS - before
        assert (row["draft"] is None) == (not row["drafted"])
        drafted = f"published {row['draft']}" if row["drafted"] else None
        assert row["published"] == (f"published title {row['title']}" if row["titled"] else drafted)
        assert max(calls.values(), default=0) <= 1


@node(output_name=("draft", "notes"))
def draft_with_notes(text: str) -> tuple[str, str]:
    CALLS["draft"] += 1
    return f"plain {text}", f"notes on {text}"


@node(output_name="draft")
def polish_notes(notes: str) -> str:
    CALLS["polish"] += 1
    return f"polished {notes}"


@ifelse(when_true="polish_notes", when_false=END)
def is_polished(polished: bool) -> bool:
    return polished


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["012345", "543210", "210534", "431025"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_gated_step_that_replaces_an_ungated_steps_column_gives_it_back_when_turned_off(store, enabled, order, runner):
    steps = _in_order([draft_with_notes, polish_notes, is_polished, publish_draft, choose_when_enabled, label], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=True, enabled=enabled)))

    for change in ({"polished": False}, {"text": "beta"}, {"polished": True}, {"station": "south"}):
        await _call(table.update("d1", **change))

        row = table.get("d1")
        assert row["draft"] == ("polished notes on " if row["polished"] else "plain ") + row["text"]
        assert row["published"] in ([f"published {row['draft']}"] if enabled and row["polished"] else [None, f"published {row['draft']}"])
        assert row["label"] == row["station"].upper()

    with pytest.raises(RuntimeError, match=r"rederive_row\(\)"):
        await _call(table.rederive("draft"))
    before = CALLS.copy()
    await _call(table.rederive("label"))
    assert CALLS - before == {"label": 1}
    await _call(table.rederive_row("d1"))
    assert table.get("d1")["draft"] == "polished notes on beta"


@node(output_name="draft", emit="drafted")
def draft_plainly(text: str) -> str:
    CALLS["draft"] += 1
    return f"plain {text}"


@node(output_name="draft", wait_for="drafted")
def polish_notes_of_text(text: str) -> str:
    CALLS["polish"] += 1
    return f"polished notes on {text}"


@node(output_name="outline")
def outline_notes(notes: str) -> str:
    CALLS["outline"] += 1
    return notes


@node(output_name=("draft", "remark"))
def polish_outline(outline: str) -> tuple[str, str]:
    CALLS["polish"] += 1
    return f"polished {outline}", f"remark on {outline}"


def _polish_gate(target):
    @ifelse(when_true=target, when_false=END)
    def is_polished(polished: bool) -> bool:
        CALLS["gate"] += 1
        return polished

    return is_polished


REPLACED = {
    "with notes": [draft_with_notes, polish_notes, _polish_gate("polish_notes")],
    "one output": [draft_plainly, polish_notes_of_text, _polish_gate("polish_notes_of_text")],
    "in two steps": [draft_with_notes, outline_notes, polish_outline, _polish_gate("outline_notes")],
}
replaced_drafts = pytest.mark.parametrize("drafting", REPLACED)
some_orders = pytest.mark.parametrize("order", ["01234567", "76543210", "21750364", "43160725"])


def _replaced_steps(drafting, order, *others):
    steps = [*REPLACED[drafting], *others]
    return [steps[int(place)] for place in order if int(place) < len(steps)]


def _expected_draft(row):
    return ("polished notes on " if row["polished"] else "plain ") + row["text"]


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("polished", [True, False])
@some_orders
@replaced_drafts
async def test_a_draft_that_a_gated_step_can_replace_stays_when_nothing_it_is_made_from_changed(store, drafting, order, polished, runner):
    steps = _replaced_steps(drafting, order, publish_placed, label)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=polished)))

    placed = {"publish": 1} if polished else {}
    for write, ran in (
        (lambda: table.rederive("label"), {"label": 1}),
        (lambda: table.rederive("published"), placed),
        (lambda: table.update("d1", station="south"), {"label": 1, **placed}),
    ):
        before = CALLS.copy()
        await _call(write())
        assert CALLS - before == ran
        row = table.get("d1")
        assert (row["draft"], row["label"]) == (_expected_draft(row), row["station"].upper())
        assert (row["published"] or "").startswith(f"{row['draft']} at {row['station']}" if polished else "")

    for change in ({"polished": not polished}, {"text": "beta"}, {"polished": polished}, {"text": "gamma", "station": "east"}):
        await _call(table.update("d1", **change))
        row = table.get("d1")
        assert (row["draft"], row["label"]) == (_expected_draft(row), row["station"].upper())


@pytest.mark.parametrize("polished", [True, False])
@some_orders
@replaced_drafts
async def test_a_changed_step_makes_a_replaced_draft_again(store, drafting, order, polished):
    steps = _replaced_steps(drafting, order, publish_draft, label)
    row = _approval_row(steps, polished=polished)
    await _table(store, *steps, runner=AsyncRunner()).insert(**row)

    @node(output_name=("draft", "notes"))
    def rewritten_with_notes(text: str) -> tuple[str, str]:
        return f"rewritten {text}", f"rewritten notes on {text}"

    @node(output_name="draft", emit="drafted")
    def rewritten_plainly(text: str) -> str:
        return f"rewritten {text}"

    changed = {"draft_with_notes": rewritten_with_notes, "draft_plainly": rewritten_plainly}
    steps = [changed[step.name].with_name(step.name) if step.name in changed else step for step in steps]
    table = _table(store, *steps, runner=AsyncRunner())
    assert not table.status().is_fresh
    await table.sync([row])

    polished_draft = "polished notes on alpha" if drafting == "one output" else "polished rewritten notes on alpha"
    assert table.get("d1")["draft"] == (polished_draft if polished else "rewritten alpha")
    await table.update("d1", polished=not polished)
    assert table.get("d1")["draft"] == ("rewritten alpha" if polished else polished_draft)


@some_orders
@replaced_drafts
async def test_an_unrelated_write_keeps_the_approval_of_a_replaced_draft(store, drafting, order):
    steps = _replaced_steps(drafting, order, approve_draft, publish, label)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, polished=True))
    drafted = {name: CALLS[name] for name in ("draft", "polish", "gate")}

    await table.update("d1", station="south")
    assert (table.get("d1")["label"], [waiting.pause.value.prompt for waiting in table.waiting()]) == ("SOUTH", ["polished notes on alpha"])
    asked = CALLS["approve"]

    await table.update("d1", approval="yes")
    await table.update("d1", station="east")
    await table.rederive("label")
    row = table.get("d1")
    assert (row["label"], row["approval"], row["published"], table.waiting()) == ("EAST", "yes", "polished notes on alpha: yes", ())
    assert ({name: CALLS[name] for name in drafted}, CALLS["approve"]) == (drafted, asked)

    receipt = await table.update("d1", approval="no", station="west", text="beta")
    assert (receipt.status, receipt.pause.value.prompt, table.get("d1")["approval"]) == (RowStatus.WAITING, "polished notes on beta", None)


@node(output_name="extra")
def make_extra(text: str) -> str | None:
    CALLS["extra"] += 1
    return None if text == "nothing" else f"extra {text}"


@node(output_name="hint")
def make_hint(text: str) -> str:
    return text


@node(output_name="extra")
def make_extra_of_hint(hint: str) -> str:
    return f"extra {hint}"


@route(targets=["make_hint", "make_extra_of_hint"], multi_target=True)
def choose_hint(enabled: bool) -> list[str]:
    return ["make_hint", "make_extra_of_hint"] if enabled else []


@ifelse(when_true="make_extra", when_false=END)
def has_text(text: str) -> bool:
    return bool(text)


@node(output_name="note")
def note_extra(station: str, extra: str | None = "no extra") -> str:
    CALLS["note"] += 1
    return f"{station}: {extra}"


@node(output_name=("draft", "remark"))
def polish_with_remark(notes: str) -> tuple[str, str]:
    return f"polished {notes}", f"remark on {notes}"


@node(output_name="note")
def note_remark(station: str, remark: str | None = "no remark") -> str:
    CALLS["note"] += 1
    return f"{station}: {remark}"


OPTIONAL_EXTRAS = {
    "behind a gate": [make_extra, _gate("make_extra", END), note_extra],
    "behind two gates": [make_extra, has_text, _gate("has_text", END), note_extra],
    "in two steps": [make_hint, make_extra_of_hint, choose_hint, note_extra],
}


async def _assert_only_note_runs(table, value, *, makers=None):
    for write in (lambda: table.update("d1", station="south"), lambda: table.rederive("note")):
        before = CALLS.copy()
        await _call(write())
        assert (table.get("d1")["note"], CALLS - before, table.status().is_fresh) == (f"south: {value}", {"note": 1, **(makers or {})}, True)
    row = table.get("d1")
    sources = {name: row[name] for name in ("doc_id", "text", "station", "enabled", "polished", "wanted") if name in row}
    before = CALLS.copy()
    receipt = await _call(table.sync([sources]))
    assert ([written.outcome for written in receipt.receipts], CALLS) == ([WriteOutcome.SKIPPED], before)


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("extra", OPTIONAL_EXTRAS)
@some_orders
async def test_a_step_that_runs_alone_takes_its_default_for_a_turned_off_output(store, order, extra, runner):
    steps = _replaced_steps("with notes", order, *OPTIONAL_EXTRAS[extra])
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=True, enabled=False)))

    await _assert_only_note_runs(table, "no extra")
    for enabled in (True, False):
        await _call(table.update("d1", enabled=enabled))
        assert table.get("d1")["note"] == ("south: extra alpha" if enabled else "south: no extra")


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@some_orders
async def test_a_step_that_runs_alone_takes_its_default_for_what_only_the_turned_off_replacement_returns(store, order, runner):
    steps = [draft_with_notes, polish_with_remark, _polish_gate("polish_with_remark"), note_remark]
    steps = [steps[int(place)] for place in order if int(place) < len(steps)]
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=False)))

    await _assert_only_note_runs(table, "no remark")


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("makers", [[make_extra, _gate("make_extra", END)], [make_extra]], ids=["gated", "not gated"])
@some_orders
async def test_a_step_that_runs_alone_gets_the_none_that_a_step_returned(store, order, makers, runner):
    steps = _replaced_steps("with notes", order, *makers, note_extra)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=True, text="nothing")))

    await _assert_only_note_runs(table, None, makers={"extra": 1})


@ifelse(when_true="make_extra", when_false=END)
def is_wanted(wanted: str) -> bool:
    return wanted == "yes"


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("drafting", [[], REPLACED["with notes"]], ids=["alone", "beside a replaced draft"])
@pytest.mark.parametrize("order", [1, -1], ids=["in order", "reversed"])
async def test_a_step_takes_its_default_for_what_a_gate_in_a_nested_graph_turned_off(store, order, drafting, runner):
    nested = Graph([make_extra, is_wanted], name="nested").select("extra").as_node()
    steps = [*drafting, nested, note_extra][::order]
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=True, wanted="no")))

    for change in ({"station": "south"}, {"wanted": "yes"}, {"wanted": "no"}, {"wanted": "yes", "text": "nothing"}, {"station": "east"}):
        await _call(table.update("d1", **change))
        row = table.get("d1")
        made = None if row["text"] == "nothing" else f"extra {row['text']}"
        assert row["note"] == f"{row['station']}: {made if row['wanted'] == 'yes' else 'no extra'}"


@node(output_name="extra")
def make_extra_with_hint(text: str, hint: str = "no hint") -> str | None:
    CALLS["extra"] += 1
    return None if text == "nothing" else f"extra {text}, {hint}"


NESTED_EXTRAS = {
    "turned off inside": ([is_wanted], {"wanted": "no"}, "no extra", {}),
    "turned on inside": ([is_wanted], {"wanted": "yes"}, "extra alpha, no hint", {}),
    "returned None behind a gate": ([is_wanted], {"wanted": "yes", "text": "nothing"}, None, {"extra": 1}),
    "returned None with no gate": ([], {"text": "nothing"}, None, {"extra": 1}),
}


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("polished", [True, False])
@pytest.mark.parametrize("extra", NESTED_EXTRAS)
@some_orders
async def test_a_nested_graph_after_a_turned_off_step_passes_on_only_what_it_returned(store, order, extra, polished, runner):
    gates, row, value, makers = NESTED_EXTRAS[extra]
    nested = Graph([make_extra_with_hint.with_name("make_extra"), *gates], name="nested").select("extra").as_node()
    steps = _replaced_steps("with notes", order, make_hint, _gate("make_hint", END), nested, note_extra)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=polished, enabled=False, **row)))

    await _assert_only_note_runs(table, value, makers=makers)


@node(output_name=("draft", "notes"))
def draft_cleaned_with_notes(cleaned: str) -> tuple[str, str]:
    CALLS["draft"] += 1
    return f"plain {cleaned}", f"notes on {cleaned}"


@pytest.mark.parametrize("polished", [True, False])
@some_orders
async def test_rederive_of_a_step_before_a_replaced_draft_refuses_only_when_the_draft_changes(store, polished, order):
    drafting = [clean_text, draft_cleaned_with_notes, polish_notes, _polish_gate("polish_notes"), label]
    steps = [drafting[int(place)] for place in order if int(place) < len(drafting)]
    await _table(store, *steps, runner=AsyncRunner()).insert(**_approval_row(steps, polished=polished))
    before = CALLS.copy()

    await _table(store, *steps, runner=AsyncRunner()).rederive("cleaned")
    assert before == CALLS

    @node(output_name="cleaned")
    def clean_loudly(text: str) -> str:
        return text.upper()

    steps = [clean_loudly.with_name("clean_text") if step.name == "clean_text" else step for step in steps]
    with pytest.raises(RuntimeError, match=r"rederive_row\(\)"):
        await _table(store, *steps, runner=AsyncRunner()).rederive("cleaned")
    assert before == CALLS


@node(output_name="items")
def split_text(text: str) -> dict[str, dict]:
    CALLS["items"] += 1
    return {"i0": {"body": f"all of {text}"}}


@ifelse(when_true="split_text", when_false="split_items")
def is_whole(whole: bool) -> bool:
    return whole


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["012345", "543210", "231054", "340512"])
async def test_a_dict_that_another_gates_step_also_makes_follows_a_turned_off_draft(store, order, runner):
    steps = _in_order([is_drafted, write_draft, is_whole, split_text, split_items, SHOUTS], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, whole=False)))

    for change in ({"drafted": False}, {"whole": True}, {"whole": False}, {"drafted": True}, {"text": "beta"}):
        await _call(table.update("d1", **change))

        row = table.get("d1")
        body = f"all of {row['text']}" if row["whole"] else row["draft"]
        assert _loud(table) == ({"i0": body.upper()} if body else {})


@node(output_name="notice", wait_for="report")
def notify(title: str) -> str:
    CALLS["notify"] += 1
    return f"notice of {title}"


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["01234567", "76543210", "61702534", "57310462"])
@pytest.mark.parametrize("gated", [True, False])
async def test_a_step_outside_the_gates_waits_for_another_step(store, gated, order, runner):
    steps = [notify, report_metadata, write_draft, label, *([rewrite_draft, is_first_version, publish_draft, choose_when_enabled] * gated)]
    steps = [steps[int(place)] for place in order if int(place) < len(steps)]
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, metadata="m1", title="t1", enabled=False)))

    await _call(table.update("d1", title="t2"))
    assert (table.get("d1")["notice"], table.get("d1")["report"]) == ("notice of t2", "report m1")

    with pytest.raises(RuntimeError, match=r"rederive_row\(\)"):
        await _call(table.rederive("notice"))

    before = CALLS.copy()
    await _call(table.update("d1", metadata="m2"))
    await _call(table.rederive("report"))
    assert (table.get("d1")["report"], table.get("d1")["notice"]) == ("report m2", "notice of t2")
    assert ((CALLS - before)["report"], (CALLS - before)["notify"]) == (2, 0)


@node(output_name="draft")
def draft_cleaned(cleaned: str) -> str:
    CALLS["draft"] += 1
    return f"draft of {cleaned}"


@node(output_name="notice", wait_for="published")
def announce_draft(draft: str) -> str:
    assert CALLS["publish"] > CALLS["notify"]
    CALLS["notify"] += 1
    return f"notice of {draft}"


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("order", ["01234", "43210", "31402", "24013"])
async def test_a_step_that_waits_runs_only_when_the_draft_it_reads_changed(store, order, runner):
    steps = _in_order([clean_text, draft_cleaned, publish_draft, announce_draft, label], order)
    table = _table(store, *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps)))

    for write, ran in (
        (lambda: table.rederive("draft"), {"draft": 1}),
        (lambda: table.update("d1", text="alpha "), {}),
        (lambda: table.update("d1", text="beta"), {"draft": 1, "publish": 1, "notify": 1}),
    ):
        before = CALLS.copy()
        await _call(write())
        row = table.get("d1")
        assert (CALLS - before, row["notice"], row["published"]) == (ran, f"notice of {row['draft']}", f"published {row['draft']}")
        assert row["draft"] == f"draft of {row['text'].strip()}"

    with pytest.raises(RuntimeError, match=r"rederive_row\(\)"):
        await _call(table.rederive("notice"))


@pytest.mark.parametrize("order", ["01234", "12034", "13042", "42130"])
async def test_a_step_that_runs_again_with_its_gate_replaces_what_the_row_kept_from_before(store, order):
    steps = [[is_first_version, write_draft, rewrite_draft, publish_draft, label][int(place)] for place in order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))

    for station in ("south", "east"):
        await table.update("d1", station=station)
        row = table.get("d1")
        assert (row["published"], row["label"]) == (f"published {row['draft']}", station.upper())


@pytest.mark.parametrize("order", ["0123", "1230", "1023", "3210"])
async def test_a_gate_that_turns_a_draft_off_clears_what_was_made_from_it_in_any_order(store, order):
    steps = [[is_drafted, write_draft, approve_draft, publish][int(place)] for place in order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps))
    await table.update("d1", approval="yes")

    await table.update("d1", drafted=False)
    assert (table.get("d1")["draft"], table.get("d1")["published"], table.waiting()) == (None, None, ())

    await table.update("d1", drafted=True)
    assert [waiting.pause.value.prompt for waiting in table.waiting()] == [table.get("d1")["draft"]] == ["draft v2"]


@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_a_gate_keeps_the_first_answer_while_the_row_waits_for_the_second(store, order):
    @interrupt(answer_name="second")
    def ask_second(approval: str) -> Approval:
        return Approval(prompt=f"after {approval}")

    @node(output_name="published")
    def publish_both(draft: str, approval: str, second: str) -> str:
        return f"{draft}: {approval}, {second}"

    others = [write_draft, approve_draft, ask_second, publish_both]
    table = _table(store, choose_both, *([label, *others] if order == "label first" else [*others, label]), runner=AsyncRunner())
    await table.insert(**_approval_row([]))
    await table.update("d1", approval="yes")

    for station in ("south", "east"):
        receipt = await table.update("d1", station=station)
        assert (receipt.pause.value.prompt, table.get("d1")["approval"], CALLS["approve"]) == ("after yes", "yes", 1)

    await table.update("d1", second="sure")
    assert table.get("d1")["published"] == "draft v1: yes, sure"


@node(output_name="quote")
def quote_text(text: str) -> str:
    return f"quote of {text}"


@node(output_name="quote")
def quote_station(station: str) -> str:
    return f"quote of {station}"


@ifelse(when_true="quote_text", when_false="quote_station")
def is_quoted(quoted: bool) -> bool:
    return quoted


@node(output_name="headline")
def headline_text(text: str) -> str:
    return f"headline of {text}"


@node(output_name="headline")
def headline_station(station: str) -> str:
    return f"headline of {station}"


@ifelse(when_true="headline_text", when_false="headline_station")
def is_headlined(headlined: bool) -> bool:
    return headlined


BESIDE_A_QUESTION = {
    "a step with no gate": [make_title],
    "a gate": [is_quoted, quote_text, quote_station],
    "two gates": [is_quoted, quote_text, quote_station, is_headlined, headline_text, headline_station],
}


def _made_beside(row, steps):
    made = {
        "title": row["text"].title(),
        "quote": f"quote of {row['text'] if row.get('quoted') else row['station']}",
        "headline": f"headline of {row['text']}",
    }
    return {name: made[name] for step in steps if not step.is_gate for name in step.data_outputs}


@pytest.mark.parametrize("change", [{}, {"quoted": False}], ids=["same branch", "other branch"])
@pytest.mark.parametrize("beside", BESIDE_A_QUESTION)
@pytest.mark.parametrize("order", ["question first", "question last", "reversed"])
async def test_a_question_that_is_asked_again_keeps_what_the_steps_beside_it_made(store, beside, change, order):
    asking, others = [clean_text, write_cleaned_draft, approve_draft], BESIDE_A_QUESTION[beside]
    steps = {"question first": [*asking, *others], "question last": [*others, *asking], "reversed": [*asking, *others][::-1]}[order]
    flags = {name: True for name in ("quoted", "headlined") if any(name in step.inputs for step in others)}
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north", **flags)
    await table.update("d1", approval="yes")

    receipt = await table.update("d1", text="two", **{name: value for name, value in change.items() if name in flags})
    waiting = table.get("d1")
    made = _made_beside(waiting, others)
    assert (receipt.pause.value.prompt, waiting["draft"], waiting["approval"]) == ("draft v2", "draft v2", None)
    assert made.items() <= waiting.items()

    receipt = await table.update("d1", approval="yes again")
    row = table.get("d1")
    assert (receipt.status, row["draft"], row["approval"]) == (RowStatus.COMPLETE, "draft v2", "yes again")
    assert made.items() <= row.items()
    assert table.status().is_fresh


@pytest.mark.parametrize("order", ["01234", "43210", "34012"])
async def test_a_gate_that_reads_the_answer_waits_for_it_beside_another_gate(store, order):
    @ifelse(when_true="publish_draft", when_false="publish_station")
    def is_approved(approval: str) -> bool:
        CALLS["approved"] += 1
        return approval == "yes"

    @node(output_name="published")
    def publish_station(station: str) -> str:
        return f"nothing from {station}"

    steps = _in_order([write_draft, approve_draft, is_approved, publish_draft, publish_station], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north")
    await table.update("d1", approval="yes")
    assert table.get("d1")["published"] == "published draft v1"
    CALLS["approved"] = 0

    await table.update("d1", text="two")
    assert (len(table.waiting()), CALLS["approved"], table.get("d1")["published"]) == (1, 0, None)

    await table.update("d1", approval="no")
    assert (table.get("d1")["published"], CALLS["approved"]) == ("nothing from north", 1)


@pytest.mark.parametrize("order", ["01234", "43210", "24013"])
async def test_a_gate_that_asks_nothing_keeps_its_step_beside_a_question_that_is_asked_again(store, order):
    @interrupt(answer_name="wording")
    def ask_wording(text: str) -> Approval:
        return Approval(prompt=text)

    @ifelse(when_true="ask_wording", when_false="make_title")
    def is_worded(worded: bool) -> bool:
        return worded

    table = _table(store, *_in_order([write_draft, approve_draft, is_worded, ask_wording, make_title], order), runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", worded=False)
    await table.update("d1", approval="yes")

    receipt = await table.update("d1", text="two")
    assert (receipt.pause.response_key, table.get("d1")["title"]) == ("approval", "Two")

    await table.update("d1", approval="yes again")
    assert (table.get("d1")["title"], table.get("d1")["approval"], table.waiting()) == ("Two", "yes again", ())


@interrupt(answer_name="wording")
def ask_wording(text: str) -> Approval:
    return Approval(prompt=text)


@ifelse(when_true="ask_wording", when_false=END)
def is_worded(worded: bool) -> bool:
    return worded


@pytest.mark.parametrize("order", ["012345", "543210", "453012"])
@pytest.mark.parametrize(
    ("first", "change", "published"),
    [
        ({"worded": True, "approval": "yes", "wording": "short"}, {"text": "two", "approval": "mine"}, "draft v2: mine: 0"),
        ({"worded": False, "approval": "yes"}, {"text": "two", "approval": "mine", "worded": True}, "draft v2: mine: 0"),
        ({"worded": True, "approval": "yes", "wording": "short"}, {"text": "one "}, "draft v1: yes: 0"),
        ({"worded": False}, {"text": "one ", "approval": "mine", "worded": True}, "draft v1: mine: 0"),
    ],
    ids=["new answer", "gate turns on", "stored answer", "reply to an unchanged draft"],
)
async def test_an_answer_the_row_takes_is_kept_when_a_gated_question_beside_it_asks(store, first, change, published, order):
    steps = _in_order([clean_text, write_cleaned_draft, approve_draft, publish_counted, is_worded, ask_wording], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", **first)

    receipt = await table.update("d1", **change)
    assert (receipt.pause.response_key, table.get("d1")["published"]) == ("wording", published)

    receipt = await table.update("d1", wording="long")
    row = table.get("d1")
    assert (receipt.status, row["published"], row["approval"], row["wording"]) == (
        RowStatus.COMPLETE,
        published,
        change.get("approval", "yes"),
        "long",
    )
    assert table.status().is_fresh


@pytest.mark.parametrize("order", ["012345", "543210", "450123"])
async def test_a_gate_that_reads_an_answer_the_row_takes_runs_before_another_gates_question(store, order):
    @ifelse(when_true="publish_draft", when_false=END)
    def is_approved(approval: str) -> bool:
        return approval != "no"

    steps = _in_order([write_draft, approve_draft, is_approved, publish_draft, is_worded, ask_wording], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", worded=True, approval="yes", wording="short")

    receipt = await table.update("d1", text="two", approval="mine")
    assert (receipt.pause.response_key, table.get("d1")["published"]) == ("wording", "published draft v2")

    await table.update("d1", wording="long")
    row = table.get("d1")
    assert (row["approval"], row["published"], row["wording"], table.waiting()) == ("mine", "published draft v2", "long", ())


@pytest.mark.parametrize("order", ["012345", "543210", "345012"])
async def test_a_reply_to_a_draft_that_changed_is_asked_again_after_the_gate_beside_it(store, order):
    steps = _in_order([clean_text, write_cleaned_draft, approve_draft, is_quoted, quote_text, quote_station], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north", quoted=True)

    receipt = await table.update("d1", text="two", approval="old")
    row = table.get("d1")
    assert (receipt.pause.value.prompt, row["approval"], row["quote"]) == ("draft v2", None, "quote of two")

    await table.update("d1", approval="new")
    row = table.get("d1")
    assert (row["approval"], row["quote"], table.waiting()) == ("new", "quote of two", ())


@interrupt(answer_name="place")
def ask_place(station: str) -> Approval:
    return Approval(prompt=station)


@node(output_name="placed")
def use_place(place: str) -> str:
    return f"placed {place}"


@node(output_name="worded_text")
def use_wording(wording: str) -> str:
    return f"worded {wording}"


@pytest.mark.parametrize("order", ["0123456", "6543210"])
@pytest.mark.parametrize("change", [{"station": "south"}, {"station": "south", "text": "gamma"}], ids=["one source", "with the list"])
async def test_a_reply_does_not_count_when_its_question_reads_a_source_that_changed(store, change, order):
    steps = _in_order([ask_place, use_place, make_title, produce_items, SHOUTS, take_opening, summarize_doc], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha|beta", station="north", metadata="m")

    receipt = await table.update("d1", place="yes to north", **change)
    row = table.get("d1")
    assert (receipt.status, receipt.pause.value.prompt, row["place"], row["placed"]) == (RowStatus.WAITING, "south", None, None)

    receipt = await table.update("d1", place="yes to south")
    assert (receipt.status, table.get("d1")["placed"]) == (RowStatus.COMPLETE, "placed yes to south")


async def test_a_reply_to_the_second_open_question_does_not_count_when_its_source_changed(store):
    table = _table(store, write_draft, approve_draft, publish, ask_place, use_place, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north", approval="yes", place="here")
    asked = (await table.update("d1", text="two", station="south")).pause.response_key
    other, source = ("place", "station") if asked == "approval" else ("approval", "text")

    await table.update("d1", **{other: "old", source: "newer"})
    row = table.get("d1")
    assert (row["place"], row["placed"], row["approval"], row["published"]) == (None, None, None, None)


@pytest.mark.parametrize("change", [{"text": "two"}, {"station": "north", "text": "two"}], ids=["another source", "the same value"])
async def test_a_reply_counts_while_the_sources_of_its_question_stay(store, change):
    table = _table(store, ask_place, use_place, make_title, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north")

    assert (await table.update("d1", place="yes", **change)).status is RowStatus.COMPLETE
    assert (table.get("d1")["placed"], table.get("d1")["title"]) == ("placed yes", "Two")

    await table.insert(doc_id="d2", text="one", station="north", place="known")
    assert table.get("d2")["placed"] == "placed known"


@pytest.mark.parametrize("order", ["0123", "3210"])
@pytest.mark.parametrize(
    ("first", "writes"),
    [
        ({"worded": True}, [{"wording": "late", "worded": False}]),
        ({"worded": True}, [{"wording": "late", "worded": False, "text": "two"}]),
        ({"worded": False}, [{"wording": "late"}]),
        ({"worded": False}, [{"wording": "late", "text": "two"}]),
        ({"worded": False, "wording": "early"}, [{"wording": "late"}]),
        ({"worded": True, "wording": "early"}, [{"worded": False}]),
        ({"worded": True, "wording": "early"}, [{"worded": False}, {"wording": "late"}]),
    ],
    ids=["closes", "closes with a source", "closed", "closed with a source", "closed from the start", "stored answer", "after it closed"],
)
async def test_an_answer_to_a_question_that_a_gate_turned_off_makes_nothing(store, first, writes, order):
    table = _table(store, *_in_order([is_worded, ask_wording, use_wording, make_title], order), runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", **first)
    for write in writes:
        assert (await table.update("d1", **write)).status is RowStatus.COMPLETE
    row = table.get("d1")
    assert (row["worded_text"], row["title"]) == (None, row["text"].title())
    assert row["wording"] is None or "wording" not in writes[-1]

    await table.rederive_row("d1")
    row = table.get("d1")
    assert (row["wording"], row["worded_text"], row["title"]) == (None, None, row["text"].title())

    assert (await table.update("d1", worded=True)).pause.response_key == "wording"
    await table.update("d1", wording="yes")
    assert (table.get("d1")["worded_text"], table.waiting()) == ("worded yes", ())


@interrupt(answer_name="reply")
def ask_reply(text: str) -> Approval:
    return Approval(prompt=text)


@node(output_name="said")
def say(reply: str) -> str:
    return f"said {reply}"


@route(targets=["ask_reply", END])
def is_over(said: str) -> str:
    return END if "bye" in said else "ask_reply"


@node(output_name="version")
def revise(text: str, verdict: str = "") -> str:
    return f"{text} {verdict}"


@interrupt(answer_name="verdict")
def judge(version: str) -> Approval:
    return Approval(prompt=version)


@route(targets=["revise", END])
def is_good(verdict: str = "") -> str:
    return "revise" if verdict.startswith("no") else END


@node(output_name="said")
def conclude(verdict: str = "") -> str:
    return f"said {verdict}"


@ifelse(when_true="confirm", when_false=END)
def is_risky(said: str) -> bool:
    return "risky" in said


@interrupt(answer_name="sure")
def confirm(said: str) -> Approval:
    return Approval(prompt=said)


@node(output_name="confirmed")
def use_sure(sure: str) -> str:
    return f"confirmed {sure}"


@ifelse(when_true="confirm_title", when_false=END)
def is_risky_title(title: str) -> bool:
    return title == "Risky"


@interrupt(answer_name="sure")
def confirm_title(title: str) -> Approval:
    return Approval(prompt=title)


@ifelse(when_true="confirm_version", when_false=END)
def is_risky_version(version: str) -> bool:
    return "risky" in version


@interrupt(answer_name="sure")
def confirm_version(version: str) -> Approval:
    return Approval(prompt=version)


LOOPS = {
    "question first": ([ask_reply, say, is_over], "ask_reply", "reply"),
    "step first": ([revise, judge, is_good, conclude], "revise", "verdict"),
}


def _loop_table(store, loop, *after, order=1):
    steps, entrypoint, answer = LOOPS[loop]
    return _table(store, *[*steps, *after][::order], runner=AsyncRunner(), entrypoint=entrypoint), answer


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("loop", LOOPS)
@pytest.mark.parametrize("text", [None, "one", "two"], ids=["derived again", "same source", "new source"])
async def test_an_answer_in_a_loop_that_ended_still_counts(store, loop, text, order):
    table, answer = _loop_table(store, loop, order=order)
    await table.insert(doc_id="d1", text="one", **{answer: "bye"})
    expected = "bye" if text is None else "bye now"

    receipt = await (table.rederive_row("d1") if text is None else table.update("d1", text=text, **{answer: expected}))

    row = table.get("d1")
    assert (receipt.status, row[answer], row["said"], row["text"]) == (RowStatus.COMPLETE, expected, f"said {expected}", text or "one")


async def test_an_answer_alone_to_the_question_that_starts_a_loop_leaves_the_row_as_it_was(store):
    table, _ = _loop_table(store, "question first")
    await table.insert(doc_id="d1", text="one", reply="bye")

    with pytest.raises(GraphConfigError, match="entrypoint"):
        await table.update("d1", reply="bye now")

    assert (table.get("d1")["reply"], table.get("d1")["said"], table.waiting()) == ("bye", "said bye", ())


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("gates", [[], [is_risky]], ids=["no gate", "open gate"])
@pytest.mark.parametrize("loop", LOOPS)
async def test_an_answer_to_a_question_after_a_loop_still_counts(store, loop, gates, order):
    table, answer = _loop_table(store, loop, *gates, confirm, use_sure, order=order)
    await table.insert(doc_id="d1", text="one", sure="yes", **{answer: "bye risky"})

    await table.rederive_row("d1")
    row = table.get("d1")
    assert (row[answer], row["sure"], row["confirmed"], table.waiting()) == ("bye risky", "yes", "confirmed yes", ())

    await table.update("d1", sure="certain")
    row = table.get("d1")
    assert (row[answer], row["sure"], row["confirmed"], table.waiting()) == ("bye risky", "certain", "confirmed certain", ())


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("early", [{}, {"sure": "early"}], ids=["never answered", "answered early"])
@pytest.mark.parametrize("late", [None, {}, {"text": "two"}], ids=["derived again", "answer", "answer with a source"])
@pytest.mark.parametrize("loop", LOOPS)
async def test_a_closed_gate_after_a_loop_takes_no_answer_and_keeps_those_of_the_loop(store, loop, late, early, order):
    table, answer = _loop_table(store, loop, is_risky, confirm, use_sure, order=order)
    await table.insert(doc_id="d1", text="one", **{answer: "bye"}, **early)

    if late is None:
        await table.rederive_row("d1")
    else:
        await table.update("d1", sure="late", **late, **({answer: "bye"} if late else {}))

    row = table.get("d1")
    assert (row[answer], row["said"], row.get("sure"), row["confirmed"], table.waiting()) == ("bye", "said bye", None, None, ())


@node(output_name="clean")
def polish(text: str, clean: str = "") -> str:
    CALLS["polish"] += 1
    return f"clean {text}"


@route(targets=["polish", END])
def is_clean(clean: str = "") -> str:
    return END if clean.startswith("clean") else "polish"


@interrupt(answer_name="approval")
def approve_clean(clean: str = "") -> Approval:
    return Approval(prompt=clean)


@node(output_name="published")
def publish_clean(approval: str, clean: str = "") -> str:
    return f"{clean}: {approval}"


@ifelse(when_true="confirm_text", when_false=END)
def is_flagged(flag: bool, clean: str = "") -> bool:
    return flag


@ifelse(when_true="confirm_text", when_false=END)
def is_risky_clean(clean: str = "") -> bool:
    return "risky" in clean


@interrupt(answer_name="sure")
def confirm_text(text: str) -> Approval:
    return Approval(prompt=text)


@node(output_name="summary")
def summarize(published: str, confirmed: str = "unconfirmed") -> str:
    return f"{published}, {confirmed}"


@node(output_name="draft")
def draft_clean(clean: str = "") -> str:
    return f"draft of {clean}"


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("approval", [{}, {"approval": "new"}], ids=["alone", "with another answer"])
@pytest.mark.parametrize("early", [{}, {"sure": "early"}], ids=["never answered", "answered early"])
@pytest.mark.parametrize(("gate", "flag"), [(is_flagged, {"flag": False}), (is_risky_clean, {})], ids=["source", "loop"])
async def test_a_refused_answer_keeps_the_other_answers_of_a_row_with_a_loop(store, gate, flag, early, approval, order):
    steps = [polish, is_clean, approve_clean, publish_clean, gate, confirm_text, use_sure, summarize]
    table = _table(store, *steps[::order], runner=AsyncRunner(), entrypoint="polish")
    await table.insert(doc_id="d1", text="one", approval="first", **flag, **early)
    await table.update("d1", approval="ok")
    polished = CALLS["polish"]

    receipt = await table.update("d1", sure="late", **approval)

    row, expected = table.get("d1"), approval.get("approval", "ok")
    assert (receipt.status, row["approval"], row["published"]) == (RowStatus.COMPLETE, expected, f"clean one: {expected}")
    assert (row["sure"], row["confirmed"], row["summary"]) == (None, None, f"clean one: {expected}, unconfirmed")
    assert (CALLS["polish"], table.waiting()) == (polished, ())


@pytest.mark.parametrize("order", [1, -1])
async def test_a_refused_answer_leaves_a_row_with_a_loop_waiting_for_its_open_question(store, order):
    steps = [polish, is_clean, draft_clean, approve_draft, publish, is_flagged, confirm_text, use_sure]
    table = _table(store, *steps[::order], runner=AsyncRunner(), entrypoint="polish")
    await table.insert(doc_id="d1", text="one", flag=False)
    polished = CALLS["polish"]

    receipt = await table.update("d1", sure="late")
    row = table.get("d1")
    assert (receipt.status, receipt.pause.response_key, row["draft"]) == (RowStatus.WAITING, "approval", "draft of clean one")
    assert (row["sure"], row["confirmed"], len(table.waiting()), CALLS["polish"]) == (None, None, 1, polished)

    receipt = await table.update("d1", sure="late", approval="yes")
    row = table.get("d1")
    assert (receipt.status, row["approval"], row["published"]) == (RowStatus.COMPLETE, "yes", "draft of clean one: yes")
    assert (row["sure"], row["confirmed"], table.waiting(), CALLS["polish"]) == (None, None, (), polished)


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize("early", [True, False], ids=["answered early", "closed after the answer"])
async def test_a_source_that_opens_a_gate_after_a_loop_keeps_the_stored_answer(store, early, order):
    table = _table(store, *[polish, is_clean, is_risky_clean, confirm_text, use_sure][::order], runner=AsyncRunner(), entrypoint="polish")
    await table.insert(doc_id="d1", text="one" if early else "risky", sure="yes")
    if not early:
        await table.update("d1", text="one")
    assert table.get("d1")["sure"] == "yes"

    receipt = await table.rederive_row("d1", text="risky two")
    row = table.get("d1")
    assert (receipt.status, row["clean"], row["sure"], row["confirmed"]) == (RowStatus.COMPLETE, "clean risky two", "yes", "confirmed yes")

    await table.update("d1", text="one")
    await table.rederive_row("d1", text="one")
    assert (table.get("d1")["sure"], table.get("d1")["confirmed"]) == (None, None)


@pytest.mark.parametrize("order", [1, -1])
async def test_a_source_that_opens_a_gate_after_a_loop_with_a_question_keeps_both_answers(store, order):
    steps = [revise, judge, is_good, is_risky_version, confirm_version, use_sure]
    table = _table(store, *steps[::order], runner=AsyncRunner(), entrypoint="revise")
    await table.insert(doc_id="d1", text="one", verdict="bye", sure="early")

    await table.rederive_row("d1", text="risky")

    row = table.get("d1")
    assert (row["version"], row["verdict"], row["sure"], row["confirmed"]) == ("risky bye", "bye", "early", "confirmed early")


async def test_a_closed_gate_that_reads_a_column_takes_no_answer(store):
    table = _table(store, make_title, is_risky_title, confirm_title, use_sure, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one")

    await table.update("d1", sure="late")
    assert (table.get("d1")["sure"], table.get("d1")["confirmed"]) == (None, None)

    assert (await table.update("d1", text="risky")).pause.response_key == "sure"
    await table.update("d1", sure="yes")
    assert (table.get("d1")["sure"], table.get("d1")["confirmed"]) == ("yes", "confirmed yes")


@pytest.mark.parametrize("order", ["01234567", "76543210", "45670123"])
@pytest.mark.parametrize("worded", [True, False])
async def test_a_question_asks_before_a_gated_one_and_keeps_the_gate_whose_step_it_shares(store, worded, order):
    @node(output_name="joined")
    def join_quote(approval: str, quote: str = "nothing") -> str:
        return f"{quote}: {approval}"

    steps = [write_draft, approve_draft, is_worded, ask_wording, is_quoted, quote_text, quote_station, join_quote]
    table = _table(store, *_in_order(steps, order), runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north", worded=True, quoted=True, approval="yes", wording="short")

    receipt = await table.update("d1", text="two", quoted=False, worded=worded)
    row = table.get("d1")
    assert (receipt.pause.response_key, receipt.pause.value.prompt) == ("approval", "draft v2")
    assert (row["quote"], row["joined"], row["approval"]) == ("quote of north", None, None)

    await table.update("d1", approval="sure")
    assert (table.get("d1")["quote"], table.get("d1")["joined"]) == ("quote of north", "quote of north: sure")


@pytest.mark.parametrize("order", ["01234", "23014"])
async def test_two_questions_that_ask_again_keep_their_order(store, order):
    steps = _in_order([ask_place, use_place, ask_wording, use_wording, make_title], order)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="one", station="north", place="here", wording="short")

    receipt = await table.update("d1", text="two", station="south")
    assert (receipt.pause.response_key, table.get("d1")["title"]) == ("place" if order[0] == "0" else "wording", "Two")


@pytest.mark.parametrize("order", ["012345", "543210", "240513"])
async def test_a_gate_inside_another_gates_slice_leaves_the_steps_outside_both_alone(store, order):
    @ifelse(when_true="label", when_false="is_first_version")
    def is_enabled(enabled: bool) -> bool:
        return enabled

    @node(output_name="title")
    def title_of(metadata: str) -> str:
        CALLS["title"] += 1
        return f"{metadata} v{CALLS['title']}"

    steps = [[is_enabled, is_first_version, write_draft, rewrite_draft, label, title_of][int(place)] for place in order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, enabled=False, metadata="report"))
    before = CALLS.copy()

    await table.update("d1", text="beta")
    row, calls = table.get("d1"), CALLS - before
    assert (row["draft"], row["label"], row["title"], calls) == ("draft v2", None, "report v1", {"draft": 1})

    await table.update("d1", enabled=True)
    await table.update("d1", text="gamma")
    row = table.get("d1")
    assert (row["draft"], row["label"], row["title"], CALLS["draft"]) == (None, "NORTH", "report v1", 2)


@pytest.mark.parametrize("order", ["label first", "label last"])
async def test_a_row_whose_question_was_never_asked_runs_each_step_once(store, order):
    table = _table(store, *_approval_steps("ifelse", order, [write_draft]), runner=AsyncRunner())
    await table.insert(**_approval_row([], enabled=False))
    before = CALLS.copy()

    await table.update("d1", text="beta")

    row = table.get("d1")
    assert (row["draft"], row["published"], row["label"], (CALLS - before)["draft"]) == ("draft v2", None, "NORTH", 1)


async def test_an_answer_with_a_new_source_counts_when_the_draft_comes_out_the_same(store):
    @node(output_name="draft")
    def trim(text: str) -> str:
        return text.strip()

    table = _table(store, trim, approve_draft, publish, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha", station="north")

    assert (await table.update("d1", approval="yes", text="alpha ")).status is RowStatus.COMPLETE
    assert table.get("d1")["published"] == "alpha: yes"


async def test_an_answer_that_arrives_with_a_new_source_is_for_the_draft_the_row_showed(store):
    table = _table(store, write_draft, approve_draft, publish, label, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha", station="north")

    receipt = await table.update("d1", approval="yes", text="beta")

    assert (receipt.status, receipt.pause.value.prompt, table.get("d1")["approval"]) == (RowStatus.WAITING, "draft v2", None)


@node(output_name=("draft", "notes"))
def write_draft_with_notes(text: str) -> tuple[str, str]:
    CALLS["draft"] += 1
    if text == "broken":
        raise ValueError("no draft")
    return f"draft v{CALLS['draft']}", f"notes v{CALLS['draft']}"


@node(output_name=("items", "draft"))
def write_draft_with_items(text: str) -> tuple[dict[str, dict], str]:
    CALLS["draft"] += 1
    if text == "broken":
        raise ValueError("no draft")
    return {"i0": {"body": text}}, f"draft v{CALLS['draft']}"


@node(output_name="draft")
def write_draft_unless_broken(text: str) -> str:
    CALLS["draft"] += 1
    if text == "broken":
        raise ValueError("no draft")
    return f"draft v{CALLS['draft']}"


@interrupt(answer_name="approval")
def approve_placed_draft(draft: str, station: str) -> Approval:
    return Approval(prompt=draft)


@node(output_name="notice", wait_for="draft")
def announce(station: str) -> str:
    return f"news from {station}"


@node(output_name="notice", wait_for="label")
def announce_labelled_draft(draft: str) -> str:
    return f"news of {draft}"


@node(output_name="summary")
def summarize_placed_draft(draft: str, station: str) -> str:
    return f"{draft} at {station}"


@interrupt(answer_name="approval")
def approve_summary(summary: str) -> Approval:
    return Approval(prompt=summary)


DRAFTED_AGAIN = {
    "a step that waits reads the draft": [write_draft_unless_broken, announce_labelled_draft, approve_draft, publish, label],
    "a gated step replaces the draft": [write_draft_with_notes, polish_notes, is_polished, approve_draft, publish, label],
    "the question also reads the station": [write_draft_with_notes, polish_notes, is_polished, approve_placed_draft, publish, label],
    "a step waits for the draft": [write_draft_unless_broken, announce, approve_draft, publish, label],
    "the draft comes with a list": [write_draft_with_items, SHOUTS, approve_draft, publish, label],
}


KEPT_DRAFTS = ["a gated step replaces the draft", "the question also reads the station", "a step that waits reads the draft"]


@pytest.mark.parametrize("answer", ["no", None])
@some_orders
@replaced_drafts
async def test_a_question_about_a_step_after_a_replaced_draft_is_asked_again_when_that_step_runs(store, drafting, order, answer):
    steps = _replaced_steps(drafting, order, summarize_placed_draft, approve_summary, publish, label)
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, polished=True))
    await table.update("d1", approval="yes")

    receipt = await table.update("d1", station="south", **({"approval": answer} if answer else {}))

    row = table.get("d1")
    assert (receipt.status, receipt.pause.value.prompt) == (RowStatus.WAITING, "polished notes on alpha at south")
    assert (row["label"], row["approval"], row["published"]) == ("SOUTH", None, None)


@pytest.mark.parametrize("answer", ["no", "yes"])
@pytest.mark.parametrize("order", [1, -1], ids=["in order", "reversed"])
@pytest.mark.parametrize("drafting", KEPT_DRAFTS)
async def test_a_new_answer_of_a_complete_row_counts_for_the_draft_the_row_keeps(store, drafting, order, answer):
    steps = DRAFTED_AGAIN[drafting][::order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, polished=True))
    await table.update("d1", approval="yes")
    answered, drafted = table.get("d1")["draft"], CALLS["draft"]

    receipt = await table.update("d1", approval=answer, station="south")

    row = table.get("d1")
    assert (receipt.status, row["draft"], row["published"], CALLS["draft"]) == (RowStatus.COMPLETE, answered, f"{answered}: {answer}", drafted)


@pytest.mark.parametrize(
    ("drafting", "change"),
    [(drafting, {"text": "beta", "station": "south"}) for drafting in DRAFTED_AGAIN]
    + [(drafting, {"station": "south"}) for drafting in DRAFTED_AGAIN if drafting not in KEPT_DRAFTS],
    ids=str,
)
@pytest.mark.parametrize("answer", ["no", "yes"])
@pytest.mark.parametrize("order", [1, -1], ids=["in order", "reversed"])
async def test_a_new_answer_of_a_complete_row_is_not_for_a_draft_written_in_the_same_write(store, drafting, order, answer, change):
    steps = DRAFTED_AGAIN[drafting][::order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(**_approval_row(steps, polished=True))
    await table.update("d1", approval="yes")
    answered = table.get("d1")["draft"]
    assert table.get("d1")["published"] == f"{answered}: yes"

    receipt = await table.update("d1", approval=answer, **change)

    row = table.get("d1")
    assert (receipt.status, row["approval"], row["published"]) == (RowStatus.WAITING, None, None)
    assert receipt.pause.value.prompt == row["draft"] != answered

    await table.update("d1", approval="sure")
    assert (table.get("d1")["published"], table.waiting(), table.status().is_fresh) == (f"{row['draft']}: sure", (), True)


@pytest.mark.parametrize("order", [1, -1], ids=["in order", "reversed"])
@pytest.mark.parametrize("drafting", DRAFTED_AGAIN)
async def test_an_answer_counts_for_a_row_with_no_draft_yet_and_for_the_draft_the_row_keeps(store, drafting, order):
    steps = DRAFTED_AGAIN[drafting][::order]
    table = Graph(steps).as_table(identity="doc_id", store=store, runner=AsyncRunner(), on_error="store")
    row = _approval_row(steps, polished=True, approval="yes")
    await table.insert(**row | {"text": "broken"})
    assert table.get("d1")["draft"] is None

    assert (await table.insert(**row)).status is RowStatus.COMPLETE
    draft = table.get("d1")["draft"]
    assert (table.get("d1")["published"], CALLS["approve"]) == (f"{draft}: yes", 0)
    drafted = CALLS["draft"]

    assert (await table.update("d1", approval="no")).status is RowStatus.COMPLETE
    assert (table.get("d1")["published"], CALLS["draft"]) == (f"{draft}: no", drafted)


@pytest.mark.parametrize("order", [1, -1], ids=["in order", "reversed"])
async def test_a_new_answer_counts_when_the_whole_graph_runs_without_the_step_that_wrote_the_draft(store, order):
    steps = [write_draft, approve_draft, publish, report_metadata, notify][::order]
    table = _table(store, *steps, runner=AsyncRunner())
    await table.insert(doc_id="d1", text="alpha", metadata="m1", title="t1", approval="yes")

    await table.update("d1", approval="no", title="t2")

    row = table.get("d1")
    assert (row["published"], row["notice"], CALLS["draft"]) == ("draft v1: no", "notice of t2", 1)


@pytest.mark.parametrize("on_child", [False, True], ids=["root row", "child row"])
@pytest.mark.parametrize("reader", ["gate", "step"])
def test_a_gate_and_the_steps_it_chooses_read_what_an_earlier_step_returns_now(store, reader, on_child):
    @node(output_name="is_long")
    def measure(body: str) -> bool:
        return len(body) > 4

    @ifelse(when_true="print_long", when_false="print_short")
    def is_printed_long(is_long: bool) -> bool:
        return is_long

    @ifelse(when_true="print_long", when_false="print_short")
    def is_enabled(enabled: bool) -> bool:
        return enabled

    @node(output_name="long_print")
    def print_long(loud: str) -> str:
        return f"long {loud}"

    @node(output_name="short_print")
    def print_short(body: str) -> str:
        return f"short {body}"

    steps = [print_short, print_long, shout, *([is_printed_long, measure] if reader == "gate" else [is_enabled])]
    row = {"body": "alphabet"} | ({} if reader == "gate" else {"enabled": True})

    @node(output_name="items")
    def one_item(body: str) -> dict[str, dict]:
        return {"i0": {**row, "body": body}}

    prints = Graph(steps, name="prints").as_node().map_over("items", identity="item_id")
    table = _table(store, *([one_item, prints] if on_child else steps))
    table.insert(doc_id="d1", **({"body": "alphabet"} if on_child else row))

    changed = "hi" if reader == "gate" else "alphabetical"
    table.update("d1", body=changed)

    printed = table.child("item").rows()[0] if on_child else table.get("d1")
    expected = (None, "short hi") if reader == "gate" else ("long ALPHABETICAL", None)
    assert (printed["long_print"], printed["short_print"]) == expected


@pytest.mark.parametrize("on_error", ["store", "raise"])
async def test_a_step_that_fails_after_the_answer_does_not_lose_it(store, on_error):
    @node(output_name="decision")
    def decide_once_it_works(answer: str, items: dict | None = None) -> str:
        if items and not CALLS["repaired"]:
            raise ValueError("not yet")
        return f"{answer}:{len(items or ())}"

    graph = Graph([produce_items, SHOUTS, ask, decide_once_it_works, label])
    table = graph.as_table(identity="doc_id", store=store, runner=AsyncRunner(), on_error=on_error)
    await table.insert(doc_id="d1", text="alpha|beta", metadata="ok?", station="north")
    await table.update("d1", answer="yes")

    if on_error == "store":
        assert (await table.update("d1", station="south")).status is RowStatus.PARTIAL
    else:
        with pytest.raises(ValueError, match="not yet"):
            await table.update("d1", station="south")
    assert (table.get("d1")["answer"], CALLS["ask"]) == ("yes", 1)

    CALLS["repaired"] = 1
    await table.update("d1", station="east")
    assert (table.get("d1")["answer"], table.get("d1")["decision"], CALLS["ask"]) == ("yes", "yes:2", 1)


@pytest.mark.parametrize("chosen", ["count", "loud_title"])
def test_a_step_whose_gate_may_choose_a_reader_of_the_list_runs_everything_once(store, chosen):
    @node(output_name="loud_title")
    def loud_title(title: str) -> str:
        CALLS["loud_title"] += 1
        return title.upper()

    @node(output_name="count")
    def count(items: dict) -> int:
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


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@some_orders
@replaced_drafts
async def test_a_branch_with_a_changed_draft_is_up_to_date_after_one_sync(tmp_path, drafting, order, runner):
    @node(output_name=("draft", "notes"))
    def rewrite_with_notes(text: str) -> tuple[str, str]:
        CALLS["draft"] += 1
        return f"rewritten {text}", f"rewritten notes on {text}"

    @node(output_name="draft", emit="drafted")
    def rewrite_plainly(text: str) -> str:
        CALLS["draft"] += 1
        return f"rewritten {text}"

    steps = _replaced_steps(drafting, order, label)
    table = _table(LanceDBStore(str(tmp_path / "store")), *steps, runner=runner())
    await _call(table.insert(**_approval_row(steps, polished=True)))
    changed = {"draft_with_notes": rewrite_with_notes, "draft_plainly": rewrite_plainly}
    steps = [changed[step.name].with_name(step.name) if step.name in changed else step for step in steps]
    branch = table.attach("rewritten", graph=Graph(steps), outputs={"text": "draft"})
    assert not branch.status().is_fresh

    await _call(branch.sync())
    assert branch.status().is_fresh
    before = CALLS.copy()
    receipt = await _call(branch.sync())
    assert ([written.outcome for written in receipt.receipts], CALLS) == ([WriteOutcome.SKIPPED], before)
