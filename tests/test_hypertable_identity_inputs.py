"""A step may read the identity of the row it derives, in the root table and in a child table, on every write path."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import ClassVar, TypedDict

import pytest

from hypergraph import Graph, ifelse, interrupt, node
from hypergraph.materialization import RowStatus, SqliteTableStore, WriteOutcome
from hypergraph.materialization._lancedb_store import LanceDBStore
from hypergraph.runners import AsyncRunner, SyncRunner

CALLS: Counter[str] = Counter()


class Page(TypedDict):
    page_id: str
    page_number: int
    page_text: str


@node(output_name="tag")
def tag_required(doc_id: str, text: str) -> str:
    CALLS["tag"] += 1
    return f"{doc_id}:{text}"


@node(output_name="tag")
def tag_defaulted(text: str, doc_id: str = "unset") -> str:
    CALLS["tag"] += 1
    return f"{doc_id}:{text}"


@node(output_name="label")
def label(station: str) -> str:
    CALLS["label"] += 1
    return station.upper()


@node(output_name="pages")
def split_pages(text: str, version: str) -> list[Page]:
    CALLS["split"] += 1
    return [Page(page_id=f"{version}_p{i}", page_number=i, page_text=part) for i, part in enumerate(text.split("|"))]


@node(output_name="locator")
def locate_required(page_id: str) -> str:
    CALLS["locate"] += 1
    return f"@{page_id}"


@node(output_name="locator")
def locate_defaulted(page_id: str = "unset") -> str:
    CALLS["locate"] += 1
    return f"@{page_id}"


@node(output_name="summary")
def enrich(page_number: int, page_text: str) -> str:
    CALLS["enrich"] += 1
    return f"{page_number}:{page_text.upper()}"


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


def _pages_table(store, locate, runner=None, lineage=None):
    pages = Graph([locate, enrich], name="page").as_node().map_over("pages", identity="page_id", schema=Page, lineage=lineage)
    return Graph([split_pages, pages, label]).as_table(identity="doc_id", store=store, runner=runner or SyncRunner())


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("tag", [tag_required, tag_defaulted])
async def test_a_root_step_reads_the_row_identity_and_stays_fresh(store, tag, runner):
    table = Graph([tag, label]).as_table(identity="doc_id", store=store, runner=runner())
    await _call(table.insert(doc_id="d1", text="alpha", station="north"))
    assert table.get("d1")["tag"] == "d1:alpha"
    assert table.status().is_fresh
    CALLS.clear()

    unchanged = await _call(table.insert(doc_id="d1", text="alpha", station="north"))
    assert (unchanged.outcome, CALLS) == (WriteOutcome.SKIPPED, {})

    await _call(table.update("d1", station="south"))
    assert CALLS == {"label": 1}
    assert (table.get("d1")["tag"], table.get("d1")["label"]) == ("d1:alpha", "SOUTH")

    CALLS.clear()
    await _call(table.update("d1", text="beta"))
    assert CALLS == {"tag": 1}
    assert table.get("d1")["tag"] == "d1:beta"


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
@pytest.mark.parametrize("locate", [locate_required, locate_defaulted])
async def test_a_child_step_reads_the_item_identity_and_stays_fresh(store, locate, runner):
    table = _pages_table(store, locate, runner())
    await _call(table.insert(doc_id="d1", text="alpha|beta", version="v1", station="north"))
    pages = table.child("page")
    assert {row["page_id"]: row["locator"] for row in pages.rows()} == {"v1_p0": "@v1_p0", "v1_p1": "@v1_p1"}
    assert table.status().is_fresh
    CALLS.clear()

    unchanged = await _call(table.insert(doc_id="d1", text="alpha|beta", version="v1", station="north"))
    assert (unchanged.outcome, CALLS) == (WriteOutcome.SKIPPED, {})

    await _call(table.update("d1", station="south"))
    assert CALLS == {"label": 1}

    CALLS.clear()
    await _call(table.update("d1", text="alpha|gamma"))
    assert CALLS == {"split": 1, "enrich": 1}
    assert (pages.get("d1", "v1_p1")["locator"], pages.get("d1", "v1_p1")["summary"]) == ("@v1_p1", "1:GAMMA")
    assert table.status().is_fresh


@pytest.mark.parametrize("locate", [locate_required, locate_defaulted])
def test_a_child_row_that_continues_another_reads_its_own_identity(store, locate):
    table = _pages_table(store, locate, lineage=("page_number",))
    table.insert(doc_id="d1", text="alpha", version="v1", station="north")
    CALLS.clear()

    table.insert(doc_id="d2", text="alpha", version="v2", station="north")

    page = table.child("page").get("d2", "v2_p0")
    assert (page["locator"], page["summary"]) == ("@v2_p0", "0:ALPHA")
    assert (CALLS["locate"], CALLS["enrich"]) == (1, 0)


@pytest.mark.parametrize("tag", [tag_required, tag_defaulted])
def test_a_step_behind_a_gate_reads_the_row_identity(store, tag):
    @ifelse(when_true=tag.name, when_false="plain")
    def is_tagged(tagged: bool) -> bool:
        return tagged

    @node(output_name="untagged")
    def plain(text: str) -> str:
        return text

    table = Graph([is_tagged, tag, plain]).as_table(identity="doc_id", store=store, runner=SyncRunner())
    table.insert(doc_id="d1", text="alpha", tagged=False)

    table.update("d1", tagged=True)

    assert table.get("d1")["tag"] == "d1:alpha"


@dataclass(frozen=True)
class Approval:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@interrupt(answer_name="answer")
def ask(text: str) -> Approval:
    return Approval(prompt=text)


@node(output_name="decision")
def decide_required(doc_id: str, answer: str) -> str:
    return f"{doc_id}:{answer}"


@node(output_name="decision")
def decide_defaulted(answer: str, doc_id: str = "unset") -> str:
    return f"{doc_id}:{answer}"


@pytest.mark.parametrize("decide", [decide_required, decide_defaulted])
async def test_a_step_behind_an_answer_reads_the_row_identity(store, decide):
    table = Graph([ask, decide, label]).as_table(identity="doc_id", store=store, runner=AsyncRunner())
    assert (await table.insert(doc_id="d1", text="ok?", station="north")).status is RowStatus.WAITING

    await table.update("d1", answer="yes")
    assert table.get("d1")["decision"] == "d1:yes"

    CALLS.clear()
    await table.update("d1", station="south")
    assert (table.get("d1")["decision"], CALLS) == ("d1:yes", {"label": 1})
