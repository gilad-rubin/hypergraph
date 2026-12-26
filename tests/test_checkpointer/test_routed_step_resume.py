"""A step a gate chose, once saved, does not run again when its run is picked up.

Each case runs in its own process against one SQLite file. The first process ends in a real death
(``os._exit`` inside a later step) or in a pause; the second one picks the run up under the same workflow id.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hypergraph import AsyncRunner, Graph, RunHome, SyncRunner, ifelse, interrupt, node, route, serve
from hypergraph.checkpointers import SqliteCheckpointer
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


if __name__ == "__main__":
    asyncio.run(work(sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])))
