"""``HyperTable.rederive_row(id)``: a forced re-derive of one row and its child rows.

Every other write reuses what is stored where the inputs match, and
``rederive(column)`` reaches one column across the whole table. Asking one
row's steps again (a model answered badly, a provider's output changed with no
input change) needs a row-sized verb that skips nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

import pytest

from hypergraph import Graph, interrupt, node
from hypergraph.materialization import RowStatus, SqliteTableStore, WriteOutcome
from hypergraph.materialization._lancedb_store import LanceDBStore
from hypergraph.runners import AsyncRunner, SyncRunner

CALLS = {"split": 0, "label": 0}
ENRICHED: list[str] = []


@node(output_name="pages")
def split_pages(text: str) -> list[dict]:
    CALLS["split"] += 1
    return [{"page_id": f"p{i}", "page_text": part} for i, part in enumerate(text.split("|"))]


@node(output_name="summary")
def enrich(page_text: str) -> str:
    ENRICHED.append(page_text)
    return f"{page_text.upper()}#{ENRICHED.count(page_text)}"


@node(output_name="label")
def label(tag: str) -> str:
    CALLS["label"] += 1
    return tag.upper()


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
    CALLS.update(split=0, label=0)
    ENRICHED.clear()


def _table(store, runner=None):
    pages = Graph([enrich], name="page").as_node().map_over("pages", identity="page_id")
    return Graph([split_pages, pages, label]).as_table(identity="doc_id", store=store, runner=runner or SyncRunner())


async def _call(result):
    return await result if hasattr(result, "__await__") else result


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
async def test_every_step_of_the_row_and_its_children_runs_again(store, runner):
    table = _table(store, runner())
    await _call(table.insert(doc_id="d1", text="alpha|beta", tag="a"))
    await _call(table.insert(doc_id="d2", text="gamma", tag="b"))
    CALLS.update(split=0, label=0)

    receipt = await _call(table.rederive_row("d1"))

    assert (receipt.id, receipt.outcome, receipt.status) == ("d1", WriteOutcome.UPDATED, RowStatus.COMPLETE)
    assert CALLS == {"split": 1, "label": 1}
    assert sorted(ENRICHED) == ["alpha", "alpha", "beta", "beta", "gamma"]
    # The new answers replaced the stored ones; the other row was not touched.
    assert {row["page_id"]: row["summary"] for row in table.child("page").rows(parent="d1")} == {"p0": "ALPHA#2", "p1": "BETA#2"}
    assert [row["summary"] for row in table.child("page").rows(parent="d2")] == ["GAMMA#1"]
    assert len(store.read_rows("page")) == 3


def test_what_was_set_on_a_child_row_is_kept(store):
    table = _table(store)
    table.insert(doc_id="d1", text="alpha|beta", tag="a")
    table.child("page").set({"page_id": "p1"}, reviewed="yes")

    table.rederive_row("d1")

    assert table.child("page").get("d1", "p1")["reviewed"] == "yes"


def test_an_unknown_row_is_a_key_error(store):
    table = _table(store)
    table.insert(doc_id="d1", text="alpha", tag="a")
    with pytest.raises(KeyError):
        table.rederive_row("missing")


@dataclass(frozen=True)
class Approval:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@interrupt(answer_name="decision")
def approve(draft: str) -> Approval:
    return Approval(prompt=f"Publish {draft}?")


@node(output_name="draft")
def write_draft(text: str) -> str:
    CALLS["split"] += 1
    return text.title()


@node(output_name="final")
def publish(draft: str, decision: str) -> str:
    CALLS["label"] += 1
    return f"{draft}:{decision}"


async def test_a_stored_answer_is_an_input_of_the_rederive(store):
    table = Graph([write_draft, approve, publish]).as_table(identity="doc_id", store=store, runner=AsyncRunner())
    assert (await table.insert(doc_id="d1", text="hello")).status is RowStatus.WAITING
    assert (await table.update("d1", decision="ok")).status is RowStatus.COMPLETE
    CALLS.update(split=0, label=0)

    receipt = await table.rederive_row("d1")

    assert receipt.status is RowStatus.COMPLETE
    assert CALLS["split"] == 1 and CALLS["label"] == 1
    assert table.get("d1")["final"] == "Hello:ok"


class CountedRoot(SqliteTableStore):
    def __init__(self) -> None:
        super().__init__()
        self.root_writes = 0

    def write_rows(self, table_name, rows):
        self.root_writes += table_name == "doc"
        super().write_rows(table_name, rows)


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
async def test_new_sources_replace_the_stored_ones_and_the_rest_stay(store, runner):
    table = _table(store, runner())
    await _call(table.insert(doc_id="d1", text="alpha|beta|gamma", tag="a", owner="ann"))
    table.child("page").set({"page_id": "p0"}, reviewed="yes")

    receipt = await _call(table.rederive_row(identity_value="d1", text="alpha|delta"))

    assert (receipt.id, receipt.outcome, receipt.status) == ("d1", WriteOutcome.UPDATED, RowStatus.COMPLETE)
    row = table.get("d1")
    assert (row["text"], row["tag"], row["label"], row["owner"]) == ("alpha|delta", "a", "A", "ann")
    pages = {page["page_id"]: page for page in table.child("page").rows(parent="d1")}
    assert {page_id: page["summary"] for page_id, page in pages.items()} == {"p0": "ALPHA#2", "p1": "DELTA#1"}
    assert pages["p0"]["reviewed"] == "yes"
    assert table.status().is_fresh

    CALLS.update(split=0, label=0)
    synced = await _call(table.sync([{"doc_id": "d1", "text": "alpha|delta", "tag": "a", "owner": "ann"}]))
    assert (synced.skipped, CALLS) == (1, {"split": 0, "label": 0})


def test_an_equal_source_still_runs_every_step(store):
    table = _table(store)
    table.insert(doc_id="d1", text="alpha", tag="a")
    CALLS.update(split=0, label=0)

    table.rederive_row("d1", tag="a")

    assert CALLS == {"split": 1, "label": 1}
    assert [row["summary"] for row in table.child("page").rows()] == ["ALPHA#2"]


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("name", ["label", "owner", "doc_id", "pages", "nope"])
async def test_only_a_source_takes_a_new_value(store, runner, name):
    table = _table(store, runner())
    await _call(table.insert(doc_id="d1", text="alpha", tag="a", owner="ann"))
    before = store.read_rows("doc")

    with pytest.raises(ValueError, match=f"Not sources: {name}\nSources: tag, text"):
        await _call(table.rederive_row("d1", tag="b", **{name: "x"}))

    assert store.read_rows("doc") == before


def test_an_unknown_row_with_new_sources_is_a_key_error(store):
    table = _table(store)
    table.insert(doc_id="d1", text="alpha", tag="a")
    with pytest.raises(KeyError):
        table.rederive_row("missing", text="beta")
    assert table.count() == 1


@node(output_name="shown")
def show_note(note: str | None, text: str) -> str:
    return f"{text}/{note}"


def test_a_null_source_is_a_value_and_stays_one(store):
    table = Graph([show_note]).as_table(identity="doc_id", store=store)
    table.insert(doc_id="d1", note=None, text="alpha")

    table.rederive_row("d1", text="beta")
    assert table.get("d1") == {"doc_id": "d1", "note": None, "text": "beta", "shown": "beta/None"}
    assert table.sync([{"doc_id": "d1", "note": None, "text": "beta"}]).skipped == 1

    table.rederive_row("d1", note="hi")
    table.rederive_row("d1", note=None)
    assert table.get("d1")["shown"] == "beta/None"

    table.update("d1", text="gamma")
    assert table.get("d1")["shown"] == "gamma/None"
    assert table.sync([{"doc_id": "d1", "note": None, "text": "gamma"}]).skipped == 1


def test_the_root_row_is_written_once():
    store = CountedRoot()
    table = _table(store)
    table.insert(doc_id="d1", text="alpha|beta", tag="a")
    store.root_writes = 0

    table.rederive_row("d1", text="gamma|delta", tag="b")

    assert store.root_writes == 1
    store.close()


@node(output_name="checked")
def check(text: str) -> str:
    if text == "bad":
        raise RuntimeError("cannot check")
    return text


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
async def test_a_raised_failure_leaves_the_root_row_as_it_was(store, runner):
    table = Graph([check]).as_table(identity="doc_id", store=store, runner=runner())
    await _call(table.insert(doc_id="d1", text="good"))
    before = store.read_rows("doc")

    with pytest.raises(RuntimeError, match="cannot check"):
        await _call(table.rederive_row("d1", text="bad"))

    assert store.read_rows("doc") == before


def test_a_stored_failure_keeps_the_new_source_with_its_error(store):
    table = Graph([check]).as_table(identity="doc_id", store=store, on_error="store")
    table.insert(doc_id="d1", text="good")

    receipt = table.rederive_row("d1", text="bad")

    assert receipt.status is RowStatus.ERROR and "cannot check" in receipt.error
    (errored,) = table.errors()
    assert errored.row["text"] == "bad"
    assert table.rederive_row("d1", text="fine").status is RowStatus.COMPLETE
    assert table.get("d1")["checked"] == "fine"
