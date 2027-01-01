"""Step outputs that a HyperTable does not store: ``@node(ephemeral=True)`` and ``as_table(exclude=...)``.

A row keeps a digest of each, so an unrelated write runs nothing, and a step that reads one again has it made again.
"""

from __future__ import annotations

import dataclasses
import inspect
import random
from collections import Counter
from collections.abc import Callable
from functools import partial
from itertools import count
from pathlib import Path
from typing import TypedDict

import numpy as np
import pytest
from pydantic import BaseModel, Field

from hypergraph import (
    END,
    FunctionNode,
    Graph,
    GraphConfigError,
    HyperNode,
    IfElseNode,
    ReplayMismatchError,
    SyncRunner,
    ifelse,
    interrupt,
    node,
    route,
)
from hypergraph.materialization import LanceDBStore, RowStatus, SqliteTableStore, WriteOutcome
from hypergraph.materialization._fingerprint import NONE_DIGEST, SKIPPED_DIGEST, ColumnStamp, digest_value
from hypergraph.runners import AsyncRunner
from tests._interrupt_questions import StringQuestion

runs: Counter[str] = Counter()
unstable: set[str] = set()
failing: set[str] = set()
sequence = count(1)


@pytest.fixture(autouse=True)
def _a_clean_start():
    runs.clear()
    unstable.clear()
    failing.clear()


def record_run(step: str, value: str) -> str:
    """``value`` as the named step returns it: another text each time when the step is unstable."""
    runs[step] += 1
    if step in failing:
        raise ValueError(f"{step} is down")
    return f"{value}~{next(sequence)}" if step in unstable else value


class TableFactory:
    """One store, opened anew for each table, and the runner that drives it."""

    def __init__(self, kind: str, runner: type, folder: Path) -> None:
        self.kind, self.runner, self.folder = kind, runner, folder

    def store(self) -> SqliteTableStore | LanceDBStore:
        return LanceDBStore(str(self.folder / "lance")) if self.kind == "lancedb" else SqliteTableStore(self.folder / "table.db")

    def open(self, steps, entrypoint=None, **options):
        history = {"keep_history": True} if self.kind == "history" else {}
        graph = Graph(steps, entrypoint=entrypoint)
        return graph.as_table(identity="doc_id", store=self.store(), runner=self.runner(), **history, **options)


RUNNERS = {"sync": SyncRunner, "async": AsyncRunner}


@pytest.fixture(params=[f"{kind}-{runner}" for kind in ("sqlite", "history", "lancedb") for runner in RUNNERS])
def factory(request, tmp_path) -> TableFactory:
    kind, runner = request.param.split("-")
    return TableFactory(kind, RUNNERS[runner], tmp_path)


@pytest.fixture(params=[f"{kind}-{runner}" for kind in ("sqlite", "lancedb") for runner in RUNNERS])
def error_factory(request, tmp_path) -> TableFactory:
    """A factory for ``on_error="store"``, which a table with history refuses."""
    kind, runner = request.param.split("-")
    return TableFactory(kind, RUNNERS[runner], tmp_path)


async def resolve(result):
    return await result if inspect.isawaitable(result) else result


async def count_runs(write) -> dict[str, int]:
    """What the steps ran for one write."""
    runs.clear()
    await resolve(write())
    return dict(runs)


def stamp(table, column: str, name: str = "doc") -> ColumnStamp:
    (row,) = table.store.read_rows(name)
    found = ColumnStamp.parse(row[f"_provenance_{column}"])
    assert found is not None
    return found


@node(output_name="raw")
def fetch(body: str) -> str:
    return record_run("fetch", body.upper())


@node(output_name="title")
def name_it(raw: str, style: str) -> str:
    return record_run("name_it", f"{style}: {raw}")


@node(output_name="words")
def count_words(raw: str) -> str:
    return record_run("count_words", str(len(raw.split())))


class Page(TypedDict):
    page_text: str
    page_style: str


@node(output_name="scan")
def scan_page(page_text: str) -> str:
    return record_run("scan_page", page_text.upper())


@node(output_name="page_title")
def title_page(scan: str, page_style: str) -> str:
    return record_run("title_page", f"{page_style}: {scan}")


@node(output_name="page_size")
def size_page(scan: str) -> str:
    return record_run("size_page", str(len(scan)))


@node(output_name=("pages", "summary"))
def split(body: str) -> tuple[dict[str, Page], str]:
    text = record_run("split", body)
    return {str(index): Page(page_text=word, page_style="plain") for index, word in enumerate(text.split())}, text[:3]


@node(output_name="heading")
def head(tag: str) -> str:
    return record_run("head", tag.upper())


def fan_out(*steps):
    return Graph([*steps], name="page").as_node(name="pages_step").map_over("pages", identity="page_id")


PAGES = fan_out(scan_page, title_page, size_page)
DOC = {"doc_id": "d", "body": "a b", "style": "plain"}


@pytest.mark.parametrize("exclude", [[], ["summary"]], ids=["stored", "excluded"])
@pytest.mark.parametrize("change", [{"body": "two words"}, {"tag": "new"}], ids=["fan-out", "beside it"])
async def test_a_write_beside_a_fan_out_that_also_makes_a_column_runs_each_step_once(factory, change, exclude):
    """A step that fills child tables and makes a column needs a run of the whole graph, which used to follow the steps that
    the write had run already."""
    table = factory.open([split, head, PAGES], exclude=exclude)
    await resolve(table.insert(doc_id="d", body="one", tag="old"))

    step_runs = await count_runs(lambda: table.update("d", **change))

    assert step_runs["head" if "tag" in change else "split"] == 1
    assert max(step_runs.get("split", 0), step_runs.get("head", 0)) == 1
    assert table.get("d")["heading"] == change.get("tag", "old").upper()
    assert table.child("page").count() == len(change.get("body", "one").split())


async def test_an_unrelated_write_runs_nothing(factory):
    table = factory.open([fetch, name_it, count_words, split, head, PAGES], exclude=["raw", "summary", "scan"])
    await resolve(table.insert(**DOC, tag="t"))

    assert await count_runs(lambda: table.update("d", note="kept")) == {}
    assert await count_runs(lambda: table.update("d", tag="u")) == {"head": 1}
    assert await count_runs(lambda: table.sync([{**DOC, "tag": "u", "note": "kept"}])) == {}
    assert table.status().is_fresh


async def test_a_step_that_reads_a_value_no_row_holds_has_it_made_again_once(factory):
    table = factory.open([fetch, name_it, count_words], exclude=["raw"])
    await resolve(table.insert(**DOC))
    before = stamp(table, "raw")

    assert await count_runs(lambda: table.update("d", style="bold")) == {"fetch": 1, "name_it": 1}

    assert table.get("d") == {"doc_id": "d", "body": "a b", "style": "bold", "title": "bold: A B", "words": "2"}
    assert stamp(table, "raw") == before


async def test_a_value_made_from_another_left_out_value_is_made_again_deepest_first(factory):
    @node(output_name="clean")
    def tidy_up(raw: str) -> str:
        return record_run("tidy_up", raw.strip())

    @node(output_name="label")
    def label(clean: str, raw: str, style: str) -> str:
        return record_run("label", f"{style}/{clean}/{raw}")

    @node(output_name="size")
    def measure(clean: str) -> str:
        return record_run("measure", str(len(clean)))

    table = factory.open([label, measure, tidy_up, fetch], exclude=["raw", "clean"])
    await resolve(table.insert(**DOC))

    assert await count_runs(lambda: table.update("d", style="bold")) == {"fetch": 1, "tidy_up": 1, "label": 1}
    assert table.get("d")["label"] == "bold/A B/A B"


async def test_child_rows_make_a_left_out_value_again_too(factory):
    table = factory.open([head, PAGES], exclude=["page.scan"])
    pages = {str(index): Page(page_text=f"text {index}", page_style="plain") for index in range(3)}
    await resolve(table.insert(doc_id="d", tag="t", pages=pages))
    assert "scan" not in table.child("page").rows()[0]

    changed = {**pages, "1": Page(page_text="text 1", page_style="bold")}

    assert await count_runs(lambda: table.update("d", pages=changed)) == {"scan_page": 1, "title_page": 1}
    assert {row["page_title"] for row in table.child("page").rows()} == {"plain: TEXT 0", "bold: TEXT 1", "plain: TEXT 2"}


async def test_an_unstable_value_is_taken_when_every_reader_runs(factory):
    table = factory.open([fetch, name_it], exclude=["raw"])
    unstable.add("fetch")
    await resolve(table.insert(**DOC))
    before = stamp(table, "raw")

    assert await count_runs(lambda: table.update("d", style="bold")) == {"fetch": 1, "name_it": 1}

    after = stamp(table, "raw")
    assert after.provenance == before.provenance and after.digest != before.digest
    assert await count_runs(lambda: table.update("d", note="n")) == {}
    assert table.status().is_fresh


async def test_an_unstable_value_is_refused_when_a_kept_column_was_made_from_it(factory):
    table = factory.open([fetch, name_it, count_words], exclude=["raw"])
    await resolve(table.insert(**DOC))
    stored = table.store.read_rows("doc")
    unstable.add("fetch")

    runs.clear()
    with pytest.raises(ReplayMismatchError) as refused:
        await resolve(table.update("d", style="bold"))

    assert str(refused.value) == (
        "Row 'd' of table 'doc' needs 'raw' again, and this time it came out differently. "
        "'words' was made from the earlier one and stays, so 'title' would not match it. Nothing of this row was written.\n"
        "How to fix: call rederive_row('d'), or rederive('raw') for every row, or store 'raw'."
    )
    assert (refused.value.table, refused.value.id, refused.value.column) == ("doc", "d", "raw")
    assert dict(runs) == {"fetch": 1}
    assert table.store.read_rows("doc") == stored

    assert await count_runs(lambda: table.rederive("raw")) == {"fetch": 1, "name_it": 1, "count_words": 1}
    unstable.clear()


async def test_a_value_made_from_one_that_changed_is_refused_when_a_kept_column_was_made_from_that_one(factory):
    @node(output_name="clean")
    def tidy_up(raw: str) -> str:
        return record_run("tidy_up", raw.strip())

    @node(output_name="label")
    def label(clean: str, style: str) -> str:
        return record_run("label", f"{style}/{clean}")

    unstable.add("fetch")
    alone = factory.open([fetch, tidy_up, label], exclude=["raw", "clean"])
    await resolve(alone.insert(**DOC))
    before = stamp(alone, "raw")
    assert await count_runs(lambda: alone.update("d", style="bold")) == {"fetch": 1, "tidy_up": 1, "label": 1}
    assert stamp(alone, "raw").digest != before.digest
    assert await count_runs(lambda: alone.update("d", note="n")) == {}

    table = factory.open([fetch, tidy_up, label, count_words], exclude=["raw", "clean"])
    await resolve(table.insert(**{**DOC, "doc_id": "e"}))
    with pytest.raises(ReplayMismatchError, match="needs 'raw' again, .* 'words' was made from the earlier one and stays, so 'clean' would not"):
        await resolve(table.update("e", style="thin"))


async def test_a_step_that_also_makes_a_stored_column_has_to_return_the_same_value(factory):
    @node(output_name=("raw", "language"))
    def read(body: str) -> tuple[str, str]:
        return record_run("read", body), "en"

    table = factory.open([read, name_it], exclude=["raw"])
    await resolve(table.insert(**DOC))
    assert await count_runs(lambda: table.update("d", style="bold")) == {"read": 1, "name_it": 1}

    unstable.add("read")
    with pytest.raises(ReplayMismatchError, match="'language' was made with the earlier one and stays, so 'title' would not match it"):
        await resolve(table.update("d", style="thin"))


class Facts(BaseModel):
    size: int


class Blob(BaseModel):
    parts: dict[str, bytes]


class Handle:
    """Holds no content that two of them could be compared by."""

    def __init__(self, text: str) -> None:
        self.text = text


@node(output_name="raw")
def grab(body: str) -> Handle:
    return Handle(record_run("grab", body))


@node(output_name="title")
def name_handle(raw: Handle, style: str) -> str:
    return record_run("name_handle", f"{style}: {raw.text}")


@node(output_name="words")
def count_handle(raw: Handle) -> str:
    return record_run("count_handle", raw.text)


async def test_a_value_nothing_can_compare_is_refused_before_any_step_runs(factory):
    table = factory.open([grab, name_handle, count_handle, head], exclude=["raw"])
    await resolve(table.insert(**DOC, tag="t"))
    assert stamp(table, "raw").digest.kind == "opaque"

    runs.clear()
    with pytest.raises(ReplayMismatchError, match="its type cannot be compared. 'words' was made from the earlier one and stays"):
        await resolve(table.update("d", style="bold", tag="u"))
    assert dict(runs) == {}

    assert await count_runs(lambda: table.update("d", tag="u")) == {"head": 1}
    assert await count_runs(lambda: table.rederive("raw")) == {"grab": 1, "name_handle": 1, "count_handle": 1}


async def test_a_value_nothing_can_compare_is_made_again_for_its_only_reader(factory):
    table = factory.open([grab, name_handle], exclude=["raw"])
    await resolve(table.insert(**DOC))

    assert await count_runs(lambda: table.update("d", style="bold")) == {"grab": 1, "name_handle": 1}
    assert table.get("d")["title"] == "bold: a b"


@node(output_name="mood")
def find_mood(style: str) -> str:
    return record_run("find_mood", style[:1])


@node(output_name="title")
def name_by_mood(raw: Handle, mood: str) -> str:
    return record_run("name_by_mood", f"{mood}: {raw.text}")


@node(output_name="words")
def count_by_mood(raw: Handle, mood: str) -> str:
    return record_run("count_by_mood", f"{mood}{raw.text}")


async def test_readers_that_may_both_run_get_a_value_nothing_can_compare_from_one_whole_run(factory):
    """Before the first step runs nothing tells whether both readers will, so the whole graph runs, each step once."""
    table = factory.open([grab, find_mood, name_by_mood, count_by_mood], exclude=["raw"])
    await resolve(table.insert(**DOC))

    assert await count_runs(lambda: table.update("d", style="bold")) == {"grab": 1, "find_mood": 1, "name_by_mood": 1, "count_by_mood": 1}
    assert (table.get("d")["title"], table.get("d")["words"]) == ("b: a b", "ba b")


async def test_a_child_row_names_its_parent_as_the_way_out(factory):
    table = factory.open([head, PAGES], exclude=["scan"])
    await resolve(table.insert(doc_id="d", tag="t", pages={"1": Page(page_text="x", page_style="plain")}))
    unstable.add("scan_page")

    with pytest.raises(ReplayMismatchError, match="Row '1' of table 'page' needs 'scan' again") as refused:
        await resolve(table.update("d", pages={"1": Page(page_text="x", page_style="bold")}))

    assert "How to fix: call rederive_row() for its parent row, or store 'scan'." in str(refused.value)
    assert table.child("page").get("d", "1")["page_title"] == "plain: X"
    await resolve(table.rederive_row("d"))
    assert table.child("page").get("d", "1")["page_title"].startswith("plain: X~")


async def test_a_refused_value_leaves_a_stored_row_as_it_was(error_factory):
    table = error_factory.open([fetch, name_it, count_words], exclude=["raw"], on_error="store")
    await resolve(table.insert(**DOC))
    stored = table.store.read_rows("doc")
    unstable.add("fetch")

    for write in (lambda: table.update("d", style="bold"), lambda: table.sync([{**DOC, "style": "bold"}])):
        receipt = await resolve(write())
        row = receipt.receipts[0] if hasattr(receipt, "receipts") else receipt
        assert (row.outcome, row.status) == (WriteOutcome.SKIPPED, RowStatus.ERROR)
        assert row.error.startswith("ReplayMismatchError: Row 'd' of table 'doc' needs 'raw' again")
        assert table.store.read_rows("doc") == stored


async def test_a_refused_value_makes_a_child_row_an_error_row(error_factory):
    table = error_factory.open([head, PAGES], exclude=["scan"], on_error="store")
    pages = {str(index): Page(page_text="x", page_style="plain") for index in range(2)}
    await resolve(table.insert(doc_id="d", tag="t", pages=pages))
    unstable.add("scan_page")

    await resolve(table.update("d", pages={**pages, "1": Page(page_text="x", page_style="bold")}))

    (errored,) = table.child("page").errors()
    assert (errored.id, errored.error.startswith("ReplayMismatchError")) == ("1", True)
    unstable.clear()
    await resolve(table.sync([{"doc_id": "d", "tag": "t", "pages": {**pages, "1": Page(page_text="x", page_style="bold")}}]))
    assert table.child("page").errors() == ()


async def test_a_step_that_fails_when_it_runs_again_is_the_failure_of_its_reader(error_factory):
    table = error_factory.open([fetch, name_it, count_words], exclude=["raw"], on_error="store")
    await resolve(table.insert(**DOC))
    before = stamp(table, "raw")
    failing.add("fetch")

    receipt = await resolve(table.update("d", style="bold"))

    (row,) = table.partial()
    assert (receipt.status, [change.column for change in row.changes], row.changes[0].node) == (RowStatus.PARTIAL, ["title"], "name_it")
    assert "fetch is down (in step 'fetch', which ran again for 'name_it')" in row.changes[0].error
    assert (row.row["words"], stamp(table, "raw")) == ("2", before)

    failing.clear()
    assert await count_runs(lambda: table.sync([{**DOC, "style": "bold"}])) == {"fetch": 1, "name_it": 1}
    assert table.get("d")["title"] == "bold: A B"


@interrupt(answer_name="verdict")
def ask(title: str) -> StringQuestion:
    return StringQuestion(prompt=title)


@node(output_name="ruling")
def rule(verdict: str) -> str:
    return record_run("rule", verdict.upper())


@pytest.mark.parametrize("kind", ["sqlite", "lancedb"])
async def test_a_refused_value_leaves_a_waiting_row_waiting(kind, tmp_path):
    table = TableFactory(kind, AsyncRunner, tmp_path).open([fetch, name_it, count_words, ask, rule], exclude=["raw"], on_error="store")
    await table.insert(**DOC)
    stored = table.store.read_rows("doc")
    unstable.add("fetch")

    receipt = await table.update("d", style="bold")

    assert (receipt.outcome, receipt.status) == (WriteOutcome.SKIPPED, RowStatus.ERROR)
    assert table.store.read_rows("doc") == stored
    assert [row.id for row in table.waiting()] == ["d"]
    unstable.clear()
    await table.update("d", verdict="yes")
    assert (table.get("d")["ruling"], table.waiting()) == ("YES", ())


@pytest.mark.parametrize("kind", ["sqlite", "history", "lancedb"])
async def test_an_answer_keeps_what_was_left_out_before_and_after_the_question(kind, tmp_path):
    @node(output_name="letter")
    def write_letter(ruling: str, style: str) -> str:
        return record_run("write_letter", f"{style}/{ruling}")

    steps = [fetch, name_it, count_words, ask, rule, write_letter]
    table = TableFactory(kind, AsyncRunner, tmp_path).open(steps, exclude=["raw", "ruling"])
    await table.insert(**DOC)
    before = stamp(table, "raw")

    assert await count_runs(lambda: table.update("d", verdict="yes")) == {"rule": 1, "write_letter": 1}
    assert (table.get("d")["letter"], stamp(table, "raw")) == ("plain/YES", before)
    assert await count_runs(lambda: table.update("d", note="n")) == {}


@node(output_name="raw")
def find_nothing(body: str) -> str | None:
    runs["find_nothing"] += 1
    return None


@node(output_name="title")
def name_maybe(style: str, raw: str | None = "default") -> str:
    return record_run("name_maybe", f"{style}: {raw}")


@ifelse(when_true="fetch", when_false=END)
def is_wanted(body: str) -> bool:
    return body != "skip"


async def test_a_returned_none_is_a_value_that_no_step_has_to_make_again(factory):
    table = factory.open([find_nothing, name_maybe], exclude=["raw"])
    await resolve(table.insert(**DOC))

    assert stamp(table, "raw").digest == NONE_DIGEST
    assert await count_runs(lambda: table.update("d", style="bold")) == {"name_maybe": 1}
    assert table.get("d")["title"] == "bold: None"


async def test_a_step_a_gate_turned_off_leaves_its_reader_the_default(factory):
    table = factory.open([is_wanted, fetch, name_maybe], exclude=["raw"])
    await resolve(table.insert(**{**DOC, "body": "skip"}))

    assert stamp(table, "raw").digest == SKIPPED_DIGEST
    assert await count_runs(lambda: table.update("d", style="bold")) == {"name_maybe": 1}
    assert table.get("d")["title"] == "bold: default"
    assert await count_runs(lambda: table.update("d", body="x")) == {"fetch": 1, "name_maybe": 1}
    assert (table.get("d")["title"], stamp(table, "raw").digest.kind) == ("bold: X", "value")


async def test_a_value_that_was_never_made_is_made_by_the_next_write(error_factory):
    table = error_factory.open([head, fetch, name_it], exclude=["raw"], on_error="store")
    failing.add("fetch")
    await resolve(table.insert(**DOC, tag="t"))
    (row,) = table.store.read_rows("doc")
    assert row["_provenance_raw"] is None

    failing.clear()
    assert await count_runs(lambda: table.sync([{**DOC, "tag": "t"}])) == {"fetch": 1, "name_it": 1}
    assert table.get("d")["title"] == "plain: A B"


def test_a_digest_tells_values_apart_by_type_and_content():
    @dataclasses.dataclass
    class Point:
        x: int

    class Scan(BaseModel):
        image: bytes
        hidden: int = Field(default=0, exclude=True)

    values = [0, False, 0.0, "0", b"0", [0], (0,), {0}, {0: 0}, {"0": 0}, [[0], 0], [0, [0]], ["ab"], ["a", "b"], "", b"", [], {}]
    values += [Point(1), Point(2), Scan(image=b"\xff"), Scan(image=b"\xfe"), Scan(image=b"\xff", hidden=1), {"image": b"\xff", "hidden": 0}]
    values += [np.zeros(4), np.zeros((2, 2)), np.zeros(4, dtype="float32"), np.float64(0), np.int64(0)]
    digests = [digest_value(value) for value in values]

    assert {digest.kind for digest in digests} == {"value"}
    assert len({digest.fingerprint for digest in digests}) == len(values)
    assert digest_value({"a": 1, "b": 2}) == digest_value({"b": 2, "a": 1})
    assert digest_value(float("nan")) == digest_value(float("nan"))


def test_a_digest_of_what_cannot_be_compared_is_never_the_same_again():
    looped: list[object] = []
    looped.append(looped)
    for value in (Handle("x"), [Handle("x")], {"a": object()}, looped, lambda: 1):
        first, second = digest_value(value), digest_value(value)
        assert first.kind == second.kind == "opaque" and first != second


@pytest.mark.parametrize(
    "text",
    [
        "a" * 64,
        f"{'a' * 64}#3",
        'ab:[[], ["u1.x"]]#2',
        f"u1.{'a' * 64}.value.{'b' * 63}",
        f"u1.{'a' * 64}.skipped.{'b' * 64}",
        f"u2.{'a' * 64}.none.{'0' * 64}",
    ],
)
def test_any_other_stamp_is_a_provenance_alone(text):
    assert ColumnStamp.parse(text) == ColumnStamp(text)
    assert ColumnStamp.parse(None) is None


@node(output_name="log", emit="logged")
def log_it(body: str) -> str:
    return record_run("log_it", body)


@node(output_name="raw", wait_for="logged")
def fetch_late(body: str) -> str:
    return record_run("fetch_late", body.upper())


@node(output_name="raw", emit="drafted")
def draft(body: str) -> str:
    return record_run("draft", body)


@node(output_name="raw", wait_for="drafted")
def redraft(body: str) -> str:
    return record_run("redraft", f"better {body}")


@ifelse(when_true="redraft", when_false=END)
def is_long(body: str) -> bool:
    runs["is_long"] += 1
    return len(body) > 2


@node(output_name="version")
def revise(body: str, verdict: str = "") -> str:
    return record_run("revise", f"{body}{len(verdict)}")


@node(output_name="verdict")
def judge(version: str) -> str:
    return record_run("judge", f"{version}!")


@route(targets=["revise", END])
def is_good(verdict: str = "") -> str:
    runs["is_good"] += 1
    return END


@node(output_name="title")
def name_version(version: str, style: str) -> str:
    return record_run("name_version", f"{style}: {version}")


@pytest.mark.parametrize(
    ("steps", "column", "title"),
    [
        ([log_it, fetch_late, name_it, count_words], "raw", "bold: A B"),
        ([draft, redraft, is_long, name_it, count_words], "raw", "bold: better a b"),
        ([revise, judge, is_good, name_version], "version", "bold: a b0"),
    ],
    ids=["wait_for", "two producers", "loop"],
)
async def test_a_value_whose_step_cannot_run_alone_takes_one_whole_run(factory, steps, column, title):
    table = factory.open(steps, exclude=[column], entrypoint="revise" if revise in steps else None)
    whole_run = await count_runs(lambda: table.insert(**DOC))

    assert await count_runs(lambda: table.update("d", note="n")) == {}
    assert await count_runs(lambda: table.update("d", style="bold")) == whole_run
    assert set(whole_run.values()) == {1}
    assert table.get("d")["title"] == title
    with pytest.raises(RuntimeError, match="rederive_row"):
        runs.clear()
        await resolve(table.rederive("title"))
    assert dict(runs) == {}


@node(output_name="clean")
def strip_it(raw: str) -> str:
    return record_run("strip_it", raw.strip())


@node(output_name="both")
def join_both(raw: str, clean: str, style: str) -> str:
    return record_run("join_both", f"{raw}|{clean}|{style}")


@node(output_name="pair")
def pair_both(raw: str, clean: str) -> str:
    return record_run("pair_both", f"{raw}+{clean}")


async def test_leaving_out_one_column_after_another_keeps_every_reader_fresh(factory):
    steps = [fetch, strip_it, join_both, pair_both, head]
    await resolve(factory.open(steps).insert(**DOC, tag="t"))

    first = factory.open(steps, exclude=["raw"])
    assert await count_runs(lambda: first.update("d", tag="u")) == {"head": 1}
    second = factory.open(steps, exclude=["raw", "clean"])
    assert await count_runs(lambda: second.update("d", tag="v")) == {"head": 1}
    assert second.status().is_fresh
    (row,) = second.store.read_rows("doc")
    assert (row["raw"], row["clean"]) == (None, None)
    assert set(second.get("d")) == {"doc_id", "body", "style", "tag", "both", "pair", "heading"}

    assert await count_runs(lambda: second.update("d", style="bold")) == {"fetch": 1, "strip_it": 1, "join_both": 1}


async def test_a_row_that_still_holds_the_value_hands_it_on_without_a_run(factory):
    steps = [fetch, name_it, count_words]
    await resolve(factory.open(steps).insert(**DOC))
    table = factory.open(steps, exclude=["raw"])

    assert await count_runs(lambda: table.update("d", style="bold")) == {"name_it": 1}
    assert await count_runs(lambda: table.update("d", style="thin")) == {"fetch": 1, "name_it": 1}


async def test_a_stale_column_count_reads_a_mixed_row_as_the_write_will(factory):
    steps = [fetch, name_it, count_words, head]
    await resolve(factory.open(steps).insert(**DOC, tag="t"))

    edited = FunctionNode(head.func, output_name="heading", version=2)

    table = factory.open([*steps[:3], edited], exclude=["raw"])
    assert table.status().stale_columns == (("heading", 1),)
    assert await count_runs(lambda: table.sync([{**DOC, "tag": "t"}])) == {"head": 1}


async def test_a_stored_vector_and_a_stored_model_are_the_same_when_they_are_made_again(factory):
    @node(output_name="vector")
    def embed(body: str) -> list[float]:
        runs["embed"] += 1
        return [0.1, 0.2, len(body) / 3]

    @node(output_name="facts")
    def find_facts(body: str) -> Facts:
        runs["find_facts"] += 1
        return Facts(size=len(body))

    @node(output_name="title")
    def name_all(vector: list[float], facts: Facts, style: str) -> str:
        return record_run("name_all", f"{style}: {len(vector)} {facts.size}")

    @node(output_name="kept")
    def keep(vector: list[float], facts: Facts) -> str:
        return record_run("keep", f"{len(vector)} {facts.size}")

    steps = [embed, find_facts, name_all, keep]
    await resolve(factory.open(steps).insert(**DOC))
    table = factory.open(steps, exclude=["vector", "facts"])
    await resolve(table.update("d", style="bold"))

    assert await count_runs(lambda: table.update("d", style="thin")) == {"embed": 1, "find_facts": 1, "name_all": 1}
    assert table.get("d")["title"] == "thin: 3 3"


async def test_a_plain_copy_keeps_the_old_value_until_the_row_is_derived(factory):
    steps = [fetch, name_it, count_words]
    await resolve(factory.open(steps).insert(**DOC))
    (before,) = factory.store().read_rows("doc")
    table = factory.open(steps, exclude=["raw"])

    await resolve(table.update("d", note="n"))
    await resolve(table.set({"doc_id": "d"}, note="m"))

    (row,) = table.store.read_rows("doc")
    assert (row["raw"], row["_provenance_raw"], row["_provenance_title"]) == ("A B", before["_provenance_raw"], before["_provenance_title"])
    assert "raw" not in table.get("d")
    assert factory.open(steps).get("d")["raw"] == "A B"


async def test_storing_a_column_again_fills_it_on_request(factory):
    steps = [fetch, name_it, count_words]
    hidden = factory.open(steps, exclude=["raw"])
    await resolve(hidden.insert(**DOC))
    await resolve(hidden.insert(**{**DOC, "doc_id": "e", "body": "e"}))

    table = factory.open(steps)
    assert (table.get("d")["raw"], table.status().is_fresh) == (None, True)
    assert await count_runs(lambda: table.update("d", note="n")) == {}
    assert await count_runs(lambda: table.rederive("raw", missing_only=True)) == {"fetch": 2}
    assert (table.get("d")["raw"], table.get("e")["raw"]) == ("A B", "E")
    assert await count_runs(lambda: table.update("d", style="bold")) == {"name_it": 1}
    assert await count_runs(lambda: table.rederive("raw", missing_only=True)) == {}


async def test_storing_an_unstable_column_again_runs_its_readers(factory):
    steps = [fetch, name_it, count_words]
    unstable.add("fetch")
    await resolve(factory.open(steps, exclude=["raw"]).insert(**DOC))

    table = factory.open(steps)
    assert await count_runs(lambda: table.rederive("raw", missing_only=True)) == {"fetch": 1, "name_it": 1, "count_words": 1}
    assert table.get("d")["title"] == f"plain: {table.get('d')['raw']}"


async def test_history_keeps_the_value_that_leaving_a_column_out_clears(tmp_path):
    steps = [fetch, name_it, head]
    for runner in RUNNERS.values():
        folder = tmp_path / runner.__name__
        folder.mkdir()
        factory = TableFactory("history", runner, folder)
        await resolve(factory.open(steps).insert(**DOC, tag="t"))
        table = factory.open(steps, exclude=["raw"])
        assert table.last_version == 1

        await resolve(table.update("d", tag="u"))
        await resolve(table.update("d", note="n"))

        assert table.last_version == 3
        assert "raw" not in table.get("d", as_of=1)
        with pytest.raises(ValueError, match="does not store"):
            table.versions(columns=["raw"])
        again = factory.open(steps)
        assert [again.get("d", as_of=version)["raw"] for version in (1, 2, 3)] == ["A B", None, None]


async def test_rederiving_a_left_out_column_runs_its_readers_only_when_it_changed(factory):
    table = factory.open([fetch, name_it, count_words], exclude=["raw"])
    await resolve(table.insert(**DOC))

    assert await count_runs(lambda: table.rederive("raw")) == {"fetch": 1}
    unstable.add("fetch")
    assert await count_runs(lambda: table.rederive("raw")) == {"fetch": 1, "name_it": 1, "count_words": 1}
    unstable.clear()
    with pytest.raises(ValueError, match="HyperTable.rederive\\(\\) names a column that table 'doc' does not store"):
        table.rederive("raw", missing_only=True)


async def test_rederiving_the_reader_of_a_left_out_column_makes_it_again(factory):
    table = factory.open([fetch, name_it, count_words], exclude=["raw"])
    await resolve(table.insert(**DOC))

    assert await count_runs(lambda: table.rederive("title")) == {"fetch": 1, "name_it": 1}
    assert await count_runs(lambda: table.rederive_row("d")) == {"fetch": 1, "name_it": 1, "count_words": 1}


def _calls(table) -> dict[str, Callable[[], object]]:
    page = table.child("page")
    return {
        "rows columns": lambda: table.rows(columns=["raw"]),
        "rows filter": lambda: table.rows({"raw": "A B"}),
        "rows predicate": lambda: table.rows([("raw", "eq", "A B")]),
        "set filter": lambda: table.set({"raw": "A B"}, note="n"),
        "set value": lambda: table.set({"doc_id": "d"}, raw="x"),
        "insert": lambda: table.insert(**{**DOC, "tag": "t", "pages": {}, "raw": "x"}),
        "insert many": lambda: table.insert([{**DOC, "tag": "t", "pages": {}, "raw": "x"}]),
        "sync": lambda: table.sync([{**DOC, "tag": "t", "pages": {}, "raw": "x"}]),
        "update": lambda: table.update("d", raw="x"),
        "child columns": lambda: page.rows(columns=["scan"]),
        "child filter": lambda: page.rows({"scan": "X"}),
        "child filter on the parent": lambda: page.rows({"raw": "A B"}),
        "child set filter": lambda: page.set({"scan": "X"}, note="n"),
        "child set value": lambda: page.set({"page_id": "1"}, scan="x"),
        "child delete": lambda: page.delete({"scan": "X"}),
    }


async def test_a_call_that_names_a_left_out_column_is_refused(factory):
    table = factory.open([fetch, name_it, head, PAGES], exclude=["raw", "scan"])
    await resolve(table.insert(**DOC, tag="t", pages={"1": Page(page_text="x", page_style="plain")}))
    stored = [table.store.read_rows(name) for name in ("doc", "page")]
    calls = _calls(table)
    if factory.kind == "history":
        calls |= {
            "as_of": lambda: table.rows({"raw": "A B"}, as_of=1),
            "versions": lambda: table.versions(columns=["raw"]),
            "child as_of": lambda: table.child("page").rows({"scan": "X"}, as_of=1),
            "child versions": lambda: table.child("page").versions(columns=["scan"]),
        }
    if factory.kind == "lancedb":
        calls |= {
            "index vector": lambda: table.create_index("i", vector="raw"),
            "index text": lambda: table.create_index("i", vector="title", text="raw"),
            "index rows": lambda: table.create_index("i", vector="title", rows={"raw": "A B"}),
            "child index": lambda: table.create_index("i", on="page", vector="scan"),
        }

    for name, call in calls.items():
        with pytest.raises(ValueError, match="does not store"):
            await resolve(call())
            pytest.fail(name)
    assert [table.store.read_rows(name) for name in ("doc", "page")] == stored


@pytest.mark.parametrize("grain", ["doc", "page"])
@pytest.mark.parametrize("runner", RUNNERS.values(), ids=RUNNERS)
async def test_a_saved_index_on_a_column_left_out_later_stops_writes_until_it_is_dropped(tmp_path, runner, grain):
    @node(output_name="vector")
    def embed(body: str) -> list[float]:
        return [1.0, 0.0]

    @node(output_name="page_vector")
    def embed_page(page_text: str) -> list[float]:
        return [1.0, 0.0]

    factory = TableFactory("lancedb", runner, tmp_path)
    steps = [embed, head, fan_out(embed_page)]
    column = {"doc": "vector", "page": "page_vector"}[grain]
    pages = {"1": {"page_text": "x"}}
    table = factory.open(steps)
    await resolve(table.insert(doc_id="d", body="b", tag="t", pages=pages))
    table.create_index("near", on=grain, vector=column)
    assert len(table.search([1.0, 0.0], index="near")) == 1

    table = factory.open(steps, exclude=[column])
    with pytest.raises(ValueError, match="does not store"):
        table.search([1.0, 0.0], index="near")
    for write in (
        lambda: table.insert(doc_id="e", body="b", tag="t", pages=pages),
        lambda: table.update("d", tag="u"),
        lambda: table.sync([]),
        lambda: table.set({"doc_id": "d"}, note="n"),
        lambda: table.delete("d"),
        lambda: table.rederive("heading"),
        lambda: table.rederive_row("d"),
        lambda: table.child("page").set({"page_id": "1"}, note="n"),
        lambda: table.child("page").delete({"page_id": "1"}),
    ):
        with pytest.raises(ValueError, match=f"while index 'near' uses a column it does not store.\n\nColumns: {column}"):
            await resolve(write())
    assert (len(table.rows()), [index["name"] for index in table.list_indexes()]) == (1, ["near"])

    table.drop_index("near")
    await resolve(table.update("d", tag="u"))
    assert table.get("d")["heading"] == "U"


def test_a_branch_and_an_excluded_column_refuse_each_other(tmp_path):
    factory = TableFactory("lancedb", SyncRunner, tmp_path)
    stored = factory.open([fetch, name_it])
    stored.insert(**DOC)
    branch_graph = Graph([fetch, count_words])
    stored.attach("counted", graph=branch_graph, outputs={"words": "words"}).sync()

    table = factory.open([fetch, name_it], exclude=["raw"])
    with pytest.raises(GraphConfigError, match="cannot use table 'doc', which leaves out 'raw'"):
        table.attach("other", graph=branch_graph, outputs={"words": "words"})
    with pytest.raises(ValueError, match="while branch 'counted' uses a column it does not store"):
        table.update("d", style="bold")
    assert table.get("d")["title"] == "plain: A B"

    hiding = FunctionNode(fetch.func, output_name="raw", ephemeral=True)
    with pytest.raises(GraphConfigError, match="cannot use the branch graph, which leaves out 'raw'"):
        stored.attach("other", graph=Graph([hiding, count_words]), outputs={"words": "words"})


@dataclasses.dataclass(frozen=True)
class BranchCase:
    """A table that left ``column`` out once and stores it again, and a branch that reads the column."""

    steps: list[HyperNode]
    branch_graph: Graph
    output: str
    table: str
    column: str
    kept: str
    maker: str
    reader: str

    def attach(self, table):
        return table.attach("sized", graph=self.branch_graph, outputs={"size": self.output})

    def rows(self, table) -> list[dict[str, object]]:
        return [*table.store.read_rows("doc"), *(table.store.read_rows("page") if self.table == "page" else [])]

    def require_one_origin(self, table) -> None:
        for row in table.store.read_rows(self.table):
            assert row[self.kept] == f"plain: {row[self.column]}"


BRANCH_CASES = {
    "root": BranchCase([fetch, name_it], Graph([fetch, count_words]), "words", "doc", "raw", "title", "fetch", "count_words"),
    "child": BranchCase(
        [split, fan_out(scan_page, title_page)],
        Graph([split, fan_out(scan_page, size_page)]),
        *("page_size", "page", "scan", "page_title", "scan_page", "size_page"),
    ),
}


@pytest.fixture(params=RUNNERS)
def branch_factory(request, tmp_path) -> TableFactory:
    """A factory for branches, which only LanceDB stores."""
    return TableFactory("lancedb", RUNNERS[request.param], tmp_path)


@pytest.fixture(params=BRANCH_CASES)
def branch_case(request) -> BranchCase:
    return BRANCH_CASES[request.param]


async def store_again(factory: TableFactory, case: BranchCase, *, fill: bool, **options):
    """The table with its column stored again. The row holds the value only when a write filled it."""
    await resolve(factory.open(case.steps, exclude=[case.column]).insert(doc_id="d", body="a", **({"style": "plain"} if case.table == "doc" else {})))
    table = factory.open(case.steps, **options)
    if fill:
        await resolve(table.rederive(case.column, missing_only=True) if case.table == "doc" else table.update("d", body="b"))
    (row,) = table.store.read_rows(case.table)
    assert (row.get(case.column) is not None) == fill
    assert stamp(table, case.column, case.table).digest.kind == "value"
    return table


@pytest.mark.parametrize("is_unstable", [False, True], ids=["stable", "unstable"])
async def test_a_branch_reuses_a_filled_column_that_was_left_out_before(branch_factory, branch_case, is_unstable):
    unstable.update({branch_case.maker} if is_unstable else ())
    table = await store_again(branch_factory, branch_case, fill=True)
    branch = branch_case.attach(table)
    (before,) = table.store.read_rows(branch_case.table)
    status = branch.status()
    assert [name for name, _ in (status.children[0] if branch_case.table == "page" else status).stale_columns] == [branch_case.output]

    assert await count_runs(branch.sync) == {branch_case.reader: 1}

    (after,) = table.store.read_rows(branch_case.table)
    assert after[branch_case.column] == before[branch_case.column]
    assert after[f"_provenance_{branch_case.column}"] == before[f"_provenance_{branch_case.column}"]
    branch_case.require_one_origin(table)
    assert branch.status().is_fresh and await count_runs(branch.sync) == {}


async def test_a_branch_fills_a_column_that_comes_out_the_same(branch_factory, branch_case):
    table = await store_again(branch_factory, branch_case, fill=False)
    branch = branch_case.attach(table)
    before = stamp(table, branch_case.column, branch_case.table)
    assert not branch.status().is_fresh

    assert await count_runs(branch.sync) == {branch_case.maker: 1, branch_case.reader: 1}

    assert stamp(table, branch_case.column, branch_case.table) == before
    branch_case.require_one_origin(table)
    assert branch.status().is_fresh and await count_runs(branch.sync) == {}
    assert table.status().is_fresh and await count_runs(lambda: table.update("d", note="n")) == {}


async def test_a_branch_refuses_to_fill_a_column_that_comes_out_differently(branch_factory, branch_case):
    unstable.add(branch_case.maker)
    table = await store_again(branch_factory, branch_case, fill=False)
    branch = branch_case.attach(table)
    await resolve(table.update("d", note="n"))
    stored = branch_case.rows(table)

    runs.clear()
    with pytest.raises(ReplayMismatchError, match="and this time it came out differently. A branch keeps the row's other columns") as refused:
        await resolve(branch.sync())

    assert dict(runs) == {branch_case.maker: 1}
    assert (refused.value.table, refused.value.column) == (branch_case.table, branch_case.column)
    assert refused.value.id == ("d" if branch_case.table == "doc" else "0")
    assert [{name: row[name] for name in before} for row, before in zip(branch_case.rows(table), stored, strict=True)] == stored

    await resolve(table.rederive("raw") if branch_case.table == "doc" else table.rederive_row("d"))
    assert await count_runs(branch.sync) == {branch_case.reader: 1}
    branch_case.require_one_origin(table)


async def test_a_branch_reports_a_refused_value_in_the_receipt_of_its_row(branch_factory, branch_case):
    unstable.add(branch_case.maker)
    table = await store_again(branch_factory, branch_case, fill=False, on_error="store")
    branch = branch_case.attach(table)
    stored = branch_case.rows(table)

    (receipt,) = (await resolve(branch.sync())).receipts

    assert (receipt.outcome, receipt.status) == (WriteOutcome.SKIPPED, RowStatus.ERROR)
    assert receipt.error.startswith(f"ReplayMismatchError: Row {'d' if branch_case.table == 'doc' else '0'!r} of table {branch_case.table!r}")
    assert [{name: row[name] for name in before} for row, before in zip(branch_case.rows(table), stored, strict=True)] == stored


async def test_a_refused_child_value_takes_back_the_child_rows_written_before_it(branch_factory):
    @node(output_name="scan")
    def scan(page_text: str) -> str:
        second_call = "scan_second_call" in unstable and runs["scan"] == 1
        return record_run("scan", f"{page_text}~{next(sequence)}" if second_call else page_text)

    steps = [split, fan_out(scan, title_page)]
    await resolve(branch_factory.open(steps, exclude=["scan"]).insert(doc_id="d", body="a b"))
    table = branch_factory.open(steps)
    branch = table.attach("sized", graph=Graph([split, fan_out(scan, size_page)]), outputs={"size": "page_size"})

    runs.clear()
    unstable.add("scan_second_call")
    with pytest.raises(ReplayMismatchError, match="Row '[01]' of table 'page' needs 'scan' again"):
        await resolve(branch.sync())

    assert dict(runs) == {"scan": 2, "size_page": 1}
    assert sorted((row["page_id"], row["scan"]) for row in table.store.read_rows("page")) == [("0", None), ("1", None)]


@node(output_name="raw")
def fetch_or_handle(body: str) -> str:
    text = record_run("fetch_or_handle", body)
    return Handle(text) if "fetch_or_handle" in unstable else text


@node(output_name="scan")
def scan_or_handle(page_text: str) -> str:
    text = record_run("scan_or_handle", page_text)
    return Handle(text) if "scan_or_handle" in unstable else text


@pytest.mark.parametrize("grain", ["root", "child"])
async def test_a_branch_refuses_a_value_nothing_can_compare_before_its_step_runs(branch_factory, grain):
    unstable.update({"fetch_or_handle", "scan_or_handle"})
    if grain == "root":
        steps, graph, output, column, name = [fetch_or_handle, name_it], Graph([fetch_or_handle, count_words]), "words", "raw", "doc"
    else:
        steps = [split, fan_out(scan_or_handle, title_page)]
        graph, output, column, name = Graph([split, fan_out(scan_or_handle, size_page)]), "page_size", "scan", "page"
    await resolve(branch_factory.open(steps, exclude=[column]).insert(doc_id="d", body="a", **({"style": "plain"} if grain == "root" else {})))
    table = branch_factory.open(steps)
    assert stamp(table, column, name).digest.kind == "opaque"
    branch = table.attach("sized", graph=graph, outputs={"size": output})

    runs.clear()
    with pytest.raises(ReplayMismatchError, match=f"table '{name}' needs '{column}' again, .* its type cannot be compared"):
        await resolve(branch.sync())

    assert dict(runs) == {}


@node(output_name="title")
def name_nothing(raw: str | None) -> str:
    return record_run("name_nothing", f"title of {raw}")


@node(output_name="words")
def count_nothing(raw: str | None) -> str:
    return record_run("count_nothing", f"words of {raw}")


async def test_a_branch_takes_a_returned_none_as_a_value(branch_factory):
    await resolve(branch_factory.open([find_nothing, name_nothing], exclude=["raw"]).insert(doc_id="d", body="a"))
    table = branch_factory.open([find_nothing, name_nothing])
    assert stamp(table, "raw").digest == NONE_DIGEST
    branch = table.attach("sized", graph=Graph([find_nothing, count_nothing]), outputs={"size": "words"})

    assert await count_runs(branch.sync) == {"count_nothing": 1}
    assert table.store.read_rows("doc")[0][branch.output("size").column] == "words of None"
    assert branch.status().is_fresh and await count_runs(branch.sync) == {}


@pytest.mark.parametrize("fill", [True, False], ids=["filled", "unfilled"])
async def test_a_branch_keeps_the_shared_readers_of_a_column_that_was_left_out_before(branch_factory, fill):
    """Their stamps hash the digest, and so does the stamp of the dict that a step makes from the column."""

    @node(output_name="pages")
    def split_raw(raw: str) -> dict[str, Page]:
        text = record_run("split_raw", raw)
        return {str(index): Page(page_text=word, page_style="plain") for index, word in enumerate(text.split())}

    steps = [fetch, name_it, split_raw, fan_out(scan_page, title_page)]
    await resolve(branch_factory.open(steps, exclude=["raw"]).insert(**DOC))
    table = branch_factory.open(steps)
    if fill:
        await resolve(table.rederive("raw", missing_only=True))
    graph = Graph([fetch, name_it, count_words, split_raw, fan_out(scan_page, title_page, size_page)])
    branch = table.attach("sized", graph=graph, outputs={"size": "page_size"})
    assert "title" not in dict(branch.status().stale_columns) and "pages" not in dict(branch.status().stale_columns)

    assert await count_runs(branch.sync) == {**({} if fill else {"fetch": 1}), "count_words": 1, "size_page": 2}
    assert branch.status().is_fresh


async def test_a_branch_that_fills_a_column_keeps_what_its_step_stored_beside_it(branch_factory):
    @node(output_name=("raw", "source"))
    def read(body: str) -> tuple[str, str]:
        return body.upper(), record_run("read", "web")

    @node(output_name="label")
    def label(source: str) -> str:
        return record_run("label", f"from {source}")

    unstable.add("read")
    await resolve(branch_factory.open([read, label], exclude=["raw"]).insert(doc_id="d", body="a b"))
    table = branch_factory.open([read, label])
    before = table.get("d")
    branch = table.attach("sized", graph=Graph([read, count_words]), outputs={"size": "words"})

    assert await count_runs(branch.sync) == {"read": 1, "count_words": 1}
    after = table.get("d")
    assert (after["raw"], after["source"], after["label"]) == ("A B", before["source"], f"from {before['source']}")


async def test_a_branch_reads_a_column_that_was_never_left_out_as_before(branch_factory, branch_case):
    unstable.add(branch_case.maker)
    table = branch_factory.open(branch_case.steps)
    await resolve(table.insert(doc_id="d", body="a", **({"style": "plain"} if branch_case.table == "doc" else {})))
    assert stamp(table, branch_case.column, branch_case.table).digest is None
    branch = branch_case.attach(table)

    assert await count_runs(branch.sync) == {branch_case.reader: 1}
    assert stamp(table, branch_case.column, branch_case.table).digest is None
    branch_case.require_one_origin(table)
    assert branch.status().is_fresh and await count_runs(branch.sync) == {}


def ephemeral(step: FunctionNode, **options) -> FunctionNode:
    return FunctionNode(step.func, name=step.name, output_name=step.data_outputs, ephemeral=True, **options)


def excluded_by(steps, exclude=()) -> dict[str, set[str]]:
    """By table, the columns that have a stamp and no value."""
    store = Graph(steps).as_table(identity="doc_id", store=SqliteTableStore(), exclude=exclude).store
    found: dict[str, set[str]] = {}
    for table in ("doc", "page"):
        names = store.column_names(table)
        stamped = {name.removeprefix("_provenance_") for name in names if name.startswith("_provenance_")}
        if hidden := stamped - set(names) - {"pages"}:
            found[table] = hidden
    return found


def test_exclude_and_ephemeral_name_the_same_thing():
    @node(output_name=("left", "right"))
    def halve(body: str) -> tuple[str, str]:
        return body, body

    inner = Graph([ephemeral(fetch), count_words], name="inner").as_node().rename_outputs(raw="source")

    assert excluded_by([fetch, name_it], ["raw"]) == excluded_by([ephemeral(fetch), name_it]) == {"doc": {"raw"}}
    assert excluded_by([ephemeral(fetch), name_it], ["title"]) == {"doc": {"raw", "title"}}
    assert excluded_by([halve], ["left"]) == {"doc": {"left"}}
    assert excluded_by([ephemeral(halve)]) == {"doc": {"left", "right"}}
    assert excluded_by([inner]) == {"doc": {"source"}}
    assert excluded_by([head, PAGES], ["scan"]) == excluded_by([head, PAGES], ["page.scan"]) == {"page": {"scan"}}
    assert excluded_by([split, PAGES], ["pages"]) == {}
    assert excluded_by([ephemeral(split), PAGES]) == {"doc": {"summary"}}


def test_an_output_of_a_type_no_store_takes_can_be_left_out(tmp_path):
    @node(output_name="raw")
    def pack(body: str) -> Blob:
        return Blob(parts={"body": body.encode() + b"\xff"})

    @node(output_name="size")
    def weigh(raw: Blob, style: str) -> str:
        return f"{style}{len(raw.parts['body'])}"

    table = Graph([pack, weigh]).as_table(identity="doc_id", store=SqliteTableStore(tmp_path / "t.db"), exclude=["raw"])
    table.insert(**DOC)
    table.update("d", style="bold")
    assert table.get("d")["size"] == "bold4"


def test_ephemeral_changes_nothing_outside_a_table():
    graph = Graph([ephemeral(fetch), name_it])
    assert SyncRunner().run(graph, body="a", style="s").values == {"raw": "A", "title": "s: A"}


def test_ephemeral_is_refused_where_it_means_nothing():
    with pytest.raises(ValueError, match="ephemeral=True has nothing to leave out on node 'note_it'"):

        @node(ephemeral=True)
        def note_it(body: str) -> None: ...

    with pytest.raises(TypeError, match="ephemeral must be True or False"):
        FunctionNode(fetch.func, output_name="raw", ephemeral="yes")


@interrupt(answer_name="reply")
def ask_raw(raw: str) -> StringQuestion:
    return StringQuestion(prompt=raw)


@node(output_name="note")
def use_reply(reply: str, raw: str) -> str:
    return raw + reply


@interrupt(answer_name="page_reply")
def ask_page(page_text: str) -> StringQuestion:
    return StringQuestion(prompt=page_text)


@node(output_name="n")
def bump(n: str) -> str:
    return n


@route(targets=["bump", END])
def is_done(n: str) -> str:
    return END


DOTTED = Graph([FunctionNode(head.func, output_name="scan")], name="page").as_node(namespaced=True)
ASKING = Graph([fetch, ask_raw, use_reply], name="asking").as_node()
LINEAGE = Graph([scan_page], name="page").as_node().map_over("pages", identity="page_id", lineage=("page_text",))
LEAVE = "and leave out a step's output instead."


def cannot(column: str, table: str, reason: str, fix: str) -> str:
    return f"as_table() cannot leave out {column!r} of table {table!r}.\n\n{reason}\n\nHow to fix: {fix}"


REFUSALS = {
    "unknown": (
        [fetch, name_it],
        ["rwa"],
        "as_table(exclude=...) names 'rwa', which no step makes.\n\nStep outputs: doc.raw, doc.title\n\nHow to fix: did you mean 'raw'?",
    ),
    "unknown in a table": (
        [head, PAGES],
        ["page.scna"],
        "as_table(exclude=...) names 'page.scna', which no step makes.\n\n"
        "Step outputs: doc.heading, page.page_size, page.page_title, page.scan\n\nHow to fix: did you mean 'page.scan'?",
    ),
    "in two tables": (
        [FunctionNode(head.func, output_name="scan"), PAGES],
        ["scan"],
        "as_table(exclude=...) cannot tell which column 'scan' is.\n\nMore than one table has it: doc.scan, page.scan.\n\n"
        "How to fix: name its table too, e.g. exclude=['doc.scan'].",
    ),
    "a dotted output": (
        [DOTTED, PAGES],
        ["page.scan"],
        "as_table(exclude=...) cannot tell which column 'page.scan' is.\n\n"
        "Table 'doc' has a column named 'page.scan', and 'page.scan' also reads as column 'scan' of table 'page'.\n\n"
        "How to fix: rename one of the two outputs.",
    ),
    "identity": (
        [fetch, FunctionNode(head.func, rename_inputs={"tag": "doc_id"}, output_name="heading")],
        ["doc_id"],
        cannot("doc_id", "doc", "'doc_id' is the identity, which names the rows.", f"take 'doc_id' out of exclude=, {LEAVE}"),
    ),
    "internal": (
        [fetch],
        ["_parent_id"],
        "as_table() cannot leave out '_parent_id'.\n\nThe table keeps that column for itself, and never shows it.\n\n"
        "How to fix: name an output of one of the graph's steps.",
    ),
    "lineage": (
        [head, LINEAGE],
        ["page_text"],
        cannot(
            "page_text",
            "page",
            "map_over(lineage=...) finds the row an item continues by its 'page_text'.",
            f"take 'page_text' out of exclude=, {LEAVE}",
        ),
    ),
    "source": (
        [fetch],
        ["body"],
        cannot("body", "doc", "A row is derived from its stored inputs, and it is an input of the graph.", f"take 'body' out of exclude=, {LEAVE}"),
    ),
    "brought dict": (
        [head, PAGES],
        ["pages"],
        cannot("pages", "doc", "A row is derived from its stored inputs, and it is an input of the graph.", f"take 'pages' out of exclude=, {LEAVE}"),
    ),
    "loop seed": (
        [ephemeral(bump), is_done],
        [],
        cannot(
            "n",
            "doc",
            "A row is derived from its stored inputs, and a step makes it, and the graph takes it as an input too.",
            f"drop ephemeral=True from step 'bump', {LEAVE}",
        ),
    ),
    "item field": (
        [split, PAGES],
        ["page_style"],
        cannot(
            "page_style",
            "page",
            "A row is derived from its stored inputs, and it is an input of the graph.",
            f"take 'page_style' out of exclude=, {LEAVE}",
        ),
    ),
    "item field no step reads": (
        [split, fan_out(scan_page)],
        ["page.page_style"],
        cannot(
            "page_style",
            "page",
            "'page_style' is a field of the mapped items, and only the outputs of steps can be left out.",
            f"take 'page.page_style' out of exclude=, {LEAVE}",
        ),
    ),
    "gate": (
        [is_wanted, fetch],
        ["_is_wanted"],
        cannot(
            "_is_wanted",
            "doc",
            "'_is_wanted' is a gate's decision, which tells the next write which steps did not run.",
            f"take '_is_wanted' out of exclude=, {LEAVE}",
        ),
    ),
    "answer": (
        [fetch, name_it, ask, rule],
        ["verdict"],
        cannot("verdict", "doc", "'verdict' is a person's answer, which no step can make again.", f"take 'verdict' out of exclude=, {LEAVE}"),
    ),
    "child asks inside": (
        [head, fan_out(scan_page, Graph([ask_page], name="asking").as_node())],
        ["page_reply"],
        cannot(
            "page_reply",
            "page",
            "Step 'asking' asks a person a question in its graph, so it cannot make 'page_reply' again alone.",
            "take 'page_reply' out of exclude=, or ask it outside that graph.",
        ),
    ),
    "asks inside": (
        [ASKING, head],
        ["note"],
        cannot(
            "note",
            "doc",
            "Step 'asking' asks a person a question in its graph, so it cannot make 'note' again alone.",
            "take 'note' out of exclude=, or ask it outside that graph.",
        ),
    ),
    "read to ask": (
        [fetch, ask_raw],
        ["raw"],
        cannot(
            "raw",
            "doc",
            "Step 'fetch' makes it before the question 'ask_raw', and step 'ask_raw' reads it to ask. "
            "The answer can come days later, in another write, and no row would hold the value by then.",
            "store 'raw', or make what 'ask_raw' needs from it in a step before the question.",
        ),
    ),
    "read after the answer": (
        [ephemeral(fetch), name_it, ask, FunctionNode(use_reply.func, rename_inputs={"reply": "verdict"}, output_name="note")],
        [],
        cannot(
            "raw",
            "doc",
            "Step 'fetch' makes it before the question 'ask', and step 'use_reply' reads it after the answer. "
            "The answer can come days later, in another write, and no row would hold the value by then.",
            "store 'raw', or make what 'use_reply' needs from it in a step before the question.",
        ),
    ),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_what_cannot_be_left_out_is_refused_when_the_table_is_made(case):
    steps, exclude, message = REFUSALS[case]

    graph = Graph(steps, entrypoint="bump" if case == "loop seed" else None)
    with pytest.raises(GraphConfigError) as refused:
        graph.as_table(identity="doc_id", store=SqliteTableStore(), exclude=exclude)

    assert str(refused.value) == message


def test_exclude_takes_a_list_of_names():
    for exclude in ("raw", [1]):
        with pytest.raises(TypeError, match="takes exclude as a list of names"):
            Graph([fetch]).as_table(identity="doc_id", store=SqliteTableStore(), exclude=exclude)


made_from: dict[str, dict[str, str | None]] = {}


def _step(name: str, reads: list[str], outputs: tuple[str, ...], width: int | None, gives_none: bool) -> FunctionNode:
    """A step over the names it ``reads``. A short ``width`` and ``None`` let a changed input stop early; with no ``width`` the
    value is unique to what it was made from."""

    def work(**given: str | None):
        text = record_run(name, f"{name}({','.join(map(str, given.values()))})")
        results = [None if gives_none else f"{output}:{text}"[-(width or 0) :] for output in outputs]
        made_from.update({value: dict(given) for value in results if value is not None})
        return results[0] if len(results) == 1 else tuple(results)

    kind = inspect.Parameter.POSITIONAL_OR_KEYWORD
    required = [inspect.Parameter(read, kind) for read in reads if read.startswith("s")]
    optional = [inspect.Parameter(read, kind, default=None) for read in reads if not read.startswith("s")]
    work.__signature__ = inspect.Signature([*required, *optional])  # type: ignore[attr-defined]
    return FunctionNode(work, name=name, output_name=outputs, version=f"{name}-{reads}-{width}-{gives_none}")


def _gate(target: str, source: str):
    def decide(**given: str) -> bool:
        return len(given[source]) > 1

    decide.__signature__ = inspect.Signature([inspect.Parameter(source, inspect.Parameter.POSITIONAL_OR_KEYWORD)])  # type: ignore[attr-defined]
    return IfElseNode(decide, when_true=target, when_false=END, name=f"{target}_gate", version=target)


def _random_steps(rng: random.Random, *, unique: bool = False) -> tuple[list[HyperNode], list[str]]:
    names = ["s0", "s1", "s2"]
    steps: list[HyperNode] = []
    for index in range(rng.randint(3, 7)):
        name = f"c{index}"
        outputs = (name, f"{name}b") if rng.random() < 0.25 else (name,)
        width = None if unique else rng.choice([1, 2, 99])
        near = names[-3:] if unique else names
        steps.append(_step(name, rng.sample(near, k=rng.randint(1, 3)), outputs, width, not unique and rng.random() < 0.15))
        if rng.random() < 0.2:
            steps.append(_gate(name, rng.choice(["s0", "s1", "s2"])))
        names.extend(outputs)
    return steps, names[3:]


def _random_write(rng: random.Random, columns: list[str]) -> tuple[str, Callable[..., object]]:
    sources = ["s0", "s1", "s2"]
    changes = {name: rng.choice("xyz") * rng.randint(1, 2) for name in rng.sample(sources, k=rng.randint(1, 2))}
    column = rng.choice(columns)
    writes: dict[str, Callable[..., object]] = {
        "update": lambda table: table.update("d", **changes),
        "note": lambda table: table.update("d", note="n"),
        "rederive": lambda table: table.rederive(column),
        "sync": lambda table: table.sync([{"doc_id": "d", **{name: table.get("d")[name] for name in sources}, **changes}]),
    }
    action = rng.choice(["update", "update", "update", *writes])
    return action, writes[action]


@pytest.mark.parametrize("seed", range(12))
async def test_random_writes_leave_what_a_table_that_stores_everything_has(factory, tmp_path_factory, seed):
    rng = random.Random(seed)
    steps, columns = _random_steps(rng)
    everything = TableFactory("sqlite", factory.runner, tmp_path_factory.mktemp("stored")).open(steps)
    exclude = rng.sample(columns, k=rng.randint(1, len(columns)))
    table = factory.open(steps, exclude=exclude)
    for target in (everything, table):
        await resolve(target.insert(doc_id="d", s0="a", s1="bb", s2="c"))

    for _ in range(8):
        if rng.random() < 0.2:
            exclude = rng.sample(columns, k=rng.randint(0, len(columns)))
            table = factory.open(steps, exclude=exclude)
        action, write = _random_write(rng, columns)
        await resolve(write(everything))
        step_runs = await count_runs(partial(write, table))

        assert max(step_runs.values(), default=0) <= 1, (action, step_runs)
        known = {name: value for name, value in everything.get("d").items() if name not in exclude}
        shown = table.get("d")
        assert shown.keys() == known.keys()
        for name, value in known.items():
            was_left_out = name in columns and stamp(table, name).digest is not None
            assert shown[name] == value or (shown[name] is None and was_left_out), (action, name)


def _require_one_origin(row: dict[str, str | None], columns: list[str]) -> None:
    """Every value of a row, and every value it was made from that the row does not show, is the only one of its name."""
    origin = {name: value for name, value in row.items() if value is not None}
    pending = [value for name, value in origin.items() if name in columns]
    while pending:
        for name, value in made_from[pending.pop()].items():
            if value is None:
                continue
            assert origin.setdefault(name, value) == value, name
            if name in columns and value not in pending:
                pending.append(value)


@pytest.mark.parametrize("seed", range(20))
async def test_every_column_of_a_row_was_made_from_the_same_values(factory, seed):
    """Steps that return another value each time: a write either leaves one row where all agree, or is refused and writes nothing."""
    rng = random.Random(seed)
    made_from.clear()
    steps, columns = _random_steps(rng, unique=True)
    unstable.update(name for name in columns if rng.random() < 0.8)
    table = factory.open(steps, exclude=rng.sample(columns, k=rng.randint(len(columns) // 2, len(columns) - 1)))
    await resolve(table.insert(doc_id="d", s0="a", s1="bb", s2="c"))

    for _ in range(8):
        _, write = _random_write(rng, columns)
        before = table.store.read_rows("doc")
        try:
            step_runs = await count_runs(partial(write, table))
        except ReplayMismatchError:
            step_runs = dict(runs)
            assert table.store.read_rows("doc") == before
        assert max(step_runs.values(), default=0) <= 1, step_runs
        _require_one_origin(table.get("d"), columns)


async def test_no_store_is_ever_given_a_left_out_value(factory, monkeypatch):
    handed: list[dict[str, object]] = []
    for store_type in (SqliteTableStore, LanceDBStore):
        written = store_type.write_rows
        monkeypatch.setattr(store_type, "write_rows", lambda self, name, rows, written=written: (handed.extend(rows), written(self, name, rows))[1])
    table = factory.open([fetch, name_it, count_words, split, PAGES], exclude=["raw", "summary", "scan"])
    await resolve(table.insert(**{**DOC, "body": "secret words"}))
    await resolve(table.update("d", style="bold"))
    await resolve(table.update("d", body="secret text"))
    await resolve(table.rederive("raw"))

    stored = [row for name in ("doc", "page") for row in table.store.read_rows(name)]
    assert all({"raw", "summary", "scan"}.isdisjoint(row) for row in (*handed, *stored))
    assert {"raw", "summary", "scan"}.isdisjoint([*table.store.column_names("doc"), *table.store.column_names("page")])


def test_leaving_columns_out_draws_the_same_graph(tmp_path):
    steps = [fetch, name_it, count_words, split, PAGES]
    views = [
        Graph(steps).as_table(identity="doc_id", store=SqliteTableStore(tmp_path / f"{index}.db"), exclude=exclude).visualize()
        for index, exclude in enumerate(([], ["raw", "summary", "scan"]))
    ]
    pictures = [picture._repr_html_() if hasattr(picture, "_repr_html_") else str(picture) for picture in views]
    assert pictures[0] == pictures[1]
