"""Issue #356 — what a table fan-out's inner runner records, and what it does not.

The gap an app hit: a `HyperTable` node running its derivation recipe per page
inside a Host-executed run, whose per-node stats vanished when the notebook
kernel died. This suite pins BOTH halves of the honest answer.

**The recording lands.** A recipe run is a nested run in everything but
delegation — the table drives it with its OWN runner, so the enclosing
runner's checkpointer, which a `GraphNode` child inherits for free, never
reached it. Now it does: inside a durable Run the recipe records to the
same Run Home the outer graph does, one `runs` row per recipe run parented
to the Host Run, with its step records — and `node_timings` folds them,
because it walks `runs.parent_run_id`. Outside a durable Run nothing
changes: a table a notebook drives itself still records nothing.

**The identity does not.** The inner run's workflow id is generated, not
derived from the row it is deriving: `RunGraph` — the single effect a write
plan yields — carries the inputs but no address. So a re-executed materialize
node mints a fresh inner run rather than addressing the same one. That is why
the rest of the design in issue #386 (address the effect, then gate recording
behind an explicit `record_steps` tier) is written down rather than shipped: a
wrong address is not a migration away, it is a re-ingest away.

`test_an_inner_run_carries_no_address_today` is deliberately written so that
landing that design BREAKS it — an inner run that gains a derived address
should fail loudly, not pass quietly.

**A crash strands the first incarnation.** For the same reason, a worker
killed mid-page leaves its recipe run ``active`` and the resume mints a
second one beside it. Nothing re-addresses the first, so the Run Home settles
it ``STOPPED`` (reason ``abandoned_incarnation``) in the transaction that
settles the submission.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from typing import TypedDict

import pytest

from hypergraph import (
    AsyncRunner,
    Graph,
    RunHome,
    RunHomeClient,
    RunHomeReadModel,
    RunQuery,
    RunRef,
    SqliteCheckpointer,
    SyncRunner,
    node,
    serve,
)
from hypergraph.checkpointers.types import WorkflowStatus
from hypergraph.host.views import TERMINAL_WORKFLOW_STATUSES
from hypergraph.materialization._lancedb_store import LanceDBStore
from tests.test_host._batch_interrupt import submit_ids, worker

pytest.importorskip("aiosqlite")

RECIPE_NODES = {"render_page", "measure"}
TABLE_DEFAULT = object()
"""Sentinel: build the table with no ``runner=`` at all, like most products do."""


def ingest_graph(tmp_path, *, table_runner=TABLE_DEFAULT, outer_runner=None, boom: bool = False) -> Graph:
    """A document graph whose middle node is a HyperTable page fan-out."""

    @node(output_name="text")
    def render_page(page: str) -> str:
        if boom:
            raise RuntimeError(f"page unreadable: {page}")
        return f"rendered-{page}"

    @node(output_name="length")
    def measure(text: str) -> int:
        return len(text)

    table_options = {} if table_runner is TABLE_DEFAULT else {"runner": table_runner}
    table = Graph([render_page, measure], name="page_recipe").as_table(
        identity="page_id",
        store=LanceDBStore(str(tmp_path / "table")),
        **table_options,
    )

    @node(output_name="page_id")
    def stage(work_item_id: str) -> str:
        return work_item_id

    @node(output_name="page")
    def pick_page(work_item_id: str) -> str:
        return f"{work_item_id}-p1"

    @node(output_name="published")
    def publish(materialization) -> str:
        return f"published:{materialization.id}"

    materialize = table.as_node(name="materialize_pages", output_name="materialization")
    return Graph([stage, pick_page, materialize, publish], name="ingest_document").with_runner(outer_runner or AsyncRunner())


class Page(TypedDict):
    page_id: str
    page: str


def paged_ingest_graph(tmp_path, *, pages: int, page_max_concurrency: int) -> Graph:
    """The real fan-out shape: ONE document deriving MANY child pages.

    The recipe's ``map_over`` child node is what makes the write plan yield a
    ``RunOperations`` instead of a lone ``RunGraph``, and the async driver
    turns each page into its own ``asyncio.create_task``. That task boundary
    is where an inherited-by-context Run Home either survives or silently
    does not, which is the whole reason this shape needs its own test.
    """

    @node(output_name="text")
    def render_page(page: str) -> str:
        return f"rendered-{page}"

    @node(output_name="length")
    def measure(text: str) -> int:
        return len(text)

    page_recipe = Graph([render_page, measure], name="page_recipe")

    @node(output_name="pages")
    def split_pages(source: str) -> list[Page]:
        return [{"page_id": f"{source}-p{index}", "page": f"{source}-p{index}"} for index in range(pages)]

    table = Graph(
        [split_pages, page_recipe.as_node(name="derive_page").map_over("pages", identity="page_id")],
        name="doc_recipe",
    ).as_table(
        identity="doc_id",
        store=LanceDBStore(str(tmp_path / "paged")),
        runner=AsyncRunner(),
        page_max_concurrency=page_max_concurrency,
    )

    @node(output_name="doc_id")
    def stage(work_item_id: str) -> str:
        return work_item_id

    @node(output_name="source")
    def pick_source(work_item_id: str) -> str:
        return work_item_id

    @node(output_name="published")
    def publish(materialization) -> str:
        return f"published:{materialization.id}"

    materialize = table.as_node(name="materialize_doc", output_name="materialization")
    return Graph([stage, pick_source, materialize, publish], name="ingest_document").with_runner(AsyncRunner())


async def settled_ingest(host, graph, workflow_id: str = "sweep"):
    receipt = await submit_ids(host, graph, ["doc-1"], workflow_id)
    async with worker(host):
        await host.client.follow(receipt.batch_ref, deadline=20)
    return receipt


def assert_fan_out_recorded(timings, *, workflow_id: str = "sweep:doc-1", item_key: str = "doc-1") -> None:
    """The fan-out's per-node cost, durable and attributed to its Host Run."""
    by_name = {timing.node_name: timing for timing in timings.nodes}
    assert by_name["render_page"].executions == 1
    assert by_name["measure"].executions == 1
    assert all(timing.average_ms is not None for timing in (by_name["render_page"], by_name["measure"]))

    inner = [step for step in timings.steps if step.node_name in RECIPE_NODES]
    # Attributed to the Host Run that drove them, and to its manifest item —
    # the join a product cannot make from `host_submissions` alone, because
    # an inner run has no submission of its own.
    assert {step.root_workflow_id for step in inner} == {workflow_id}
    assert {step.item_key for step in inner} == {item_key}
    assert {step.workflow_id for step in inner} != {workflow_id}

    # And the Host Run's own totals stay the Host Run's: the inner nodes are
    # not counted into the parent's node_count.
    host_run = next(run for run in timings.runs if run.workflow_id == workflow_id)
    assert host_run.node_count == 4


async def test_a_recipe_runner_without_a_checkpointer_inherits_the_host_run_home(tmp_path, home, ledger):
    """THE gap, closed: the table's own runner offers the Home nothing, and
    the widest, most expensive part of the ingestion is recorded anyway."""
    graph = ingest_graph(tmp_path, table_runner=AsyncRunner())
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    timings = await RunHomeReadModel(host.client).node_timings()

    assert {timing.node_name for timing in timings.nodes} == {"stage", "pick_page", "materialize_pages", "publish", *RECIPE_NODES}
    assert_fan_out_recorded(timings)


async def test_the_default_table_runner_is_recorded_too(tmp_path, home, ledger):
    """`as_table()` without a `runner=` is the shape most products write.

    Its default is a SyncRunner, driven off the event loop by the async
    materialization executor — so this is also the harder case: the Run
    Home is written from a worker thread while the loop keeps running.
    """
    graph = ingest_graph(tmp_path)
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    timings = await RunHomeReadModel(host.client).node_timings()

    assert_fan_out_recorded(timings)


async def test_every_page_of_a_wide_fan_out_is_attributed_across_the_task_boundary(tmp_path, home, ledger):
    """Many pages, run concurrently, each in its own task — all attributed.

    A single-page fan-out never reaches `RunOperations`, so it cannot tell
    whether the inherited Run Home survives `asyncio.create_task`. This one
    yields one `RunOperations` of twelve, so the driver creates twelve tasks
    at once and a semaphore of four lets them run in waves — twelve chances
    for a page to execute somewhere other than the task that published the
    recorder.
    """
    pages = 12
    graph = paged_ingest_graph(tmp_path, pages=pages, page_max_concurrency=4)
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    timings = await RunHomeReadModel(host.client).node_timings()

    by_name = {timing.node_name: timing for timing in timings.nodes}
    assert by_name["render_page"].executions == pages
    assert by_name["measure"].executions == pages

    recipe_steps = [step for step in timings.steps if step.node_name in RECIPE_NODES]
    assert len(recipe_steps) == pages * len(RECIPE_NODES)
    # EVERY one of them, not most: a page whose task lost the recorder would
    # leave no row here at all, and the counts above would simply be smaller.
    assert {step.root_workflow_id for step in recipe_steps} == {"sweep:doc-1"}
    assert {step.item_key for step in recipe_steps} == {"doc-1"}
    # One inner run per page, each parented to the Host Run.
    assert len({step.workflow_id for step in recipe_steps}) == pages
    assert len([run for run in home.runs(limit=None) if run.graph_name == "page_recipe"]) == pages
    assert next(run for run in timings.runs if run.workflow_id == "sweep:doc-1").node_count == 4


async def test_a_sync_host_run_records_its_fan_out_the_same_way(tmp_path, home, ledger):
    """Sync/async parity: the outer graph carries a SyncRunner this time."""
    graph = ingest_graph(tmp_path, table_runner=SyncRunner(), outer_runner=SyncRunner())
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    timings = await RunHomeReadModel(host.client).node_timings()

    assert_fan_out_recorded(timings)


async def test_a_recipe_runner_holding_its_own_checkpointer_keeps_it(tmp_path, home, ledger):
    """An explicit `checkpointer=` still wins: the product said where these go.

    The store it names is a DIFFERENT database from the Run Home, so the
    assertion can tell "the table's own checkpointer won" from "the host
    overrode it" — passing the Home itself would read the same either way.
    """
    elsewhere = SqliteCheckpointer(f"file:{tmp_path / 'elsewhere.db'}")
    try:
        graph = ingest_graph(tmp_path, table_runner=AsyncRunner(checkpointer=elsewhere))
        host = serve(graph, home=home, deployment_version="v1")
        await settled_ingest(host, graph)

        timings = await RunHomeReadModel(host.client).node_timings()

        # The recipe rows went where the product said, not where the host is.
        recipe_runs = elsewhere.runs(limit=None)
        assert [run.graph_name for run in recipe_runs] == ["page_recipe"]
        assert {step.node_name for step in await elsewhere.get_steps(recipe_runs[0].id)} == RECIPE_NODES
        assert not RECIPE_NODES & {timing.node_name for timing in timings.nodes}
        assert [run.graph_name for run in home.runs(limit=None)] == ["ingest_document"]
    finally:
        await elsewhere.close()


async def test_a_table_driven_outside_a_durable_run_still_records_nothing(tmp_path, home, ledger):
    """The scope boundary: inheritance belongs to the Run, not to the table.

    The same table object, derived by hand in this process, writes no Run
    Home row at all — a notebook exploring a recipe is not durable work
    and must not start committing runs because a host exists somewhere.
    """
    graph = ingest_graph(tmp_path, table_runner=AsyncRunner())
    serve(graph, home=home, deployment_version="v1")
    table = graph.nodes["materialize_pages"].table

    await table.insert(page_id="loose-1", page="loose-1-p1")

    assert home.runs(limit=None) == []


async def test_an_unreadable_page_reports_its_error_rather_than_vanishing(tmp_path, home, ledger):
    """The failure path: a recipe node that raises is durable evidence now.

    Before, a page that could not be rendered left the same trace as a page
    that was never attempted — none. The honest status is that `render_page`
    ran once and errored once, under the Host Run that drove it.
    """
    graph = ingest_graph(tmp_path, table_runner=AsyncRunner(), boom=True)
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    timings = await RunHomeReadModel(host.client).node_timings()

    by_name = {timing.node_name: timing for timing in timings.nodes}
    assert (by_name["render_page"].executions, by_name["render_page"].errors) == (1, 1)
    assert "measure" not in by_name  # never reached: nothing to report
    failed = [step for step in timings.steps if step.node_name == "render_page"]
    assert [step.error for step in failed] != [None]
    assert {step.root_workflow_id for step in failed} == {"sweep:doc-1"}


async def test_a_recipe_step_that_returns_bytes_is_recorded_and_the_document_completes(tmp_path, home, ledger):
    """A recipe reads its document's source file as bytes, a value a table holds as a blob. Recorded into the Run
    Home (R18), the step's bytes reached a JSON writer with no bytes form, so every document failed; they are stored
    and read back as the same bytes."""

    @node(output_name="source_bytes")
    def load_source(page: str) -> bytes:
        return b"%PDF-1.7\x00" + page.encode()

    @node(output_name="length")
    def measure(source_bytes: bytes) -> int:
        return len(source_bytes)

    table = Graph([load_source, measure], name="page_recipe").as_table(
        identity="page_id",
        store=LanceDBStore(str(tmp_path / "table")),
        runner=AsyncRunner(),
    )

    @node(output_name="page_id")
    def stage(work_item_id: str) -> str:
        return work_item_id

    @node(output_name="page")
    def pick_page(work_item_id: str) -> str:
        return f"{work_item_id}-p1"

    graph = Graph([stage, pick_page, table.as_node(name="materialize_pages", output_name="materialization")], name="ingest_document").with_runner(
        AsyncRunner()
    )
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    outcome = await host.client.result(RunRef(home=home.uri, run_id="sweep:doc-1"))
    assert outcome.status == WorkflowStatus.COMPLETED
    recipe = next(run for run in home.runs(limit=None) if run.parent_run_id == "sweep:doc-1")
    assert home.state(recipe.id)["source_bytes"] == b"%PDF-1.7\x00doc-1-p1"


async def test_the_fan_out_s_timings_survive_the_process_that_wrote_them(tmp_path, home, ledger):
    """The restart contract: close the Home, reopen it, read the same facts.

    A fresh `RunHome` + `RunHomeClient` over the same file — no graph code,
    no table, no runner — is what an operator's second process actually
    holds. The numbers it reads are the numbers the sweep committed.
    """
    graph = ingest_graph(tmp_path, table_runner=AsyncRunner())
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)
    read = RunHomeReadModel(host.client)
    before = await read.node_timings()
    uri = home.uri

    await home.close()

    reopened = RunHome.open(uri)
    try:
        after = await RunHomeReadModel(RunHomeClient(reopened)).node_timings()
    finally:
        await reopened.close()

    assert after.to_dict() == before.to_dict()
    assert_fan_out_recorded(after)
    assert len([step for step in after.steps if step.node_name in RECIPE_NODES]) == 2


async def test_a_second_worker_records_its_own_fan_out_into_the_same_home(tmp_path, home, ledger):
    """The restart contract, the other way round: the WORKER goes away.

    The first host settles one document and its Run Home is closed. A second
    host opens the same file and serves the same Definition — a new process,
    as far as the database is concerned — and drives a second document. Both
    sweeps' recipe nodes are in the one aggregate, each under its own Host
    Run, and the first sweep's numbers did not move.
    """
    graph = ingest_graph(tmp_path, table_runner=AsyncRunner())
    first = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(first, graph, "sweep")
    before = await RunHomeReadModel(first.client).node_timings()
    uri = home.uri

    await home.close()

    restarted = RunHome.open(uri)
    try:
        second = serve(graph, home=restarted, deployment_version="v1")
        receipt = await submit_ids(second, graph, ["doc-2"], "sweep-restarted")
        async with worker(second, worker_id="w-restarted"):
            await second.client.follow(receipt.batch_ref, deadline=20)
        read = RunHomeReadModel(second.client)
        restarted_sweep = await read.node_timings(batch=receipt.batch_ref)
        both = await read.node_timings()
    finally:
        await restarted.close()

    assert_fan_out_recorded(restarted_sweep, workflow_id="sweep-restarted:doc-2", item_key="doc-2")
    assert {step.root_workflow_id for step in both.steps if step.node_name in RECIPE_NODES} == {"sweep:doc-1", "sweep-restarted:doc-2"}
    # The first process's facts are untouched by the second's.
    kept = [step for step in both.steps if step.root_workflow_id == "sweep:doc-1"]
    assert [step.to_dict() for step in kept] == [step.to_dict() for step in before.steps]


async def test_an_inner_run_carries_no_address_today(tmp_path, home, ledger):
    """The unshipped half of #386, pinned so it cannot change silently.

    ``RunGraph`` yields a graph and its inputs — never which row, column, or
    branch it derives — so the driver has nothing to derive a workflow id
    from and the runner generates one. Landing the addressed-effect design
    should make this test FAIL and be rewritten to assert the address.
    """
    graph = ingest_graph(tmp_path, table_runner=AsyncRunner())
    host = serve(graph, home=home, deployment_version="v1")
    await settled_ingest(host, graph)

    inner_runs = [run for run in home.runs(limit=None) if run.parent_run_id == "sweep:doc-1"]

    assert [run.graph_name for run in inner_runs] == ["page_recipe"]
    # A GraphNode child is `<parent>/<node>`; a recipe run is a generated id.
    assert not inner_runs[0].id.startswith("sweep:doc-1")


# The same Definition as ``ingest_graph(tmp_path)``, in a process of its own,
# whose page recipe announces itself and then hangs so it can be SIGKILLed
# mid-page. Function source is not part of a Definition's structural hash, so
# the in-process restart below serves the identical identity.
_KILLED_MID_PAGE_SCRIPT = """
import asyncio
import time

from hypergraph import AsyncRunner, Graph, RunHome, node, serve
from hypergraph.materialization._lancedb_store import LanceDBStore


@node(output_name="text")
def render_page(page: str) -> str:
    with open({marker!r}, "w") as f:
        f.write("render_page")
    time.sleep(30)
    return "rendered-" + page


@node(output_name="length")
def measure(text: str) -> int:
    return len(text)


@node(output_name="page_id")
def stage(work_item_id: str) -> str:
    return work_item_id


@node(output_name="page")
def pick_page(work_item_id: str) -> str:
    return work_item_id + "-p1"


@node(output_name="published")
def publish(materialization) -> str:
    return "published:" + materialization.id


table = Graph([render_page, measure], name="page_recipe").as_table(identity="page_id", store=LanceDBStore({table!r}))
materialize = table.as_node(name="materialize_pages", output_name="materialization")
graph = Graph([stage, pick_page, materialize, publish], name="ingest_document").with_runner(AsyncRunner())
home = RunHome.open({uri!r})
host = serve(graph, home=home, deployment_version="v1")
host.submit_sync(graph, {{"work_item_id": "doc-1"}}, workflow_id="outer")
# lease_ttl is short on purpose: this worker is about to be SIGKILLed, and
# the successor may only adopt a claim whose lease has run out.
asyncio.run(host.work_forever("w-child", poll_interval=0.02, lease_ttl=0.5))
"""


async def test_the_recipe_run_a_killed_worker_abandoned_settles_with_the_host_run(tmp_path, home):
    """The #465 leak, end to end, across a real process boundary.

    The worker is SIGKILLed inside the page recipe, so its recipe run is left
    ``active`` with a never-started boundary. The restarted worker resumes
    the Host Run, which mints a SECOND recipe run and completes. Nothing ever
    re-addresses the first one — so when the submission settles, the Run
    Home settles it too, instead of reporting it executing forever.
    """
    marker = tmp_path / "inside-recipe"
    script = _KILLED_MID_PAGE_SCRIPT.format(marker=str(marker), table=str(tmp_path / "table"), uri=home.uri)
    proc = subprocess.Popen([sys.executable, "-c", script])
    try:
        deadline = time.time() + 40
        while not marker.exists():
            if proc.poll() is not None:
                raise AssertionError("child worker exited before the page recipe started")
            if time.time() > deadline:
                raise AssertionError("child never entered the page recipe")
            time.sleep(0.02)
        proc.kill()  # SIGKILL mid-page: a real crash, no cleanup
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()

    (stranded,) = [run for run in home.runs(limit=None) if run.graph_name == "page_recipe"]
    assert (stranded.status, stranded.parent_run_id) == (WorkflowStatus.ACTIVE, "outer")

    host = serve(ingest_graph(tmp_path), home=home, deployment_version="v1")
    async with worker(host, worker_id="w-restarted", poll_interval=0.02):
        view = await host.client.follow(RunRef(home=home.uri, run_id="outer"), deadline=40)
    assert view.status is WorkflowStatus.COMPLETED

    runs = home.runs(limit=None)
    assert [run for run in runs if run.parent_run_id and run.status not in TERMINAL_WORKFLOW_STATUSES] == []
    recipe_runs = {run.id: run.status for run in runs if run.graph_name == "page_recipe"}
    assert recipe_runs.pop(stranded.id) is WorkflowStatus.STOPPED
    assert list(recipe_runs.values()) == [WorkflowStatus.COMPLETED]
    # One status update, carrying the reason, is all the settle writes.
    updates = home._read_run_updates_sync(stranded.id)
    assert [kind for _, kind, _, _ in updates] == ["run_started", "status"]
    assert json.loads(updates[-1][2]) == {"status": "stopped", "reason": "abandoned_incarnation"}
    # Its never-started boundary is gone: every boundary left has its step.
    db = home._sync_db()
    assert db.execute("SELECT COUNT(*) FROM pending_nodes").fetchone() == db.execute("SELECT COUNT(*) FROM steps").fetchone()
    assert await RunHomeClient(home).list(RunQuery(status=WorkflowStatus.ACTIVE)) == []
