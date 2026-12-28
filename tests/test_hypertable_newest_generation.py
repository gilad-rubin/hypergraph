"""Every read and write filter answers from a row's newest generation.

A write puts a row's new generation in the table before it deletes the old one,
so a process that dies in between leaves both. ``Crash`` plays that death: it
stops the real write at its first delete. A row that predates ``_write_gen`` has
an unset one, which is older than every written generation.
"""

from __future__ import annotations

from typing import TypedDict

import pyarrow as pa
import pytest

from hypergraph import Graph, node
from hypergraph.materialization import LanceDBStore, SqliteTableStore, Table, TableStore


class Page(TypedDict):
    page_id: str
    body: str


@node(output_name="title")
def make_title(text: str) -> str:
    return text.upper()


@node(output_name="pages")
def split_pages(text: str) -> list[Page]:
    return [Page(page_id=f"p{index}", body=body) for index, body in enumerate(text.split("|"))]


@node(output_name="loud")
def shout(body: str) -> str:
    return body.upper()


def _documents(store):
    pages = Graph([shout], name="process_page").as_node().map_over("pages", identity="page_id")
    return Graph([make_title, split_pages, pages]).as_table(identity="doc_id", store=store)


def _open(kind, tmp_path):
    return LanceDBStore(tmp_path / "store") if kind == "lance" else SqliteTableStore(tmp_path / "store.db")


@pytest.fixture(params=["lance", "sqlite"])
def store(request, tmp_path):
    opened = _open(request.param, tmp_path)
    yield opened
    if isinstance(opened, SqliteTableStore):
        opened.close()


class Crash(BaseException):
    """The process died here."""


def _crash_before_cleanup(store, write):
    def die(*_args, **_kwargs):
        raise Crash

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "delete_rows", die)
        with pytest.raises(Crash):
            write()


def _add_generation(store, table, where, generation, **changes):
    row = store.read_rows(table, where)[0]
    store.write_rows(table, [{**row, **changes, "_write_gen": generation}])


def _ids(rows, name="doc_id"):
    return [row[name] for row in rows]


def _page_keys(rows):
    return [(row["doc_id"], row["page_id"]) for row in rows]


def _record_reads(store, patch):
    """Every ``read_rows`` the store answers from here on: its predicate and how many rows it returned."""
    reads = []
    original = store.read_rows

    def read_rows(table_name, where=None, *, limit=None, columns=None):
        rows = original(table_name, where, limit=limit, columns=columns)
        reads.append((list(where or ()), len(rows)))
        return rows

    patch.setattr(store, "read_rows", read_rows)
    return reads


# --- the root table ---------------------------------------------------------


@pytest.fixture
def documents(store):
    table = _documents(store)
    table.insert([{"doc_id": f"d{index}", "text": "a|b", "owner": "ann"} for index in (1, 2, 3)])
    table.child("page").set(None, shelf="front")
    return table


@pytest.fixture
def moved(store, documents):
    """``d1`` went from ann to bob, and the process died before the old generation was deleted."""
    _crash_before_cleanup(store, lambda: documents.update("d1", owner="bob"))
    assert len(store.read_rows("doc", [("doc_id", "eq", "d1")])) == 2
    return documents


def test_a_filtered_read_leaves_out_a_row_whose_newest_generation_moved_on(moved):
    assert _ids(moved.rows({"owner": "ann"})) == ["d2", "d3"]
    assert _ids(moved.rows({"owner": "bob"})) == ["d1"]
    assert _ids(moved.rows([("owner", "in", ["ann", "bob"])])) == ["d1", "d2", "d3"]
    assert moved.count() == 3


def test_a_limited_filtered_read_is_filled_with_current_rows(moved):
    assert _ids(moved.rows({"owner": "ann"}, limit=1)) == ["d2"]
    assert _ids(moved.rows({"owner": "ann"}, limit=2)) == ["d2", "d3"]
    assert _ids(moved.rows({"owner": "ann"}, limit=9)) == ["d2", "d3"]
    assert moved.rows({"owner": "ann"}, limit=0) == []
    assert moved.rows({"owner": "bob"}, limit=1, columns=["owner", "title"]) == [{"owner": "bob", "title": "A|B"}]


def test_a_bulk_set_never_brings_an_older_generation_back(moved):
    assert moved.set({"owner": "ann"}, seen="yes") == 2
    assert moved.get("d1")["owner"] == "bob"
    assert _ids(moved.rows({"seen": "yes"})) == ["d2", "d3"]


@pytest.mark.parametrize("unset", [0, None])
@pytest.mark.parametrize(("status", "read"), [("waiting", "waiting"), ("error", "errors"), ("partial", "partial")])
def test_a_status_list_leaves_out_a_row_that_has_since_completed(store, documents, status, read, unset):
    _add_generation(store, "doc", [("doc_id", "eq", "d1")], unset, _status=status, _error="was here")
    assert getattr(documents, read)() == ()


def test_a_status_list_still_reports_a_row_that_has_since_failed(store, documents):
    _add_generation(store, "doc", [("doc_id", "eq", "d1")], 99, _status="error", _error="broke")
    assert [(row.id, row.error) for row in documents.errors()] == [("d1", "broke")]


# --- the child table --------------------------------------------------------


@pytest.fixture
def reshelved(store, documents):
    """Page ``d1/p0`` went from the front shelf to the back one, and the process died before the old generation was deleted."""
    pages = documents.child("page")
    where = [("doc_id", "eq", "d1"), ("page_id", "eq", "p0")]
    _crash_before_cleanup(store, lambda: pages.set(where, shelf="back"))
    assert len(store.read_rows("page", [("_parent_id", "eq", "d1"), ("page_id", "eq", "p0")])) == 2
    return pages


ON_THE_FRONT_SHELF = [("d1", "p1"), ("d2", "p0"), ("d2", "p1"), ("d3", "p0"), ("d3", "p1")]


def test_a_filtered_child_read_leaves_out_a_row_whose_newest_generation_moved_on(reshelved):
    assert _page_keys(reshelved.rows({"shelf": "front"})) == ON_THE_FRONT_SHELF
    assert _page_keys(reshelved.rows({"shelf": "back"})) == [("d1", "p0")]
    assert _page_keys(reshelved.rows({"shelf": "front"}, parent="d1")) == [("d1", "p1")]
    assert _page_keys(reshelved.rows({"shelf": "front", "owner": "ann"}, limit=2)) == ON_THE_FRONT_SHELF[:2]
    assert reshelved.get("d1", "p0")["shelf"] == "back"
    assert reshelved.count() == 6


def test_a_child_set_never_brings_an_older_generation_back(reshelved):
    assert reshelved.set({"shelf": "front"}, seen="yes") == 5
    assert reshelved.get("d1", "p0")["shelf"] == "back"


def test_a_child_delete_takes_only_current_matches_and_counts_rows(reshelved):
    assert reshelved.delete({"shelf": "front"}) == 5
    assert _page_keys(reshelved.rows()) == [("d1", "p0")]
    assert reshelved.delete({"shelf": "back"}) == 1
    assert reshelved.count() == 0


def test_a_child_read_by_a_parent_column_follows_the_newest_parent(moved):
    pages = moved.child("page")
    assert _page_keys(pages.rows({"owner": "ann"})) == [("d2", "p0"), ("d2", "p1"), ("d3", "p0"), ("d3", "p1")]
    assert _page_keys(pages.rows({"owner": "bob", "body": "b"})) == [("d1", "p1")]
    assert pages.set({"owner": "ann"}, seen="yes") == 4
    assert pages.delete({"owner": "ann"}) == 4
    assert _page_keys(pages.rows()) == [("d1", "p0"), ("d1", "p1")]


@pytest.mark.parametrize(("status", "read"), [("waiting", "waiting"), ("error", "errors")])
def test_a_child_status_list_leaves_out_a_row_that_has_since_completed(store, documents, status, read):
    where = [("_parent_id", "eq", "d2"), ("page_id", "eq", "p0")]
    _add_generation(store, "page", where, 0, _status=status, _error="was here")
    assert getattr(documents.child("page"), read)() == ()


# --- Table ------------------------------------------------------------------


@pytest.fixture
def jobs(store):
    table = Table(identity="job_id", store=store)
    table.append([{"job_id": f"j{index:02d}", "state": "queued", "note": "old"} for index in range(12)])
    return table


def test_a_table_reads_and_counts_each_row_once_after_a_crash(store, jobs):
    for index in range(5):
        _add_generation(store, "job", [("job_id", "eq", f"j{index:02d}")], index + 2, state="done")

    queued = [f"j{index:02d}" for index in range(5, 12)]
    assert jobs.count() == len(jobs.rows()) == 12
    assert _ids(jobs.rows({"state": "queued"}), "job_id") == queued
    assert _ids(jobs.rows({"state": "queued"}, limit=1), "job_id") == queued[:1]
    assert _ids(jobs.rows({"state": "queued"}, limit=3), "job_id") == queued[:3]
    assert _ids(jobs.rows({"state": "queued"}, limit=50), "job_id") == queued
    assert jobs.rows({"job_id": "j00"}, columns=["state"]) == [{"state": "done"}]
    assert len(jobs.rows(limit=12)) == 12


def test_a_limited_read_returns_the_newest_values_of_a_row_that_matches_twice(store, jobs):
    _add_generation(store, "job", [("job_id", "eq", "j00")], 2, note="new")

    assert jobs.rows({"state": "queued"}, limit=1) == [{"job_id": "j00", "state": "queued", "note": "new"}]
    assert jobs.rows(limit=1, columns=["note"]) == [{"note": "new"}]
    assert jobs.rows({"note": "old"}, limit=1, columns=["job_id"]) == [{"job_id": "j01"}]


def test_a_row_rewritten_during_a_filtered_read_is_still_found(store, jobs):
    """The write lands between the read that matches the row and the one that looks its generations up."""
    original = store.read_rows
    pending = [lambda: jobs.compare_and_set("j03", note="new")]

    def read_rows(table_name, where=None, *, limit=None, columns=None):
        rows = original(table_name, where, limit=limit, columns=columns)
        if pending:
            pending.pop()()
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "read_rows", read_rows)
        found = jobs.rows({"state": "queued"})
    assert [row["note"] for row in found if row["job_id"] == "j03"] == ["new"]
    assert len(found) == 12


def test_two_rows_of_one_generation_answer_as_the_first_one_does(store, jobs):
    row = store.read_rows("job", [("job_id", "eq", "j00")])[0]
    store.write_rows("job", [{**row, "state": "done"}])

    assert jobs.get("j00")["state"] == "queued"
    assert jobs.rows({"state": "done"}) == []
    assert len(jobs.rows({"state": "queued"})) == 12


@pytest.mark.parametrize("path", ["native", "default"])
def test_an_update_starts_from_the_newest_generation_and_drops_the_older_ones(store, jobs, path):
    _add_generation(store, "job", [("job_id", "eq", "j00")], 5, note="newest")
    _add_generation(store, "job", [("job_id", "eq", "j01")], 0, note="older, written later")
    _add_generation(store, "job", [("job_id", "eq", "j02")], 1, note="same generation, written later")
    _add_generation(store, "job", [("job_id", "eq", "j03")], 7, note="newest", state="done")
    changes = {"j00": {"state": "done"}, "j01": {"state": "done"}, "j02": {"state": "done"}, "j03": {"note": None}, "j04": {"extra": 1}}

    if path == "native":
        jobs.update_many(changes)
    else:
        assert TableStore.update_matched(store, "job", "job_id", changes, {"extra": pa.int64()}) == []

    assert jobs.get("j00") == {"job_id": "j00", "state": "done", "note": "newest", "extra": None}
    assert _physical(store, "job", "job_id", "state")[:5] == [("j00", "done"), ("j01", "done"), ("j02", "done"), ("j03", "done"), ("j04", "queued")]
    assert {row["job_id"]: row["note"] for row in jobs.rows()} == {f"j{index:02d}": "old" for index in range(12)} | {"j00": "newest", "j03": None}
    assert jobs.count() == len(store.read_rows("job")) == 12


# --- what a filtered read costs ---------------------------------------------


def _seed(store, stored):
    table = _documents(store)
    table.count()
    store.evolve_schema("doc", {"owner": pa.utf8()})
    store.evolve_schema("page", {"shelf": pa.utf8()})
    kinds = {index: "rare" if index in (7, 40) else "common" for index in range(stored)}
    store.write_rows(
        "doc",
        [
            {"doc_id": f"d{index}", "text": "a", "owner": kind, "_write_gen": 1, "_status": "error" if kind == "rare" else "complete"}
            for index, kind in kinds.items()
        ],
    )
    store.write_rows(
        "page",
        [{"_parent_id": f"d{index}", "page_id": "p0", "body": "a", "shelf": kind, "_write_gen": 1} for index, kind in kinds.items()],
    )
    _add_generation(store, "doc", [("doc_id", "eq", "d3")], 0, owner="rare", _status="error")
    _add_generation(store, "page", [("_parent_id", "eq", "d3")], 0, shelf="rare")
    return table


FILTERED = {
    "rows": lambda table: _ids(table.rows({"owner": "rare"})),
    "rows, limited": lambda table: _ids(table.rows({"owner": "rare"}, limit=2)),
    "errors": lambda table: [row.id for row in table.errors()],
    "child rows": lambda table: _ids(table.child("page").rows({"shelf": "rare"})),
    "child rows, limited": lambda table: _ids(table.child("page").rows({"shelf": "rare"}, limit=2)),
    "child rows by a parent column": lambda table: _ids(table.child("page").rows({"owner": "rare"})),
    "set": lambda table: ["d7", "d40"] if table.set({"owner": "rare"}, seen="yes") == 2 else [],
    "child set": lambda table: ["d7", "d40"] if table.child("page").set({"shelf": "rare"}, seen="yes") == 2 else [],
}


@pytest.mark.parametrize("call", FILTERED)
@pytest.mark.parametrize(("kind", "sizes"), [("lance", (100, 1_000)), ("sqlite", (500, 5_000))])
def test_a_filtered_call_fetches_its_matches_and_never_the_table(tmp_path, monkeypatch, kind, sizes, call):
    costs = []
    for stored in sizes:
        store = _open(kind, tmp_path / str(stored))
        table = _seed(store, stored)
        with monkeypatch.context() as patch:
            reads = _record_reads(store, patch)
            assert FILTERED[call](table) == ["d7", "d40"]
        assert all(where for where, _count in reads), "a filtered call never reads a whole table"
        costs.append([count for _where, count in reads])
        if isinstance(store, SqliteTableStore):
            store.close()
    assert costs[0] == costs[1]
    assert max(costs[0]) <= 4, "three keys match, and one of them holds two generations"


def test_a_limited_read_that_matches_nothing_sends_no_empty_list(store, reshelved, documents, jobs, monkeypatch):
    reads = _record_reads(store, monkeypatch)

    assert jobs.rows({"state": "never"}, limit=2) == []
    assert jobs.rows({"state": "never"}, limit=2, columns=["note"]) == []
    assert documents.rows({"owner": "nobody"}, limit=2) == []
    assert reshelved.rows({"shelf": "never"}, limit=2) == []
    assert reshelved.rows({"owner": "nobody"}, limit=2) == []
    assert reshelved.rows({"shelf": "front", "page_id": "p0"}, parent="d1", limit=2) == [], "only an older generation matches"
    assert len(reads) >= 6
    assert not [where for where, _count in reads for _column, op, value in where if op == "in" and not value]


def test_a_large_match_is_looked_up_in_bounded_lists(store, jobs, monkeypatch):
    ids = [f"k{index:04d}" for index in range(2_300)]
    store.write_rows("job", [{"job_id": job, "state": "bulk", "note": "old", "_write_gen": 5} for job in ids])
    store.write_rows("job", [{"job_id": "k1500", "state": "done", "note": "new", "_write_gen": 6}])
    reads = _record_reads(store, monkeypatch)

    expected = [job for job in ids if job != "k1500"]
    assert _ids(jobs.rows({"state": "bulk"}), "job_id") == expected
    assert _ids(jobs.rows({"state": "bulk"}, limit=2_000), "job_id") == expected[:2_000]
    lists = [len(value) for where, _count in reads for _column, op, value in where if op == "in"]
    assert len(lists) > 3 and max(lists) <= 1_000


# --- an unset generation ----------------------------------------------------


@pytest.fixture(params=[("lance", None), ("sqlite", None), ("sqlite", "")], ids=["lance-null", "sqlite-null", "sqlite-empty"])
def unset(request, tmp_path):
    """A store, and a function that makes every row of a table predate ``_write_gen``."""
    kind, value = request.param
    store = _open(kind, tmp_path)

    def erase(table):
        rows = store.read_rows(table)
        store.delete_rows(table, [("_write_gen", "gte", 0)])
        store.write_rows(table, [{**row, "_write_gen": None} for row in rows])
        if value == "":
            store._connection(create=False).execute(f"UPDATE \"{table}\" SET _write_gen = ''")
        assert len(store.read_rows(table)) == len(rows)

    yield store, erase
    if isinstance(store, SqliteTableStore):
        store.close()


def _physical(store, table, *key):
    return sorted(tuple(row[name] for name in key) for row in store.read_rows(table))


def test_a_table_write_replaces_a_row_with_an_unset_generation(unset):
    store, erase = unset
    table = Table(identity="job_id", store=store)
    table.append([{"job_id": f"j{index}", "state": "queued"} for index in range(3)])
    erase("job")
    assert store.max_write_gen("job") == 0

    table.update("j0", state="done")
    assert table.compare_and_set("j1", expected={"state": "queued"}, state="claimed")
    table.append(job_id="j3", state="queued")

    assert _physical(store, "job", "job_id", "state") == [("j0", "done"), ("j1", "claimed"), ("j2", "queued"), ("j3", "queued")]
    assert _ids(table.rows({"state": "queued"}), "job_id") == ["j2", "j3"]


def test_a_hypertable_write_replaces_rows_with_an_unset_generation(unset):
    store, erase = unset
    table = _documents(store)
    table.insert([{"doc_id": "d1", "text": "a|b|c", "owner": "ann"}, {"doc_id": "d2", "text": "a", "owner": "ann"}])
    table.child("page").set(None, shelf="front")
    erase("doc")
    erase("page")

    table.update("d1", text="z|b")
    table.set({"doc_id": "d2"}, owner="bob")
    table.child("page").set({"doc_id": "d2"}, shelf="back")

    assert _physical(store, "doc", "doc_id", "text", "owner") == [("d1", "z|b", "ann"), ("d2", "a", "bob")]
    assert _physical(store, "page", "_parent_id", "page_id", "body", "shelf") == [
        ("d1", "p0", "z", "front"),
        ("d1", "p1", "b", "front"),
        ("d2", "p0", "a", "back"),
    ]


def test_a_written_generation_wins_over_an_unset_one(unset):
    store, erase = unset
    table = Table(identity="job_id", store=store)
    table.append(job_id="j0", state="queued")
    erase("job")
    _add_generation(store, "job", [("job_id", "eq", "j0")], 1, state="done")

    assert table.get("j0")["state"] == "done"
    assert table.rows() == [{"job_id": "j0", "state": "done"}]
    assert table.rows({"state": "queued"}) == []
    assert table.count() == 1

    table.update("j0", note="kept the newest state")
    assert _physical(store, "job", "job_id", "state", "note") == [("j0", "done", "kept the newest state")]


def test_an_unset_generation_is_zero_and_any_other_null_stays_unknown(unset):
    store, erase = unset
    table = Table(identity="job_id", store=store)
    table.append([{"job_id": "low", "score": 3}, {"job_id": "none", "score": None}, {"job_id": "high", "score": 9}])
    erase("job")

    def matching(*predicate):
        return _ids(store.read_rows("job", [predicate]), "job_id")

    everything = ["low", "none", "high"]
    assert matching("_write_gen", "lt", 1) == matching("_write_gen", "eq", 0) == matching("_write_gen", "in", [0, 7]) == everything
    assert matching("_write_gen", "lt", 0) == matching("_write_gen", "gt", 0) == []
    assert matching("score", "lt", 5) == ["low"]
    assert matching("score", "ne", 3) == ["high"]
    assert store.delete_rows("job", [("score", "lt", 5)]) == 1
    assert store.delete_rows("job", [("job_id", "in", [])]) == 0
    assert _ids(store.read_rows("job"), "job_id") == ["none", "high"]
    assert store.delete_rows("job", [("_write_gen", "in", [0])]) == 2
