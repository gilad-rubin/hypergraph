"""Issue #386 — durable per-node cost, readable after the process that made it.

The facts were always there: ``steps.duration_ms``/``cached``/``error`` and
the Run's own ``duration_ms``/``node_count`` are committed while the work
runs. What was missing was a public way to read them. The only route was
``SqliteRunInspector``, which needs a ``SqliteCheckpointer`` — and therefore
a schema-ensuring WRITE on open — so an operator whose notebook kernel died
mid-sweep had no read-side answer for the work it had driven.

The fold also walks ``runs.parent_run_id``. A Host Run is only the outermost
run of the work it drove: nested graphs and every item of a ``map`` commit
their own runs rows, and a join matching only
``runs.id = host_submissions.workflow_id`` threw exactly that fan-out
evidence away.
"""

from __future__ import annotations

import json

import pytest

from hypergraph import AsyncRunner, Graph, RunHome, RunHomeClient, RunHomeReadModel, node, serve
from tests.test_host._batch_interrupt import submit_ids, worker
from tests.test_host._ingestion_fixture import ingestion_graph

pytest.importorskip("aiosqlite")


def fan_out_graph(name: str = "fanout") -> Graph:
    """One document that derives three pages through an inner map."""

    @node(output_name="derived")
    def derive_page(page: int) -> int:
        return page * 2

    @node(output_name="pages")
    def split_pages(work_item_id: str) -> list[int]:
        return [1, 2, 3]

    @node(output_name="outcome")
    def publish(derived: list) -> int:
        return sum(derived)

    fan = Graph([derive_page], name="page").as_node(name="derive_pages").map_over("page").rename_inputs(page="pages")
    return Graph([split_pages, fan, publish], name=name).with_runner(AsyncRunner())


async def settled_sweep(host, graph, ids, workflow_id):
    receipt = await submit_ids(host, graph, ids, workflow_id)
    async with worker(host):
        await host.client.follow(receipt.batch_ref, deadline=20)
    return receipt


async def test_per_node_cost_folds_every_execution_the_journal_recorded(home, ledger):
    graph = ingestion_graph()
    host = serve(graph, home=home, deployment_version="v1")
    receipt = await settled_sweep(host, graph, ["work-clean", "work-two"], "sweep-cost")
    read = RunHomeReadModel(host.client)

    timings = await read.node_timings(definition=graph.name)

    assert timings.definition == graph.name
    assert {run.workflow_id for run in timings.runs} == {"sweep-cost:work-clean", "sweep-cost:work-two"}
    assert all(run.item_key in {"work-clean", "work-two"} for run in timings.runs)
    assert all(run.batch_id == receipt.batch_ref.batch_id for run in timings.runs)
    assert all(run.status == "completed" and run.duration_ms is not None and run.node_count > 0 for run in timings.runs)

    # Both Runs took the clean path, so every node on it ran exactly twice.
    by_name = {node_timing.node_name: node_timing for node_timing in timings.nodes}
    assert by_name["stage_candidate"].executions == 2
    assert by_name["keep_candidate"].executions == 2
    assert "wait_for_duplicate_review" not in by_name  # never reached: nothing to report
    assert all(timing.errors == 0 and timing.cached == 0 for timing in timings.nodes)
    assert all(timing.average_ms is not None and timing.total_seconds >= 0.0 for timing in timings.nodes)

    # Heaviest first — the question an operator brings to this table.
    assert [timing.total_seconds for timing in timings.nodes] == sorted((t.total_seconds for t in timings.nodes), reverse=True)
    json.dumps(timings.to_dict())


async def test_the_raw_step_records_let_a_caller_fold_per_document(home, ledger):
    graph = ingestion_graph()
    host = serve(graph, home=home, deployment_version="v1")
    await settled_sweep(host, graph, ["work-clean", "work-two"], "sweep-steps")
    read = RunHomeReadModel(host.client)

    timings = await read.node_timings()

    per_document: dict[str, float] = {}
    for step in timings.steps:
        per_document[step.item_key] = per_document.get(step.item_key, 0.0) + step.duration_ms
    assert set(per_document) == {"work-clean", "work-two"}

    # The steps ARE the aggregate's evidence: folding them the caller's way
    # must reach the library's number, or one of the two is lying.
    folded = sum(step.duration_ms for step in timings.steps) / 1000.0
    assert folded == pytest.approx(sum(timing.total_seconds for timing in timings.nodes))
    assert all(step.status == "completed" and step.error is None and not step.cached for step in timings.steps)
    assert all(step.completed_at is not None and step.superstep >= 0 for step in timings.steps)


async def test_a_failed_node_reports_its_error_count_not_a_silent_zero(home, ledger):
    graph = ingestion_graph()
    host = serve(graph, home=home, deployment_version="v1")
    await settled_sweep(host, graph, ["work-boom"], "sweep-failure")
    read = RunHomeReadModel(host.client)

    timings = await read.node_timings()

    staging = next(timing for timing in timings.nodes if timing.node_name == "stage_candidate")
    assert (staging.executions, staging.errors) == (1, 1)
    assert timings.runs[0].status == "failed"
    assert timings.runs[0].error_count == 1
    assert [step.error for step in timings.steps if step.node_name == "stage_candidate"] != [None]


async def test_a_fan_out_s_inner_nodes_are_folded_under_the_host_run_that_drove_them(home, ledger):
    """The evidence a `runs.id = host_submissions.workflow_id` join loses."""
    graph = fan_out_graph()
    host = serve(graph, home=home, deployment_version="v1")
    await settled_sweep(host, graph, ["doc-1"], "sweep-fanout")
    read = RunHomeReadModel(host.client)

    timings = await read.node_timings()

    by_name = {timing.node_name: timing for timing in timings.nodes}
    assert by_name["split_pages"].executions == 1
    # Three inner runs, one per page — invisible to the parent's own runs row.
    assert by_name["derive_page"].executions == 3

    inner = [step for step in timings.steps if step.node_name == "derive_page"]
    assert len({step.workflow_id for step in inner}) == 3
    assert {step.root_workflow_id for step in inner} == {"sweep-fanout:doc-1"}
    assert {step.item_key for step in inner} == {"doc-1"}
    assert {step.run_ref.home for step in timings.steps} == {home.uri}

    # The Run's own totals stay the Run's: wall time is not the sum of the
    # parts a fan-out ran concurrently, and both numbers are true.
    assert timings.runs[0].node_count == 3
    assert timings.runs[0].workflow_id == "sweep-fanout:doc-1"


async def test_declining_to_descend_reports_only_each_run_s_own_steps(home, ledger):
    """The opposite question: what did the OUTER graph cost, fan-out aside?"""
    graph = fan_out_graph()
    host = serve(graph, home=home, deployment_version="v1")
    await settled_sweep(host, graph, ["doc-1"], "sweep-scope")
    read = RunHomeReadModel(host.client)

    folded = await read.node_timings()
    own = await read.node_timings(descend=False)

    assert "derive_page" in {timing.node_name for timing in folded.nodes}
    assert "derive_page" not in {timing.node_name for timing in own.nodes}
    assert {timing.node_name for timing in own.nodes} == {"split_pages", "derive_pages", "publish"}
    assert {step.workflow_id for step in own.steps} == {"sweep-scope:doc-1"}

    # Only the FOLD narrows: the same Runs were selected, and every step in
    # the narrower answer is one the wider answer also reported.
    assert own.runs == folded.runs
    assert set(own.steps) <= set(folded.steps)

    with pytest.raises(TypeError, match="descend must be a bool"):
        await read.node_timings(descend="no")


async def test_the_selection_narrows_by_definition_batch_and_limit(home, ledger):
    graph = ingestion_graph()
    other = ingestion_graph(name="other-ingest")
    host = serve(graph, home=home, deployment_version="v1")
    other_host = serve(other, home=home, deployment_version="v1")
    first = await settled_sweep(host, graph, ["work-clean"], "sweep-one")
    await settled_sweep(host, graph, ["work-two"], "sweep-two")
    await settled_sweep(other_host, other, ["work-clean"], "sweep-other")
    read = RunHomeReadModel(host.client)

    assert {run.workflow_id for run in (await read.node_timings(definition="other-ingest")).runs} == {"sweep-other:work-clean"}
    assert {run.workflow_id for run in (await read.node_timings(batch=first.batch_ref)).runs} == {"sweep-one:work-clean"}
    assert {run.workflow_id for run in (await read.node_timings(batch=first.batch_ref.batch_id)).runs} == {"sweep-one:work-clean"}
    assert len((await read.node_timings(definition=graph.name, limit=1)).runs) == 1
    assert (await read.node_timings(definition="never-served")).nodes == ()

    with pytest.raises(ValueError, match="limit must be a positive int"):
        await read.node_timings(limit=0)
    with pytest.raises(TypeError, match="definition must be a Definition name string"):
        await read.node_timings(definition=object())
    with pytest.raises(TypeError, match="batch must be a BatchRef"):
        await read.node_timings(batch=object())


async def test_an_accepted_run_that_never_executed_reports_itself_honestly(home, ledger):
    graph = ingestion_graph()
    host = serve(graph, home=home, deployment_version="v1")
    await submit_ids(host, graph, ["work-never"], "sweep-unstarted")
    read = RunHomeReadModel(host.client)

    timings = await read.node_timings()

    assert [run.workflow_id for run in timings.runs] == ["sweep-unstarted:work-never"]
    assert timings.runs[0].status is None
    assert timings.runs[0].duration_ms is None
    assert (timings.runs[0].node_count, timings.runs[0].error_count) == (0, 0)
    # Nothing ran, so nothing is reported to have run — never a zero-cost node.
    assert timings.nodes == () and timings.steps == ()


def test_sync_timings_mirror_the_async_ones(home, ledger):
    graph = ingestion_graph(sync=True)
    host = serve(graph, home=home, deployment_version="v1")
    host.submit_batch_sync(
        graph,
        {"work_item_id": ["work-clean"]},
        map_over="work_item_id",
        identity="work_item_id",
        workflow_id="sweep-sync-timings",
    )
    read = RunHomeReadModel(host.client)

    timings = read.node_timings_sync(definition=graph.name)

    assert [run.workflow_id for run in timings.runs] == ["sweep-sync-timings:work-clean"]
    assert read.node_timings_sync(definition="never-served").runs == ()
    assert read.node_timings_sync(definition=graph.name, descend=False).runs == timings.runs


def test_the_timing_read_writes_nothing_to_the_run_home(home, ledger):
    """The whole point: read durable cost WITHOUT becoming a writer of it."""
    graph = ingestion_graph(sync=True)
    host = serve(graph, home=home, deployment_version="v1")
    host.submit_batch_sync(
        graph,
        {"work_item_id": ["work-clean"]},
        map_over="work_item_id",
        identity="work_item_id",
        workflow_id="sweep-readonly-timings",
    )
    read = RunHomeReadModel(host.client)
    before = home._sync_db().total_changes

    read.node_timings_sync()
    read.node_timings_sync(definition=graph.name, limit=5)

    assert home._sync_db().total_changes == before


@pytest.fixture(params=["async", "sync"])
def timings_of(request):
    """``node_timings`` through either door, awaited the same way."""

    async def ask(read: RunHomeReadModel, **selection):
        if request.param == "sync":
            return read.node_timings_sync(**selection)
        return await read.node_timings(**selection)

    return ask


def _named(timings) -> list[str]:
    return [run.workflow_id for run in timings.runs]


class TestSelectingRunsById:
    async def test_ids_narrow_with_definition_and_batch_before_the_limit(self, home, ledger, timings_of):
        graph = ingestion_graph()
        other = ingestion_graph(name="other-ingest")
        host = serve(graph, home=home, deployment_version="v1")
        oldest = await settled_sweep(host, graph, ["work-clean", "work-two"], "sweep-old")
        await settled_sweep(host, graph, ["work-clean"], "sweep-new")
        await settled_sweep(serve(other, home=home, deployment_version="v1"), other, ["work-clean"], "sweep-other")
        read = RunHomeReadModel(host.client)
        old, new, foreign = "sweep-old:work-clean", "sweep-new:work-clean", "sweep-other:work-clean"

        assert set(_named(await timings_of(read, run_ids=None))) == {old, "sweep-old:work-two", new, foreign}
        # Newest first, whatever order the ids came in, each Run once.
        assert _named(await timings_of(read, run_ids=[old, foreign, new, old])) == [foreign, new, old]
        # Two newer Runs exist: a limit applied first would answer with nothing.
        only_old = await timings_of(read, run_ids=(old,), limit=1)
        assert _named(only_old) == [old]
        assert {step.root_workflow_id for step in only_old.steps} == {old}
        assert _named(await timings_of(read, run_ids=[old, foreign, new], limit=2)) == [foreign, new]

        assert _named(await timings_of(read, definition=graph.name, run_ids=[old, foreign])) == [old]
        assert _named(await timings_of(read, batch=oldest.batch_ref, run_ids=[old, new])) == [old]
        assert _named(await timings_of(read, definition="other-ingest", batch=oldest.batch_ref, run_ids=[old])) == []

    async def test_an_unknown_id_selects_nothing_and_an_unstarted_run_answers(self, home, ledger, timings_of):
        graph = ingestion_graph()
        host = serve(graph, home=home, deployment_version="v1")
        await submit_ids(host, graph, ["work-never", "work-other"], "sweep-waiting")
        read = RunHomeReadModel(host.client)

        waiting = await timings_of(read, run_ids=["sweep-waiting:work-never", "nobody"])

        assert _named(waiting) == ["sweep-waiting:work-never"]
        assert (waiting.runs[0].status, waiting.runs[0].duration_ms) == (None, None)
        assert (await timings_of(read, run_ids=["nobody"])).runs == ()

    async def test_descending_from_a_named_run(self, home, ledger, timings_of):
        graph = fan_out_graph()
        host = serve(graph, home=home, deployment_version="v1")
        await settled_sweep(host, graph, ["doc-1", "doc-2"], "sweep-pages")
        read = RunHomeReadModel(host.client)
        named = ["sweep-pages:doc-1"]

        folded = await timings_of(read, run_ids=named)
        own = await timings_of(read, run_ids=named, descend=False)

        assert {timing.node_name: timing.executions for timing in folded.nodes}["derive_page"] == 3
        assert {step.workflow_id for step in own.steps} == set(named)
        assert "derive_page" not in {timing.node_name for timing in own.nodes}
        # A page's own run has no submission, so naming it names no Host Run.
        page = next(step.workflow_id for step in folded.steps if step.node_name == "derive_page")
        assert (await timings_of(read, run_ids=[page])).runs == ()

    async def test_a_selection_wider_than_sqlite_s_bind_limit_is_one_read(self, home, ledger, timings_of):
        graph = ingestion_graph()
        host = serve(graph, home=home, deployment_version="v1")
        await submit_ids(host, graph, ["work-a", "work-b", "work-c"], "sweep-wide")
        read = RunHomeReadModel(host.client)
        # The three real ids sit far apart, where windows would each apply the limit.
        ids = [f"nobody-{i}" for i in range(40_000)]
        ids[0], ids[20_000], ids[39_999] = (f"sweep-wide:work-{name}" for name in "abc")

        assert len((await timings_of(read, run_ids=ids)).runs) == 3
        assert len((await timings_of(read, run_ids=ids, limit=2)).runs) == 2

    async def test_an_empty_selection_reads_nothing(self, tmp_path, timings_of):
        path = tmp_path / "never-opened.db"
        unopened = RunHome.open(path)
        read = RunHomeReadModel(RunHomeClient(unopened))
        try:
            timings = await timings_of(read, definition="ingest", run_ids=[])
            assert (timings.definition, timings.runs, timings.nodes, timings.steps) == ("ingest", (), (), ())
            assert not path.exists(), "the first statement would have created the file"
            with pytest.raises(ValueError, match="limit must be a positive int"):
                await timings_of(read, run_ids=[], limit=0)
        finally:
            await unopened.close()

    @pytest.mark.parametrize("bad", ["sweep:work", 7, {"sweep:work"}, ["sweep:work", 7], [None], iter(["sweep:work"])])
    async def test_a_selection_that_is_not_a_sequence_of_ids_is_refused(self, home, timings_of, bad):
        with pytest.raises(TypeError, match=r"node_timings\(\) run_ids must"):
            await timings_of(RunHomeReadModel(RunHomeClient(home)), run_ids=bad)

    async def test_reading_named_runs_costs_the_same_whatever_the_home_holds(self, home, ledger):
        """Every stored Run shares the Definition and the Batch, the indexes that would walk them all."""
        graph = ingestion_graph()
        host = serve(graph, home=home, deployment_version="v1")
        receipt = await submit_ids(host, graph, ["work-clean"], "sweep-scale")
        read = RunHomeReadModel(host.client)
        db = home._sync_db()
        columns = [row[1] for row in db.execute("PRAGMA table_info(host_submissions)") if row[1] != "workflow_id"]

        def fill_to(total: int) -> None:
            stored = db.execute("SELECT COUNT(*) FROM host_submissions").fetchone()[0]
            db.execute(
                "WITH RECURSIVE n(i) AS (SELECT ? UNION ALL SELECT i + 1 FROM n WHERE i < ?) "
                f"INSERT INTO host_submissions (workflow_id, {', '.join(columns)}) "
                f"SELECT 'copy-' || n.i, {', '.join(f's.{name}' for name in columns)} "
                "FROM n, host_submissions s WHERE s.workflow_id = 'sweep-scale:work-clean'",
                (stored, total - 1),
            )
            db.commit()
            assert db.execute("SELECT COUNT(*) FROM host_submissions").fetchone()[0] == total

        def steps_taken() -> int:
            taken = 0

            def count() -> int:
                nonlocal taken
                taken += 1
                return 0

            db.set_progress_handler(count, 1)
            try:
                timings = read.node_timings_sync(graph.name, batch=receipt.batch_ref, run_ids=["copy-7", "copy-9"])
            finally:
                db.set_progress_handler(None, 0)
            assert set(_named(timings)) == {"copy-7", "copy-9"}
            return taken

        fill_to(500)
        at_500 = steps_taken()
        fill_to(5_000)
        assert steps_taken() <= at_500 * 1.1
