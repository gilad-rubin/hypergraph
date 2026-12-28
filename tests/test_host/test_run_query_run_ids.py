"""``RunQuery(run_ids=...)``: list exactly the Runs a caller names, through every door that takes a RunQuery."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
from datetime import datetime, timedelta, timezone

import pytest

from hypergraph import Graph, RunHome, RunHomeClient, RunHomeReadModel, RunQuery, SyncRunner, WaitingCondition, node, serve
from hypergraph.checkpointers.types import WorkflowStatus

pytest.importorskip("aiosqlite")


# === Helpers ===


@pytest.fixture(params=["client.list", "client.list_sync", "read.list_runs", "read.list_runs_sync"])
def listed(request):
    """The workflow ids a query lists, in order, through each of the four doors."""

    async def ask(client: RunHomeClient, **filters) -> list[str]:
        query = RunQuery(**filters)
        read = RunHomeReadModel(client)
        if request.param == "client.list":
            rows = await client.list(query)
        elif request.param == "client.list_sync":
            rows = client.list_sync(query)
        elif request.param == "read.list_runs":
            rows = await read.list_runs(query)
        else:
            rows = read.list_runs_sync(query)
        return [row.workflow_id for row in rows]

    return ask


def _graph(name: str = "review") -> Graph:
    @node(output_name="verdict")
    def decide(document_id: str) -> str:
        return f"reviewed {document_id}"

    return Graph([decide], name=name).with_runner(SyncRunner())


@contextlib.asynccontextmanager
async def _worker(host):
    task = asyncio.create_task(host.work_forever("w-run-ids", poll_interval=0.01, drain_timeout=1.0))
    try:
        yield task
    finally:
        host.shutdown()
        await asyncio.wait_for(task, timeout=20)


def _write(home: RunHome, statement: str, *params) -> None:
    db = home._sync_db()
    db.execute(statement, params)
    db.commit()


def _accepted_at(home: RunHome, workflow_id: str, moment: datetime) -> None:
    _write(home, "UPDATE host_submissions SET created_at = ? WHERE workflow_id = ?", moment.isoformat(), workflow_id)
    _write(home, "UPDATE runs SET created_at = ? WHERE id = ?", moment.isoformat(), workflow_id)


async def _submit(home: RunHome, *workflow_ids: str, name: str = "review", **options):
    graph = _graph(name)
    host = serve(graph, home=home, deployment_version="v1")
    for workflow_id in workflow_ids:
        await host.submit(graph, {"document_id": workflow_id}, workflow_id=workflow_id, **options)
    return host


async def _settle(home: RunHome, workflow_id: str, **options):
    graph = _graph()
    host = serve(graph, home=home, deployment_version="v1")
    receipt = await host.submit(graph, {"document_id": "doc"}, workflow_id=workflow_id, **options)
    async with _worker(host):
        await host.client.follow(receipt.run_ref, deadline=15)
    return receipt


# === The value ===


class TestTheQueryValue:
    def test_ids_are_stored_once_each_in_order_and_the_query_stays_hashable(self):
        ids = ["b", "a", "b"]
        query = RunQuery(run_ids=ids)
        ids.append("c")

        assert query.run_ids == ("b", "a")
        assert query == RunQuery(run_ids=("b", "a"))
        assert hash(query) == hash(RunQuery(run_ids=("b", "a", "a")))
        assert dataclasses.replace(query, run_ids=["z", "z"]).run_ids == ("z",)
        assert (RunQuery().run_ids, RunQuery(run_ids=[]).run_ids) == (None, ())

    @pytest.mark.parametrize("bad", ["a", b"a", b"", 7, {"a"}, iter(["a"]), ["a", 7], [None], [b"a"]])
    def test_anything_but_a_sequence_of_strings_is_refused(self, bad):
        with pytest.raises(TypeError, match=r"RunQuery\(\) run_ids must"):
            RunQuery(run_ids=bad)

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_a_blank_id_is_refused(self, blank):
        with pytest.raises(ValueError, match="RunQuery.run_ids must not contain a blank run id"):
            RunQuery(run_ids=["a", blank])


# === Selection ===


class TestSelectingRunsById:
    async def test_named_runs_come_newest_first_with_the_id_breaking_ties(self, home, listed):
        client = (await _submit(home, "a", "b", "newest", "unnamed")).client
        await home.create_run("bare", graph_name="audit")
        moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for workflow_id in ("a", "b", "bare", "unnamed"):
            _accepted_at(home, workflow_id, moment)
        _accepted_at(home, "newest", moment + timedelta(seconds=1))

        assert await listed(client, run_ids=["a", "newest", "bare", "b", "a"]) == ["newest", "bare", "b", "a"]
        assert await listed(client, run_ids=("a", "newest", "bare", "b"), limit=2) == ["newest", "bare"]
        assert set(await listed(client, run_ids=None)) == {"a", "b", "newest", "unnamed", "bare"}

    async def test_an_unknown_id_selects_nothing(self, home, listed):
        client = (await _submit(home, "a", "b")).client

        assert await listed(client, run_ids=["nobody", "a"]) == ["a"]
        assert await listed(client, run_ids=["nobody"]) == []

    async def test_a_nested_run_is_listed_when_named_although_node_timings_skips_it(self, home, listed):
        inner = _graph("inner")
        outer = Graph([inner.as_node()], name="outer")
        SyncRunner().with_checkpointer(home).run(outer, document_id="doc", workflow_id="tier0")
        client = RunHomeClient(home)
        (nested,) = home._sync_db().execute("SELECT id FROM runs WHERE parent_run_id = 'tier0'").fetchone()

        assert await listed(client, run_ids=[nested]) == [nested]
        assert await listed(client, run_ids=["tier0"]) == ["tier0"]
        assert (await RunHomeReadModel(client).node_timings(run_ids=[nested, "tier0"])).runs == ()

    async def test_the_default_limit_still_caps_the_named_runs(self, home, listed):
        ids = [f"bare-{i}" for i in range(105)]
        for workflow_id in ids:
            await home.create_run(workflow_id, graph_name="audit")
        client = RunHomeClient(home)

        assert len(await listed(client, run_ids=ids)) == 100
        assert set(await listed(client, run_ids=ids, limit=max(len(ids), 1))) == set(ids)

    async def test_more_ids_than_sqlite_binds_are_one_selection(self, home, listed):
        client = (await _submit(home, "a", "b", "c")).client
        await home.create_run("bare", graph_name="audit")
        ids = [f"nobody-{i}" for i in range(40_000)]
        ids[0], ids[15_000], ids[30_000], ids[39_999] = "a", "bare", "b", "c"

        assert set(await listed(client, run_ids=ids)) == {"a", "b", "c", "bare"}
        assert len(await listed(client, run_ids=ids, limit=2)) == 2
        assert await listed(client, run_ids=ids, repeated=True) == []

    async def test_an_empty_selection_reads_nothing(self, tmp_path, listed):
        path = tmp_path / "never-opened.db"
        unopened = RunHome.open(path)
        try:
            client = RunHomeClient(unopened)
            for empty in ([], ()):
                assert await listed(client, run_ids=empty) == []
                assert await listed(client, run_ids=empty, key="review:doc", repeated=False) == []
            assert not path.exists(), "the first statement would have created the file"
            with pytest.raises(ValueError, match="limit must be a positive int"):
                await listed(client, run_ids=[], limit=0)
        finally:
            await unopened.close()


# === Together with every other filter ===


async def test_ids_intersect_with_every_other_filter(home, listed):
    """Every filter matches one named Run and one unnamed Run, so neither half alone gives the answer."""
    await _settle(home, "held", exclusive_key="review:doc")
    await _settle(home, "held-unnamed", exclusive_key="review:doc")
    await _submit(home, "later", "later-unnamed", start_at=datetime.now(timezone.utc) + timedelta(days=1))
    await _submit(home, "aged", "aged-unnamed", name="ingest")
    for workflow_id in ("aged", "aged-unnamed"):
        _accepted_at(home, workflow_id, datetime.now(timezone.utc) - timedelta(days=60))
    graph = _graph()
    host = serve(graph, home=home, deployment_version="v1")
    batch = await host.submit_batch(graph, {"document_id": ["d1", "d2"]}, map_over="document_id", identity="document_id", workflow_id="sweep")
    for workflow_id in ("tier0", "tier0-unnamed"):
        SyncRunner().with_checkpointer(home).run(_graph("audit"), document_id="doc", workflow_id=workflow_id)
    named = ["held", "later", "aged", "sweep:d1", "tier0"]

    expected = [
        ({"definition": "review"}, {"held", "later", "sweep:d1"}),
        ({"definition": "audit"}, {"tier0"}),
        ({"status": WorkflowStatus.COMPLETED}, {"held", "tier0"}),
        ({"waiting": WaitingCondition.SCHEDULED}, {"later"}),
        ({"older_than": timedelta(days=30)}, {"aged"}),
        ({"batch": batch.batch_ref}, {"sweep:d1"}),
        ({"batch": batch.batch_ref.batch_id}, {"sweep:d1"}),
        ({"key": "review:doc"}, {"held"}),
        ({"repeated": False}, set(named)),
        ({"definition": "review", "status": WorkflowStatus.COMPLETED}, {"held"}),
        ({"definition": "ingest", "status": WorkflowStatus.COMPLETED}, set()),
    ]
    for filters, matching in expected:
        everything = set(await listed(host.client, **filters))
        assert set(await listed(host.client, run_ids=named, **filters)) == matching == everything & set(named), filters
    assert await listed(host.client, run_ids=["later", "tier0"], key="review:doc") == []


# === ``repeated`` is a fact about the whole Home, not about the ids named ===


class TestRepeatedOverTheWholeHome:
    async def test_a_source_is_repeated_although_its_rerun_is_not_named(self, home, listed):
        source = await _settle(home, "source")
        graph = _graph()
        host = serve(graph, home=home, deployment_version="v1")
        rerun = await host.client.rerun(source.run_ref, fresh=True)

        async def assert_only_the_source_is_repeated() -> None:
            assert await listed(host.client, run_ids=["source"], repeated=True) == ["source"]
            assert await listed(host.client, run_ids=["source"], repeated=False) == []
            assert await listed(host.client, run_ids=[rerun.workflow_id], repeated=True) == []
            assert await listed(host.client, run_ids=[rerun.workflow_id], repeated=False) == [rerun.workflow_id]

        await assert_only_the_source_is_repeated()
        async with _worker(host):
            await host.client.follow(rerun.run_ref, deadline=15)
        await assert_only_the_source_is_repeated()

    async def test_the_runs_row_names_the_source_before_the_submission_does(self, home, listed):
        """Narrowed and whole-Home listings agree on each shape a recorded ``retry_of`` takes."""
        sources = ["by-submission", "overruled", "by-run", "fallback", "by-bare-run", "never"]
        client = (await _submit(home, *sources, "r1", "r2", "r3")).client
        for source in sources:
            await home.create_run(source, graph_name="review")
        for rerun, submitted_source in (("r1", "by-submission"), ("r2", "overruled"), ("r3", "fallback")):
            _write(home, "UPDATE host_submissions SET retry_of = ? WHERE workflow_id = ?", submitted_source, rerun)
        await home.create_run("r2", graph_name="review", retry_of="by-run")
        await home.create_run("r3", graph_name="review")
        await home.create_run("r4", graph_name="review", retry_of="by-bare-run")

        repeated = {"by-submission", "by-run", "fallback", "by-bare-run"}
        assert set(await listed(client, repeated=True)) == repeated
        assert set(await listed(client, run_ids=sources, repeated=True)) == repeated
        assert set(await listed(client, run_ids=sources, repeated=False)) == {"overruled", "never"}

    async def test_a_key_listing_counts_a_rerun_that_does_not_hold_the_key(self, home, listed):
        await _settle(home, "first", exclusive_key="review:doc")
        await _settle(home, "second", exclusive_key="review:doc")
        await home.create_run("bare-retry", graph_name="review", retry_of="first")
        client = RunHomeClient(home)

        assert await listed(client, key="review:doc") == ["second", "first"]
        assert await listed(client, key="review:doc", repeated=True) == ["first"]
        assert await listed(client, key="review:doc", repeated=False) == ["second"]
        assert "first" not in await listed(client, repeated=False)

    async def test_a_key_and_ids_together_still_read_the_whole_home(self, home, listed):
        await _settle(home, "first", exclusive_key="review:doc")
        await home.create_run("bare-retry", graph_name="review", retry_of="first")

        assert await listed(RunHomeClient(home), key="review:doc", run_ids=["first"], repeated=True) == ["first"]
        assert await listed(RunHomeClient(home), key="review:doc", run_ids=["first"], repeated=False) == []


# === Cost ===


async def test_every_narrowed_statement_searches_an_index(home):
    from hypergraph.host.home import _bare_runs_query, _list_rows_query, _repeated_ids_query

    db = home._sync_db()

    def plan(statement: str, params) -> list[str]:
        return [str(row[-1]) for row in db.execute(f"EXPLAIN QUERY PLAN {statement}", params).fetchall()]

    def scanned(lines: list[str]) -> set[str]:
        return {match[1] for line in lines if (match := re.match(r"SCAN (?:TABLE )?(s|r|runs|host_submissions)\b", line))}

    for key in (None, "review:doc"):
        listing = plan(*_list_rows_query(key, ["a", "b"]))
        assert any(re.match(r"SEARCH .*\(workflow_id=\?\)", line) for line in listing), listing
        assert not scanned(listing), listing
    bare = plan(*_bare_runs_query(["a", "b"]))
    assert any(re.match(r"SEARCH .*\(id=\?\)", line) for line in bare), bare
    assert not scanned(bare), bare
    for selection in ((None, ["a"]), ("review:doc", None)):
        repeats = plan(*_repeated_ids_query(*selection))
        assert any("idx_runs_retry_of" in line for line in repeats), repeats
        assert scanned(repeats) <= {"s"}, repeats


async def test_listing_named_runs_costs_the_same_whatever_the_home_holds(home):
    """Every stored submission shares one key, the index that would walk them all."""
    client = (await _submit(home, "seed")).client
    await home.create_run("bare-seed", graph_name="audit")
    _write(home, "UPDATE host_submissions SET state = 'finished', exclusive_key = 'review:doc' WHERE workflow_id = 'seed'")
    db = home._sync_db()

    def fill(table: str, id_column: str, seed: str, total: int) -> None:
        columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})") if row[1] != id_column]
        stored = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        _write(
            home,
            "WITH RECURSIVE n(i) AS (SELECT ? UNION ALL SELECT i + 1 FROM n WHERE i < ?) "
            f"INSERT INTO {table} ({id_column}, {', '.join(columns)}) "
            f"SELECT ? || '-' || n.i, {', '.join(f't.{name}' for name in columns)} FROM n, {table} t WHERE t.{id_column} = ?",
            stored,
            total - 1,
            seed,
            seed,
        )
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == total

    def steps_taken(expected: set[str], **filters) -> int:
        taken = 0

        def count() -> int:
            nonlocal taken
            taken += 1
            return 0

        db.set_progress_handler(count, 1)
        try:
            views = client.list_sync(RunQuery(run_ids=["seed-7", "seed-9", "bare-seed-7"], **filters))
        finally:
            db.set_progress_handler(None, 0)
        assert {view.workflow_id for view in views} == expected
        return taken

    def cost_at(total: int) -> tuple[int, int]:
        fill("host_submissions", "workflow_id", "seed", total)
        fill("runs", "id", "bare-seed", total)
        return steps_taken({"seed-7", "seed-9", "bare-seed-7"}), steps_taken({"seed-7", "seed-9"}, key="review:doc")

    at_500 = cost_at(500)
    at_5_000 = cost_at(5_000)
    assert all(large <= small * 1.1 for small, large in zip(at_500, at_5_000, strict=True)), (at_500, at_5_000)
