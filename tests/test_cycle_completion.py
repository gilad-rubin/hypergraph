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

from hypergraph import END, AsyncRunner, Graph, InfiniteLoopError, RunStatus, SyncRunner, ifelse, interrupt, node, route
from hypergraph.checkpointers import MemoryCheckpointer, SqliteCheckpointer
from tests._interrupt_questions import StringQuestion

CALLS: Counter = Counter()
KEPT: list[str] = []


@pytest.fixture(autouse=True)
def _reset():
    CALLS.clear()
    KEPT.clear()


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


async def test_a_pause_in_a_loop_with_an_equal_draft_is_a_pause_until_the_loop_ends(tmp_path) -> None:
    answers = ["shorter", "warmer", "done"]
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


ANSWERS = {
    "each-different": ["shorter", "warmer", "done"],
    "all-equal": ["again", "again", "again"],
    "last-two-equal": ["shorter", "again", "again"],
    "an-earlier-one-returns": ["shorter", "warmer", "done", "warmer"],
}


@pytest.fixture(params=["sqlite", "memory"])
async def checkpointer(request, tmp_path):
    if request.param == "memory":
        yield MemoryCheckpointer()
        return
    durable = SqliteCheckpointer(str(tmp_path / "runs.db"))
    yield durable
    await durable.close()


@pytest.fixture(params=ANSWERS.values(), ids=ANSWERS.keys())
def answers(request) -> list[str]:
    return request.param


@route(targets=["editor", END])
def edited_enough(draft: str, notes: list, rounds: int) -> str:
    return END if len(notes) >= rounds else "editor"


@node(output_name="notes")
def keep_note(feedback: str) -> list:
    KEPT.append(feedback)
    return list(KEPT)


def _review_loop(rounds: int, entrypoint: str) -> Graph:
    return Graph([ask_editor, keep_note, redraft, reviewed_enough], name="review", entrypoint=entrypoint).bind(rounds=rounds)


def _nested(graph: Graph, depth: int, name: str) -> Graph:
    for _ in range(depth):
        graph = Graph([graph.as_node(name=name)], name=name, entrypoint=name)
    return graph


async def _run_with_answers(graph: Graph, checkpointer, answers: list[str], first: dict | None = None) -> list:
    """Start the run, then hand each pause the next answer."""
    runner = AsyncRunner(checkpointer=checkpointer)
    results = [await runner.run(graph, first or {}, workflow_id="review")]
    for answer in answers:
        assert results[-1].paused, f"the run ended before the answer {answer!r}: notes={results[-1].values.get('notes')}"
        results.append(await runner.run(graph, {results[-1].pause.response_key: answer}, workflow_id="review"))
    return results


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "nested", "nested-twice"])
async def test_a_loop_takes_every_answer_whatever_the_last_one_was(checkpointer, answers, depth) -> None:
    graph = _nested(_review_loop(len(answers), "ask_editor"), depth, "review")

    results = await _run_with_answers(graph, checkpointer, answers)

    assert [result.paused for result in results] == [True] * len(answers) + [False]
    assert results[-1].status is RunStatus.COMPLETED
    assert results[-1]["notes"] == answers


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "nested", "nested-twice"])
async def test_a_loop_takes_an_answer_equal_to_the_value_it_started_from(checkpointer, answers, depth) -> None:
    graph = _nested(_review_loop(len(answers), "keep_note"), depth, "review")

    results = await _run_with_answers(graph, checkpointer, answers[1:], first={"feedback": answers[0]})

    assert [result.paused for result in results] == [True] * (len(answers) - 1) + [False]
    assert results[-1]["notes"] == answers


@pytest.mark.parametrize("depth", [1, 2], ids=["nested", "nested-twice"])
async def test_a_loop_around_a_nested_question_takes_every_answer(checkpointer, answers, depth) -> None:
    editor = _nested(Graph([ask_editor], name="editor"), depth - 1, "editor").as_node(name="editor")
    graph = Graph([editor, keep_note, redraft, edited_enough], name="review", entrypoint="editor").bind(rounds=len(answers))

    results = await _run_with_answers(graph, checkpointer, answers)

    assert [result.paused for result in results] == [True] * len(answers) + [False]
    assert results[-1]["notes"] == answers


async def test_a_nested_graph_with_two_questions_reports_both_answers(checkpointer) -> None:
    @interrupt(answer_name="tone")
    def ask_tone() -> StringQuestion:
        return StringQuestion(prompt="Which tone?")

    @interrupt(answer_name="length")
    def ask_length(tone: str) -> StringQuestion:
        return StringQuestion(prompt=f"How long, if {tone}?")

    editor = Graph([ask_tone, ask_length], name="editor").as_node()
    keep_tone = keep_note.rename_inputs(feedback="tone")
    graph = Graph([editor, keep_tone, redraft, edited_enough], name="review", entrypoint="editor").bind(rounds=2)

    results = await _run_with_answers(graph, checkpointer, ["warm", "short", "warm", "long"])

    assert [result.paused for result in results] == [True, True, True, True, False]
    assert (results[-1]["notes"], results[-1]["length"]) == (["warm", "warm"], "long")


@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
async def test_an_answer_sent_again_beside_the_next_one_is_not_a_second_answer(checkpointer, nested) -> None:
    @interrupt(answer_name="tone")
    def ask_tone() -> StringQuestion:
        return StringQuestion(prompt="Which tone?")

    @interrupt(answer_name="length")
    def ask_length(tone: str) -> StringQuestion:
        return StringQuestion(prompt=f"How long, if {tone}?")

    @node(output_name="brief")
    def write_brief(tone: str, length: str) -> str:
        CALLS["write_brief"] += 1
        return f"{tone} and {length}"

    questions = [Graph([ask_tone, ask_length], name="editor").as_node()] if nested else [ask_tone, ask_length]
    graph = Graph([*questions, write_brief], name="brief")
    runner = AsyncRunner(checkpointer=checkpointer)

    await runner.run(graph, {}, workflow_id="brief")
    await runner.run(graph, {"tone": "warm"}, workflow_id="brief")
    result = await runner.run(graph, {"tone": "warm", "length": "short"}, workflow_id="brief")

    assert result.status is RunStatus.COMPLETED
    assert result["brief"] == "warm and short"
    assert CALLS["write_brief"] == 1


@node(output_name="messages")
def add_user_message(messages: list, user_input: str) -> list:
    CALLS["add_user_message"] += 1
    return [*messages, user_input]


@node(output_name="reply")
def llm_reply(messages: list, crash_on_call: int) -> str:
    CALLS["llm_reply"] += 1
    if CALLS["llm_reply"] == crash_on_call:
        raise RuntimeError("the model is down")
    return f"reply {CALLS['llm_reply']}"


@node(output_name="messages")
def add_reply(messages: list, reply: str) -> list:
    return [*messages, reply]


@interrupt(answer_name="user_input")
def wait_for_user(messages: list) -> StringQuestion:
    return StringQuestion(prompt=f"What next, after {len(messages)} messages?")


@route(targets=["wait_for_user", END])
def should_continue(messages: list) -> str:
    return END if len(messages) >= 10 else "wait_for_user"


def _chat(crash_on_call: int = 0) -> Graph:
    """The shape of examples/chat_app.py: the first message starts the loop, every later one answers its question."""
    return Graph(
        [wait_for_user, add_user_message, llm_reply, add_reply, should_continue],
        edges=[(add_user_message, llm_reply), (llm_reply, add_reply), (add_reply, should_continue)],
        name="chat",
        shared=["messages"],
        entrypoint="add_user_message",
    ).bind(messages=[], crash_on_call=crash_on_call)


@pytest.mark.parametrize("saved", [False, True], ids=["no-checkpointer", "checkpointer"])
@pytest.mark.parametrize("depth", [0, 1], ids=["root", "nested"])
async def test_a_chat_answers_its_first_message_once(saved, depth) -> None:
    runner = AsyncRunner(checkpointer=MemoryCheckpointer()) if saved else AsyncRunner()

    result = await runner.run(_nested(_chat(), depth, "chat"), {"user_input": "hello"})

    assert result.status is (RunStatus.PAUSED if saved else RunStatus.COMPLETED)
    assert CALLS["llm_reply"] == 1
    if depth == 0:
        assert result["messages"] == ["hello", "reply 1"]


@pytest.mark.parametrize("saved", [False, True], ids=["no-checkpointer", "checkpointer"])
async def test_a_step_before_a_nested_chat_reads_the_first_message_once(saved) -> None:
    @node(output_name="topic")
    def classify(user_input: str) -> str:
        CALLS["classify"] += 1
        return f"about {user_input}"

    runner = AsyncRunner(checkpointer=MemoryCheckpointer()) if saved else AsyncRunner()
    graph = Graph([classify, _chat().as_node()], edges=[("classify", "chat")], name="support")

    result = await runner.run(graph, {"user_input": "hello"})

    assert result.status is (RunStatus.PAUSED if saved else RunStatus.COMPLETED)
    assert (CALLS["classify"], CALLS["add_user_message"], CALLS["llm_reply"]) == (1, 1, 1)


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "nested", "nested-twice"])
async def test_a_value_the_loop_started_from_is_processed_once(depth) -> None:
    result = await AsyncRunner().run(_nested(_review_loop(3, "keep_note"), depth, "review"), {"feedback": "again"})

    assert result.status is RunStatus.COMPLETED
    assert KEPT == ["again"]


@pytest.mark.parametrize(
    ("entrypoint", "status"),
    [("keep_note", RunStatus.COMPLETED), (["editor", "keep_note"], RunStatus.PAUSED)],
    ids=["read-first", "read-beside-the-question"],
)
@pytest.mark.parametrize("depth", [1, 2], ids=["nested", "nested-twice"])
async def test_a_value_a_loop_around_a_nested_question_started_from_is_processed_once(depth, entrypoint, status) -> None:
    editor = _nested(Graph([ask_editor], name="editor"), depth - 1, "editor").as_node(name="editor")
    graph = Graph([editor, keep_note, redraft, edited_enough], name="review", entrypoint=entrypoint).bind(rounds=3)

    result = await AsyncRunner().run(graph, {"feedback": "again"})

    assert result.status is status
    assert KEPT == ["again"]


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "nested", "nested-twice"])
@pytest.mark.parametrize("rounds", [1, 2])
async def test_an_answer_given_up_front_that_no_node_has_read_skips_the_question_once(depth, rounds) -> None:
    result = await AsyncRunner().run(_nested(_review_loop(rounds, "ask_editor"), depth, "review"), {"feedback": "again"})

    assert result.paused is (rounds > 1)
    assert KEPT == ["again"]


@pytest.mark.parametrize("nested", [False, True], ids=["root", "nested"])
async def test_an_answer_given_up_front_skips_a_question_whose_draft_already_read_it(nested) -> None:
    @node(output_name="draft")
    def write_for(topic: str, decision: str) -> str:
        CALLS["write_for"] += 1
        return f"{topic}, hoping for {decision}"

    @interrupt(answer_name="decision")
    def approve(draft: str) -> StringQuestion:
        return StringQuestion(prompt=f"Send {draft}?")

    @node(output_name="sent")
    def send(draft: str, decision: str) -> str:
        CALLS["send"] += 1
        return f"{draft}: {decision}"

    question = Graph([approve], name="approval").as_node() if nested else approve
    graph = Graph([write_for, question, send], edges=[(write_for, question), (write_for, send), (question, send)], name="release")

    result = await AsyncRunner().run(graph, {"topic": "tea", "decision": "yes"})

    assert result.status is RunStatus.COMPLETED
    assert result["sent"] == "tea, hoping for yes: yes"
    assert (CALLS["write_for"], CALLS["send"]) == (1, 1)


@node(output_name="draft")
def redraft_after_a_crash(notes: list) -> str:
    CALLS["redraft"] += 1
    if CALLS["redraft"] == 1:
        raise RuntimeError("the editor is down")
    return "the same draft"


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "nested", "nested-twice"])
async def test_an_answer_sent_again_after_a_crash_is_read_once(checkpointer, depth) -> None:
    loop = Graph([ask_editor, keep_note, redraft_after_a_crash, reviewed_enough], name="review", entrypoint="ask_editor").bind(rounds=2)
    graph = _nested(loop, depth, "review")
    runner = AsyncRunner(checkpointer=checkpointer)

    assert (await runner.run(graph, {}, workflow_id="review")).paused
    with pytest.raises(RuntimeError, match="the editor is down"):
        await runner.run(graph, {"feedback": "again"}, workflow_id="review")
    await runner.run(graph, {"feedback": "again"}, workflow_id="review")

    assert CALLS["redraft"] == 2
    assert KEPT == ["again"]


@pytest.mark.parametrize("depth", [1, 2], ids=["nested", "nested-twice"])
async def test_a_nested_question_whose_answer_is_sent_again_after_a_crash_asks_for_the_next_one(checkpointer, depth) -> None:
    editor = _nested(Graph([ask_editor], name="editor"), depth - 1, "editor").as_node(name="editor")
    graph = Graph([editor, keep_note, redraft_after_a_crash, edited_enough], name="review", entrypoint="editor").bind(rounds=2)
    runner = AsyncRunner(checkpointer=checkpointer)

    assert (await runner.run(graph, {}, workflow_id="review")).paused
    with pytest.raises(RuntimeError, match="the editor is down"):
        await runner.run(graph, {"feedback": "again"}, workflow_id="review")
    result = await runner.run(graph, {"feedback": "again"}, workflow_id="review")

    assert result.paused
    assert KEPT == ["again"]


@pytest.mark.parametrize("depth", [0, 1], ids=["root", "nested"])
@pytest.mark.parametrize("crash_on_call", [2, 3])
async def test_a_chat_message_sent_again_after_a_crash_is_read_once(checkpointer, depth, crash_on_call) -> None:
    graph = _nested(_chat(crash_on_call), depth, "chat")
    runner = AsyncRunner(checkpointer=checkpointer)

    for _ in range(crash_on_call - 1):
        assert (await runner.run(graph, {"user_input": "hello"}, workflow_id="chat")).paused
    with pytest.raises(RuntimeError, match="the model is down"):
        await runner.run(graph, {"user_input": "hello"}, workflow_id="chat")
    await runner.run(graph, {"user_input": "hello"}, workflow_id="chat")

    assert CALLS["llm_reply"] == crash_on_call + 1
    assert CALLS["add_user_message"] == crash_on_call


async def test_a_nested_graph_that_fails_after_an_equal_answer_still_moves_the_loop_on(checkpointer) -> None:
    @node(output_name="polished")
    def polish(feedback: str) -> str:
        CALLS["polish"] += 1
        if CALLS["polish"] == 2:
            raise RuntimeError("polish is down")
        return f"{feedback}, politely"

    editor = Graph([ask_editor, polish], name="editor").as_node()
    graph = Graph([editor, keep_note, redraft, edited_enough], name="review", entrypoint="editor").bind(rounds=2)
    runner = AsyncRunner(checkpointer=checkpointer)

    await _run_with_answers(graph, checkpointer, ["again"])
    with pytest.raises(RuntimeError, match="polish is down"):
        await runner.run(graph, {"feedback": "again"}, workflow_id="review")
    result = await runner.run(graph, {}, workflow_id="review")

    assert result.status is RunStatus.COMPLETED
    assert result["notes"] == ["again", "again"]


@pytest.mark.parametrize("lineage", ["fork_from", "retry_from"])
@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "nested", "nested-twice"])
async def test_a_copy_of_a_paused_loop_takes_an_equal_answer(checkpointer, depth, lineage) -> None:
    graph = _nested(_review_loop(2, "ask_editor"), depth, "review")
    assert (await _run_with_answers(graph, checkpointer, ["again"]))[-1].paused

    result = await AsyncRunner(checkpointer=checkpointer).run(graph, {"feedback": "again"}, workflow_id="copy", **{lineage: "review"})

    assert result.status is RunStatus.COMPLETED
    assert result["notes"] == ["again", "again"]


@pytest.mark.parametrize("saved", [False, True], ids=["no-checkpointer", "checkpointer"])
async def test_an_equal_value_no_one_answered_still_leaves_the_loop_quiet(saved) -> None:
    @ifelse(when_true="ask_editor", when_false="approve")
    def needs_an_editor(draft: str) -> bool:
        return "editor" in draft

    @node(output_name="feedback")
    def approve(draft: str) -> str:
        CALLS["approve"] += 1
        return "fine"

    editor = Graph([needs_an_editor, ask_editor, approve], name="editor").as_node()
    graph = Graph([editor, keep_note, redraft, edited_enough], name="review", entrypoint="editor").bind(rounds=3)

    runner = AsyncRunner(checkpointer=MemoryCheckpointer()) if saved else AsyncRunner()
    result = await runner.run(graph, {"draft": "a first draft"})

    assert result.status is RunStatus.COMPLETED
    assert result["notes"] == ["fine"]
    assert CALLS["approve"] == 2
