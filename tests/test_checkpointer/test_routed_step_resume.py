"""Every completed step is saved, and a saved step does not run again when its run is picked up.

The crash cases run each phase in its own process against one SQLite file. The first process ends in a real death
(``os._exit`` inside a later step) or in a pause; the second one picks the run up under the same workflow id.
The later cases stay in one process: a step fails or asks, then the run is resumed, rerun, answered or forked.
The last ones are loops in which a step runs again with the same inputs, or returns the value it returned before.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hypergraph import END, AsyncRunner, Graph, RunHome, RunRef, SyncRunner, ifelse, interrupt, node, route, serve
from hypergraph.checkpointers import CheckpointPolicy, SqliteCheckpointer
from hypergraph.checkpointers.types import BoundaryState, StepStatus
from tests._interrupt_questions import StringQuestion

WORKFLOW = "wf-routed"
REPO = Path(__file__).resolve().parents[2]


def build_graph(shape: str, calls: Path, dies: bool) -> Graph:
    def called(name: str) -> None:
        with calls.open("a") as log:
            log.write(f"{name}\n")

    @node(output_name="doc")
    def fetch(source: str) -> str:
        called("fetch")
        return "doc"

    @node(output_name="answer")
    def cheap(doc: str) -> str:
        called("cheap")
        if dies and shape == "dies_in_routed_step":
            os._exit(9)
        return f"cheap answer {os.getpid()}"

    @node(output_name="answer")
    def strong(doc: str) -> str:
        called("strong")
        return "strong answer"

    @node(output_name="published")
    def publish(answer: str) -> str:
        called("publish")
        if dies:
            os._exit(9)
        return f"published {answer}"

    @ifelse(when_true="strong", when_false="cheap")
    def pick(doc: str) -> bool:
        called("pick")
        return False

    if shape in ("ifelse", "dies_in_routed_step"):
        return Graph([fetch, pick, strong, cheap, publish], name="routed")

    if shape == "step_after":

        @node(output_name="answer")
        def cheap_draft(doc: str) -> str:
            called("cheap")
            return f"draft {os.getpid()}"

        @node(output_name="formatted")
        def layout(answer: str) -> str:
            called("layout")
            return answer.upper()

        @node(output_name="published")
        def publish_formatted(formatted: str) -> str:
            called("publish")
            if dies:
                os._exit(9)
            return formatted

        @ifelse(when_true="strong", when_false="cheap_draft")
        def pick_draft(doc: str) -> bool:
            called("pick")
            return False

        return Graph([fetch, pick_draft, strong, cheap_draft, layout, publish_formatted], name="routed")

    if shape == "no_gate":
        return Graph([fetch, cheap, publish], name="routed")

    if shape == "nested":
        return Graph([Graph([fetch, pick, strong, cheap, publish], name="inner").as_node()], name="routed")

    if shape == "routed_graph":

        @route(targets=["cheap_flow", "strong"])
        def pick_flow(doc: str) -> str:
            called("pick")
            return "cheap_flow"

        cheap_flow = Graph([cheap], name="cheap_flow").as_node()
        return Graph([fetch, pick_flow, cheap_flow, strong, publish], name="routed")

    if shape == "multi_target":

        @node(output_name="left")
        def go_left(doc: str) -> str:
            called("left")
            return "l"

        @node(output_name="right")
        def go_right(doc: str) -> str:
            called("right")
            return "r"

        @route(targets=["go_left", "go_right"], multi_target=True)
        def pick_many(doc: str) -> list[str]:
            called("pick")
            return ["go_left", "go_right"]

        @node(output_name="published")
        def join(left: str, right: str) -> str:
            called("join")
            if dies:
                os._exit(9)
            return left + right

        return Graph([fetch, pick_many, go_left, go_right, join], name="routed")

    if shape == "siblings":

        @node(output_name="doc")
        def sibling(source: str) -> str:
            called("sibling")
            return "doc"

        @node(output_name="answer")
        async def dying(source: str) -> str:
            await asyncio.sleep(0.3)
            called("dying")
            if dies:
                os._exit(9)
            return "answer"

        @node(output_name="published")
        def combine(doc: str, answer: str) -> str:
            called("combine")
            return doc + answer

        return Graph([sibling, dying, combine], name="routed")

    if shape in ("loop_exit", "loop_exit_unsaved"):

        @node(output_name="count")
        def improve(count: int) -> int:
            called(f"improve{count}")
            return count + 1

        @route(targets=["improve", "finish"])
        def again(count: int) -> str:
            called(f"again{count}")
            return "finish" if count >= 3 else "improve"

        @node(output_name="finished")
        def finish(count: int) -> int:
            called("finish")
            if dies and shape == "loop_exit_unsaved":
                os._exit(9)
            return count

        @node(output_name="sent")
        def send(finished: int) -> int:
            called("send")
            if dies:
                os._exit(9)
            return finished

        return Graph([improve, again, finish, send], name="routed", entrypoint="improve")

    if shape == "pause":

        @interrupt(answer_name="approved")
        def ask(answer: str) -> StringQuestion:
            return StringQuestion(prompt=answer)

        @node(output_name="published")
        def release(answer: str, approved: str) -> str:
            called("release")
            return f"{answer} {approved}"

        return Graph([fetch, pick, strong, cheap, ask, release], name="routed")

    raise ValueError(shape)


def inputs(shape: str) -> dict:
    return {"count": 0} if shape.startswith("loop") else {"source": "s3://x"}


async def work(shape: str, engine: str, phase: str, folder: Path) -> None:
    graph = build_graph(shape, folder / f"{phase}.calls", dies=phase == "first")
    if engine == "host":
        home = RunHome.open(f"file:{folder / 'runs.db'}")
        host = serve(graph.with_runner(AsyncRunner()), home=home, deployment_version="v1")
        if phase == "first":
            await host.submit(graph, inputs(shape), workflow_id=WORKFLOW)
        worker = asyncio.create_task(host.work_forever(f"w-{phase}", poll_interval=0.02, lease_ttl=0.5))
        while not (run := await home.get_run_async(WORKFLOW)) or run.status.value not in ("completed", "failed"):
            await asyncio.sleep(0.02)
        print(run.status.value)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await home.close()
        return

    values = inputs(shape) if phase == "first" else {"approved": "yes"} if shape == "pause" else {}
    checkpointer = SqliteCheckpointer(str(folder / "runs.db"), durability="sync")
    try:
        if engine == "async":
            result = await AsyncRunner(checkpointer=checkpointer).run(graph, values, workflow_id=WORKFLOW)
        else:
            result = SyncRunner(checkpointer=checkpointer).run(graph, values, workflow_id=WORKFLOW)
        print(result.status.value)
    finally:
        await checkpointer.close()


def run_phase(shape: str, engine: str, phase: str, folder: Path) -> tuple[subprocess.CompletedProcess, list[str]]:
    command = [sys.executable, "-m", "tests.test_checkpointer.test_routed_step_resume", shape, engine, phase, str(folder)]
    done = subprocess.run(command, cwd=REPO, capture_output=True, text=True, timeout=60)
    calls = folder / f"{phase}.calls"
    return done, calls.read_text().split() if calls.exists() else []


def saved_steps(folder: Path, workflow_id: str = WORKFLOW) -> list[str]:
    steps = SqliteCheckpointer(str(folder / "runs.db")).steps(workflow_id)
    return [step.node_name for step in steps if step.status == StepStatus.COMPLETED]


@pytest.mark.parametrize("engine", ["async", "sync", "host"])
@pytest.mark.parametrize(
    ("shape", "saved_in", "routed", "resumed"),
    [
        pytest.param("ifelse", WORKFLOW, ["cheap"], ["publish"], id="ifelse"),
        pytest.param("multi_target", WORKFLOW, ["go_left", "go_right"], ["join"], id="multi_target"),
        pytest.param("nested", f"{WORKFLOW}/inner", ["cheap"], ["publish"], id="nested"),
        pytest.param("routed_graph", WORKFLOW, ["cheap_flow"], ["publish"], id="routed_graph"),
        pytest.param("loop_exit", WORKFLOW, ["finish"], ["send"], id="loop_exit"),
        pytest.param("step_after", WORKFLOW, ["cheap_draft", "layout"], ["publish"], id="step_after"),
    ],
)
def test_a_saved_routed_step_does_not_run_again_after_a_crash(tmp_path, engine, shape, saved_in, routed, resumed) -> None:
    first, _ = run_phase(shape, engine, "first", tmp_path)
    assert first.returncode == 9, first.stderr
    assert set(routed) <= set(saved_steps(tmp_path, saved_in))

    second, calls = run_phase(shape, engine, "second", tmp_path)

    assert second.stdout.split() == ["completed"], second.stderr
    assert calls == resumed


def test_a_saved_routed_step_does_not_run_again_after_an_answer(tmp_path) -> None:
    first, _ = run_phase("pause", "async", "first", tmp_path)
    assert first.stdout.split() == ["paused"], first.stderr
    assert "cheap" in saved_steps(tmp_path)

    second, calls = run_phase("pause", "async", "second", tmp_path)

    assert second.stdout.split() == ["completed"], second.stderr
    assert calls == ["release"]


@pytest.mark.parametrize("engine", ["async", "sync", "host"])
@pytest.mark.parametrize(
    ("shape", "resumed"),
    [
        pytest.param("no_gate", ["publish"], id="no_gate"),
        pytest.param("dies_in_routed_step", ["cheap", "publish"], id="dies_in_routed_step"),
        pytest.param("loop_exit_unsaved", ["finish", "send"], id="loop_exit_unsaved"),
    ],
)
def test_only_the_unsaved_steps_run_after_a_crash(tmp_path, engine, shape, resumed) -> None:
    first, _ = run_phase(shape, engine, "first", tmp_path)
    assert first.returncode == 9, first.stderr

    second, calls = run_phase(shape, engine, "second", tmp_path)

    assert second.stdout.split() == ["completed"], second.stderr
    assert calls == resumed


@pytest.mark.parametrize("engine", ["async", "host"])
def test_a_step_that_finished_beside_the_crash_runs_again(tmp_path, engine) -> None:
    first, calls = run_phase("siblings", engine, "first", tmp_path)
    assert first.returncode == 9, first.stderr
    assert calls == ["sibling", "dying"]
    assert saved_steps(tmp_path) == []
    boundaries = SqliteCheckpointer(str(tmp_path / "runs.db")).get_node_boundaries_sync(WORKFLOW)
    assert {b.node_name: b.state for b in boundaries} == {"sibling": BoundaryState.SETTLED_UNRECORDED, "dying": BoundaryState.PENDING}

    second, calls = run_phase("siblings", engine, "second", tmp_path)

    assert second.stdout.split() == ["completed"], second.stderr
    assert calls == ["sibling", "dying", "combine"]


RAN: list[str] = []
DOWN: set[str] = set()


@pytest.fixture(autouse=True)
def _reset():
    RAN.clear()
    DOWN.clear()


def run_step(name: str) -> None:
    RAN.append(name)
    if name in DOWN:
        raise RuntimeError(f"{name} is down")


async def run_direct(engine: str, graph: Graph, values: dict, folder: Path, workflow_id: str = WORKFLOW, *, retention: str = "full", **lineage):
    checkpointer = SqliteCheckpointer(str(folder / "runs.db"), policy=CheckpointPolicy(durability="sync", retention=retention))
    try:
        runner = AsyncRunner(checkpointer=checkpointer) if engine == "async" else SyncRunner(checkpointer=checkpointer)
        result = runner.run(graph, values, workflow_id=workflow_id, **lineage)
        return await result if inspect.isawaitable(result) else result
    finally:
        await checkpointer.close()


async def run_hosted(graph: Graph, folder: Path, request) -> str:
    """Make one request of a Durable Host and return the status its Run rests at."""
    home = RunHome.open(f"file:{folder / 'runs.db'}")
    host = serve(graph.with_runner(AsyncRunner()), home=home, deployment_version="v1")
    ref = await request(host, RunRef(home=home.uri, run_id=WORKFLOW))

    async def resting_status() -> str:
        while True:
            run = await home.get_run_async(ref.run_id)
            status = run.status.value if run else None
            slot = await home.get_pause_slot(ref.run_id)
            if status in ("completed", "failed", "partial") or (status == "paused" and slot is not None and slot.is_open):
                return status
            await asyncio.sleep(0.02)

    worker = asyncio.create_task(host.work_forever("worker", poll_interval=0.02))
    try:
        return await asyncio.wait_for(resting_status(), timeout=30)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await home.close()


async def start(engine: str, graph: Graph, values: dict, folder: Path) -> str:
    if engine != "host":
        try:
            return (await run_direct(engine, graph, values, folder)).status.value
        except RuntimeError:
            return "failed"

    async def submit(host, ref):
        return (await host.submit(graph, values, workflow_id=ref.run_id)).run_ref

    return await run_hosted(graph, folder, submit)


async def pick_up(engine: str, graph: Graph, folder: Path, answer: dict | None = None) -> str:
    """Continue the run: answer its question, or run it again after a failure."""
    if engine != "host":
        return (await run_direct(engine, graph, answer or {}, folder)).status.value

    async def continue_run(host, ref):
        if answer is None:
            return (await host.client.rerun(ref)).run_ref
        slot = await host.client.get_run_slot(ref)
        await host.client.answer(ref, pause_id=slot.pause_id, value=answer[slot.response_key])
        return ref

    return await run_hosted(graph, folder, continue_run)


def branch_graph() -> Graph:
    @node(output_name="doc")
    def fetch(source: str) -> str:
        run_step("fetch")
        return source.strip()

    @ifelse(when_true="strong", when_false="cheap")
    def pick(doc: str, level: int) -> bool:
        run_step("pick")
        return doc == "hard" or level > 9

    @node(output_name="answer")
    def cheap(doc: str, style: str) -> str:
        run_step("cheap")
        return f"{style} {doc}"

    @node(output_name="answer")
    def strong(doc: str) -> str:
        run_step("strong")
        return f"strong {doc}"

    @node(output_name="published")
    def publish(answer: str, footer: str) -> str:
        run_step("publish")
        return f"{answer}{footer}"

    return Graph([fetch, pick, cheap, strong, publish], name="branch")


BRANCH_INPUTS = {"source": "easy", "level": 1, "style": "plain", "footer": "."}


def chained_gates_graph() -> Graph:
    @route(targets=["inner", "skip"])
    def outer(doc: str) -> str:
        run_step("outer")
        return "inner"

    @node(output_name="skipped")
    def skip(doc: str) -> str:
        run_step("skip")
        return doc

    @route(targets=["work", END])
    def inner(doc: str) -> str:
        run_step("inner")
        return "work"

    @node(output_name="answer")
    def work(doc: str) -> str:
        run_step("work")
        return doc

    @node(output_name="published")
    def publish(answer: str) -> str:
        run_step("publish")
        return answer

    return Graph([outer, skip, inner, work, publish], name="chained")


def cut_off_gate_graph() -> Graph:
    """``inner`` chooses ``left_over`` and ``advance``; before ``left_over`` can run, ``outer`` routes away from ``inner``."""

    @node(output_name="step")
    def advance(step: int) -> int:
        run_step("advance")
        return step + 1

    @route(targets=["inner", "leave"])
    def outer(step: int) -> str:
        run_step("outer")
        return "inner" if step == 1 else "leave"

    @route(targets=["left_over", "advance"], multi_target=True)
    def inner(doc: str) -> list[str]:
        run_step("inner")
        return ["left_over", "advance"]

    @node(output_name="token")
    def leave(doc: str) -> str:
        run_step("leave")
        return "token"

    @node(output_name="extra")
    def left_over(token: str) -> str:
        run_step("left_over")
        return token

    @node(output_name="published")
    def publish(token: str) -> str:
        run_step("publish")
        return token

    return Graph([advance, outer, inner, leave, left_over, publish], name="cut_off", entrypoint="advance")


def improving_loop_graph() -> Graph:
    @node(output_name="count")
    def improve(count: int) -> int:
        run_step("improve")
        return count + 1

    @route(targets=["improve", "finish"])
    def again(count: int) -> str:
        run_step("again")
        return "finish" if count >= 3 else "improve"

    @node(output_name="finished")
    def finish(count: int) -> int:
        run_step("finish")
        return count

    @node(output_name="published")
    def publish(finished: int) -> int:
        run_step("publish")
        return finished

    return Graph([improve, again, finish, publish], name="improving", entrypoint="improve")


@pytest.mark.parametrize("engine", ["async", "sync", "host"])
@pytest.mark.parametrize(
    ("build", "values", "down", "resumed"),
    [
        pytest.param(branch_graph, BRANCH_INPUTS, "publish", ["publish"], id="a_later_step_failed"),
        pytest.param(branch_graph, BRANCH_INPUTS, "cheap", ["cheap", "publish"], id="the_routed_step_failed"),
        pytest.param(chained_gates_graph, {"doc": "d"}, "publish", ["publish"], id="a_gate_behind_a_gate"),
        pytest.param(cut_off_gate_graph, {"step": 0, "doc": "d"}, "publish", ["publish"], id="a_gate_cut_off_by_another"),
        pytest.param(improving_loop_graph, {"count": 0}, "publish", ["publish"], id="a_loop_that_ended"),
        pytest.param(improving_loop_graph, {"count": 0}, "finish", ["finish", "publish"], id="a_loop_whose_last_step_failed"),
    ],
)
async def test_after_a_failure_only_the_unsaved_steps_run(tmp_path, engine, build, values, down, resumed) -> None:
    DOWN.add(down)
    assert await start(engine, build(), values, tmp_path) in ("failed", "partial")
    assert RAN[-1] == down
    DOWN.clear()
    RAN.clear()

    assert await pick_up(engine, build(), tmp_path) == "completed"

    assert resumed == RAN


@pytest.mark.parametrize("engine", ["async", "sync"])
@pytest.mark.parametrize("build", [branch_graph, improving_loop_graph])
async def test_a_saved_routed_step_does_not_run_again_from_a_compacted_history(tmp_path, engine, build) -> None:
    values = BRANCH_INPUTS if build is branch_graph else {"count": 0}
    DOWN.add("publish")
    with pytest.raises(RuntimeError, match="publish is down"):
        await run_direct(engine, build(), values, tmp_path, retention="latest")
    DOWN.clear()
    RAN.clear()

    result = await run_direct(engine, build(), {}, tmp_path, retention="latest")

    assert result.status.value == "completed"
    assert RAN == ["publish"]


def two_targets_graph(second: str) -> Graph:
    @node(output_name="doc")
    def fetch(source: str) -> str:
        run_step("fetch")
        return "doc"

    @route(targets=["go_left", "go_right"], multi_target=True)
    def pick_both(doc: str) -> list[str]:
        run_step("pick_both")
        return ["go_left", "go_right"]

    @node(output_name="left")
    def go_left(doc: str) -> str:
        run_step("go_left")
        return "l"

    @node(output_name="ready")
    def prepare(left: str) -> str:
        run_step("prepare")
        return "ready"

    @node(output_name="right")
    def beside(doc: str) -> str:
        run_step("go_right")
        return "r"

    @node(output_name="right")
    def after_prepare(ready: str) -> str:
        run_step("go_right")
        return "r"

    @interrupt(answer_name="right")
    def ask(ready: str) -> StringQuestion:
        return StringQuestion(prompt="Right?")

    @node(output_name="published")
    def join(left: str, right: str, footer: str) -> str:
        run_step("join")
        return f"{left}{right}{footer}"

    go_right = {"beside": beside, "after_prepare": after_prepare, "ask": ask}[second].with_name("go_right")
    return Graph([fetch, pick_both, go_left, prepare, go_right, join], name="two_targets")


TWO_TARGETS_INPUTS = {"source": "s3://x", "footer": "."}


@pytest.mark.parametrize("engine", ["async", "sync", "host"])
@pytest.mark.parametrize(
    ("second", "down", "resumed"),
    [
        pytest.param("beside", "go_right", {"prepare", "go_right", "join"}, id="the_other_target_failed_beside_it"),
        pytest.param("after_prepare", "prepare", {"prepare", "go_right", "join"}, id="the_other_target_had_not_started"),
    ],
)
async def test_only_the_target_that_has_not_run_runs_after_a_failure(tmp_path, engine, second, down, resumed) -> None:
    DOWN.add(down)
    assert await start(engine, two_targets_graph(second), TWO_TARGETS_INPUTS, tmp_path) in ("failed", "partial")
    assert "go_left" in saved_steps(tmp_path)
    DOWN.clear()
    RAN.clear()

    assert await pick_up(engine, two_targets_graph(second), tmp_path) == "completed"

    assert sorted(RAN) == sorted(resumed)


@pytest.mark.parametrize("engine", ["async", "host"])
async def test_an_answer_to_one_target_does_not_run_the_other_again(tmp_path, engine) -> None:
    assert await start(engine, two_targets_graph("ask"), TWO_TARGETS_INPUTS, tmp_path) == "paused"
    assert "go_left" in saved_steps(tmp_path)
    RAN.clear()

    assert await pick_up(engine, two_targets_graph("ask"), tmp_path, {"right": "yes"}) == "completed"

    assert RAN == ["join"]


@pytest.mark.parametrize("engine", ["async", "host"])
async def test_a_reviewed_draft_is_written_once_a_round(tmp_path, engine) -> None:
    @node(output_name="draft")
    def write(topic: str, feedback: str = "none") -> str:
        run_step("write")
        return f"{topic}, {feedback}"

    @interrupt(answer_name="feedback")
    def review(draft: str) -> StringQuestion:
        return StringQuestion(prompt=draft)

    @node(output_name="notes")
    def log(feedback: str = "none") -> str:
        run_step("log")
        return f"noted {feedback}"

    @route(targets=["write", END])
    def approved(notes: str) -> str:
        run_step("approved")
        return END if notes == "noted done" else "write"

    graph = Graph([write, review, log, approved], name="review", entrypoint="write")
    statuses = [await start(engine, graph, {"topic": "tea"}, tmp_path)]
    for answer in ("shorter", "warmer", "done"):
        statuses.append(await pick_up(engine, graph, tmp_path, {"feedback": answer}))

    assert statuses == ["paused", "paused", "paused", "completed"]
    assert RAN == ["write", "log", "approved", "write", "log", "approved", "write", "log", "approved"]


@pytest.mark.parametrize("engine", ["async", "host"])
async def test_a_loop_with_two_questions_takes_every_answer(tmp_path, engine) -> None:
    @interrupt(answer_name="topic")
    def ask_topic(turn: int) -> StringQuestion:
        return StringQuestion(prompt=f"Topic {turn}?")

    @node(output_name="outline")
    def outline(topic: str) -> str:
        run_step(f"outline {topic}")
        return f"about {topic}"

    @interrupt(answer_name="length")
    def ask_length(outline: str) -> StringQuestion:
        return StringQuestion(prompt=f"How long, {outline}?")

    @node(output_name="turn")
    def keep(length: str, turn: int) -> int:
        run_step(f"keep {length}")
        return turn + 1

    @route(targets=["ask_topic", END])
    def another(turn: int) -> str:
        return END if turn >= 2 else "ask_topic"

    graph = Graph([ask_topic, outline, ask_length, keep, another], name="two_questions", entrypoint="ask_topic")
    statuses = [await start(engine, graph, {"turn": 0}, tmp_path)]
    for answer in ({"topic": "tea"}, {"length": "short"}, {"topic": "coffee"}, {"length": "long"}):
        statuses.append(await pick_up(engine, graph, tmp_path, answer))

    assert statuses == ["paused", "paused", "paused", "paused", "completed"]
    assert RAN == ["outline tea", "keep short", "outline coffee", "keep long"]


@pytest.mark.parametrize("engine", ["async", "sync"])
@pytest.mark.parametrize(
    ("changed", "reran", "published"),
    [
        pytest.param({"style": "loud"}, ["cheap", "publish"], "loud easy.", id="only_the_routed_step_reads_it"),
        pytest.param({"level": 2}, ["pick", "cheap"], "plain easy.", id="only_the_gate_reads_it"),
        pytest.param({"footer": "!"}, ["publish"], "plain easy!", id="only_a_later_step_reads_it"),
        pytest.param({"source": "easy "}, ["fetch"], "plain easy.", id="an_earlier_step_returns_the_same"),
        pytest.param({"source": "simple"}, ["fetch", "pick", "cheap", "publish"], "plain simple.", id="an_earlier_step_returns_another"),
        pytest.param({"source": "hard"}, ["fetch", "pick", "strong", "publish"], "strong hard.", id="the_gate_chooses_the_other_branch"),
        pytest.param({}, [], "plain easy.", id="nothing_changed"),
    ],
)
async def test_a_fork_runs_what_its_changed_input_reaches(tmp_path, engine, changed, reran, published) -> None:
    await run_direct(engine, branch_graph(), BRANCH_INPUTS, tmp_path)
    RAN.clear()

    result = await run_direct(engine, branch_graph(), changed, tmp_path, "wf-fork", fork_from=WORKFLOW)

    assert result.status.value == "completed"
    assert reran == RAN
    assert result["published"] == published


@pytest.mark.parametrize("engine", ["async", "sync"])
async def test_a_fork_with_a_changed_input_still_runs_the_target_that_failed(tmp_path, engine) -> None:
    DOWN.add("go_right")
    assert await start(engine, two_targets_graph("beside"), TWO_TARGETS_INPUTS, tmp_path) in ("failed", "partial")
    DOWN.clear()
    RAN.clear()

    result = await run_direct(engine, two_targets_graph("beside"), {"footer": "!"}, tmp_path, "wf-fork", fork_from=WORKFLOW)

    assert sorted(RAN) == ["go_right", "join", "prepare"]
    assert result["published"] == "lr!"


def answering_graph(when_true, when_false) -> Graph:
    def answering_step(name: str):
        @node(output_name="answer")
        def answer_with(doc: str) -> str:
            run_step(name)
            return f"{name} {doc}"

        return answer_with.with_name(name)

    @ifelse(when_true=when_true, when_false=when_false)
    def pick(doc: str) -> bool:
        run_step("pick")
        return False

    @node(output_name="published")
    def publish(answer: str) -> str:
        run_step("publish")
        return f"{answer}."

    steps = [answering_step(target) for target in (when_true, when_false) if target is not END]
    return Graph([pick, *steps, publish], name="answering")


@pytest.mark.parametrize("engine", ["async", "sync"])
@pytest.mark.parametrize(
    ("saved_targets", "down", "new_targets", "ran", "published"),
    [
        pytest.param(("strong", "cheap"), "cheap", ("strong", "cheap_v2"), ["cheap_v2", "publish"], "cheap_v2 d.", id="renamed_after_it_failed"),
        pytest.param(("strong", "cheap"), None, ("strong", "cheap_v2"), ["cheap_v2", "publish"], "cheap_v2 d.", id="renamed_after_it_ran"),
        pytest.param(("strong", "cheap"), None, ("cheap", "strong"), ["strong", "publish"], "strong d.", id="swapped"),
        pytest.param(("strong", END), None, ("strong", "cheap"), ["cheap", "publish"], "cheap d.", id="a_step_where_it_ended"),
        pytest.param(("strong", "cheap"), None, ("strong", END), [], "cheap d.", id="an_end_where_a_step_ran"),
        pytest.param(("strong", "cheap"), None, ("strong", "cheap"), [], "cheap d.", id="unchanged"),
    ],
)
async def test_a_fork_onto_a_changed_graph_follows_its_branches(tmp_path, engine, saved_targets, down, new_targets, ran, published) -> None:
    if down is not None:
        DOWN.add(down)
    assert await start(engine, answering_graph(*saved_targets), {"doc": "d"}, tmp_path) == ("failed" if down else "completed")
    DOWN.clear()
    RAN.clear()

    result = await run_direct(engine, answering_graph(*new_targets), {}, tmp_path, "wf-fork", fork_from=WORKFLOW)

    assert result.status.value == "completed"
    assert ran == RAN
    assert result["published"] == published


def saved_rows(folder: Path, node_name: str) -> list[tuple[str, object]]:
    """Each saved step of ``node_name``: its status and the value it saved."""
    steps = [step for step in SqliteCheckpointer(str(folder / "runs.db")).steps(WORKFLOW) if step.node_name == node_name]
    return [(step.status.value, next(iter(step.values.values()), None) if step.values else None) for step in steps]


def saved_state(folder: Path) -> dict:
    return SqliteCheckpointer(str(folder / "runs.db")).state(WORKFLOW)


def two_questions_graph(nested: bool) -> Graph:
    @interrupt(answer_name="topic")
    def ask_topic() -> StringQuestion:
        return StringQuestion(prompt="Topic?")

    @interrupt(answer_name="length")
    def ask_length(topic: str) -> StringQuestion:
        return StringQuestion(prompt=f"How long, for {topic}?")

    @node(output_name="turn")
    def keep(length: str, turn: int = 0) -> int:
        run_step(f"keep {length}")
        return turn + 1

    @route(targets=["ask_topic", END])
    def another(turn: int = 0) -> str:
        return END if turn >= 3 else "ask_topic"

    first = Graph([ask_topic], name="ask_topic").as_node() if nested else ask_topic
    return Graph([first, ask_length, keep, another], name="two_questions", entrypoint="ask_topic")


EQUAL_ANSWERS = [("tea", "short")] * 3
CHANGING_ANSWERS = [("tea", "short"), ("coffee", "long"), ("tea", "short")]


@pytest.mark.parametrize("engine", ["async", "host"])
@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
@pytest.mark.parametrize("rounds", [EQUAL_ANSWERS, CHANGING_ANSWERS], ids=["equal", "changing"])
async def test_a_question_with_no_inputs_saves_every_answer(tmp_path, engine, nested, rounds) -> None:
    status = await start(engine, two_questions_graph(nested), {}, tmp_path)
    for topic, length in rounds:
        for name, answer in (("topic", topic), ("length", length)):
            assert status == "paused"
            status = await pick_up(engine, two_questions_graph(nested), tmp_path, {name: answer})
            assert saved_state(tmp_path)[name] == answer

    assert status == "completed"
    assert [f"keep {length}" for _, length in rounds] == RAN
    assert saved_rows(tmp_path, "ask_topic") == [row for topic, _ in rounds for row in (("paused", None), ("completed", topic))]
    assert saved_rows(tmp_path, "ask_length") == [row for _, length in rounds for row in (("paused", None), ("completed", length))]


@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
@pytest.mark.parametrize("rounds", [EQUAL_ANSWERS, CHANGING_ANSWERS], ids=["equal", "changing"])
async def test_a_question_with_no_inputs_takes_every_answer_from_a_compacted_history(tmp_path, nested, rounds) -> None:
    graph = two_questions_graph(nested)
    result = await run_direct("async", graph, {}, tmp_path, retention="latest")
    for topic, length in rounds:
        for answer in ({"topic": topic}, {"length": length}):
            assert result.status.value == "paused"
            result = await run_direct("async", graph, answer, tmp_path, retention="latest")

    assert result.status.value == "completed"
    assert [f"keep {length}" for _, length in rounds] == RAN


@pytest.mark.parametrize("engine", ["async", "host"])
@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
@pytest.mark.parametrize("answers", [("again", "again"), ("first", "second")], ids=["equal", "changing"])
async def test_a_saved_answer_is_read_after_its_reader_failed(tmp_path, engine, nested, answers) -> None:
    @interrupt(answer_name="feedback")
    def ask() -> StringQuestion:
        return StringQuestion(prompt="Feedback?")

    @node(output_name="turn")
    def keep(feedback: str, turn: int = 0) -> int:
        run_step(f"keep {turn} {feedback}")
        return turn + 1

    @route(targets=["ask", END])
    def another(turn: int = 0) -> str:
        return END if turn >= 2 else "ask"

    question = Graph([ask], name="ask").as_node() if nested else ask
    graph = Graph([question, keep, another], name="feedback", entrypoint="ask")
    first, second = answers
    DOWN.add(f"keep 1 {second}")

    assert await start(engine, graph, {}, tmp_path) == "paused"
    assert await pick_up(engine, graph, tmp_path, {"feedback": first}) == "paused"
    if engine == "host":
        assert await pick_up(engine, graph, tmp_path, {"feedback": second}) in ("failed", "partial")
    else:
        with pytest.raises(RuntimeError, match="is down"):
            await pick_up(engine, graph, tmp_path, {"feedback": second})
    assert saved_rows(tmp_path, "ask") == [("paused", None), ("completed", first), ("paused", None), ("completed", second)]
    DOWN.clear()
    RAN.clear()

    assert await pick_up(engine, graph, tmp_path) == "completed"

    assert [f"keep 1 {second}"] == RAN


def polling_graph() -> Graph:
    @node(output_name="reading")
    def poll() -> int:
        attempt = 1 + sum(step.startswith("poll") for step in RAN)
        run_step(f"poll {attempt}")
        return attempt

    @route(targets=["poll", "publish"])
    def ready(reading: int) -> str:
        return "publish" if reading >= 3 else "poll"

    @node(output_name="published")
    def publish(reading: int) -> int:
        run_step(f"publish {reading}")
        return reading

    return Graph([poll, ready, publish], name="polling", entrypoint="poll")


@pytest.mark.parametrize("engine", ["async", "sync", "host"])
@pytest.mark.parametrize(
    ("down", "saved", "resumed"),
    [
        pytest.param("publish 3", [("completed", 1), ("completed", 2), ("completed", 3)], ["publish 3"], id="a_later_step_failed"),
        pytest.param("poll 2", [("completed", 1), ("failed", None)], ["poll 3", "publish 3"], id="its_second_run_failed"),
    ],
)
async def test_a_step_with_no_inputs_saves_every_run(tmp_path, engine, down, saved, resumed) -> None:
    DOWN.add(down)
    assert await start(engine, polling_graph(), {}, tmp_path) in ("failed", "partial")
    assert saved_rows(tmp_path, "poll") == saved
    DOWN.clear()
    before = len(RAN)

    assert await pick_up(engine, polling_graph(), tmp_path) == "completed"

    assert RAN[before:] == resumed


@pytest.mark.parametrize(
    ("engine", "second", "saved", "resumed"),
    [
        pytest.param("async", "step", "failed", ["check"], id="async-beside_a_failure"),
        pytest.param("sync", "step", "failed", ["check"], id="sync-beside_a_failure"),
        pytest.param("host", "step", "failed", ["check"], id="host-beside_a_failure"),
        pytest.param("async", "question", "paused", [], id="async-beside_a_question"),
        pytest.param("host", "question", "paused", [], id="host-beside_a_question"),
    ],
)
async def test_a_second_run_is_saved_beside_a_step_that_did_not_finish(tmp_path, engine, second, saved, resumed) -> None:
    @node(output_name="reading")
    def poll() -> str:
        run_step("poll")
        return "ok"

    @node(output_name="step")
    def advance(reading: str, step: int = 0) -> int:
        return step + 1

    @route(targets=["poll", "check"], multi_target=True)
    def pick(step: int = 0) -> list[str]:
        return ["poll", "check"]

    @node(output_name="approved")
    def check() -> str:
        run_step("check")
        return "yes"

    @interrupt(answer_name="approved")
    def ask() -> StringQuestion:
        return StringQuestion(prompt="Approve?")

    @route(targets=["poll", END])
    def settle(approved: str) -> str:
        return END

    beside = check if second == "step" else Graph([ask], name="check").as_node()
    graph = Graph([poll, advance, pick, beside, settle], name="beside", entrypoint="poll")
    DOWN.add("check")

    assert await start(engine, graph, {}, tmp_path) in ("failed", "partial", "paused")
    assert saved_rows(tmp_path, "poll") == [("completed", "ok"), ("completed", "ok")]
    assert saved_rows(tmp_path, "check") == [(saved, None)]
    DOWN.clear()
    RAN.clear()

    assert await pick_up(engine, graph, tmp_path, {"approved": "yes"} if second == "question" else None) == "completed"

    assert resumed == RAN


def labelled_loop_graph(labels: list[str], last: str) -> Graph:
    """Each round writes the next label; ``read`` has no gate, so only a changed label runs it again."""

    @node(output_name="count")
    def advance(count: int) -> int:
        return count + 1

    @node(output_name="label")
    def write(count: int) -> str:
        run_step("write")
        return labels[count - 1]

    @node(output_name="note")
    def read(label: str) -> str:
        run_step(f"read {label}")
        return label.upper()

    @route(targets=["advance", "publish"])
    def again(count: int, note: str) -> str:
        return "publish" if count >= len(labels) else "advance"

    @node(output_name="published")
    def publish(count: int) -> str:
        run_step("publish")
        return "done"

    @interrupt(answer_name="published")
    def ask(count: int) -> StringQuestion:
        return StringQuestion(prompt="Publish?")

    end = publish if last == "step" else ask.with_name("publish")
    return Graph([advance, write, read, again, end], name="labels", entrypoint="advance")


@pytest.mark.parametrize(
    ("engine", "last", "resumed"),
    [
        pytest.param("async", "step", ["publish"], id="async-after_a_failure"),
        pytest.param("sync", "step", ["publish"], id="sync-after_a_failure"),
        pytest.param("host", "step", ["publish"], id="host-after_a_failure"),
        pytest.param("async", "question", [], id="async-after_an_answer"),
        pytest.param("host", "question", [], id="host-after_an_answer"),
    ],
)
async def test_the_reader_of_an_equal_value_does_not_run_again(tmp_path, engine, last, resumed) -> None:
    DOWN.add("publish")
    graph = labelled_loop_graph(["same", "same", "same"], last)

    assert await start(engine, graph, {"count": 0}, tmp_path) in ("failed", "partial", "paused")
    assert [step for step in RAN if step != "publish"] == ["write", "read same", "write", "write"]
    assert saved_rows(tmp_path, "write") == [("completed", "same")] * 3
    DOWN.clear()
    RAN.clear()

    assert await pick_up(engine, graph, tmp_path, {"published": "yes"} if last == "question" else None) == "completed"

    assert resumed == RAN


@pytest.mark.parametrize("engine", ["async", "sync"])
async def test_the_reader_of_a_changed_value_runs_after_it_failed(tmp_path, engine) -> None:
    DOWN.add("read new")
    graph = labelled_loop_graph(["same", "same", "new"], "step")

    assert await start(engine, graph, {"count": 0}, tmp_path) in ("failed", "partial")
    DOWN.clear()
    RAN.clear()

    assert await pick_up(engine, graph, tmp_path) == "completed"

    assert [step for step in RAN if step != "publish"] == ["read new"]


def nested_lookup_graph(pauses: bool) -> Graph:
    """A loop whose nested graph finds the same thing every round."""

    @node(output_name="found")
    def look_up(question: str) -> str:
        run_step(f"look_up {question}")
        return "nothing"

    @interrupt(answer_name="question")
    def ask(turn: int) -> StringQuestion:
        return StringQuestion(prompt=f"Question {turn}?")

    @node(output_name="question")
    def next_question(turn: int) -> str:
        return f"q{turn}"

    @node(output_name="turn")
    def count(question: str, turn: int) -> int:
        return turn + 1

    @route(targets=["ask", END])
    def again(turn: int, found: str) -> str:
        return END if turn >= 4 else "ask"

    question = ask if pauses else next_question.with_name("ask")
    lookup = Graph([look_up], name="lookup").as_node()
    return Graph([question, lookup, count, again], name="lookups", entrypoint="ask")


@pytest.mark.parametrize("engine", ["async", "sync", "host"])
async def test_a_nested_graph_that_returns_the_same_runs_every_round(tmp_path, engine) -> None:
    assert await start(engine, nested_lookup_graph(pauses=False), {"turn": 0}, tmp_path) == "completed"

    assert [f"look_up q{turn}" for turn in range(4)] == RAN


@pytest.mark.parametrize("engine", ["async", "host"])
async def test_a_nested_graph_that_returns_the_same_runs_after_every_answer(tmp_path, engine) -> None:
    statuses = [await start(engine, nested_lookup_graph(pauses=True), {"turn": 0}, tmp_path)]
    for turn in range(4):
        statuses.append(await pick_up(engine, nested_lookup_graph(pauses=True), tmp_path, {"question": f"q{turn}"}))

    assert statuses == ["paused"] * 4 + ["completed"]
    assert [f"look_up q{turn}" for turn in range(4)] == RAN


if __name__ == "__main__":
    asyncio.run(work(sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])))
