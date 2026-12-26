"""A value a graph binds is part of its definition, never an input of its run.

A mapped batch step inside a durable run checkpoints each item as a child run. The inner graph's own binds reach that
child as values (they are the GraphNode's parent-facing addresses); stored as inputs, a live part (a model client, an
opened corpus) refused every child ("cannot be stored by this checkpointer's serializer"), and its repr, which carries
an address, made each item's signature differ in the process that rebuilt the graph after a restart. Each child is now
rebuilt from its definition, as a top-level run is: the live part is checkpointable, and a restart over new live parts
restores the items that finished.
"""

from __future__ import annotations

import inspect
import warnings

import pytest

from hypergraph import AsyncRunner, Graph, SyncRunner, node
from hypergraph.checkpointers import SqliteCheckpointer
from hypergraph.graph.validation import GraphConfigError


class Live:
    """A live part, built anew by each process: no store can hold it."""

    def __init__(self, broken: tuple[str, ...] = ()) -> None:
        self.broken = broken
        self.calls: list[str] = []

    def __reduce__(self):  # noqa: ANN204
        raise TypeError("a live part cannot be stored")


@node(output_name="outcome")
async def answer(live: Live, query: str) -> str:
    live.calls.append(query)
    if query in live.broken:
        raise RuntimeError(f"the provider refused {query!r}")
    return f"answered {query}"


@node(output_name="filed")
def file_items(outcomes: list[str]) -> int:
    """The step after the batch: it reads every item's outcome."""
    return len(outcomes)


def evaluation(live: Live) -> Graph:
    """Questions answered as a batch step over a graph that binds a live part, then a step after the batch."""
    case = Graph([answer], name="case").bind(live=live)
    return Graph(
        [case.as_node(name="questions").map_over("query").rename_outputs(outcome="outcomes"), file_items],
        name="evaluation",
    )


@pytest.fixture
async def checkpointer(tmp_path):
    held = SqliteCheckpointer(str(tmp_path / "runs.db"))
    yield held
    await held.close()


async def test_a_batch_step_over_a_graph_holding_a_live_part_checkpoints_each_item(checkpointer) -> None:
    live = Live()
    result = await AsyncRunner(checkpointer=checkpointer).run(evaluation(live), {"query": ["a", "b"]}, workflow_id="eval")

    assert result["outcomes"] == ["answered a", "answered b"] and result["filed"] == 2
    children = {run.id: run for run in checkpointer.runs() if run.id.startswith("eval/questions/")}
    assert sorted(children) == ["eval/questions/0", "eval/questions/1"]
    assert all(run.status.value == "completed" for run in children.values())


async def test_a_restart_over_new_live_parts_restores_the_items_that_finished(checkpointer) -> None:
    runner = AsyncRunner(checkpointer=checkpointer)
    first = Live(broken=("b",))
    with pytest.raises(RuntimeError, match="refused 'b'"):
        await runner.run(evaluation(first), {"query": ["a", "b"]}, workflow_id="eval-restart")
    assert first.calls == ["a", "b"]

    # The process that takes the run over rebuilds the graph over its own live part.
    second = Live()
    result = await runner.run(evaluation(second), workflow_id="eval-restart")

    assert result["outcomes"] == ["answered a", "answered b"] and result["filed"] == 2
    assert second.calls == ["b"], "the item that finished before the restart ran again"


async def test_a_different_value_for_a_bound_name_is_still_an_input(checkpointer) -> None:
    """Only the graph's own object is its definition: a value handed in over a bind is an override, and is stored
    as an input like any other (so an unstorable one still refuses, by name)."""
    case = Graph([answer], name="case").bind(live=Live())
    with pytest.warns(UserWarning, match="overrides bound value for 'live'"), pytest.raises(TypeError, match="live"):
        await AsyncRunner(checkpointer=checkpointer).run(case, {"query": "a", "live": Live()}, workflow_id="override")


class Settings:
    """A plain object: it copies, but no JSON store can hold it."""

    tone = "plainly"


SETTINGS = Settings()


@node(output_name="outcome")
def reply(live: Live, query: str) -> str:
    live.calls.append(query)
    if query in live.broken:
        raise RuntimeError(f"the provider refused {query!r}")
    return f"answered {query}"


@node(output_name="outcome")
def reply_in_tone(query: str, settings: Settings = SETTINGS) -> str:
    return f"{settings.tone} answered {query}"


@node(output_name="outcome")
def reply_with_suffix(query: str, suffix: str) -> str:
    return f"answered {query}{suffix}"


def _child(name: str = "questions", **boundary):
    return Graph([reply], name="case").as_node(name=name, **boundary)


def bound_on_the_enclosing_graph(live: Live) -> Graph:
    return Graph([_child()], name="outer").bind(live=live)


def bound_two_levels_up(live: Live) -> Graph:
    return Graph([Graph([_child("inner")], name="middle").as_node(name="questions")], name="outer").bind(live=live)


def bound_on_the_middle_graph(live: Live) -> Graph:
    return Graph([Graph([_child("inner")], name="middle").bind(live=live).as_node(name="questions")], name="outer")


def bound_at_a_namespaced_address(live: Live) -> Graph:
    return Graph([_child(namespaced=True)], name="outer").bind({"questions.live": live})


def bound_under_a_new_name(live: Live) -> Graph:
    return Graph([_child().rename_inputs(live="client")], name="outer").bind(client=live)


@pytest.fixture(params=[SyncRunner, AsyncRunner])
def run(request, checkpointer):
    """Run one graph to its result, on either runner over the same store."""

    async def _run(graph: Graph, values: dict | None = None, *, workflow_id: str):
        result = request.param(checkpointer=checkpointer).run(graph, values or {}, workflow_id=workflow_id)
        return await result if inspect.isawaitable(result) else result

    return _run


@pytest.mark.parametrize(
    "build",
    [
        bound_on_the_enclosing_graph,
        bound_two_levels_up,
        bound_on_the_middle_graph,
        bound_at_a_namespaced_address,
        bound_under_a_new_name,
    ],
)
async def test_a_part_bound_on_any_enclosing_graph_is_never_a_childs_input(checkpointer, run, build) -> None:
    graph = build(Live())
    (query,) = graph.inputs.required

    result = await run(graph, {query: "a"}, workflow_id="eval")

    assert list(result.values.values()) == ["answered a"]
    children = [child.id for child in checkpointer.runs() if child.id.startswith("eval/")]
    assert children
    for child in children:
        assert await checkpointer.get_run_inputs(child) == {"query": "a"}


async def test_a_restart_hands_a_failed_child_the_new_enclosing_part(run) -> None:
    with pytest.raises(RuntimeError, match="refused 'a'"):
        await run(bound_two_levels_up(Live(broken=("a",))), {"query": "a"}, workflow_id="eval")

    second = Live()
    result = await run(bound_two_levels_up(second), workflow_id="eval")

    assert result["outcome"] == "answered a"
    assert second.calls == ["a"]


async def test_a_restart_over_a_new_enclosing_part_restores_the_items_that_finished(run) -> None:
    def batch(live: Live) -> Graph:
        return Graph([_child().map_over("query")], name="outer").bind(live=live)

    with pytest.raises(RuntimeError, match="refused 'b'"):
        await run(batch(Live(broken=("b",))), {"query": ["a", "b"]}, workflow_id="eval")

    second = Live()
    result = await run(batch(second), workflow_id="eval")

    assert result["outcome"] == ["answered a", "answered b"]
    assert second.calls == ["b"], "the item that finished before the restart ran again"


async def test_a_signature_default_is_never_a_childs_input(checkpointer, run) -> None:
    graph = Graph([Graph([reply_in_tone], name="case").as_node(name="questions")], name="outer")

    result = await run(graph, {"query": "a"}, workflow_id="eval")

    assert result["outcome"] == "plainly answered a"
    assert await checkpointer.get_run_inputs("eval/questions") == {"query": "a"}


async def test_a_run_value_over_an_enclosing_bind_is_still_a_childs_input(checkpointer, run) -> None:
    graph = Graph([Graph([reply_with_suffix], name="case").as_node(name="questions")], name="outer").bind(suffix="!")

    with pytest.warns(UserWarning, match="overrides bound value for 'suffix'"):
        result = await run(graph, {"query": "a", "suffix": "?"}, workflow_id="eval")

    assert result["outcome"] == "answered a?"
    assert await checkpointer.get_run_inputs("eval/questions") == {"query": "a", "suffix": "?"}


async def test_a_live_part_a_nested_graph_binds_is_lifted_not_bound_twice(checkpointer, run) -> None:
    def built(case: Graph) -> Graph:
        return Graph([Graph([case.as_node(name="inner")], name="middle").as_node(name="questions")], name="outer")

    owner = Graph([reply], name="case").bind(live=Live(broken=("a",)))
    with pytest.raises(GraphConfigError, match="GraphNode 'questions' already binds 'live'"):
        built(owner).bind(live=Live())

    live = Live()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = await run(built(owner.unbind("live")).bind(live=live), {"query": "a"}, workflow_id="eval")

    assert result["outcome"] == "answered a"
    assert live.calls == ["a"]
    for child in ("eval/questions", "eval/questions/inner"):
        assert await checkpointer.get_run_inputs(child) == {"query": "a"}
