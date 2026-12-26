"""A graph can hold the list its map spreads: ``graph.bind(question=[...])``, then ``map_over="question"``.

A run drops the values a graph binds itself, because they are its definition.
A mapped list is different: each item gets its own value of it, so the list is
an input of the map wherever it comes from. Dropped with the rest, it left the
map with a bare ``KeyError``.
"""

from __future__ import annotations

import inspect
import warnings

import pytest

from hypergraph import AsyncRunner, Graph, SyncRunner, node
from hypergraph.checkpointers import SqliteCheckpointer
from hypergraph.runners._shared.map_resume import MAP_SIGNATURE_CONFIG_KEY, compute_map_item_signature


@node(output_name="answer")
def answer(question: str, tone: str = "plain") -> str:
    return f"{tone}:{question}"


@node(output_name="size")
def note_and_size(question: str, seen: list) -> int:
    seen.append(question)
    return len(seen)


@pytest.fixture(params=[SyncRunner, AsyncRunner], ids=["sync", "async"])
def runner(request):
    return request.param()


@pytest.fixture(params=["map", "map_iter"])
def spread(request, runner):
    """Map a graph on either runner, buffered or streamed, to its results in item order."""

    async def _spread(graph: Graph, values: dict | None = None, **options):
        started = getattr(runner, request.param)(graph, values, **options)
        if request.param == "map":
            return list(await started if inspect.isawaitable(started) else started)
        pairs = [pair async for pair in started] if hasattr(started, "__aiter__") else list(started)
        return [result for _, result in sorted(pairs, key=lambda pair: pair[0])]

    return _spread


async def _run(runner, graph: Graph, values: dict | None = None, **options):
    result = runner.run(graph, values, **options)
    return await result if inspect.isawaitable(result) else result


def _answers(results) -> list[str]:
    return [result["answer"] for result in results]


def _user_warnings(caught) -> list[str]:
    return [str(warning.message) for warning in caught if warning.category is UserWarning]


@pytest.mark.parametrize("map_over", ["question", ["question"]])
async def test_an_omitted_bound_list_is_spread(spread, map_over) -> None:
    graph = Graph([answer]).bind(question=["a", "b"])

    assert _answers(await spread(graph, map_over=map_over)) == ["plain:a", "plain:b"]


async def test_the_bound_list_handed_back_in_is_spread_quietly(spread) -> None:
    questions = ["a", "b"]
    graph = Graph([answer]).bind(question=questions)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        results = await spread(graph, {"question": questions}, map_over="question")

    assert _answers(results) == ["plain:a", "plain:b"]


@pytest.mark.parametrize("override", [["a", "b"], ["c", "d", "e"]], ids=["equal-copy", "distinct"])
async def test_another_list_overrides_the_bound_one_and_says_so_once(spread, override) -> None:
    graph = Graph([answer]).bind(question=["a", "b"])

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        results = await spread(graph, {"question": override}, map_over="question")

    assert _answers(results) == [f"plain:{item}" for item in override]
    (message,) = _user_warnings(caught)
    assert "overrides bound value for 'question'" in message


async def test_a_broadcast_override_says_so_once_not_per_item(spread) -> None:
    graph = Graph([answer]).bind(question=["a", "b", "c"], tone="kind")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        results = await spread(graph, {"tone": "blunt"}, map_over="question")

    assert _answers(results) == ["blunt:a", "blunt:b", "blunt:c"]
    (message,) = _user_warnings(caught)
    assert "overrides bound value for 'tone'" in message


async def test_an_empty_bound_list_spreads_to_no_items(spread) -> None:
    assert await spread(Graph([answer]).bind(question=[]), map_over="question") == []


async def test_bound_and_given_lists_zip_and_multiply(spread) -> None:
    graph = Graph([answer]).bind(question=["a", "b"])
    options = {"map_over": ["question", "tone"]}

    zipped = await spread(graph, {"tone": ["x", "y"]}, **options)
    product = await spread(graph, {"tone": ["x", "y", "z"]}, map_mode="product", **options)

    assert _answers(zipped) == ["x:a", "y:b"]
    assert _answers(product) == ["x:a", "y:a", "z:a", "x:b", "y:b", "z:b"]
    with pytest.raises(ValueError, match="equal lengths in zip mode"):
        await spread(graph, {"tone": ["x"]}, **options)


async def test_a_bound_list_that_is_not_mapped_reaches_every_item_whole(spread) -> None:
    seen: list = ["earlier"]
    results = await spread(Graph([note_and_size]).bind(seen=seen), {"question": ["a", "b"]}, map_over="question")

    assert sorted(result["size"] for result in results) == [2, 3]
    assert sorted(seen) == ["a", "b", "earlier"]


async def test_a_mapped_input_nobody_supplies_is_still_an_error(spread) -> None:
    with pytest.raises(KeyError, match="question"):
        await spread(Graph([answer]).bind(tone="kind"), map_over="question")


@pytest.mark.parametrize(
    "mapped",
    [
        pytest.param(lambda child: child.map_over("question"), id="flat"),
        pytest.param(lambda child: child.rename_inputs(question="who").map_over("who"), id="renamed-then-mapped"),
        pytest.param(lambda child: child.map_over("question").rename_inputs(question="who"), id="mapped-then-renamed"),
    ],
)
async def test_a_mapped_graphnode_spreads_the_list_its_own_graph_binds(runner, mapped) -> None:
    child = Graph([answer], name="case").bind(question=["a", "b"]).as_node()

    assert (await _run(runner, Graph([mapped(child)], name="outer")))["answer"] == ["plain:a", "plain:b"]


async def test_a_namespaced_mapped_graphnode_spreads_the_list_its_own_graph_binds(runner) -> None:
    child = Graph([answer], name="case").bind(question=["a", "b"]).as_node(namespaced=True).map_over("question")

    assert (await _run(runner, Graph([child], name="outer")))["case.answer"] == ["plain:a", "plain:b"]


async def test_a_map_of_a_graph_reaches_a_list_bound_below_it(spread) -> None:
    child = Graph([answer], name="case").bind(question=["a", "b"]).as_node()

    assert _answers(await spread(Graph([child], name="outer"), map_over="question")) == ["plain:a", "plain:b"]


async def test_a_bound_list_spreads_over_cloned_broadcast_values(spread) -> None:
    seen: list = []
    graph = Graph([note_and_size]).bind(question=["a", "b"])

    results = await spread(graph, {"seen": seen}, map_over="question", clone=True)

    assert [result["size"] for result in results] == [1, 1]
    assert seen == [] and graph.inputs.bound == {"question": ["a", "b"]}


async def test_a_run_that_is_no_map_still_gets_the_whole_list(runner) -> None:
    graph = Graph([answer]).bind(question=["a", "b"])

    assert (await _run(runner, graph))["answer"] == "plain:['a', 'b']"


class Client:
    """A live part every item shares: no store can hold it."""

    def __init__(self, broken: tuple[str, ...] = ()) -> None:
        self.broken = broken
        self.calls: list[str] = []

    def __reduce__(self):  # noqa: ANN204
        raise TypeError("a live client cannot be stored")


@node(output_name="answer")
def ask(client: Client, question: str) -> str:
    client.calls.append(question)
    if question in client.broken:
        raise RuntimeError(f"the provider refused {question!r}")
    return f"answered {question}"


@pytest.mark.parametrize("runner_type", [SyncRunner, AsyncRunner])
async def test_a_restarted_map_of_a_bound_list_reuses_the_items_that_finished(tmp_path, runner_type) -> None:
    checkpointer = SqliteCheckpointer(str(tmp_path / "runs.db"))
    options = {"map_over": "question", "workflow_id": "eval"}
    if runner_type is AsyncRunner:
        options["max_concurrency"] = 1

    async def batch(client: Client):
        graph = Graph([ask], name="case").bind(client=client, question=["a", "b"])
        result = runner_type(checkpointer=checkpointer).map(graph, **options)
        return await result if inspect.isawaitable(result) else result

    try:
        with pytest.raises(RuntimeError, match="refused 'b'"):
            await batch(Client(broken=("b",)))
        restarted = Client()
        results = await batch(restarted)

        assert results["answer"] == ["answered a", "answered b"]
        assert restarted.calls == ["b"], "the item that finished before the restart ran again"
        assert await checkpointer.get_run_inputs("eval/0") == {"question": "a"}
        signature = checkpointer.get_run("eval/0").config[MAP_SIGNATURE_CONFIG_KEY]
        assert signature == compute_map_item_signature({"question": "a"}, ["question"], "zip")
    finally:
        await checkpointer.close()
