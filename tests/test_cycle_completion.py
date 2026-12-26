"""When a loop is done: a routed pass that changes nothing leaves nothing to run.

A gate that says "again" re-runs its target once. What runs after that depends
on what the pass changed: a new value or an emit wakes its readers, an equal
value wakes nobody, and a loop with nothing left to run is complete. The runner
never calls that a failure, because it cannot tell a stalled agent from a fixed
point. A loop that must not stall says so itself (see "Preventing Infinite
Loops" in docs/03-patterns/03-agentic-loops.md).
"""

from __future__ import annotations

import inspect
from collections import Counter

import pytest

from hypergraph import END, AsyncRunner, Graph, InfiniteLoopError, RunStatus, SyncRunner, interrupt, node, route
from hypergraph.checkpointers import SqliteCheckpointer
from tests._interrupt_questions import StringQuestion

CALLS: Counter = Counter()


@pytest.fixture(autouse=True)
def _reset():
    CALLS.clear()


@pytest.fixture(params=[SyncRunner, AsyncRunner], ids=["sync", "async"])
def run(request):
    async def _run(graph: Graph, values: dict, **options):
        result = request.param().run(graph, values, **options)
        return await result if inspect.isawaitable(result) else result

    return _run


@node(output_name="draft")
def write(topic: str) -> str:
    CALLS["write"] += 1
    return f"about {topic}"


@node(output_name="score")
def score(draft: str) -> float:
    CALLS["score"] += 1
    return 0.1


@route(targets=["write", END])
def good_enough(score: float) -> str:
    CALLS["good_enough"] += 1
    return END if score >= 0.8 else "write"


@node(output_name="page")
def publish(draft: str, score: float) -> str:
    CALLS["publish"] += 1
    return f"{draft} ({score})"


async def test_a_routed_pass_with_an_equal_draft_completes_the_run(run) -> None:
    result = await run(Graph([write, score, good_enough, publish], entrypoint="write"), {"topic": "tea"})

    assert result.status is RunStatus.COMPLETED
    assert result["page"] == "about tea (0.1)"
    assert CALLS == {"write": 2, "score": 1, "good_enough": 1, "publish": 1}


def _guarded(drafts: dict[str, str]) -> Graph:
    """The documented guard: each pass hands on the draft it replaced, and the gate compares the two."""

    @node(output_name=("previous_draft", "draft"))
    def revise(draft: str) -> tuple[str, str]:
        CALLS["revise"] += 1
        return draft, drafts.get(draft, draft)

    @node(output_name="score", emit="graded")
    def grade(draft: str, previous_draft: str) -> float:
        return 0.9 if draft == "final" else 0.1

    @route(targets=["revise", END], wait_for="graded")
    def good_enough(score: float, draft: str, previous_draft: str) -> str:
        if score >= 0.8:
            return END
        if draft == previous_draft:
            raise ValueError("Refinement asked for another pass without changing the draft.")
        return "revise"

    return Graph([revise, grade, good_enough], entrypoint="revise")


async def test_the_documented_guard_fails_a_loop_that_stops_changing(run) -> None:
    with pytest.raises(ValueError, match="without changing the draft"):
        await run(_guarded({"first": "second"}), {"draft": "first"})

    assert CALLS["revise"] == 2


async def test_the_documented_guard_lets_a_loop_that_keeps_changing_reach_its_end(run) -> None:
    result = await run(_guarded({"first": "second", "second": "final"}), {"draft": "first"})

    assert result.status is RunStatus.COMPLETED
    assert (result["draft"], CALLS["revise"]) == ("final", 2)


async def test_a_loop_that_reaches_its_fixed_point_completes(run) -> None:
    @node(output_name="guess")
    def halve(guess: int) -> int:
        CALLS["halve"] += 1
        return guess // 2

    @route(targets=["halve", END])
    def again(guess: int) -> str:
        return "halve"

    result = await run(Graph([halve, again], entrypoint="halve"), {"guess": 5})

    assert result.status is RunStatus.COMPLETED
    assert (result["guess"], CALLS["halve"]) == (0, 4)


async def test_an_equal_draft_beside_an_attempt_counter_keeps_the_loop_going(run) -> None:
    @node(output_name=("draft", "attempts"))
    def attempt(topic: str, attempts: int) -> tuple[str, int]:
        CALLS["attempt"] += 1
        return f"about {topic}", attempts + 1

    @route(targets=["attempt", END])
    def tried_enough(draft: str, attempts: int) -> str:
        return END if attempts >= 3 else "attempt"

    result = await run(Graph([attempt, tried_enough], entrypoint="attempt"), {"topic": "tea", "attempts": 0})

    assert result.status is RunStatus.COMPLETED
    assert (result["draft"], CALLS["attempt"]) == ("about tea", 3)


def _send_with_an_equal_receipt():
    @node(output_name="receipt", emit="sent")
    def send(topic: str) -> str:
        CALLS["send"] += 1
        return "ok"

    return send


def _send_with_no_output():
    @node(emit="sent")
    def send(topic: str) -> None:
        CALLS["send"] += 1

    return send


@pytest.mark.parametrize("sender", [_send_with_an_equal_receipt, _send_with_no_output])
async def test_an_emit_keeps_the_loop_going_whatever_the_pass_returns(run, sender) -> None:
    @route(targets=["send", END], wait_for="sent")
    def sent_enough(topic: str) -> str:
        CALLS["sent_enough"] += 1
        return END if CALLS["send"] >= 3 else "send"

    result = await run(Graph([sender(), sent_enough], entrypoint="send"), {"topic": "tea"})

    assert result.status is RunStatus.COMPLETED
    assert CALLS == {"send": 3, "sent_enough": 3}


async def test_a_routed_node_with_no_output_runs_once_per_decision(run) -> None:
    @node
    def notify(topic: str) -> None:
        CALLS["notify"] += 1

    @route(targets=["notify", END])
    def worth_it(draft: str) -> str:
        CALLS["worth_it"] += 1
        return "notify"

    result = await run(Graph([write, worth_it, notify]), {"topic": "tea"})

    assert result.status is RunStatus.COMPLETED
    assert CALLS == {"write": 1, "worth_it": 1, "notify": 1}


async def test_one_loop_going_quiet_leaves_an_independent_loop_running(run) -> None:
    @node(output_name="count")
    def step(count: int) -> int:
        CALLS["step"] += 1
        return count + 1

    @route(targets=["step", END])
    def counted_enough(count: int) -> str:
        return END if count >= 6 else "step"

    graph = Graph([write, score, good_enough, step, counted_enough], entrypoint=["write", "step"])
    result = await run(graph, {"topic": "tea", "count": 0})

    assert result.status is RunStatus.COMPLETED
    assert (result["draft"], result["count"]) == ("about tea", 6)
    assert (CALLS["write"], CALLS["step"]) == (2, 6)


async def test_a_loop_that_keeps_changing_and_never_ends_hits_the_iteration_cap(run) -> None:
    @node(output_name="count")
    def step(count: int) -> int:
        return count + 1

    @route(targets=["step", END])
    def never_enough(count: int) -> str:
        return "step"

    with pytest.raises(InfiniteLoopError):
        await run(Graph([step, never_enough], entrypoint="step"), {"count": 0}, max_iterations=8)


@interrupt(answer_name="feedback")
def ask_editor() -> StringQuestion:
    return StringQuestion(prompt="What should change?")


@node(output_name="notes")
def take_note(notes: list, feedback: str) -> list:
    return [*notes, feedback]


@node(output_name="draft")
def redraft(notes: list) -> str:
    CALLS["redraft"] += 1
    return "the same draft"


@route(targets=["ask_editor", END])
def reviewed_enough(draft: str, notes: list, rounds: int) -> str:
    return END if len(notes) >= rounds else "ask_editor"


@pytest.mark.parametrize("answers", [["shorter", "warmer", "done"], ["again", "again", "again"]], ids=["new-answers", "equal-answers"])
async def test_a_pause_in_a_loop_with_an_equal_draft_is_a_pause_until_the_loop_ends(tmp_path, answers) -> None:
    checkpointer = SqliteCheckpointer(str(tmp_path / "runs.db"))
    graph = Graph([ask_editor, take_note, redraft, reviewed_enough], name="review", entrypoint="take_note").bind(notes=[], rounds=3)
    try:
        runner = AsyncRunner(checkpointer=checkpointer)
        results = [await runner.run(graph, {"feedback": answer}, workflow_id="review") for answer in answers]

        assert [result.paused for result in results] == [True, True, False]
        assert results[-1].status is RunStatus.COMPLETED
        assert results[-1]["notes"] == answers
        assert CALLS["redraft"] == 3
    finally:
        await checkpointer.close()
