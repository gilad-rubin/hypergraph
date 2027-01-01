"""``as_table(..., keep_history=True)``: every version of every row, in a real SQLite file.

Writers that overlap are two stores on one file, as two processes are. The second one writes from inside a step of the
first, so each overlap happens at one known place and needs no thread.
"""

from __future__ import annotations

import asyncio
import inspect
import multiprocessing
import random
import shutil
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, TypedDict

import pytest

from hypergraph import AsyncRunner, Graph, StaleRowError, SyncRunner, interrupt, node
from hypergraph.graph import GraphConfigError
from hypergraph.materialization import HyperTable, LanceDBStore, RowStatus, RowVersion, SqliteTableStore, check_store_conformance


class Page(TypedDict):
    page_text: str


@dataclass
class Documents:
    """A table of documents, one page for each word, and what its steps do besides their work."""

    path: Path
    kind: str = "sync"
    before: dict[str, Callable[[], object]] = field(default_factory=dict)
    """What to do once when a step of that name starts."""
    calls: list[str] = field(default_factory=list)

    def started(self, step: str) -> None:
        self.calls.append(step)
        self.before.pop(step, lambda: None)()

    def table(
        self,
        *,
        keep_history: bool = True,
        recipe: int = 1,
        store: SqliteTableStore | None = None,
        name: str | None = None,
        identity: str = "doc_id",
        page_identity: str = "page_id",
    ) -> HyperTable:
        """A new handle on its own connection. Another ``recipe`` is other code that derives the same values."""

        def title_of(text: str) -> str:
            self.started("title")
            return text.split(" ")[0].title()

        def title_of_again(text: str) -> str:
            self.started("title")
            words = text.split(" ")
            return words[0].title()

        @node(output_name="pages")
        def split(text: str) -> dict[str, Page]:
            self.started("split")
            return {f"p{number}": Page(page_text=word) for number, word in enumerate(text.split())}

        @node(output_name="tag")
        def tag(page_text: str) -> str:
            self.started(f"tag {page_text}")
            return f"#{page_text}"

        title = node(output_name="title")(title_of if recipe == 1 else title_of_again)
        pages = Graph([tag], name="page_steps").as_node(name="page_steps").map_over("pages", identity=page_identity)
        return Graph([title, split, pages], name="document").as_table(
            identity=identity,
            name=name,
            store=store if store is not None else SqliteTableStore(self.path),
            runner=SyncRunner() if self.kind == "sync" else AsyncRunner(),
            page_max_concurrency=1,
            keep_history=keep_history,
        )

    def sql(self, statement: str) -> list[tuple[object, ...]]:
        """Read the file directly."""
        with sqlite3.connect(self.path) as db:
            found = db.execute(statement).fetchall()
        db.close()
        return found

    def revision(self) -> int:
        ((revision,),) = self.sql("SELECT revision FROM _history_roots")
        assert isinstance(revision, int)
        return revision


@pytest.fixture(params=["sync", "async"])
def documents(request: pytest.FixtureRequest, tmp_path: Path) -> Documents:
    return Documents(tmp_path / "documents.db", request.param)


def done(result: object) -> object:
    """The result of a table's write, with either runner."""
    if not inspect.isawaitable(result):
        return result

    async def settle(pending: Awaitable[object]) -> object:
        return await pending

    return asyncio.run(settle(result))


def filled(row: dict[str, object]) -> dict[str, object]:
    """A row without the columns it holds nothing for: a column added later reads as None in an older version."""
    return {name: value for name, value in row.items() if value is not None}


def by_key(rows: list[dict[str, object]], *key: str) -> dict[tuple[object, ...], dict[str, object]]:
    found = {tuple(row[name] for name in key): filled(row) for row in rows}
    assert len(found) == len(rows), "one row per key"
    return found


def replayed(feed: list[RowVersion], until: int) -> dict[tuple[object, ...], dict[str, object]]:
    """The rows a reader of the feed holds after version ``until``."""
    held: dict[tuple[object, ...], dict[str, object]] = {}
    for event in feed:
        if event.version > until:
            break
        key = (event.id,) if event.parent_id is None else (event.parent_id, event.id)
        if event.row is None:
            del held[key]  # a deletion of a row the reader does not hold is a bug
        else:
            held[key] = filled(event.row)
    return held


def state(table: HyperTable) -> tuple[object, ...]:
    """All a reader can see of a table, its past included."""
    pages = table.child("page")
    return (table.last_version, by_key(table.rows(), "doc_id"), by_key(pages.rows(), "doc_id", "page_id"), table.versions(), pages.versions())


# ---------------------------------------------------------------------------
# The feed, as_of and the newest rows tell one story
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
def test_the_feed_as_of_and_the_rows_agree_after_every_random_write(documents: Documents, seed: int) -> None:
    table, pages = documents.table(), documents.table().child("page")
    chance = random.Random(seed)
    ids, words = ["d1", "d2", "d3"], ["ant", "bee", "cat", "dog"]
    live: dict[int, tuple[object, object]] = {0: ({}, {})}

    def text() -> str:
        return " ".join(chance.choices(words, k=chance.randint(0, 4)))

    def write() -> object:
        doc_id, stored = chance.choice(ids), [row["doc_id"] for row in table.rows()]
        verb = chance.choice(["insert", "insert many", "update", "set", "delete", "sync", "rederive", "page set", "page delete"])
        if verb == "insert" or not stored:
            return table.insert(doc_id=doc_id, text=text())
        if verb == "insert many":
            return table.insert([{"doc_id": name, "text": text()} for name in ids])
        if verb == "update":
            return table.update(chance.choice(stored), text=text())
        if verb == "set":
            return table.set([("doc_id", "in", chance.sample(ids, 2))], note=chance.choice(["new", "old"]))
        if verb == "delete":
            return table.delete(doc_id)
        if verb == "sync":
            return table.sync([{"doc_id": name, "text": text()} for name in chance.sample(ids, 2)])
        if verb == "rederive":
            return table.rederive("title")
        if verb == "page set":
            return table.child("page").set({"doc_id": doc_id}, mark=chance.choice(["a", "b"]))
        return table.child("page").delete({"page_id": "p1"})

    for _ in range(25):
        done(write())
        live[table.last_version] = (by_key(table.rows(), "doc_id"), by_key(pages.rows(), "doc_id", "page_id"))
        assert (replayed(table.versions(), table.last_version), replayed(pages.versions(), table.last_version)) == live[table.last_version]

    feeds = table.versions(), pages.versions()
    assert {event.version for feed in feeds for event in feed} == set(range(1, table.last_version + 1)), "every version has an event"
    for version in range(table.last_version + 1):
        past = by_key(table.rows(as_of=version), "doc_id"), by_key(pages.rows(as_of=version), "doc_id", "page_id")
        assert past == (replayed(feeds[0], version), replayed(feeds[1], version))
        assert past == live.get(version, past)
        assert [row["doc_id"] for row in table.rows(as_of=version)] == sorted(row["doc_id"] for row in table.rows(as_of=version))


def test_a_deleted_row_that_comes_back_is_three_events_and_is_absent_in_between(documents: Documents) -> None:
    table, pages = documents.table(), documents.table().child("page")
    done(table.insert(doc_id="d1", text="ant bee"))
    done(table.delete("d1"))
    done(table.insert(doc_id="d1", text="ant"))

    assert [(event.version, event.status, event.row and event.row["text"]) for event in table.versions("d1")] == [
        (1, RowStatus.COMPLETE, "ant bee"),
        (2, None, None),
        (3, RowStatus.COMPLETE, "ant"),
    ]
    assert [(event.version, event.parent_id, event.id, event.row is None) for event in pages.versions("d1")] == [
        (1, "d1", "p0", False),
        (1, "d1", "p1", False),
        (2, "d1", "p0", True),
        (2, "d1", "p1", True),
        (3, "d1", "p0", False),
    ]
    assert (table.get("d1", as_of=0), table.get("d1", as_of=2), pages.get("d1", "p0", as_of=2)) == (None, None, None)
    assert table.get("d1", as_of=1)["text"] == "ant bee"
    assert pages.get("d1", "p1", as_of=1) == {"page_id": "p1", "page_text": "bee", "tag": "#bee", "doc_id": "d1"}
    assert pages.versions(child_id="p1") == [event for event in pages.versions() if event.id == "p1"]
    assert pages.versions("d1", "p1", columns=["tag"])[0].row == {"tag": "#bee"}


def test_a_filter_on_a_parent_column_reads_the_parent_at_the_same_version(documents: Documents) -> None:
    table, pages = documents.table(), documents.table().child("page")
    done(table.insert([{"doc_id": "d1", "text": "ant bee"}, {"doc_id": "d2", "text": "ant"}]))
    done(table.update("d1", text="cat bee"))

    assert table.last_version == 3
    assert [row["doc_id"] for row in pages.rows({"title": "Ant"})] == ["d2"]
    assert [(row["doc_id"], row["page_text"]) for row in pages.rows({"title": "Ant"}, as_of=2)] == [("d1", "ant"), ("d1", "bee"), ("d2", "ant")]
    assert pages.rows({"title": "Cat"}, as_of=2) == []
    assert [row["page_text"] for row in pages.rows({"title": "Cat"}, as_of=3, parent="d1", columns=["page_text"], limit=1)] == ["cat"]


def test_a_limit_counts_versions_and_never_splits_one(documents: Documents) -> None:
    table, pages = documents.table(), documents.table().child("page")
    done(table.insert([{"doc_id": name, "text": "ant bee cat"} for name in ("d1", "d2", "d3")]))
    done(table.set([("doc_id", "in", ["d1", "d3"])], note="read"))
    done(table.child("page").set({"page_id": "p1"}, mark="a"))

    assert [(event.version, event.id) for event in table.versions(since=3, limit=1)] == [(4, "d1"), (4, "d3")]
    assert [(event.version, event.parent_id, event.id) for event in pages.versions(since=3, limit=1)] == [
        (5, "d1", "p1"),
        (5, "d2", "p1"),
        (5, "d3", "p1"),
    ]
    assert [event.version for event in pages.versions("d2", since=1, limit=2)] == [2, 2, 2, 5], "the limit counts the versions that match"
    for feed in (table, pages):
        for limit in (1, 2, 3):
            read: list[RowVersion] = []
            while page := feed.versions(since=read[-1].version if read else 0, limit=limit):
                assert len({event.version for event in page}) <= limit
                read += page
            assert read == feed.versions()


# ---------------------------------------------------------------------------
# What makes a version
# ---------------------------------------------------------------------------


def test_a_recipe_that_derives_the_same_values_moves_the_revision_and_no_version(documents: Documents) -> None:
    done(documents.table().insert(doc_id="d1", text="ant bee"))
    before, revision = state(documents.table()), documents.revision()

    done(documents.table(recipe=2).insert(doc_id="d1", text="ant bee"))

    assert documents.revision() == revision + 1
    assert state(documents.table()) == before
    assert documents.table(recipe=2).status().is_fresh, "the row carries the new recipe's stamp"

    done(documents.table(recipe=2).sync([{"doc_id": "d1", "text": "ant bee"}]))
    assert documents.revision() == revision + 1, "nothing changed, so nothing was written"


def test_a_write_that_changes_nothing_is_not_committed(documents: Documents) -> None:
    table = documents.table()
    done(table.insert(doc_id="d1", text="ant bee"))
    done(table.update("d1", note="read", score=float("nan"), labels=["a"]))
    table.child("page").set({"page_id": "p0"}, mark="a")
    version, revision = table.last_version, documents.revision()

    done(table.insert(doc_id="d1", text="ant bee"))
    done(table.update("d1", note="read", score=float("nan"), labels=["a"]))
    done(table.set({"doc_id": "d1"}, note="read"))
    table.child("page").set({"page_id": "p0"}, mark="a")
    done(table.delete("d9"))

    assert (table.last_version, documents.revision()) == (version, revision)


def test_one_root_row_with_its_child_rows_is_one_version_and_so_is_one_set(documents: Documents) -> None:
    table, pages = documents.table(), documents.table().child("page")
    done(table.insert([{"doc_id": "d1", "text": "ant bee"}, {"doc_id": "d2", "text": "ant"}]))
    assert table.last_version == 2
    done(table.sync([{"doc_id": "d1", "text": "cat"}, {"doc_id": "d3", "text": "dog"}]))
    assert table.last_version == 5, "one updated, one inserted, one deleted"
    done(table.set([("doc_id", "ne", "d9")], note="read"))
    assert table.last_version == 6

    assert [(event.id, event.row is None) for event in table.versions(since=2)] == [
        ("d1", False),
        ("d3", False),
        ("d2", True),
        ("d1", False),
        ("d3", False),
    ]
    assert [(event.version, event.parent_id, event.id, event.row is None) for event in pages.versions(since=2)] == [
        (3, "d1", "p0", False),
        (3, "d1", "p1", True),
        (4, "d3", "p0", False),
        (5, "d2", "p0", True),
    ]


@dataclass(frozen=True)
class Question:
    answer_type: ClassVar[object] = str
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


def test_waiting_and_its_answer_are_versions_and_take_the_child_rows_along(tmp_path: Path) -> None:
    @interrupt(answer_name="decision")
    def review(text: str) -> Question:
        return Question(prompt=f"Split {text}?")

    @node(output_name="pages")
    def split(text: str, decision: str) -> dict[str, Page]:
        return {f"p{number}": Page(page_text=f"{decision} {word}") for number, word in enumerate(text.split())}

    @node(output_name="tag")
    def tag(page_text: str) -> str:
        return f"#{page_text}"

    steps = Graph([tag], name="page_steps").as_node(name="page_steps").map_over("pages", identity="page_id")
    table = Graph([review, split, steps], name="document").as_table(
        identity="doc_id", store=SqliteTableStore(tmp_path / "t.db"), runner=AsyncRunner(), keep_history=True
    )
    pages = table.child("page")

    done(table.insert(doc_id="d1", text="ant bee"))
    done(table.update("d1", decision="yes"))
    done(table.update("d1", text="cat bee"))
    done(table.update("d1", decision="no"))

    waiting, complete = RowStatus.WAITING, RowStatus.COMPLETE
    assert [(event.version, event.status) for event in table.versions()] == [(1, waiting), (2, complete), (3, waiting), (4, complete)]
    assert [(event.version, event.id, event.row and event.row["tag"]) for event in pages.versions()] == [
        (2, "p0", "#yes ant"),
        (2, "p1", "#yes bee"),
        (3, "p0", None),
        (3, "p1", None),
        (4, "p0", "#no cat"),
        (4, "p1", "#no bee"),
    ]
    assert pages.rows(as_of=3) == []
    assert [row["tag"] for row in pages.rows(as_of=2)] == ["#yes ant", "#yes bee"]


def test_a_row_that_only_starts_to_wait_is_a_new_version(tmp_path: Path) -> None:
    @node(output_name="title")
    def title(text: str) -> str:
        return text.title()

    @interrupt(answer_name="decision")
    def review(title: str) -> Question:
        return Question(prompt=f"Publish {title}?")

    store = SqliteTableStore(tmp_path / "t.db")
    for steps in ([title], [title, review]):
        table = Graph(steps).as_table(identity="doc_id", store=store, runner=AsyncRunner(), keep_history=True)
        done(table.insert(doc_id="d1", text="ant"))

    assert [(event.version, event.status, filled(event.row or {})) for event in table.versions()] == [
        (1, RowStatus.COMPLETE, {"doc_id": "d1", "text": "ant", "title": "Ant"}),
        (2, RowStatus.WAITING, {"doc_id": "d1", "text": "ant", "title": "Ant"}),
    ]


def test_only_a_fan_out_that_settled_empty_removes_child_rows(documents: Documents) -> None:
    table, pages = documents.table(), documents.table().child("page")
    done(table.insert(doc_id="d1", text="ant bee"))
    before = state(table)

    def fail() -> None:
        raise ConnectionError("the model is down")

    for step in ("title", "split", "tag dog"):
        documents.before[step] = fail
        with pytest.raises(ConnectionError, match="the model is down"):
            done(table.update("d1", text="cat dog"))
        assert state(table) == before, f"{step} failed, so nothing of the row was written"

    for step in ("title", "split", "tag cat"):
        runner = SyncRunner() if documents.kind == "sync" else AsyncRunner()
        documents.before[step] = lambda runner=runner: runner.stop("ingest")

        @node(output_name="receipt")
        def write() -> object:
            return table.update("d1", text="cat dog")

        @node(output_name="receipt")
        async def write_async() -> object:
            return await table.update("d1", text="cat dog")

        result = done(runner.run(Graph([write if documents.kind == "sync" else write_async]), workflow_id="ingest"))
        assert result.stopped and result["receipt"].status is RowStatus.PARTIAL
        assert state(table) == before, f"the run was stopped in {step}, so nothing of the row was written"

    done(table.update("d1", text=""))
    assert pages.rows() == []
    assert [(event.version, event.id, event.row) for event in pages.versions(since=1)] == [(2, "p0", None), (2, "p1", None)]


# ---------------------------------------------------------------------------
# Two writers
# ---------------------------------------------------------------------------


def _insert(table: HyperTable) -> None:
    table.insert(doc_id="d1", text="dog dog")


def _insert_and_delete(table: HyperTable) -> None:
    table.insert(doc_id="d1", text="dog dog")
    table.delete("d1")


def _delete(table: HyperTable) -> None:
    table.delete("d1")


def _delete_and_insert_the_same(table: HyperTable) -> None:
    table.delete("d1")
    table.insert(doc_id="d1", text="ant bee")


def _set_a_page(table: HyperTable) -> None:
    assert table.child("page").set({"doc_id": "d1", "page_id": "p1"}, mark="a") == 1


def _delete_a_page(table: HyperTable) -> None:
    assert table.child("page").delete({"doc_id": "d1", "page_id": "p1"}) == 1


def _set_the_row(table: HyperTable) -> None:
    assert table.set({"doc_id": "d1"}, note="read") == 1


def _restamp(table: HyperTable) -> None:
    table.insert(doc_id="d1", text="ant bee")


@pytest.mark.parametrize("step", ["title", "tag cat"])
@pytest.mark.parametrize("other_write", [_insert, _insert_and_delete])
def test_a_slow_insert_loses_to_a_write_of_the_same_row(documents: Documents, other_write: Callable[[HyperTable], None], step: str) -> None:
    table = documents.table()
    done(table.insert(doc_id="d0", text="ant"))
    documents.before[step] = lambda: other_write(Documents(documents.path).table())

    with pytest.raises(StaleRowError, match="'d1' of table 'doc' changed") as caught:
        done(table.insert(doc_id="d1", text="cat bee"))

    assert (caught.value.table, caught.value.id) == ("doc", "d1")
    assert not [event for event in table.versions() if event.row is not None and event.row["text"] == "cat bee"]
    done(table.insert(doc_id="d1", text="cat bee"))
    assert table.get("d1")["text"] == "cat bee", "the same call works once it starts from the row as it is"


@pytest.mark.parametrize("step", ["title", "tag cat"])
@pytest.mark.parametrize(
    "other_write", [_set_a_page, _delete_a_page, _set_the_row, _delete, _delete_and_insert_the_same, _restamp], ids=lambda write: write.__name__
)
@pytest.mark.parametrize("verb", ["update", "sync", "rederive_row"])
def test_a_slow_update_loses_to_any_write_of_the_row_or_its_child_rows(
    documents: Documents, verb: str, other_write: Callable[[HyperTable], None], step: str
) -> None:
    table = documents.table()
    done(table.insert([{"doc_id": "d1", "text": "ant bee"}, {"doc_id": "d2", "text": "ant"}]))

    def write() -> object:
        if verb == "sync":
            return table.sync([{"doc_id": "d2", "text": "ant"}, {"doc_id": "d1", "text": "cat bee"}])
        return getattr(table, verb)("d1", text="cat bee")

    written: list[tuple[object, ...]] = []

    def overlap() -> None:
        other = Documents(documents.path).table(recipe=2 if other_write is _restamp else 1)
        other_write(other)
        written.append(state(other))

    documents.before[step] = overlap
    with pytest.raises(StaleRowError):
        done(write())
    assert [state(table)] == written, "the other write stands, whole"


def test_a_slow_update_is_not_held_up_by_a_write_of_another_row(documents: Documents) -> None:
    table = documents.table()
    done(table.insert([{"doc_id": "d1", "text": "ant bee"}, {"doc_id": "d2", "text": "ant bee"}]))

    def overlap() -> None:
        other = Documents(documents.path).table()
        other.update("d2", text="dog dog")
        other.child("page").set({"doc_id": "d2", "page_id": "p1"}, mark="a")
        other.insert(doc_id="d3", text="ant")
        other.delete("d3")

    documents.before["tag cat"] = overlap
    done(table.update("d1", text="cat bee"))

    assert {row["doc_id"]: row["text"] for row in table.rows()} == {"d1": "cat bee", "d2": "dog dog"}


def test_a_rederived_column_and_the_rows_sync_deletes_are_judged_by_what_was_first_read(documents: Documents) -> None:
    table = documents.table()
    done(table.insert([{"doc_id": "d1", "text": "ant"}, {"doc_id": "d2", "text": "ant"}]))

    documents.before["title"] = lambda: Documents(documents.path).table().set({"doc_id": "d2"}, note="read")
    with pytest.raises(StaleRowError, match="'d2'"):
        done(table.rederive("title"))

    documents.before["title"] = lambda: Documents(documents.path).table().set({"doc_id": "d2"}, note="again")
    with pytest.raises(StaleRowError, match="'d2'"):
        done(table.sync([{"doc_id": "d1", "text": "cat"}]))
    assert table.get("d1")["text"] == "cat", "a row committed before the refused one stays"
    assert table.get("d2")["note"] == "again"

    documents.before["title"] = lambda: Documents(documents.path).table().delete("d2")
    with pytest.raises(StaleRowError, match="'d2'"):
        done(table.sync([{"doc_id": "d1", "text": "dog"}, {"doc_id": "d2", "text": "dog"}]))
    assert [row["doc_id"] for row in table.rows()] == ["d1"]


def test_one_call_may_write_the_same_row_twice(documents: Documents) -> None:
    table = documents.table()
    done(table.insert([{"doc_id": "d1", "text": "ant"}, {"doc_id": "d1", "text": "bee"}]))
    done(table.sync([{"doc_id": "d1", "text": "cat"}, {"doc_id": "d1", "text": "dog"}]))

    assert [event.row["text"] for event in table.versions("d1") if event.row] == ["ant", "bee", "cat", "dog"]


def test_async_calls_that_overlap_in_one_table_do_not_share_what_they_stage(tmp_path: Path) -> None:
    @node(output_name="upper")
    async def shout(text: str) -> str:
        await asyncio.sleep(0)
        return text.upper()

    table = Graph([shout]).as_table(identity="doc_id", store=SqliteTableStore(tmp_path / "t.db"), runner=AsyncRunner(), keep_history=True)

    async def scenario() -> None:
        await asyncio.gather(*(table.insert(doc_id=f"d{number}", text=f"text {number}") for number in range(12)))

    asyncio.run(scenario())

    assert table.last_version == 12
    assert {event.id: event.row and event.row["upper"] for event in table.versions()} == {f"d{number}": f"TEXT {number}" for number in range(12)}


def test_a_reader_sees_one_state_while_another_connection_writes(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    store = SqliteTableStore(documents.path)
    table = documents.table(store=store)
    table.insert(doc_id="d1", text="ant bee")

    with store.history(table._spec).reading():
        before = state(table)
        Documents(documents.path).table().update("d1", text="cat")
        assert state(table) == before

    assert table.last_version == 2 and table.get("d1")["text"] == "cat"


def _insert_five(path: Path, process: int) -> None:
    table = Documents(path).table()
    for number in range(5):
        table.insert(doc_id=f"d{process}-{number}", text="ant bee")
        table.child("page").set({"doc_id": f"d{process}-{number}", "page_id": "p1"}, mark="a")


def test_processes_that_create_and_write_one_table_at_once_lose_nothing(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    spawn = multiprocessing.get_context("spawn")
    writers = [spawn.Process(target=_insert_five, args=(documents.path, process)) for process in range(4)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=120)

    assert [writer.exitcode for writer in writers] == [0] * 4
    table = documents.table()
    pages = table.child("page")
    assert (table.count(), pages.count(), table.last_version) == (20, 40, 40)
    assert sorted({event.version for feed in (table, pages) for event in feed.versions()}) == list(range(1, 41))
    assert all(row["mark"] == "a" for row in pages.rows({"page_id": "p1"}))


# ---------------------------------------------------------------------------
# A commit is whole or absent
# ---------------------------------------------------------------------------


def test_a_crash_at_any_statement_of_an_update_leaves_all_of_it_or_none(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    store = SqliteTableStore(documents.path)
    table = documents.table(store=store)
    table.insert(doc_id="d1", text="ant bee cat")
    before = state(table)
    copies: list[Path] = []

    def crash_here(_statement: str | None = None) -> None:
        copy = tmp_path / f"crash-{len(copies)}.db"
        for suffix in ("", "-wal"):  # what a killed process leaves on the disk
            if (file := Path(f"{documents.path}{suffix}")).exists():
                shutil.copyfile(file, f"{copy}{suffix}")
        copies.append(copy)

    connection = store._conn
    assert connection is not None
    connection.set_trace_callback(crash_here)
    table.update("d1", text="ant dog")
    connection.set_trace_callback(None)
    crash_here()
    after = state(table)

    assert len(copies) > 30, "the update really was cut at each of its statements"
    found = [state(Documents(copy).table()) for copy in copies]
    assert before != after and found == [before] * found.count(before) + [after] * found.count(after)
    assert found.count(before) > 10 and found[-1] == after
    reopened = Documents(copies[0]).table()
    reopened.update("d1", text="ant dog")
    assert state(reopened) == after, "the update can be made again after the crash"


class FailingConnection(sqlite3.Connection):
    """Fails the statement ``fail_at`` counts down to, before SQLite runs it."""

    fail_at = -1

    def execute(self, *args: object) -> sqlite3.Cursor:  # type: ignore[override]
        self.fail_at -= 1
        if self.fail_at == 0:
            raise sqlite3.OperationalError("disk I/O error")
        return super().execute(*args)  # type: ignore[arg-type]


def test_a_statement_that_fails_leaves_the_open_table_as_it_was(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    store = SqliteTableStore(documents.path)
    connection = store._conn = sqlite3.connect(documents.path, factory=FailingConnection, isolation_level=None, check_same_thread=False)
    table = documents.table(store=store)
    table.insert(doc_id="d1", text="ant bee cat")
    before, failures = state(table), 0

    while True:
        connection.fail_at = failures + 1
        try:
            table.update("d1", text="ant dog")
        except sqlite3.OperationalError as error:
            assert str(error) == "disk I/O error"
            connection.fail_at = -1
            assert state(table) == before
            failures += 1
        else:
            break
    connection.fail_at = -1

    assert failures > 30, "each statement of the update failed once"
    assert table.last_version == 2 and [row["page_text"] for row in table.child("page").rows(as_of=2)] == ["ant", "dog"]


# ---------------------------------------------------------------------------
# Opening a table, and who may write it
# ---------------------------------------------------------------------------


def _simple(store: SqliteTableStore, *, identity: str = "doc_id", value: type = str, **options: object) -> HyperTable:
    def derive(text):
        raise AssertionError("no step may run before a refusal")

    derive.__annotations__ = {"text": str, "return": value}
    return Graph([node(output_name="value")(derive)]).as_table(identity=identity, store=store, **options)


def test_a_handle_opened_before_the_history_cannot_write_past_it(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    without = documents.table(keep_history=False)
    assert without.count() == 0  # opens the tables, still empty
    store = without.store
    table = documents.table()
    table.insert(doc_id="d1", text="ant bee")
    before = state(table)

    for write in (
        lambda: without.insert(doc_id="d1", text="cat"),
        lambda: without.update("d1", note="read"),
        lambda: without.set({"doc_id": "d1"}, note="read"),
        lambda: without.delete("d1"),
        lambda: without.child("page").set({"page_id": "p0"}, mark="a"),
        lambda: without.child("page").delete({"page_id": "p0"}),
        lambda: store.write_rows("doc", [{"doc_id": "d9"}]),
        lambda: store.delete_rows("page", []),
        lambda: store.delete_rows("doc__history", []),
        lambda: store.delete_rows("_history_roots", []),
        lambda: store.evolve_schema("doc", {}),
        lambda: store.compare_and_set("doc", "doc_id", "d1", {}, {"note": "read"}, {}),
        lambda: store.update_matched("doc", "doc_id", {"d1": {"title": "x"}}, {}),
    ):
        with pytest.raises(ValueError, match="it is part of a history"):
            write()
    assert state(table) == before


def test_a_history_is_never_reopened_without_it(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    documents.table().insert(doc_id="d1", text="ant")

    with pytest.raises(ValueError, match=r"'doc'.*it is part of a history(.|\n)*as_table\(\.\.\., keep_history=True\)"):
        documents.table(keep_history=False).rows()


def test_rows_without_history_are_not_adopted_and_an_empty_table_is(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    without = documents.table(keep_history=False)
    without.insert(doc_id="d1", text="ant")
    rows = without.rows()
    documents.calls.clear()

    with pytest.raises(ValueError, match=r"'doc': it already holds rows that have no history(.|\n)*open a new file"):
        documents.table().insert(doc_id="d2", text="ant")
    assert documents.calls == [] and without.rows() == rows
    assert documents.sql("SELECT name FROM sqlite_master WHERE name LIKE '%history%'") == []

    without.delete("d1")
    documents.table().insert(doc_id="d2", text="ant")
    assert documents.table().last_version == 1


def test_a_table_belongs_to_one_root(tmp_path: Path) -> None:
    documents = Documents(tmp_path / "documents.db")
    documents.table().insert(doc_id="d1", text="ant")
    store = SqliteTableStore(documents.path)

    with pytest.raises(ValueError, match="'page' for root table 'page': it belongs to the history of root table 'doc'"):
        _simple(store, identity="page_id", keep_history=True).insert(page_id="p1", text="ant")
    book = documents.table(store=store)
    book._identity, book._name = "doc_id", "book"
    with pytest.raises(ValueError, match="'page' for root table 'book': it belongs to the history of root table 'doc'"):
        book.insert(doc_id="d1", text="ant")
    assert documents.sql("SELECT root FROM _history_roots") == [("doc",)]


def test_a_changed_column_type_is_refused_before_any_step(tmp_path: Path) -> None:
    @node(output_name="value")
    def copy(text: str) -> str:
        return text

    store = SqliteTableStore(tmp_path / "t.db")
    Graph([copy]).as_table(identity="doc_id", store=store, keep_history=True).insert(doc_id="d1", text="a")

    with pytest.raises(ValueError, match=r"declares column 'value' as int64 \(int\), and the table stores it as utf8 \(str\)"):
        _simple(store, value=int, keep_history=True).insert(doc_id="d2", text="a")


@pytest.mark.parametrize(
    ("name", "renamed", "refusal"),
    [
        ("docs", {"identity": "doc"}, "table 'docs': the graph declares identity 'doc', and the table stores it as 'doc_id'"),
        (None, {"identity": "doc"}, "table 'doc': the graph declares identity 'doc', and the table stores it as 'doc_id'"),
        (None, {"page_identity": "page"}, "table 'page': the graph declares identity 'page', and the table stores it as 'page_id'"),
    ],
    ids=["name kept", "root", "child"],
)
def test_a_renamed_identity_is_refused_before_any_step(documents: Documents, name: str | None, renamed: dict[str, str], refusal: str) -> None:
    done(documents.table(name=name).insert(doc_id="d1", text="ant bee"))
    before, revision = state(documents.table(name=name)), documents.revision()
    documents.calls.clear()

    row = {renamed.get("identity", "doc_id"): "d1", "text": "cat"}
    for use in (
        lambda table: table.insert(**row),
        lambda table: table.sync([row]),
        lambda table: table.delete("d1"),
        lambda table: table.rows(as_of=1),
    ):
        with pytest.raises(ValueError, match=refusal):
            done(use(documents.table(name=name, **renamed)))
    assert (documents.calls, state(documents.table(name=name)), documents.revision()) == ([], before, revision)

    same = documents.table(name=name)
    done(same.update("d1", text="cat"))
    assert [row["page_text"] for row in same.child("page").rows()] == ["cat"]
    done(same.delete("d1"))
    assert (same.rows(), same.child("page").rows(), same.get("d1", as_of=1)["text"]) == ([], [], "ant bee")


def test_a_value_of_another_type_than_its_undeclared_column_writes_nothing(documents: Documents) -> None:
    table = documents.table()
    done(table.insert(doc_id="d1", text="ant", note="read"))
    before = state(table)

    with pytest.raises(TypeError, match="cannot store int 5 in column 'note'"):
        done(table.insert(doc_id="d2", text="ant", note=5, later="x"))
    with pytest.raises(ValueError, match="Columns: _history_end"):
        done(table.insert(doc_id="d2", text="ant", _history_end=5))
    assert state(table) == before
    assert "later" not in table.store.column_names("doc")


@pytest.mark.parametrize("name", ["doc__history", "Doc__HISTORY", "doc__head", "_history_roots"])
@pytest.mark.parametrize("keep_history", [True, False])
def test_names_a_store_keeps_for_history_are_refused(name: str, keep_history: bool) -> None:
    with pytest.raises(GraphConfigError, match="is reserved"):
        _simple(SqliteTableStore(), name=name, keep_history=keep_history).rows()
    with pytest.raises(GraphConfigError, match="is reserved"):
        _simple(SqliteTableStore(), identity=f"{name}_id", keep_history=keep_history).rows()
    for column in ("_history_version", "_history_end", "_history_removed"):
        with pytest.raises(ValueError, match=f"{column!r} is reserved"):
            _simple(SqliteTableStore(), identity=column, keep_history=keep_history).rows()


def test_what_history_cannot_go_with_is_refused(tmp_path: Path) -> None:
    @node(output_name="size")
    def size(value: str) -> int:
        return len(value)

    with pytest.raises(GraphConfigError, match="cannot keep history with on_error='store'"):
        _simple(SqliteTableStore(), keep_history=True, on_error="store")
    with pytest.raises(GraphConfigError, match=r"LanceDBStore cannot keep the history of table 'doc'(.|\n)*store=SqliteTableStore\(path\)"):
        _simple(LanceDBStore(str(tmp_path / "lance")), keep_history=True).insert(doc_id="d1", text="a")
    with pytest.raises(GraphConfigError, match="keeps history, so it takes no Materialization Branch"):
        _simple(SqliteTableStore(), keep_history=True).attach("sizes", graph=Graph([size]), outputs={"size": "size"})


def test_reading_leaves_an_existing_file_as_it_is_and_the_first_commit_adds_what_it_lacks(documents: Documents) -> None:
    @node(output_name="title")
    def title(text: str) -> str:
        return text.title()

    smaller = Graph([title]).as_table(identity="doc_id", store=SqliteTableStore(documents.path), keep_history=True)
    smaller.insert(doc_id="d1", text="ant")
    tables = documents.sql("SELECT name, sql FROM sqlite_master")

    @node(output_name="size")
    def size(text: str) -> int:
        return len(text)

    grown = documents.table()
    counted = Graph([title, size]).as_table(identity="doc_id", store=SqliteTableStore(documents.path), keep_history=True)
    assert (grown.child("page").rows(), grown.child("page").versions(), grown.child("page").rows(as_of=1)) == ([], [], [])
    assert counted.get("d1", as_of=1) == counted.get("d1") == {"doc_id": "d1", "text": "ant", "title": "Ant", "size": None}
    assert counted.versions(columns=["size"])[0].row == {"size": None}
    assert documents.sql("SELECT name, sql FROM sqlite_master") == tables

    done(grown.insert(doc_id="d2", text="bee"))
    counted.sync([{"doc_id": "d1", "text": "ant"}, {"doc_id": "d2", "text": "bee"}])
    assert [row["tag"] for row in grown.child("page").rows()] == ["#bee"]
    assert [(event.version, event.row and event.row["size"]) for event in counted.versions("d1")] == [(1, None), (3, 3)]


def test_deleting_a_row_takes_the_child_rows_of_a_table_the_graph_no_longer_declares(documents: Documents) -> None:
    done(documents.table().insert(doc_id="d1", text="ant bee"))

    @node(output_name="title")
    def title(text: str) -> str:
        return text.title()

    Graph([title]).as_table(identity="doc_id", store=SqliteTableStore(documents.path), keep_history=True).delete("d1")

    pages = documents.table().child("page")
    assert pages.rows() == []
    assert [(event.version, event.id, event.row is None) for event in pages.versions(since=1)] == [(2, "p0", True), (2, "p1", True)]


# ---------------------------------------------------------------------------
# What the reads take
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("as_of", [-1, 2, 2**70, True, False, 1.0, "1"])
def test_as_of_takes_only_a_version_the_table_has(tmp_path: Path, as_of: object) -> None:
    table = Documents(tmp_path / "documents.db").table()
    table.insert(doc_id="d1", text="ant")

    for read in (table.rows, lambda as_of: table.get("d1", as_of=as_of), table.child("page").rows):
        with pytest.raises(ValueError, match="has no version"):
            read(as_of=as_of)


def test_versions_takes_a_cursor_and_a_positive_limit(tmp_path: Path) -> None:
    table = Documents(tmp_path / "documents.db").table()
    table.insert(doc_id="d1", text="ant")

    for feed in (table, table.child("page")):
        for since in (-1, True, 1.5, None, 2**63, 2**70):
            with pytest.raises(ValueError, match="cannot take since="):
                feed.versions(since=since)
        for limit in (0, -1, True, 1.5, 2**63, 2**70):
            with pytest.raises(ValueError, match="cannot take limit="):
                feed.versions(limit=limit)
        with pytest.raises(ValueError, match="Internal columns: _write_gen"):
            feed.versions(columns=["_write_gen"])
        assert feed.versions(since=99) == feed.versions(since=2**63 - 1) == []
        assert feed.versions(limit=2**63 - 1) == feed.versions() != []


@pytest.mark.parametrize("keep_history", [True, False])
def test_rows_refuses_a_limit_sqlite_cannot_hold(tmp_path: Path, keep_history: bool) -> None:
    table = Documents(tmp_path / "documents.db").table(keep_history=keep_history)
    table.insert(doc_id="d1", text="ant")

    for rows in (table.rows, table.child("page").rows):
        for as_of in (None, 1) if keep_history else (None,):
            with pytest.raises(ValueError, match="cannot take limit="):
                rows(limit=2**63, as_of=as_of)
            assert rows(limit=2**63 - 1, as_of=as_of) == rows() != []


def test_a_table_without_history_says_how_to_keep_one(tmp_path: Path) -> None:
    table = Documents(tmp_path / "documents.db").table(keep_history=False)
    table.insert(doc_id="d1", text="ant")

    for read in (
        lambda: table.last_version,
        table.versions,
        table.child("page").versions,
        lambda: table.rows(as_of=1),
        lambda: table.get("d1", as_of=0),
        lambda: table.child("page").get("d1", "p0", as_of=1),
    ):
        with pytest.raises(ValueError, match=r"keeps no history(.|\n)*keep_history=True"):
            read()


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def _large_table(path: Path, rows: int) -> tuple[HyperTable, sqlite3.Connection]:
    """A table of ``rows`` documents with one page each, every one of them with an earlier version."""
    store = SqliteTableStore(path)
    table = Documents(path).table(store=store)
    table.insert(doc_id="d0", text="ant")
    connection = store._conn
    assert connection is not None
    columns = {name: ", ".join(f'"{column}"' for column in store.column_names(name)) for name in ("doc", "page")}
    numbers = f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {rows - 1})"

    def copied(name: str, own: str, version: str) -> str:
        values = {own: "'d' || i", "_write_gen": version, "_history_version": version}
        return ", ".join(values.get(column, f'"{column}"') for column in store.column_names(name))

    with connection:
        for name, own in (("doc", "doc_id"), ("page", "_parent_id")):
            connection.execute(f"{numbers} INSERT INTO {name} ({columns[name]}) SELECT {copied(name, own, 'i * 2 + 1')} FROM n, {name}")
            source = f"n, (SELECT * FROM {name} LIMIT 1)"
            target = f"{name}__history ({columns[name]}, _history_end, _history_removed)"
            connection.execute(f"{numbers} INSERT INTO {target} SELECT {copied(name, own, 'i * 2')}, i * 2 + 1, 0 FROM {source}")
        connection.execute(f"UPDATE _history_roots SET revision = {rows * 2}, version = {rows * 2}")
    return table, connection


READS_AND_WRITES: dict[str, Callable[[HyperTable], object]] = {
    "get as_of": lambda table: table.get("d7", as_of=table.last_version - 1),
    "pages as_of": lambda table: table.child("page").rows(parent="d7", as_of=table.last_version - 1),
    "feed": lambda table: table.versions(since=table.last_version - 20, limit=3),
    "feed from the start": lambda table: table.versions(limit=3),
    "page feed": lambda table: table.child("page").versions(since=10, limit=3),
    "one row's versions": lambda table: table.versions("d7"),
    "update": lambda table: table.update("d7", text="cat dog"),
    "page set": lambda table: table.child("page").set({"doc_id": "d8"}, mark="a"),
    "delete": lambda table: table.delete("d9"),
}


@pytest.mark.parametrize("name", READS_AND_WRITES)
def test_the_cost_of_one_row_does_not_grow_with_the_table(tmp_path: Path, name: str) -> None:
    steps: dict[int, int] = {}
    for rows in (500, 5_000):
        table, connection = _large_table(tmp_path / f"{rows}.db", rows)
        READS_AND_WRITES["page set"](table)  # the first write of a handle looks at the schema
        count = 0

        def step() -> int:
            nonlocal count
            count += 1
            return 0

        connection.set_progress_handler(step, 1)
        READS_AND_WRITES[name](table)
        connection.set_progress_handler(None, 1)
        steps[rows] = count

    assert 0 < steps[5_000] <= steps[500] * 1.2, f"SQLite instructions at each size: {steps}"


def test_every_statement_on_one_row_or_a_cursor_uses_an_index(tmp_path: Path) -> None:
    table, connection = _large_table(tmp_path / "t.db", 500)
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    for read_or_write in READS_AND_WRITES.values():
        read_or_write(table)
    connection.set_trace_callback(None)

    used: set[str] = set()
    for statement in statements:
        if not statement.startswith(("SELECT", "DELETE")):
            continue
        for *_, detail in connection.execute(f"EXPLAIN QUERY PLAN {statement}"):
            if detail.startswith(("SCAN", "SEARCH")) and detail.split()[1] in ("doc", "page", "doc__history", "page__history"):
                assert "INDEX ix__" in detail, f"{detail}\n{statement}"
                used.add(detail.split("INDEX ")[1].split()[0])
    assert used >= {"ix__doc__key", "ix__page__key", "ix__doc__version", "ix__page__version", "ix__doc__history_version", "ix__page__history_version"}
    assert used & {"ix__doc__history_key", "ix__doc__history_gen"}


def test_the_conformance_harness_reports_a_store_that_lets_other_writes_into_a_history() -> None:
    class OpenDoor(SqliteTableStore):
        def _refuse_kept_history(self, db: sqlite3.Connection, table: str) -> None:
            return None

    with pytest.raises(AssertionError, match="history_refuses_other_writes"):
        check_store_conformance(OpenDoor())
