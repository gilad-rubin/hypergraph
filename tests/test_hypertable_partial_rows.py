"""One failing node degrades its own column, not the whole row (#323)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, TypedDict

import pytest
from pydantic import BaseModel

from hypergraph import END, Graph, NodeContext, SqliteCheckpointer, ifelse, interrupt, node, route
from hypergraph.materialization import ChangeReason, LanceDBStore, RowStatus, SqliteTableStore, WriteOutcome
from hypergraph.runners import AsyncRunner, SyncRunner
from tests.test_hypertable_on_error import MemoryStore

# ---------------------------------------------------------------------------
# A three-stage recipe: the expensive stages come first, the fragile one last.
# ---------------------------------------------------------------------------

calls: dict[str, int] = {}
failing: set[str] = set()


def _record(name: str) -> None:
    calls[name] = calls.get(name, 0) + 1
    if name in failing:
        raise RuntimeError(f"{name} service is down")


@node(output_name="extracted")
def extract(text: str) -> str:
    _record("extract")
    return text.upper()


@node(output_name="summary")
def summarize(extracted: str) -> str:
    _record("summarize")
    return extracted[:5]


@node(output_name="embedding")
def embed(summary: str) -> str:
    _record("embed")
    return f"vec({summary})"


# A branch the failure cannot reach, and a node that legitimately returns None.


@node(output_name="aside")
def aside(extracted: str) -> str:
    _record("aside")
    return f"aside({extracted})"


@node(output_name="maybe")
def maybe(extracted: str) -> str | None:
    _record("maybe")
    return None


@node(output_name="tail")
def tail(maybe: str | None) -> str:
    _record("tail")
    return f"tail({maybe})"


@pytest.fixture(autouse=True)
def _reset() -> None:
    calls.clear()
    failing.clear()


def _table(store: MemoryStore, runner=None, **kwargs):
    return Graph([extract, summarize, embed]).as_table(
        identity="doc_id",
        store=store,
        on_error="store",
        runner=runner or SyncRunner(),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# The record shape
# ---------------------------------------------------------------------------


def test_a_late_failure_keeps_the_earlier_columns_and_names_the_failed_one() -> None:
    table = _table(MemoryStore())
    failing.add("embed")

    receipt = table.insert(doc_id="d1", text="hello world")

    row = table.get("d1")
    assert row["extracted"] == "HELLO WORLD"
    assert row["summary"] == "HELLO"
    assert row["embedding"] is None
    assert receipt.status is RowStatus.PARTIAL
    assert not receipt.failed
    assert table.errors() == ()

    (partial,) = table.partial()
    assert partial.id == "d1"
    (change,) = partial.changes
    assert change.column == "embedding"
    assert change.reason is ChangeReason.NODE_ERROR
    assert change.node == "embed"
    assert change.error == "RuntimeError: embed service is down"


def test_a_column_the_failure_blocked_reads_as_an_upstream_error() -> None:
    table = _table(MemoryStore())
    failing.add("summarize")

    table.insert(doc_id="d1", text="hello world")

    (partial,) = table.partial()
    assert partial.row["extracted"] == "HELLO WORLD"
    by_column = {change.column: change for change in partial.changes}
    assert by_column["summary"].reason is ChangeReason.NODE_ERROR
    assert by_column["embedding"].reason is ChangeReason.UPSTREAM_ERROR
    assert by_column["embedding"].node == "embed"
    assert by_column["embedding"].error is None
    assert calls.get("embed") is None


def test_a_column_the_failure_cannot_reach_reads_as_not_run() -> None:
    """`aside` does not depend on the failed node — the run simply ended first."""
    store = MemoryStore()
    table = Graph([extract, summarize, embed, aside]).as_table(
        identity="doc_id",
        store=store,
        on_error="store",
        runner=SyncRunner(),
    )
    failing.add("summarize")

    table.insert(doc_id="d1", text="hello world")

    assert calls.get("aside") is None, "the superstep ended before aside was scheduled"
    (partial,) = table.partial()
    by_column = {change.column: change for change in partial.changes}
    assert by_column["summary"].reason is ChangeReason.NODE_ERROR
    assert by_column["embedding"].reason is ChangeReason.UPSTREAM_ERROR
    assert by_column["aside"].reason is ChangeReason.NOT_RUN
    assert by_column["aside"].node == "aside"
    assert by_column["aside"].error is None
    assert partial.row["extracted"] == "HELLO WORLD"


def test_a_node_that_returned_none_is_a_value_not_a_change() -> None:
    """`maybe` ran and returned None. Nothing failed on it, so nothing is recorded."""
    store = MemoryStore()
    table = Graph([extract, maybe, tail]).as_table(
        identity="doc_id",
        store=store,
        on_error="store",
        runner=SyncRunner(),
    )
    failing.add("tail")

    table.insert(doc_id="d1", text="hello world")

    assert calls["maybe"] == 1
    (partial,) = table.partial()
    assert [change.column for change in partial.changes] == ["tail"]
    assert partial.changes[0].reason is ChangeReason.NODE_ERROR
    assert partial.row["maybe"] is None
    assert partial.row["extracted"] == "HELLO WORLD"


def test_a_partial_row_reads_as_needing_heal() -> None:
    table = _table(MemoryStore())
    failing.add("embed")
    table.insert(doc_id="d1", text="hello world")

    status = table.status()

    assert status.total == 1
    assert status.fresh == 0
    assert status.stale == 1
    assert status.errored == 0
    assert status.stale_ids == ("d1",)
    assert dict(status.stale_columns)["embedding"] == 1
    assert not status.is_fresh


# ---------------------------------------------------------------------------
# The retry
# ---------------------------------------------------------------------------


def test_healing_a_partial_row_re_derives_only_the_nulled_column() -> None:
    table = _table(MemoryStore())
    failing.add("embed")
    table.insert(doc_id="d1", text="hello world")
    assert calls == {"extract": 1, "summarize": 1, "embed": 1}

    failing.clear()
    receipt = table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls == {"extract": 1, "summarize": 1, "embed": 2}, "the expensive stages must not be paid twice"
    assert table.get("d1")["embedding"] == "vec(HELLO)"
    assert table.partial() == ()
    assert table.status().is_fresh
    assert receipt.completed


def test_a_second_failure_keeps_what_the_first_one_saved() -> None:
    table = _table(MemoryStore())
    failing.add("embed")
    table.insert(doc_id="d1", text="hello world")

    table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls == {"extract": 1, "summarize": 1, "embed": 2}
    row = table.get("d1")
    assert row["extracted"] == "HELLO WORLD"
    assert row["summary"] == "HELLO"
    assert row["embedding"] is None
    assert table.errors() == ()
    (partial,) = table.partial()
    assert [change.column for change in partial.changes] == ["embedding"]


def test_a_source_change_still_re_derives_the_whole_row() -> None:
    table = _table(MemoryStore())
    failing.add("embed")
    table.insert(doc_id="d1", text="hello world")
    failing.clear()

    table.sync([{"doc_id": "d1", "text": "goodbye world"}])

    assert calls == {"extract": 2, "summarize": 2, "embed": 2}
    assert table.get("d1")["embedding"] == "vec(GOODB)"
    assert table.partial() == ()


# ---------------------------------------------------------------------------
# What a partial row refuses to claim
# ---------------------------------------------------------------------------


def test_a_first_node_failure_is_still_a_total_loss_error_row() -> None:
    """Nothing survived, so there is no column granularity to claim."""
    table = _table(MemoryStore())
    failing.add("extract")

    receipt = table.insert(doc_id="d1", text="hello world")

    assert receipt.failed
    assert receipt.status is RowStatus.ERROR
    assert table.partial() == ()
    assert table.errors()[0].id == "d1"
    assert "RuntimeError: extract service is down" in table.errors()[0].error
    assert table.get("d1")["extracted"] is None


def test_an_unattributable_failure_is_still_a_total_loss_error_row() -> None:
    """A plan-level failure names no node, so the row keeps its old shape."""
    store = MemoryStore()
    table = _table(store)

    receipt = table.insert(doc_id="d1")

    assert receipt.failed
    assert "MissingInputError" in receipt.error
    assert table.partial() == ()
    assert table.errors()[0].id == "d1"


@node
def notify(extracted: str) -> None:
    _record("notify")


def _notify_table(nodes, runner=None):
    return Graph(nodes).as_table(identity="doc_id", store=MemoryStore(), on_error="store", runner=runner or SyncRunner())


def test_a_failing_node_with_no_output_is_still_a_total_loss_error_row() -> None:
    """`notify` owns no stored column: no change entry can name it, and a partial
    row's column-scoped heal would never run it again — so the row stays ERROR
    and the retry re-runs it."""
    table = _notify_table([extract, summarize, notify])
    failing.add("notify")

    receipt = table.insert(doc_id="d1", text="hello world")

    assert receipt.status is RowStatus.ERROR
    assert table.partial() == ()

    failing.clear()
    table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls["notify"] == 2, "the failed node must run again"
    assert table.status().is_fresh


def test_a_failed_no_output_node_beside_a_nulled_column_is_an_error_row_retried_in_full() -> None:
    """`notify` raised before `summarize` was scheduled. The nulled columns would
    make a partial row, but none of its entries would name `notify`."""
    table = _notify_table([extract, notify, summarize, embed])
    failing.add("notify")

    receipt = table.insert(doc_id="d1", text="hello world")

    assert calls.get("summarize") is None, "the run ended before summarize was scheduled"
    assert receipt.status is RowStatus.ERROR
    assert table.partial() == ()

    failing.clear()
    calls.clear()
    table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls == {"extract": 1, "notify": 1, "summarize": 1, "embed": 1}
    assert table.status().is_fresh


def test_on_error_raise_still_raises_and_stores_nothing() -> None:
    store = MemoryStore()
    table = Graph([extract, summarize, embed]).as_table(identity="doc_id", store=store, runner=SyncRunner())
    failing.add("embed")

    with pytest.raises(RuntimeError, match="embed service is down"):
        table.insert(doc_id="d1", text="hello world")

    assert store.rows.get("doc", []) == []


# ---------------------------------------------------------------------------
# A failing fan-out boundary (#464)
#
# `split` produces the items a child table maps over. The parent stores no
# column for them, so a failure there has no stored column of its own to null.
# ---------------------------------------------------------------------------


class Word(TypedDict):
    word_id: str
    text: str


@node(output_name="words")
def split(extracted: str) -> list[Word]:
    _record("split")
    return [Word(word_id=f"w{i}", text=word) for i, word in enumerate(extracted.split())]


@node(output_name="tagged")
def tag(text: str) -> str:
    _record("tag")
    return f"tag:{text}"


def _word_node():
    return Graph([tag], name="word").as_node().map_over("words", identity="word_id")


def _fanout_table(store: MemoryStore, runner=None, *, on_error="store"):
    return Graph([extract, summarize, split, _word_node()], name="doc").as_table(
        identity="doc_id",
        store=store,
        on_error=on_error,
        runner=runner or SyncRunner(),
    )


def _words(table) -> list[tuple[str, str]]:
    return sorted((row["word_id"], row["tagged"]) for row in table.child("word").rows(parent="d1"))


ARMS = ("a fresh insert", "a re-sync on new text")
GAMMA = [{"doc_id": "d1", "text": "gamma delta"}]


def _fail_the_boundary(table, arm: str):
    """Write d1 on "gamma delta" while the boundary is down — as a new row (the
    full-derive arm) or over a healthy row on older text (the reconcile arm)."""
    if arm == "a re-sync on new text":
        table.sync([{"doc_id": "d1", "text": "alpha beta"}])
    failing.add("split")
    calls.clear()
    return table.sync(GAMMA)


def test_a_failing_fanout_boundary_keeps_the_columns_that_succeeded() -> None:
    table = _fanout_table(MemoryStore())

    receipt = _fail_the_boundary(table, "a re-sync on new text")

    (row_receipt,) = receipt.receipts
    assert row_receipt.status is RowStatus.PARTIAL
    assert row_receipt.error == "RuntimeError: split service is down"
    assert calls == {"extract": 1, "summarize": 1, "split": 1}
    row = table.get("d1")
    assert row["extracted"] == "GAMMA DELTA"
    assert row["summary"] == "GAMMA"
    assert table.errors() == ()
    status = table.status()
    assert (status.stale, status.errored) == (1, 0)
    assert status.stale_columns == (), "the parent stores no column for the fan-out"
    assert _words(table) == [("w0", "tag:ALPHA"), ("w1", "tag:BETA")], "the earlier child rows stay as they are"


@pytest.mark.parametrize("arm", ARMS)
def test_a_failing_fanout_boundary_names_the_fan_out_it_could_not_build(arm: str) -> None:
    table = _fanout_table(MemoryStore())

    _fail_the_boundary(table, arm)

    (partial,) = table.partial()
    (change,) = partial.changes
    assert change.column == "words", "the map_over input, not a stored column"
    assert change.reason is ChangeReason.NODE_ERROR
    assert change.node == "split"
    assert change.error == "RuntimeError: split service is down"
    assert partial.row["summary"] == "GAMMA"


@pytest.mark.parametrize("arm", ARMS)
def test_healing_a_failed_fanout_re_runs_only_the_boundary(arm: str) -> None:
    table = _fanout_table(MemoryStore())
    _fail_the_boundary(table, arm)

    failing.clear()
    calls.clear()
    receipt = table.sync(GAMMA)

    assert calls == {"split": 1, "tag": 2}, "extract and summarize must not be paid twice"
    assert _words(table) == [("w0", "tag:GAMMA"), ("w1", "tag:DELTA")]
    assert receipt.completed
    assert table.partial() == ()
    assert table.status().is_fresh

    calls.clear()
    again = table.sync(GAMMA)

    assert calls == {}, "a healed row converges"
    assert again.receipts[0].outcome is WriteOutcome.SKIPPED


@node(output_name="letters")
def count_letters(text: str) -> int:
    _record("count_letters")
    return len(text)


class KeyedWord(TypedDict):
    word_id: str
    length_id: str
    text: str


@node(output_name="words")
def split_keyed(extracted: str) -> list[KeyedWord]:
    _record("split")
    return [KeyedWord(word_id=f"w{i}", length_id=f"l{i}", text=word) for i, word in enumerate(extracted.split())]


def test_two_child_tables_over_one_fan_out_get_one_entry() -> None:
    """Two child tables over one input need distinct child identities: a table is
    named after its identity, so one identity would make them one table."""
    lengths = Graph([count_letters], name="word_length").as_node().map_over("words", identity="length_id")
    table = Graph([extract, summarize, split_keyed, _word_node(), lengths], name="doc").as_table(
        identity="doc_id",
        store=MemoryStore(),
        on_error="store",
        runner=SyncRunner(),
    )

    _fail_the_boundary(table, "a fresh insert")

    (partial,) = table.partial()
    assert [(change.column, change.reason, change.node) for change in partial.changes] == [
        ("words", ChangeReason.NODE_ERROR, "split_keyed"),
    ]


def test_a_fanout_boundary_failure_with_nothing_else_derived_is_still_an_error_row() -> None:
    """With `extracted` a source, the boundary is the only derived producer: nothing stood."""
    table = Graph([split, _word_node()], name="doc").as_table(
        identity="doc_id",
        store=MemoryStore(),
        on_error="store",
        runner=SyncRunner(),
    )
    failing.add("split")

    receipt = table.insert(doc_id="d1", extracted="gamma delta")

    assert receipt.status is RowStatus.ERROR
    assert table.partial() == ()
    assert table.errors()[0].error == "RuntimeError: split service is down"


def test_a_non_boundary_failure_in_a_fanout_graph_names_no_fan_out() -> None:
    table = _fanout_table(MemoryStore())
    table.sync([{"doc_id": "d1", "text": "alpha beta"}])
    failing.add("summarize")

    table.sync([{"doc_id": "d1", "text": "gamma delta"}])

    (partial,) = table.partial()
    columns = [change.column for change in partial.changes]
    assert "summary" in columns
    assert "words" not in columns


def test_a_failing_fanout_boundary_inside_a_mounted_graph_is_blamed_by_its_path() -> None:
    stage = Graph([split], name="split_stage").as_node(name="split_stage")
    table = Graph([extract, summarize, stage, _word_node()], name="doc").as_table(
        identity="doc_id",
        store=MemoryStore(),
        on_error="store",
        runner=SyncRunner(),
    )
    failing.add("split")

    receipt = table.insert(doc_id="d1", text="gamma delta")

    assert receipt.status is RowStatus.PARTIAL
    (partial,) = table.partial()
    (change,) = partial.changes
    assert (change.column, change.reason, change.node) == ("words", ChangeReason.NODE_ERROR, "split_stage/split")
    assert partial.row["summary"] == "GAMMA"


def test_on_error_raise_still_raises_on_a_failing_fanout_boundary_and_stores_nothing() -> None:
    store = MemoryStore()
    table = _fanout_table(store, on_error="raise")
    failing.add("split")

    with pytest.raises(RuntimeError, match="split service is down"):
        table.insert(doc_id="d1", text="gamma delta")

    assert store.rows.get("doc", []) == []
    assert store.rows.get("word", []) == []


# ---------------------------------------------------------------------------
# A real store
# ---------------------------------------------------------------------------


def _lance_table(path: str):
    from hypergraph.materialization import LanceDBStore

    return Graph([extract, summarize, embed]).as_table(
        identity="doc_id",
        store=LanceDBStore(path),
        on_error="store",
        runner=SyncRunner(),
    )


def test_a_partial_row_round_trips_through_lancedb_and_heals_there(tmp_path) -> None:
    path = str(tmp_path / "partial_store")
    failing.add("embed")
    _lance_table(path).insert(doc_id="d1", text="hello world")

    reader = _lance_table(path)
    (partial,) = reader.partial()
    assert partial.changes[0].column == "embedding"
    assert partial.changes[0].error == "RuntimeError: embed service is down"
    assert partial.row["summary"] == "HELLO"
    assert reader.status().stale_ids == ("d1",)

    failing.clear()
    _lance_table(path).sync([{"doc_id": "d1", "text": "hello world"}])

    healed = _lance_table(path)
    assert calls == {"extract": 1, "summarize": 1, "embed": 2}
    assert healed.get("d1")["embedding"] == "vec(HELLO)"
    assert healed.partial() == ()
    assert healed.status().is_fresh


def test_a_store_written_before_changes_existed_takes_a_partial_row(tmp_path) -> None:
    """The _changes column is additive: an existing table grows it on first use."""
    from dataclasses import replace

    from hypergraph.materialization import LanceDBStore
    from hypergraph.materialization._schema import CHANGES_COLUMN, analyze_table

    path = str(tmp_path / "legacy_store")
    spec = analyze_table(Graph([extract, summarize, embed]), "doc_id", {}, [])
    LanceDBStore(path).open(replace(spec, columns=[column for column in spec.columns if column.name != CHANGES_COLUMN]), [])
    assert CHANGES_COLUMN not in LanceDBStore(path).column_names("doc")

    failing.add("embed")
    receipt = _lance_table(path).insert(doc_id="d1", text="hello world")

    assert receipt.status is RowStatus.PARTIAL
    assert CHANGES_COLUMN in LanceDBStore(path).column_names("doc")
    (partial,) = _lance_table(path).partial()
    assert partial.changes[0].column == "embedding"


def _real_store(kind: str, tmp_path):
    from hypergraph.materialization import LanceDBStore, SqliteTableStore

    return LanceDBStore(str(tmp_path / "lance")) if kind == "lance" else SqliteTableStore(str(tmp_path / "table.db"))


@pytest.mark.parametrize("arm", ARMS)
@pytest.mark.parametrize("kind", ["lance", "sqlite"])
def test_two_child_tables_over_one_fan_out_open_fail_and_heal_on_a_real_store(kind: str, arm: str, tmp_path) -> None:
    """Both child tables share one boundary stamp column, so the parent table opens on a real store."""
    lengths = Graph([count_letters], name="word_length").as_node().map_over("words", identity="length_id")
    table = Graph([extract, summarize, split_keyed, _word_node(), lengths], name="doc").as_table(
        identity="doc_id",
        store=_real_store(kind, tmp_path),
        on_error="store",
        runner=SyncRunner(),
    )

    receipt = _fail_the_boundary(table, arm)

    assert receipt.receipts[0].status is RowStatus.PARTIAL
    (partial,) = table.partial()
    assert [(change.column, change.reason, change.node) for change in partial.changes] == [
        ("words", ChangeReason.NODE_ERROR, "split_keyed"),
    ]

    failing.clear()
    calls.clear()
    healed = table.sync(GAMMA)

    # Loose on purpose: the heal runs the boundary once per child table over one
    # map_over input (split runs twice here), filed as its own issue (D45).
    assert calls.pop("split") >= 1
    assert calls == {"tag": 2, "count_letters": 2}, "extract and summarize must not be paid twice"
    assert healed.completed
    assert _words(table) == [("w0", "tag:GAMMA"), ("w1", "tag:DELTA")]
    assert sorted((row["length_id"], row["letters"]) for row in table.child("length").rows(parent="d1")) == [("l0", 5), ("l1", 5)]
    assert table.partial() == ()
    assert table.status().is_fresh

    calls.clear()
    again = table.sync(GAMMA)

    assert calls == {}, "a healed row converges"
    assert again.receipts[0].outcome is WriteOutcome.SKIPPED


# ---------------------------------------------------------------------------
# Receipts, nested graphs, async parity
# ---------------------------------------------------------------------------


def test_a_sync_receipt_separates_partial_rows_from_errors() -> None:
    table = _table(MemoryStore())
    failing.update({"embed"})

    receipt = table.sync([{"doc_id": "d1", "text": "hello world"}, {"doc_id": "d2", "text": "second doc"}])

    assert {row.id for row in receipt.partial} == {"d1", "d2"}
    assert receipt.errors == ()
    assert not receipt.completed
    assert not receipt.failed


def test_a_failure_inside_a_mounted_graph_is_blamed_on_its_column() -> None:
    store = MemoryStore()
    stage = Graph([embed], name="embedding_stage")
    table = Graph([extract, summarize, stage.as_node(name="embed_stage")]).as_table(
        identity="doc_id",
        store=store,
        on_error="store",
        runner=SyncRunner(),
    )
    failing.add("embed")

    table.insert(doc_id="d1", text="hello world")

    (partial,) = table.partial()
    (change,) = partial.changes
    assert change.column == "embedding"
    assert change.reason is ChangeReason.NODE_ERROR
    assert change.node == "embed_stage/embed"
    assert partial.row["summary"] == "HELLO"


@pytest.mark.asyncio
async def test_async_keeps_the_same_partial_row_and_heals_it_the_same_way() -> None:
    table = _table(MemoryStore(), runner=AsyncRunner())
    failing.add("embed")

    await table.insert(doc_id="d1", text="hello world")

    (partial,) = table.partial()
    assert partial.changes[0].column == "embedding"
    assert partial.row["summary"] == "HELLO"
    assert table.status().stale == 1

    failing.clear()
    await table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls == {"extract": 1, "summarize": 1, "embed": 2}
    assert table.get("d1")["embedding"] == "vec(HELLO)"
    assert table.partial() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ARMS)
async def test_async_keeps_the_same_fanout_partial_row_and_heals_it_the_same_way(arm: str) -> None:
    table = _fanout_table(MemoryStore(), runner=AsyncRunner())
    if arm == "a re-sync on new text":
        await table.sync([{"doc_id": "d1", "text": "alpha beta"}])
    failing.add("split")
    calls.clear()

    receipt = await table.sync(GAMMA)

    assert receipt.receipts[0].status is RowStatus.PARTIAL
    assert table.get("d1")["summary"] == "GAMMA"
    (partial,) = table.partial()
    (change,) = partial.changes
    assert (change.column, change.reason, change.node, change.error) == (
        "words",
        ChangeReason.NODE_ERROR,
        "split",
        "RuntimeError: split service is down",
    )

    failing.clear()
    calls.clear()
    healed = await table.sync(GAMMA)

    assert calls == {"split": 1, "tag": 2}
    assert _words(table) == [("w0", "tag:GAMMA"), ("w1", "tag:DELTA")]
    assert healed.completed
    assert table.partial() == ()

    calls.clear()
    again = await table.sync(GAMMA)

    assert calls == {}, "a healed row converges"
    assert again.receipts[0].outcome is WriteOutcome.SKIPPED


@pytest.mark.asyncio
async def test_async_a_failed_no_output_node_beside_a_failed_boundary_is_an_error_row_retried_in_full() -> None:
    """`split` and `notify` raise in one superstep. The fan-out entry would name
    `split` only, so a partial row would drop `notify`'s failure for good."""
    table = _notify_table([extract, summarize, split, notify, _word_node()], runner=AsyncRunner())
    failing.update({"split", "notify"})

    receipt = await table.sync(GAMMA)

    assert (calls["split"], calls["notify"]) == (1, 1), "both raised"
    assert receipt.receipts[0].status is RowStatus.ERROR
    assert table.partial() == ()

    failing.clear()
    calls.clear()
    await table.sync(GAMMA)

    assert calls == {"extract": 1, "summarize": 1, "split": 1, "notify": 1, "tag": 2}
    assert table.status().is_fresh


@pytest.mark.asyncio
async def test_async_a_mounted_graph_whose_inner_nodes_both_raised_stays_partial() -> None:
    """Both failures belong to `stage`, which the heal re-runs whole — so the
    entries name `stage` once and still cover both."""
    stage = Graph([summarize, aside], name="stage").as_node(name="stage")
    table = _notify_table([extract, stage], runner=AsyncRunner())
    failing.update({"summarize", "aside"})

    receipt = await table.insert(doc_id="d1", text="hello world")

    assert (calls["summarize"], calls["aside"]) == (1, 1), "both raised"
    assert receipt.status is RowStatus.PARTIAL
    (partial,) = table.partial()
    assert {change.node.split("/", 1)[0] for change in partial.changes} == {"stage"}

    failing.clear()
    calls.clear()
    await table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls == {"summarize": 1, "aside": 1}, "only the mounted graph re-runs"
    assert table.status().is_fresh


@pytest.mark.asyncio
async def test_async_a_failed_no_output_node_beside_a_nulled_column_is_an_error_row_retried_in_full() -> None:
    table = _notify_table([extract, notify, summarize, embed], runner=AsyncRunner())
    failing.add("notify")

    receipt = await table.insert(doc_id="d1", text="hello world")

    assert receipt.status is RowStatus.ERROR
    assert table.partial() == ()

    failing.clear()
    calls.clear()
    await table.sync([{"doc_id": "d1", "text": "hello world"}])

    assert calls == {"extract": 1, "notify": 1, "summarize": 1, "embed": 1}
    assert table.status().is_fresh


# ---------------------------------------------------------------------------
# A stopped run leaves a row unfinished, never complete
# ---------------------------------------------------------------------------


class StopControl:
    """Calls a table from inside a run, and stops that run while one named step is running."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.runner = SyncRunner() if kind == "sync" else AsyncRunner()
        self.at: str | None = None
        self.calls: dict[str, int] = {}

    def table_runner(self) -> SyncRunner | AsyncRunner:
        return SyncRunner() if self.kind == "sync" else AsyncRunner()

    def step(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1
        if name == self.at:
            self.runner.stop("ingest")

    def call(self, operation: Callable[[], Any]) -> Any:
        """The operation's receipt, with nothing stopped."""
        if self.kind == "sync":
            return operation()

        async def settle() -> Any:
            return await operation()

        return asyncio.run(settle())

    def stop(self, at: str, operation: Callable[[], Any]) -> Any:
        """The operation's receipt when its run is stopped at ``at``; ``"start"`` is before the table runs anything."""

        @node(output_name="receipt")
        def act() -> object:
            self.step("start")
            return operation()

        @node(output_name="receipt")
        async def act_async() -> object:
            self.step("start")
            return await operation()

        self.at = at
        try:
            if self.kind == "sync":
                result = self.runner.run(Graph([act]), workflow_id="ingest")
            else:
                result = asyncio.run(self.runner.run(Graph([act_async]), workflow_id="ingest"))
        finally:
            self.at = None
        assert result.stopped, "the run must really have been stopped"
        return result["receipt"]


@pytest.fixture(params=["sync", "async"])
def control(request) -> StopControl:
    return StopControl(request.param)


@pytest.fixture(params=["sqlite", "lancedb"])
def durable_store(request, tmp_path) -> SqliteTableStore | LanceDBStore:
    return SqliteTableStore(tmp_path / "t.db") if request.param == "sqlite" else LanceDBStore(str(tmp_path / "t"))


def _judged_table(control: StopControl, store, *, on_error: str = "store", tail: tuple[Any, ...] = ()):
    @node(output_name="answer")
    def write_answer(question: str) -> str:
        control.step("answer")
        return f"Answer to {question}"

    @node(output_name="verdict")
    def judge(answer: str) -> str:
        control.step("judge")
        return f"pass: {answer}"

    return Graph([write_answer, judge, *tail], name="case").as_table(
        name="cases", identity="example_id", store=store, runner=control.table_runner(), on_error=on_error
    )


def test_a_stop_between_two_steps_keeps_the_first_and_the_next_write_fills_in_the_second(control, durable_store) -> None:
    table = _judged_table(control, durable_store)

    receipt = control.stop("answer", lambda: table.insert(example_id="e1", question="q1"))

    assert receipt.status is RowStatus.PARTIAL
    (partial,) = table.partial()
    assert partial.row == {"example_id": "e1", "question": "q1", "answer": "Answer to q1", "verdict": None}
    assert [(change.column, change.reason, change.node) for change in partial.changes] == [("verdict", ChangeReason.NOT_RUN, "judge")]
    assert not table.status().is_fresh

    receipt = control.call(lambda: table.insert(example_id="e1", question="q1"))

    assert receipt.status is RowStatus.COMPLETE
    assert table.get("e1")["verdict"] == "pass: Answer to q1"
    assert table.status().is_fresh
    assert control.calls == {"start": 1, "answer": 1, "judge": 1}, "the finished step is not paid for twice"


def test_a_stop_before_the_first_step_never_reads_as_complete(control, durable_store) -> None:
    table = _judged_table(control, durable_store)

    receipt = control.stop("start", lambda: table.insert(example_id="e1", question="q1"))

    assert receipt.status is not RowStatus.COMPLETE
    assert table.status().fresh == 0

    control.call(lambda: table.sync([{"example_id": "e1", "question": "q1"}]))

    assert table.get("e1")["verdict"] == "pass: Answer to q1"
    assert table.status().is_fresh
    assert table.errors() == () and table.partial() == ()


def test_a_stop_after_the_last_step_leaves_a_complete_row(control, durable_store) -> None:
    table = _judged_table(control, durable_store)

    receipt = control.stop("judge", lambda: table.insert(example_id="e1", question="q1"))

    assert receipt.status is RowStatus.COMPLETE
    assert table.get("e1")["verdict"] == "pass: Answer to q1"
    assert table.partial() == ()


@pytest.mark.parametrize("on_error", ["store", "raise"])
def test_every_row_of_a_stopped_map_is_filled_in_by_the_next_run(durable_store, on_error) -> None:
    async def scenario() -> None:
        started = 0
        all_started, release = asyncio.Event(), asyncio.Event()

        @node(output_name="answer")
        async def write_answer(question: str) -> str:
            nonlocal started
            started += 1
            if started == 6:
                all_started.set()
            await release.wait()
            return f"Answer to {question}"

        @node(output_name="verdict")
        async def judge(answer: str) -> str:
            return "pass"

        table = Graph([write_answer, judge], name="case").as_table(
            name="cases", identity="example_id", store=durable_store, runner=AsyncRunner(), on_error=on_error
        )
        save = Graph([table.as_node(name="save")], name="run")
        rows = {"example_id": [f"e{i}" for i in range(6)], "question": [f"q{i}" for i in range(6)]}

        def start():
            return AsyncRunner().start_map(save, rows, map_over=["example_id", "question"], max_concurrency=10)

        handle = start()
        await all_started.wait()
        handle.stop()
        release.set()
        stopped = await handle.result(raise_on_failure=False)

        assert stopped.stopped and not stopped.any_failed
        saved = 6 if on_error == "store" else 0
        assert (table.count(), len(table.partial())) == (saved, saved)
        assert sorted(row["answer"] for row in table.rows()) == [f"Answer to q{i}" for i in range(saved)]

        await start().result()

        assert [row["verdict"] for row in table.rows()] == ["pass"] * 6
        assert table.status().is_fresh

    asyncio.run(scenario())


@pytest.mark.parametrize("on_error", ["store", "raise"])
def test_a_workflow_resumed_after_a_stop_finishes_the_row(durable_store, tmp_path, on_error) -> None:
    """The step that saved an unfinished row is not a completed step, so a resume runs it again."""

    async def scenario() -> None:
        checkpointer = SqliteCheckpointer(str(tmp_path / "home.db"))
        runner = AsyncRunner(checkpointer=checkpointer)
        stopping = True

        @node(output_name="answer")
        def write_answer(question: str) -> str:
            if stopping:
                runner.stop("ingest")
            return f"Answer to {question}"

        @node(output_name="verdict")
        def judge(answer: str) -> str:
            return "pass"

        table = Graph([write_answer, judge], name="case").as_table(
            name="cases", identity="example_id", store=durable_store, runner=AsyncRunner(), on_error=on_error
        )
        save = Graph([table.as_node(name="save")], name="run")
        try:
            stopped = await runner.run(save, {"example_id": "e1", "question": "q1"}, workflow_id="ingest")
            assert stopped.stopped
            stopping = False

            resumed = await runner.run(save, {"example_id": "e1", "question": "q1"}, workflow_id="ingest")

            assert resumed["receipt"].status is RowStatus.COMPLETE
            assert table.get("e1")["verdict"] == "pass"
        finally:
            await checkpointer.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("at", ["start", "answer"])
def test_an_update_that_was_stopped_is_finished_by_the_next_write(control, durable_store, at) -> None:
    table = _judged_table(control, durable_store)
    control.call(lambda: table.insert(example_id="e1", question="q1"))

    receipt = control.stop(at, lambda: table.update("e1", question="q2"))

    assert receipt.status is RowStatus.PARTIAL
    assert table.get("e1")["question"] == "q2"
    assert table.get("e1")["verdict"] == "pass: Answer to q1", "a stop does not cost the row a value it held"
    assert not table.status().is_fresh

    control.call(lambda: table.insert(example_id="e1", question="q2"))

    assert table.get("e1") == {"example_id": "e1", "question": "q2", "answer": "Answer to q2", "verdict": "pass: Answer to q2"}
    assert table.status().is_fresh


def test_a_stopped_rederive_leaves_the_rows_it_never_reached_as_they_were(control, durable_store) -> None:
    table = _judged_table(control, durable_store)
    control.call(lambda: table.insert([{"example_id": f"e{i}", "question": f"q{i}"} for i in range(3)]))
    before = {row["example_id"]: row for row in table.rows()}
    generations = {row["example_id"]: row["_write_gen"] for row in durable_store.read_rows("cases")}

    receipt = control.stop("start", lambda: table.rederive("answer"))

    assert {row["example_id"]: row for row in table.rows()} == before
    assert {row["example_id"]: row["_write_gen"] for row in durable_store.read_rows("cases")} == generations
    assert table.status().is_fresh
    assert receipt.skipped == 3 and receipt.updated == 0

    receipt = control.stop("start", lambda: table.rederive_row("e1"))

    assert receipt.outcome is WriteOutcome.SKIPPED
    assert {row["example_id"]: row for row in table.rows()} == before


def test_a_forced_rederive_row_stopped_halfway_keeps_every_value_and_is_not_complete(control, durable_store) -> None:
    table = _judged_table(control, durable_store)
    control.call(lambda: table.insert(example_id="e1", question="q1"))

    receipt = control.stop("answer", lambda: table.rederive_row("e1", question="q2"))

    assert receipt.status is RowStatus.PARTIAL
    assert table.get("e1") == {"example_id": "e1", "question": "q2", "answer": "Answer to q2", "verdict": "pass: Answer to q1"}

    control.call(lambda: table.insert(example_id="e1", question="q2"))

    assert table.get("e1")["verdict"] == "pass: Answer to q2"
    assert table.status().is_fresh


def test_a_step_without_a_column_left_out_by_a_stop_runs_on_the_next_write(control, durable_store) -> None:
    """No change entry can name it and no column-scoped heal runs it, so the row is derived again whole (R25)."""

    @node
    def announce(verdict: str) -> None:
        control.step("announce")

    table = _judged_table(control, durable_store, tail=(announce,))

    receipt = control.stop("judge", lambda: table.insert(example_id="e1", question="q1"))
    assert receipt.status is RowStatus.ERROR
    assert "announce" not in control.calls

    control.call(lambda: table.insert(example_id="e1", question="q1"))

    assert control.calls["announce"] == 1
    assert table.status().is_fresh


class Page(TypedDict):
    page_id: str
    page_text: str


def _paged_table(control: StopControl, store, *, on_error: str = "store"):
    @node(output_name="title")
    def name_document(text: str) -> str:
        control.step("title")
        return text.split()[0]

    @node(output_name="pages")
    def split(text: str, title: str) -> list[Page]:
        control.step("split")
        return [Page(page_id=f"p{i}", page_text=word) for i, word in enumerate(text.split())]

    @node(output_name="clean")
    def clean(page_text: str) -> str:
        control.step(f"clean {page_text}")
        return page_text.upper()

    @node(output_name="tag")
    def tag(clean: str) -> str:
        control.step(f"tag {clean}")
        return f"#{clean}"

    pages = Graph([clean, tag], name="page_steps").as_node(name="page_steps").map_over("pages", identity="page_id")
    return Graph([name_document, split, pages], name="document").as_table(
        identity="doc_id", store=store, runner=control.table_runner(), on_error=on_error, page_max_concurrency=1
    )


def test_a_stop_inside_the_fan_out_leaves_no_child_or_parent_complete_with_a_hole(control, durable_store) -> None:
    table = _paged_table(control, durable_store)

    receipt = control.stop("clean two", lambda: table.insert(doc_id="d1", text="one two three"))

    assert receipt.status is RowStatus.PARTIAL
    (partial,) = table.partial()
    assert partial.row["title"] == "one"
    assert [(change.column, change.reason, change.node) for change in partial.changes] == [("pages", ChangeReason.NOT_RUN, "split")]
    pages = table.child("page")
    assert [row["tag"] for row in pages.rows() if row["tag"] is not None] == ["#ONE"]
    assert sorted(error.id for error in pages.errors()) == ["p1", "p2"]

    receipt = control.call(lambda: table.insert(doc_id="d1", text="one two three"))

    assert receipt.status is RowStatus.COMPLETE
    assert sorted(row["tag"] for row in pages.rows()) == ["#ONE", "#THREE", "#TWO"]
    assert table.status().is_fresh
    assert (control.calls["title"], control.calls["split"], control.calls["clean one"]) == (1, 1, 1), "finished work is not paid for twice"


@pytest.mark.parametrize("on_error", ["store", "raise"])
def test_a_stop_among_concurrent_child_rows_leaves_none_complete_with_a_hole(durable_store, on_error) -> None:
    """Sixteen child runs are in flight when the stop comes, and the rest have not started."""

    async def scenario() -> None:
        runner = AsyncRunner()
        started = 0

        @node(output_name="clean")
        async def clean(page_text: str) -> str:
            nonlocal started
            started += 1
            await asyncio.sleep(0)
            if started >= 20:
                runner.stop("ingest")
            return page_text.upper()

        @node(output_name="tag")
        async def tag(clean: str) -> str:
            return f"#{clean}"

        @node(output_name="pages")
        def split(text: str) -> list[Page]:
            return [Page(page_id=f"p{i}", page_text=word) for i, word in enumerate(text.split())]

        steps = Graph([clean, tag], name="page_steps").as_node(name="page_steps").map_over("pages", identity="page_id")
        table = Graph([split, steps], name="document").as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error=on_error)
        text = " ".join(f"w{i}" for i in range(40))
        save = Graph([table.as_node(name="save")])
        pages = table.child("page")

        stopped = await runner.run(save, {"doc_id": "d1", "text": text}, workflow_id="ingest")

        assert stopped["receipt"].status is RowStatus.PARTIAL
        assert (table.count(), pages.count()) == ((1, 40) if on_error == "store" else (0, 0))
        unfinished = {error.id for error in pages.errors()}
        assert bool(unfinished) is (on_error == "store")
        assert unfinished == {row["page_id"] for row in pages.rows() if row["tag"] is None}

        receipt = await table.insert(doc_id="d1", text=text)

        assert receipt.status is RowStatus.COMPLETE
        assert sorted(row["tag"] for row in pages.rows()) == sorted(f"#W{i}" for i in range(40))
        assert durable_store.count("page") == 40, "no superseded child row is left behind"

    asyncio.run(scenario())


def test_a_stop_before_the_fan_out_does_not_delete_the_stored_child_rows(control, durable_store) -> None:
    table = _paged_table(control, durable_store)
    control.call(lambda: table.insert(doc_id="d1", text="one two three"))
    pages = table.child("page")

    receipt = control.stop("title", lambda: table.update("d1", text="four five"))

    assert receipt.status is RowStatus.PARTIAL
    assert sorted(row["tag"] for row in pages.rows()) == ["#ONE", "#THREE", "#TWO"]

    control.call(lambda: table.insert(doc_id="d1", text="four five"))

    assert sorted(row["tag"] for row in pages.rows()) == ["#FIVE", "#FOUR"]
    assert table.status().is_fresh


def test_a_repair_of_a_child_row_that_was_stopped_does_not_claim_the_parent_is_healed(control, durable_store) -> None:
    table = _paged_table(control, durable_store)
    control.stop("clean two", lambda: table.insert(doc_id="d1", text="one two three"))
    control.call(lambda: table.insert(doc_id="d1", text="one two three"))
    durable_store.delete_rows("page", [("page_id", "eq", "p2")])

    receipt = control.stop("clean three", lambda: table.sync([{"doc_id": "d1", "text": "one two three"}]))

    assert (receipt.healed, receipt.skipped, receipt.completed) == (0, 0, False)
    assert not table.status().is_fresh

    control.call(lambda: table.sync([{"doc_id": "d1", "text": "one two three"}]))

    assert sorted(row["tag"] for row in table.child("page").rows()) == ["#ONE", "#THREE", "#TWO"]
    assert table.status().is_fresh


def test_a_stop_inside_a_routed_slice_is_finished_by_the_next_write(control, durable_store) -> None:
    @node(output_name="size")
    def measure(text: str) -> int:
        control.step("measure")
        return len(text)

    @ifelse(when_true="shorten", when_false="keep")
    def is_long(size: int) -> bool:
        control.step("gate")
        return size > 5

    @node(output_name="body")
    def shorten(text: str) -> str:
        control.step("body")
        return text[:5]

    @node(output_name="body")
    def keep(text: str) -> str:
        control.step("body")
        return text

    @node(output_name="label")
    def label(body: str) -> str:
        control.step("label")
        return f"<{body}>"

    table = Graph([measure, is_long, shorten, keep, label]).as_table(
        identity="doc_id", store=durable_store, runner=control.table_runner(), on_error="store"
    )
    control.call(lambda: table.insert(doc_id="d1", text="tiny"))

    receipt = control.stop("body", lambda: table.update("d1", text="long enough"))

    assert receipt.status is RowStatus.PARTIAL
    assert table.get("d1")["body"] == "long "

    control.call(lambda: table.insert(doc_id="d1", text="long enough"))

    assert table.get("d1")["label"] == "<long >"
    assert table.status().is_fresh


def test_a_step_that_can_see_the_stop_is_run_again_not_stored_cut_short(control, durable_store) -> None:
    @node(output_name="answer")
    def stream_answer(question: str, ctx: NodeContext) -> str:
        control.step("answer")
        return "Ans" if ctx.stop_requested else f"Answer to {question}"

    @node(output_name="verdict")
    def judge(answer: str) -> str:
        return f"pass: {answer}"

    table = Graph([stream_answer, judge]).as_table(identity="example_id", store=durable_store, runner=control.table_runner(), on_error="store")

    receipt = control.stop("answer", lambda: table.insert(example_id="e1", question="q1"))
    assert receipt.status is not RowStatus.COMPLETE

    control.call(lambda: table.insert(example_id="e1", question="q1"))

    assert table.get("e1")["answer"] == "Answer to q1"
    assert table.get("e1")["verdict"] == "pass: Answer to q1"


def test_a_loop_cut_by_a_stop_does_not_store_its_unfinished_draft(control, durable_store) -> None:
    @node(output_name="draft")
    def write(question: str, feedback: str = "") -> str:
        control.step("write")
        return question + feedback

    @node(output_name="feedback")
    def critique(draft: str) -> str:
        control.step("critique")
        return "!" * (draft.count("!") + 1)

    @route(targets=["write", END])
    def again(feedback: str = "") -> str:
        return END if len(feedback) >= 3 else "write"

    table = Graph([write, critique, again], entrypoint="write").as_table(
        identity="example_id", store=durable_store, runner=control.table_runner(), on_error="store"
    )
    control.call(lambda: table.insert(example_id="whole", question="q"))
    finished = table.get("whole")["draft"]

    receipt = control.stop("critique", lambda: table.insert(example_id="e1", question="q"))
    assert receipt.status is not RowStatus.COMPLETE

    control.call(lambda: table.insert(example_id="e1", question="q"))

    assert table.get("e1")["draft"] == finished
    assert table.status().is_fresh


@pytest.mark.parametrize("resumed_with", ["q0", "q1"])
@pytest.mark.parametrize(
    "write_again",
    [lambda table: table.rederive_row("e1", question="q1"), lambda table: table.update("e1", question="q1")],
    ids=["rederive_row", "update"],
)
def test_a_step_after_a_loop_never_stays_beside_the_draft_of_another_run(control, durable_store, write_again, resumed_with) -> None:
    @node(output_name="draft")
    def write(question: str, feedback: str = "") -> str:
        return question + feedback

    @node(output_name="feedback")
    def critique(draft: str) -> str:
        return "!" * (draft.count("!") + 1)

    @route(targets=["write", "final"])
    def again(feedback: str = "") -> str:
        return "final" if len(feedback) >= 3 else "write"

    @node(output_name="summary")
    def final(draft: str) -> str:
        control.step("final")
        return f"sum({draft})"

    table = Graph([write, critique, again, final], entrypoint="write").as_table(
        identity="example_id", store=durable_store, runner=control.table_runner(), on_error="store"
    )
    control.call(lambda: table.insert(example_id="e1", question="q0"))
    assert (table.get("e1")["draft"], table.get("e1")["summary"]) == ("q0!!", "sum(q0!!)")

    receipt = control.stop("final", lambda: write_again(table))
    assert receipt.status is RowStatus.PARTIAL

    receipt = control.call(lambda: table.insert(example_id="e1", question=resumed_with))

    assert receipt.status is RowStatus.COMPLETE
    assert (table.get("e1")["draft"], table.get("e1")["summary"]) == (f"{resumed_with}!!", f"sum({resumed_with}!!)")
    assert table.status().is_fresh


def test_a_branch_not_taken_does_not_pass_its_old_value_off_as_fresh_after_a_failure(durable_store) -> None:
    failing: set[str] = set()

    @ifelse(when_true="shorten", when_false="keep")
    def is_long(text: str) -> bool:
        return len(text) > 5

    @node(output_name="short")
    def shorten(text: str) -> str:
        return text[:5]

    @node(output_name="full")
    def keep(text: str) -> str:
        return text

    @node(output_name="size")
    def measure(text: str) -> int:
        if failing:
            raise RuntimeError("no ruler")
        return len(text)

    table = Graph([is_long, shorten, keep, measure]).as_table(identity="doc_id", store=durable_store, on_error="store")
    table.insert(doc_id="d1", text="long enough")
    failing.add("measure")
    assert table.update("d1", text="tiny").status is RowStatus.PARTIAL
    failing.clear()

    assert table.insert(doc_id="d1", text="tiny").status is RowStatus.COMPLETE

    assert table.get("d1") == {"doc_id": "d1", "text": "tiny", "short": None, "full": "tiny", "size": 4}


class Loud(BaseModel):
    text: str


def test_a_mounted_graph_cut_by_a_stop_does_not_store_its_short_list(control, durable_store) -> None:
    @node(output_name="words")
    def split(text: str) -> list[str]:
        return text.split()

    @node(output_name="loud")
    def shout(words: str) -> Loud:
        control.step(f"shout {words}")
        return Loud(text=words.upper())

    each = Graph([shout], name="each").as_node(name="each").map_over("words")
    stage = Graph([split, each], name="stage").select("loud").as_node(name="stage")

    @node(output_name="total")
    def total(loud: list[Loud]) -> int:
        return len(loud)

    table = Graph([stage, total]).as_table(identity="doc_id", store=durable_store, runner=control.table_runner(), on_error="store")

    receipt = control.stop("shout one", lambda: table.insert(doc_id="d1", text="one two three"))
    assert receipt.status is not RowStatus.COMPLETE

    control.call(lambda: table.insert(doc_id="d1", text="one two three"))

    assert table.get("d1")["total"] == 3
    assert table.status().is_fresh


@dataclass(frozen=True)
class ReviewQuestion:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@pytest.mark.parametrize("at", ["start", "stamp"])
def test_an_answer_given_to_a_stopped_run_is_kept_and_not_asked_for_again(durable_store, at) -> None:
    control = StopControl("async")

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        control.step("ask")
        return ReviewQuestion(prompt=f"File {text}?")

    @node(output_name="stamped")
    def stamp(decision: str) -> str:
        control.step("stamp")
        return f"{decision}!"

    @node(output_name="filed")
    def file(stamped: str) -> str:
        return f"filed {stamped}"

    table = Graph([review, stamp, file]).as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="store")
    assert control.call(lambda: table.insert(doc_id="d1", text="draft")).paused

    receipt = control.stop(at, lambda: table.update("d1", decision="yes"))
    assert receipt.status is RowStatus.PARTIAL

    receipt = control.call(lambda: table.insert(doc_id="d1", text="draft"))

    assert receipt.status is RowStatus.COMPLETE
    assert table.get("d1") == {"doc_id": "d1", "text": "draft", "decision": "yes", "stamped": "yes!", "filed": "filed yes!"}
    assert control.calls["ask"] == 1


def test_a_question_asked_again_does_not_leave_the_steps_after_it_looking_fresh(durable_store) -> None:
    control = StopControl("async")

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"File {text}?")

    @interrupt(answer_name="confirmation")
    def confirm(decision: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"Sure about {decision}?")

    @node(output_name="filed")
    def file(decision: str, confirmation: str) -> str:
        return f"{decision}, {confirmation}"

    @node(output_name="label")
    def tag(note: str) -> str:
        return note.upper()

    table = Graph([review, confirm, file, tag]).as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="store")
    control.call(lambda: table.insert(doc_id="d1", text="draft", note="a"))
    control.call(lambda: table.update("d1", decision="yes"))
    assert control.call(lambda: table.update("d1", confirmation="sure")).status is RowStatus.COMPLETE

    assert control.call(lambda: table.update("d1", decision="no")).paused
    assert (table.get("d1")["confirmation"], table.get("d1")["filed"]) == (None, None)
    assert control.call(lambda: table.update("d1", note="b")).paused, "the answer about yes does not answer for no"
    assert control.call(lambda: table.update("d1", confirmation="certain")).status is RowStatus.COMPLETE

    assert table.get("d1")["filed"] == "no, certain"


def test_a_changed_answer_that_takes_another_branch_leaves_no_value_of_the_first(durable_store) -> None:
    control = StopControl("async")

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"File {text}?")

    @ifelse(when_true="approve", when_false="reject")
    def is_yes(decision: str) -> bool:
        return decision == "yes"

    @node(output_name="approval")
    def approve(decision: str) -> str:
        return "approved"

    @node(output_name="refusal")
    def reject(decision: str) -> str:
        return "refused"

    table = Graph([review, is_yes, approve, reject]).as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="store")
    control.call(lambda: table.insert(doc_id="d1", text="draft"))
    control.call(lambda: table.update("d1", decision="yes"))
    assert (table.get("d1")["approval"], table.get("d1")["refusal"]) == ("approved", None)

    control.call(lambda: table.update("d1", decision="no"))

    assert (table.get("d1")["approval"], table.get("d1")["refusal"]) == (None, "refused")


# ---------------------------------------------------------------------------
# An answer completes a row only when everything it does not re-run is current
# ---------------------------------------------------------------------------


def _reviewed_table(control: StopControl, store, *steps, on_error: str = "store", tag_version: str = ""):
    """A question about ``text``, beside two steps that never read its answer."""

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        control.step("review")
        return ReviewQuestion(prompt=f"File {text}?")

    @node(output_name="label")
    def tag(note: str, version: str) -> str:
        control.step("tag")
        return f"{note.upper()}{version}"

    @node(output_name="loud")
    def shout(label: str) -> str:
        control.step("shout")
        return f"{label}!"

    graph = Graph([review, tag, shout, *steps], name="doc").bind(version=tag_version)
    return graph.as_table(identity="doc_id", store=store, runner=AsyncRunner(), on_error=on_error)


def test_an_answer_does_not_carry_an_approval_of_the_old_text_over_to_the_new(durable_store) -> None:
    control = StopControl("async")

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        control.step("review")
        return ReviewQuestion(prompt=f"File {text}?")

    @interrupt(answer_name="confirmation")
    def confirm(decision: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"Sure about {decision}?")

    @node(output_name="filed")
    def file(decision: str, confirmation: str) -> str:
        return f"{decision}, {confirmation}"

    table = Graph([review, confirm, file]).as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="store")
    control.call(lambda: table.insert(doc_id="d1", text="old"))
    control.call(lambda: table.update("d1", decision="yes"))
    assert control.call(lambda: table.update("d1", confirmation="ok")).status is RowStatus.COMPLETE
    assert control.stop("start", lambda: table.update("d1", text="new")).status is RowStatus.PARTIAL

    receipt = control.call(lambda: table.update("d1", confirmation="certain"))

    assert receipt.paused
    assert receipt.pause.value.prompt == "File new?"
    assert table.get("d1") == {"doc_id": "d1", "text": "new", "decision": None, "confirmation": None, "filed": None}

    assert control.call(lambda: table.update("d1", decision="no")).pause.value.prompt == "Sure about no?"
    assert control.call(lambda: table.update("d1", confirmation="sure")).status is RowStatus.COMPLETE
    assert table.get("d1")["filed"] == "no, sure"
    assert table.status().is_fresh


def test_an_answer_finishes_the_steps_a_stop_left_behind(durable_store) -> None:
    control = StopControl("async")
    announced: list[str] = []

    @node
    def announce(decision: str) -> None:
        announced.append(decision)

    table = _reviewed_table(control, durable_store, announce)
    control.call(lambda: table.insert(doc_id="d1", text="draft", note="a", decision="yes"))
    assert control.stop("tag", lambda: table.update("d1", note="b")).status is RowStatus.PARTIAL
    assert (table.get("d1")["label"], table.get("d1")["loud"]) == ("B", "A!")
    asked = dict(control.calls)

    receipt = control.call(lambda: table.update("d1", decision="no"))

    assert receipt.status is RowStatus.COMPLETE
    assert table.get("d1") == {"doc_id": "d1", "text": "draft", "note": "b", "decision": "no", "label": "B", "loud": "B!"}
    assert table.status().is_fresh
    assert announced == ["yes", "no"], "a step without a column still hears the new answer"
    assert control.calls["tag"] == asked["tag"], "the finished step is not paid for twice"


@pytest.mark.parametrize("ended_by", ["stop", "failure"])
def test_an_answer_to_a_row_with_nothing_derived_derives_all_of_it(durable_store, ended_by) -> None:
    control = StopControl("async")
    broken = ended_by == "failure"

    @node(output_name="prepared")
    def prepare(text: str) -> str:
        if broken:
            raise RuntimeError("no reader")
        return text.upper()

    @node(output_name="filed")
    def file(decision: str) -> str:
        return f"filed {decision}"

    table = _reviewed_table(control, durable_store, prepare, file)
    write = lambda: table.insert(doc_id="d1", text="draft", note="a")  # noqa: E731
    receipt = control.call(write) if broken else control.stop("start", write)
    assert receipt.status is not RowStatus.COMPLETE
    broken = False

    assert control.call(lambda: table.update("d1", decision="yes")).status is RowStatus.COMPLETE

    row = table.get("d1")
    assert (row["prepared"], row["loud"], row["filed"]) == ("DRAFT", "A!", "filed yes")
    assert table.status().is_fresh


def test_an_answer_derives_the_steps_the_question_kept_from_running(durable_store) -> None:
    control = StopControl("async")

    @node(output_name="echoed")
    def echo(loud: str) -> str:
        return f"{loud} {loud}"

    table = _reviewed_table(control, durable_store, echo)
    assert control.call(lambda: table.insert(doc_id="d1", text="draft", note="a")).paused
    assert table.get("d1")["echoed"] is None

    assert control.call(lambda: table.update("d1", decision="yes")).status is RowStatus.COMPLETE

    assert table.get("d1")["echoed"] == "A! A!"
    assert table.status().is_fresh
    assert control.calls["review"] == 1

    assert control.call(lambda: table.update("d1", text="final")).paused
    assert control.call(lambda: table.update("d1", decision="no")).status is RowStatus.COMPLETE

    assert table.get("d1") == {
        "doc_id": "d1",
        "text": "final",
        "note": "a",
        "decision": "no",
        "label": "A",
        "loud": "A!",
        "echoed": "A! A!",
    }


@pytest.mark.parametrize("answers", [("decision", "price"), ("price", "decision")])
def test_a_second_question_beside_the_answered_one_is_asked_too(durable_store, answers) -> None:
    control = StopControl("async")

    @interrupt(answer_name="price")
    def appraise(text: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"What is {text} worth?")

    @node(output_name="filed")
    def file(price: str) -> str:
        return f"filed at {price}"

    table = _reviewed_table(control, durable_store, appraise, file)
    assert control.call(lambda: table.insert(doc_id="d1", text="draft", note="a")).paused

    replies = {"decision": "yes", "price": "10"}
    for name in (*answers, *answers):
        if table.waiting():
            control.call(lambda name=name: table.update("d1", **{name: replies[name]}))

    row = table.get("d1")
    assert (row["decision"], row["price"], row["filed"]) == ("yes", "10", "filed at 10")
    assert table.waiting() == ()
    assert table.status().is_fresh


@pytest.mark.parametrize("answered", ["waiting", "complete"])
def test_an_answer_does_not_stamp_a_value_of_an_older_recipe_as_current(durable_store, answered) -> None:
    control = StopControl("async")
    old = _reviewed_table(control, durable_store)
    control.call(lambda: old.insert(doc_id="d1", text="draft", note="a"))
    if answered == "complete":
        assert control.call(lambda: old.update("d1", decision="yes")).completed

    table = _reviewed_table(control, durable_store, tag_version=" v2")
    assert control.call(lambda: table.update("d1", decision="no")).completed

    assert (table.get("d1")["label"], table.get("d1")["loud"]) == ("A v2", "A v2!")
    assert table.status().is_fresh


def test_an_answer_keeps_the_child_rows_it_has_nothing_to_do_with(durable_store) -> None:
    control = StopControl("async")

    @node(output_name="pages")
    def split(text: str) -> list[Page]:
        control.step("split")
        return [Page(page_id=f"p{i}", page_text=word) for i, word in enumerate(text.split())]

    @node(output_name="clean")
    def clean(page_text: str) -> str:
        control.step("clean")
        return page_text.upper()

    pages = Graph([clean], name="page_steps").as_node(name="page_steps").map_over("pages", identity="page_id")
    table = _reviewed_table(control, durable_store, split, pages)
    assert control.call(lambda: table.insert(doc_id="d1", text="one two", note="a")).paused

    assert control.call(lambda: table.update("d1", decision="yes")).completed
    assert sorted(row["clean"] for row in table.child("page").rows()) == ["ONE", "TWO"]
    paid = {name: control.calls[name] for name in ("split", "clean")}

    assert control.call(lambda: table.update("d1", decision="no")).completed

    assert sorted(row["clean"] for row in table.child("page").rows()) == ["ONE", "TWO"]
    assert {name: control.calls[name] for name in ("split", "clean")} == paid
    assert control.call(lambda: table.insert(doc_id="d1", text="one two", note="a")).outcome is WriteOutcome.SKIPPED


def _gated_review_table(control: StopControl, store):
    """A gate decides between two questions in a row and a step that needs none."""

    @node(output_name="size")
    def measure(text: str) -> int:
        control.step("measure")
        return len(text)

    @ifelse(when_true="review", when_false="approve")
    def is_long(size: int) -> bool:
        control.step("gate")
        return size > 5

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        control.step("review")
        return ReviewQuestion(prompt=f"File {text}?")

    @interrupt(answer_name="confirmation")
    def confirm(decision: str) -> ReviewQuestion:
        control.step("confirm")
        return ReviewQuestion(prompt=f"Sure about {decision}?")

    @node(output_name="filed")
    def file(decision: str, confirmation: str) -> str:
        return f"{decision}, {confirmation}"

    @node(output_name="approval")
    def approve(size: int) -> str:
        control.step("approve")
        return f"approved at {size}"

    @node(output_name="label")
    def tag(note: str) -> str:
        control.step("tag")
        return note.upper()

    @node(output_name="loud")
    def shout(label: str) -> str:
        control.step("shout")
        return f"{label}!"

    return Graph([measure, is_long, review, confirm, file, approve, tag, shout]).as_table(
        identity="doc_id", store=store, runner=AsyncRunner(), on_error="store"
    )


def test_an_answer_below_a_gate_is_taken_the_first_time(durable_store) -> None:
    control = StopControl("async")
    table = _gated_review_table(control, durable_store)
    assert control.call(lambda: table.insert(doc_id="d1", text="long draft", note="a")).pause.response_key == "decision"

    assert control.call(lambda: table.update("d1", decision="yes")).pause.response_key == "confirmation"
    assert control.call(lambda: table.update("d1", confirmation="ok")).completed

    assert table.get("d1")["filed"] == "yes, ok"
    assert table.get("d1")["loud"] == "A!"
    assert (control.calls["measure"], control.calls["gate"], control.calls["review"], control.calls.get("approve")) == (1, 1, 1, None)

    assert control.stop("start", lambda: table.update("d1", confirmation="sure")).status is RowStatus.PARTIAL
    assert control.call(lambda: table.update("d1", confirmation="certain")).completed

    assert (table.get("d1")["filed"], table.get("d1")["loud"], table.get("d1")["approval"]) == ("yes, certain", "A!", None)
    assert control.calls["review"] == 1


def test_an_answer_does_not_hold_a_row_on_a_branch_its_new_text_does_not_take(durable_store) -> None:
    control = StopControl("async")
    table = _gated_review_table(control, durable_store)
    control.call(lambda: table.insert(doc_id="d1", text="long draft", note="a"))
    control.call(lambda: table.update("d1", decision="yes"))
    assert control.call(lambda: table.update("d1", confirmation="ok")).completed
    assert control.stop("start", lambda: table.update("d1", text="tiny")).status is RowStatus.PARTIAL

    assert control.call(lambda: table.update("d1", confirmation="certain")).completed

    row = table.get("d1")
    assert (row["size"], row["approval"], row["decision"], row["filed"]) == (4, "approved at 4", None, None)


def test_an_answer_asks_nothing_on_a_branch_the_row_did_not_take(durable_store) -> None:
    control = StopControl("async")
    table = _gated_review_table(control, durable_store)
    assert control.call(lambda: table.insert(doc_id="d1", text="tiny", note="a")).completed

    assert control.call(lambda: table.update("d1", note="b")).completed

    @interrupt(answer_name="price")
    def appraise(text: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"What is {text} worth?")

    wider = Graph([*table.graph.nodes.values(), appraise]).as_table(
        name=table.table_name, identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="store"
    )
    assert control.call(lambda: wider.update("d1", price="10")).completed

    row = wider.get("d1")
    assert (row["price"], row["approval"], row.get("decision"), row["loud"]) == ("10", "approved at 4", None, "B!")
    assert control.calls.get("review") is None


def test_a_step_after_the_answer_reads_the_stored_value_of_an_input_with_a_default(durable_store) -> None:
    control = StopControl("async")

    @node(output_name="filed")
    def file(decision: str, loud: str = "quiet") -> str:
        return f"{decision} {loud}"

    table = _reviewed_table(control, durable_store, file)
    assert control.call(lambda: table.insert(doc_id="d1", text="draft", note="a", decision="yes")).completed
    assert table.get("d1")["filed"] == "yes A!"

    assert control.call(lambda: table.update("d1", decision="no")).completed

    assert table.get("d1")["filed"] == "no A!"


def test_a_step_that_fails_again_does_not_cost_the_row_its_answer(durable_store) -> None:
    control = StopControl("async")
    broken = True

    @node(output_name="vector")
    def embed(label: str) -> str:
        if broken:
            raise RuntimeError("no embedder")
        return f"vec({label})"

    @node(output_name="filed")
    def file(decision: str) -> str:
        return f"filed {decision}"

    table = _reviewed_table(control, durable_store, embed, file)
    assert control.call(lambda: table.insert(doc_id="d1", text="draft", note="a", decision="yes")).status is RowStatus.PARTIAL

    assert control.call(lambda: table.update("d1", decision="no")).status is RowStatus.PARTIAL
    assert (table.get("d1")["decision"], table.get("d1")["label"], table.get("d1")["vector"]) == ("no", "A", None)

    broken = False
    assert control.call(lambda: table.sync([{"doc_id": "d1", "text": "draft", "note": "a"}])).completed
    row = table.get("d1")
    assert (row["decision"], row["vector"], row["filed"]) == ("no", "vec(A)", "filed no")
    assert control.calls.get("review") is None


@pytest.mark.parametrize("beside", ["current", "outdated"])
def test_a_step_after_an_answer_that_fails_is_still_an_error_row(durable_store, beside) -> None:
    control = StopControl("async")

    @node(output_name="filed")
    def file(decision: str) -> str:
        if decision == "burn":
            raise RuntimeError("no fire")
        return f"filed {decision}"

    table = _reviewed_table(control, durable_store, file)
    assert control.call(lambda: table.insert(doc_id="d1", text="draft", note="a", decision="yes")).completed
    if beside == "outdated":
        assert control.stop("tag", lambda: table.update("d1", note="b")).status is RowStatus.PARTIAL

    receipt = control.call(lambda: table.update("d1", decision="burn"))

    assert (receipt.status, receipt.error) == (RowStatus.ERROR, "RuntimeError: no fire")
    assert control.call(lambda: table.update("d1", decision="no")).completed
    assert (table.get("d1")["filed"], table.get("d1")["loud"]) == ("filed no", "A!" if beside == "current" else "B!")


@pytest.mark.parametrize("answered", ["waiting", "complete"])
def test_an_answer_to_a_current_row_runs_only_what_reads_it(durable_store, answered) -> None:
    control = StopControl("async")

    @node(output_name="filed")
    def file(decision: str, loud: str) -> str:
        control.step("file")
        return f"{decision} {loud}"

    @interrupt(answer_name="decision")
    def review(text: str, loud: str) -> ReviewQuestion:
        control.step("review")
        return ReviewQuestion(prompt=f"File {text} {loud}?")

    @node(output_name="label")
    def tag(note: str) -> str:
        control.step("tag")
        return note.upper()

    @node(output_name="loud")
    def shout(label: str) -> str:
        control.step("shout")
        return f"{label}!"

    table = Graph([tag, shout, review, file]).as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="store")
    assert control.call(lambda: table.insert(doc_id="d1", text="draft", note="a")).paused
    if answered == "complete":
        assert control.call(lambda: table.update("d1", decision="yes")).completed
    control.calls.clear()

    assert control.call(lambda: table.update("d1", decision="no")).completed

    assert control.calls == {"file": 1}
    assert (table.get("d1")["loud"], table.get("d1")["filed"]) == ("A!", "no A!")
    assert table.status().is_fresh


# ---------------------------------------------------------------------------
# Under on_error="raise" a stop saves nothing of the row it cut short
# ---------------------------------------------------------------------------


def _stored(store, *tables: str) -> list[list[dict[str, Any]]]:
    """Every physical row of each table, older generations too."""
    return [sorted(store.read_rows(table), key=repr) for table in tables]


@pytest.mark.parametrize("at", ["start", "answer"])
def test_under_raise_a_stopped_new_row_is_not_saved(control, durable_store, at) -> None:
    table = _judged_table(control, durable_store, on_error="raise")

    receipt = control.stop(at, lambda: table.insert(example_id="e1", question="q1"))

    assert (receipt.outcome, receipt.completed, receipt.failed) == (WriteOutcome.SKIPPED, False, False)
    assert "RunStopped" in receipt.error
    assert table.count() == 0
    assert _stored(durable_store, "cases") == [[]]

    receipt = control.call(lambda: table.insert(example_id="e1", question="q1"))

    assert receipt.completed
    assert table.get("e1")["verdict"] == "pass: Answer to q1"


@pytest.mark.parametrize("at", ["start", "answer"])
@pytest.mark.parametrize(
    "write",
    [
        lambda table: table.insert(example_id="e1", question="q2"),
        lambda table: table.sync([{"example_id": "e1", "question": "q2"}]),
        lambda table: table.update("e1", question="q2"),
        lambda table: table.rederive_row("e1", question="q2"),
    ],
    ids=["insert", "sync", "update", "rederive_row"],
)
def test_under_raise_a_stopped_write_leaves_the_stored_row_untouched(control, durable_store, write, at) -> None:
    table = _judged_table(control, durable_store, on_error="raise")
    control.call(lambda: table.insert(example_id="e1", question="q1"))
    before = _stored(durable_store, "cases")

    receipt = control.stop(at, lambda: write(table))

    (row_receipt,) = getattr(receipt, "receipts", (receipt,))
    assert row_receipt.outcome is WriteOutcome.SKIPPED
    assert _stored(durable_store, "cases") == before

    receipt = control.call(lambda: write(table))

    assert receipt.completed
    row = table.get("e1")
    assert row["verdict"] == f"pass: Answer to {row['question']}"
    assert table.status().is_fresh


@pytest.mark.parametrize("at", ["start", "answer"])
def test_under_raise_a_stopped_rederive_leaves_the_stored_row_untouched(control, durable_store, at) -> None:
    @node(output_name="answer")
    def write_answer(question: str) -> str:
        control.step("answer")
        return f"{question} v{control.calls['answer']}"

    @node(output_name="verdict")
    def judge(answer: str) -> str:
        return f"pass: {answer}"

    table = Graph([write_answer, judge]).as_table(
        name="cases", identity="example_id", store=durable_store, runner=control.table_runner(), on_error="raise"
    )
    control.call(lambda: table.insert(example_id="e1", question="q1"))
    before = _stored(durable_store, "cases")

    receipt = control.stop(at, lambda: table.rederive("answer"))

    assert (receipt.skipped, receipt.updated) == (1, 0)
    assert _stored(durable_store, "cases") == before

    assert control.call(lambda: table.rederive("answer")).completed
    row = table.get("e1")
    assert row["answer"] == f"q1 v{control.calls['answer']}"
    assert row["verdict"] == f"pass: {row['answer']}"


@pytest.mark.parametrize("at", ["title", "split", "clean five"])
def test_under_raise_a_stopped_fan_out_takes_back_the_child_rows_it_wrote(control, durable_store, at) -> None:
    table = _paged_table(control, durable_store, on_error="raise")
    pages = table.child("page")

    receipt = control.stop(at, lambda: table.insert(doc_id="new", text="four five six"))

    assert not receipt.completed
    assert _stored(durable_store, "doc", "page") == [[], []]

    control.call(lambda: table.insert(doc_id="d1", text="one two three"))
    before = _stored(durable_store, "doc", "page")

    receipt = control.stop(at, lambda: table.update("d1", text="four five six"))

    assert (receipt.outcome, receipt.completed) == (WriteOutcome.SKIPPED, False)
    assert _stored(durable_store, "doc", "page") == before

    control.call(lambda: table.update("d1", text="four five six"))

    assert sorted(row["tag"] for row in pages.rows()) == ["#FIVE", "#FOUR", "#SIX"]
    assert table.status().is_fresh


def test_under_raise_a_stopped_child_repair_leaves_the_damage_to_the_next_write(control, durable_store) -> None:
    table = _paged_table(control, durable_store, on_error="raise")
    control.call(lambda: table.insert(doc_id="d1", text="one two three"))
    durable_store.delete_rows("page", [("page_id", "in", ["p1", "p2"])])
    before = _stored(durable_store, "doc", "page")

    receipt = control.stop("clean three", lambda: table.sync([{"doc_id": "d1", "text": "one two three"}]))

    assert (receipt.healed, receipt.completed) == (0, False)
    assert _stored(durable_store, "doc", "page") == before

    assert control.call(lambda: table.sync([{"doc_id": "d1", "text": "one two three"}])).healed == 1
    assert sorted(row["tag"] for row in table.child("page").rows()) == ["#ONE", "#THREE", "#TWO"]


def test_under_raise_an_answer_given_to_a_stopped_run_leaves_the_question_open(durable_store) -> None:
    control = StopControl("async")

    @interrupt(answer_name="decision")
    def review(text: str) -> ReviewQuestion:
        return ReviewQuestion(prompt=f"File {text}?")

    @node(output_name="stamped")
    def stamp(decision: str) -> str:
        control.step("stamp")
        return f"{decision}!"

    @node(output_name="filed")
    def file(stamped: str) -> str:
        return f"filed {stamped}"

    table = Graph([review, stamp, file]).as_table(identity="doc_id", store=durable_store, runner=AsyncRunner(), on_error="raise")
    control.call(lambda: table.insert(doc_id="d1", text="draft"))
    before = _stored(durable_store, "doc")

    assert not control.stop("stamp", lambda: table.update("d1", decision="yes")).completed
    assert [{name: value for name, value in row.items() if value is not None} for row in _stored(durable_store, "doc")[0]] == [
        {name: value for name, value in row.items() if value is not None} for row in before[0]
    ]
    assert [waiting.id for waiting in table.waiting()] == ["d1"]

    assert control.call(lambda: table.update("d1", decision="yes")).completed
    assert table.get("d1")["filed"] == "filed yes!"
