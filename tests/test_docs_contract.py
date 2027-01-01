"""Static documentation contract checks for public API drift."""

from __future__ import annotations

import ast
import inspect
import re
from collections import Counter
from functools import cache
from pathlib import Path
from typing import get_args, get_type_hints

from markdown_it import MarkdownIt

from hypergraph import (
    AsyncHandle,
    AsyncRunner,
    DaftRunner,
    FailureEvidence,
    Graph,
    InterruptNode,
    MapResult,
    PauseInfo,
    RunResult,
    SyncHandle,
    SyncRunner,
    WorkflowStoppedError,
    interrupt,
)
from hypergraph.checkpointers import (
    BoundaryState,
    Checkpointer,
    MemoryCheckpointer,
    NodeBoundary,
    PendingNode,
    Run,
    SqliteCheckpointer,
    SqliteRunInspector,
    node_address,
)
from hypergraph.events import RunEndEvent
from hypergraph.materialization import (
    ChangeReason,
    ColumnChange,
    ErroredRow,
    HyperTable,
    LanceDBStore,
    MaterializationBranch,
    MaterializedArtifact,
    PartialRow,
    RowReceipt,
    RowStatus,
    RowVersion,
    SqliteTableStore,
    TableReceipt,
    WaitingRow,
    WriteOutcome,
)
from hypergraph.runners._shared.results import NodeRecord

ROOT = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (ROOT / path).read_text()


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    next_heading = text.find("\n##", start + len(heading))
    if next_heading == -1:
        return text[start:]
    return text[start:next_heading]


def _scoped_section(text: str, heading: str) -> str:
    """Return one Markdown heading through the next heading at the same level."""
    start = text.index(heading)
    level = heading.split(maxsplit=1)[0]
    next_heading = text.find(f"\n{level} ", start + len(heading))
    if next_heading == -1:
        return text[start:]
    return text[start:next_heading]


def _function_def(path: str, name: str) -> ast.FunctionDef:
    tree = ast.parse(_read(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"Could not find function {name!r} in {path}")


def _documented_function_defs(section: str) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    code = section.split("```python\n", maxsplit=1)[1].split("\n```", maxsplit=1)[0]
    tree = ast.parse(code)
    return {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _hypergraph_all() -> tuple[str, ...]:
    """Root exports, as a tuple (kept out of the assertion for readability)."""
    import hypergraph

    return tuple(hypergraph.__all__)


def _parameter_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    arguments = function.args
    names = [
        *(argument.arg for argument in arguments.posonlyargs),
        *(argument.arg for argument in arguments.args),
        *(argument.arg for argument in arguments.kwonlyargs),
    ]
    if arguments.vararg is not None:
        names.append(arguments.vararg.arg)
    if arguments.kwarg is not None:
        names.append(arguments.kwarg.arg)
    return tuple(names)


@cache
def _anchors_and_links(page: Path) -> tuple[set[str], list[str]]:
    anchors, links, slugs = set(), [], Counter()
    tokens = MarkdownIt().parse(page.read_text(encoding="utf-8"))
    for opening, token in zip(tokens, tokens[1:], strict=False):
        children = token.children or []
        links += [child.attrs["href"] for child in children if child.type == "link_open"]
        html = "".join(part.content for part in (token, *children) if part.type.startswith("html"))
        anchors.update(re.findall(r'\bid="([^"]+)"', html))
        if opening.type == "heading_open":
            text = "".join(child.content for child in children if child.type in ("text", "code_inline"))
            slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
            anchors.add(f"{slug}-{slugs[slug]}" if slugs[slug] else slug)
            slugs[slug] += 1
    return anchors, links


def test_relative_doc_links_target_existing_anchors() -> None:
    broken = []
    for page in (ROOT / "README.md", *(ROOT / "docs").rglob("*.md")):
        for link in _anchors_and_links(page)[1]:
            path, _, anchor = link.partition("#")
            target = (page.parent / path).resolve() if path else page
            if anchor and "://" not in path and target.suffix == ".md" and not (target.is_file() and anchor in _anchors_and_links(target)[0]):
                broken.append(f"{page.relative_to(ROOT)}: {link}")
    assert not broken, "\n".join(broken)


def test_no_changelog_release_repeats_a_section_heading() -> None:
    for release in _read("docs/changelog.md").split("\n## ")[1:]:
        title, *lines = release.splitlines()
        headings = [line for line in lines if line.startswith("### ")]
        repeated = sorted({heading for heading in headings if headings.count(heading) > 1})
        assert not repeated, f"{title}: merge the repeated sections {repeated}"


def test_public_docs_track_current_api_contracts() -> None:
    runners = _read("docs/06-api-reference/runners.md")
    graph_api = _read("docs/06-api-reference/graph.md")
    events = _read("docs/06-api-reference/events.md")
    visualize = _read("docs/05-how-to/visualize-graphs.md")

    assert inspect.signature(Graph.visualize).parameters["show_types"].default is True
    graph_visualize = _section(graph_api, "### `visualize(")
    assert "show_types=True" in graph_visualize
    assert "Default: True" in graph_visualize
    assert "show_types=True" in visualize
    assert "Dagre" in visualize
    assert "Kiwi" not in visualize
    assert "Dagre" in inspect.getdoc(Graph.visualize)
    assert "Kiwi" not in inspect.getdoc(Graph.visualize)

    # `fit` opens readable by default; the docs name both modes and the `.png` picture.
    assert inspect.signature(Graph.visualize).parameters["fit"].default == "readable"
    assert 'fit="readable"' in graph_visualize
    assert '"whole"' in graph_visualize and ".png" in graph_visualize
    assert 'fit="whole"' in visualize and ".png" in visualize

    # `simplify` must stay on by default and stay identical across the
    # interactive widget and the Mermaid exporter — a diagram and its text
    # export disagreeing about which edges exist is the drift to catch.
    assert inspect.signature(Graph.visualize).parameters["simplify"].default is True
    assert inspect.signature(Graph.to_mermaid).parameters["simplify"].default is True
    assert "simplify=True" in graph_visualize
    assert "simplify=True" in visualize
    assert "simplify" in _section(visualize, "## Mermaid Text Diagrams")

    # Inputs are hidden by default and revealed on demand; bound inputs are
    # included (#595, D56). The one resolver decides both `None` defaults.
    from hypergraph.viz.widget import _resolve_input_visibility

    assert inspect.signature(Graph.visualize).parameters["show_inputs"].default is None
    assert inspect.signature(Graph.visualize).parameters["show_bounded_inputs"].default is None
    assert _resolve_input_visibility(None, None, None) == (False, True)
    assert "show_inputs=None, show_bounded_inputs=None" in graph_visualize
    parameters = _scoped_section(visualize, "## Parameters").split("```")[1]
    assert "show_inputs=False," in parameters
    assert "show_bounded_inputs=True," in parameters
    assert "raw ← fetch" in _scoped_section(visualize, "### Inputs on demand")

    assert tuple(inspect.signature(Graph.as_node).parameters) == (
        "self",
        "name",
        "namespaced",
        "runner",
        "complete_on_stop",
    )
    graph_as_node = _section(graph_api, "### `as_node(")
    assert "runner=None" in graph_as_node
    assert "complete_on_stop=False" in graph_as_node
    assert "with_runner" in runners
    assert "inherits the parent runner" in runners
    assert "DaftRunner" in runners and "does not support runner overrides" in runners

    map_dataframe = _section(runners, "### map_dataframe()")
    map_dataframe_def = _function_def("src/hypergraph/runners/daft/runner.py", "map_dataframe")
    map_dataframe_args = {arg.arg for arg in (map_dataframe_def.args.args + map_dataframe_def.args.kwonlyargs)}
    assert {"select", "on_missing", "error_handling"} - map_dataframe_args == {
        "select",
        "on_missing",
        "error_handling",
    }
    assert ") -> DataFrame" in map_dataframe
    # No runtime select parameter — output scope comes from graph.select(...),
    # which map_dataframe honors by projecting output columns (D15 / #143).
    assert "select=" not in map_dataframe
    assert "graph.select" in map_dataframe
    assert "on_missing" not in map_dataframe
    assert "error_handling" not in map_dataframe
    assert "MapResult" not in map_dataframe

    assert 'PARTIAL = "partial"' in runners
    assert 'STOPPED = "stopped"' in runners
    assert "PARTIAL` when some items completed and some failed" in runners
    assert "FAILED` when at least one item failed and none completed" in runners
    assert "STOPPED` if any item stopped" in runners

    value_resolution = _section(runners, "### Value Resolution Order")
    assert "Strict resume" in value_resolution
    assert "rejects fresh runtime inputs" in value_resolution
    assert "Interrupt response payloads" in value_resolution
    assert "`fork_from`" in value_resolution and "`retry_from`" in value_resolution

    assert "### SuperstepStartEvent" in events
    assert "SuperstepStartEvent" in _section(events, "### Event (Union Type)")
    assert "on_superstep_start" in events

    run_result_docs = inspect.getdoc(RunResult)
    assert run_result_docs is not None
    assert "STOPPED" in run_result_docs
    assert "PARTIAL" not in run_result_docs


def test_interrupt_docs_pin_answer_name_contract() -> None:
    human = _read("docs/03-patterns/07-human-in-the-loop.md")
    nodes = _scoped_section(_read("docs/06-api-reference/nodes.md"), "## InterruptNode")
    runners = _scoped_section(_read("docs/06-api-reference/runners.md"), "## RunResult")
    readme = _section(_read("README.md"), "### Human-in-the-Loop")

    for callable_ in (interrupt, InterruptNode):
        parameters = inspect.signature(callable_).parameters
        answer_name = parameters["answer_name"]
        assert answer_name.kind is inspect.Parameter.KEYWORD_ONLY
        assert answer_name.default is inspect.Parameter.empty
        assert "output_name" not in parameters

    assert tuple(PauseInfo.__dataclass_fields__) == (
        "node_name",
        "value",
        "response_key",
    )
    for surface in (human, nodes, readme):
        assert "answer_name" in surface
        assert "response_key" in surface
    assert "response_key" in runners

    assert "def review(draft: str) -> Confirm:" in human
    assert 'return Confirm(prompt=f"Publish this draft?", evidence=(draft,))' in human
    assert "always pauses" in " ".join(nodes.split())
    assert "output_params" not in runners


def test_hypertable_docs_pin_graph_backed_receipt_contract() -> None:
    pages = {name: _read(f"docs/08-hypertable/{name}.md") for name in ("overview", "getting-started", "api-reference", "implementing-a-store")}
    examples = "\n".join(
        _read(path)
        for path in (
            "docs/08-hypertable/examples/document-processing.md",
            "docs/08-hypertable/examples/media-knowledge-base.md",
            "docs/08-hypertable/examples/cold-boot.py",
        )
    )
    human = _read("docs/03-patterns/07-human-in-the-loop.md")

    parameters = inspect.signature(Graph.as_table).parameters
    assert tuple(parameters) == ("self", "identity", "store", "runner", "page_max_concurrency", "on_error", "name", "keep_history", "exclude")
    assert parameters["runner"].default is None
    assert parameters["page_max_concurrency"].default == 16
    assert parameters["on_error"].default == "raise"
    assert parameters["name"].default is None
    assert parameters["keep_history"].default is False
    assert parameters["exclude"].default == ()
    assert isinstance(HyperTable.store, property)

    attach_parameters = inspect.signature(HyperTable.attach).parameters
    assert tuple(attach_parameters) == ("self", "name", "graph", "outputs")
    assert attach_parameters["name"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert attach_parameters["graph"].kind is inspect.Parameter.KEYWORD_ONLY
    assert attach_parameters["outputs"].kind is inspect.Parameter.KEYWORD_ONLY
    assert tuple(MaterializedArtifact.__dataclass_fields__) == ("table", "column", "lineage", "references")
    assert {name for name in MaterializationBranch.__dict__ if not name.startswith("_")} == {
        "name",
        "output",
        "artifacts",
        "sync",
        "status",
        "create_index",
    }

    assert tuple(RowReceipt.__dataclass_fields__) == ("id", "outcome", "status", "pause", "error")
    assert tuple(TableReceipt.__dataclass_fields__) == ("receipts", "deleted")
    assert tuple(WaitingRow.__dataclass_fields__) == ("id", "pause", "row", "provenance")
    assert tuple(ErroredRow.__dataclass_fields__) == ("id", "error", "row")
    assert tuple(PartialRow.__dataclass_fields__) == ("id", "changes", "row")
    assert tuple(ColumnChange.__dataclass_fields__) == ("column", "reason", "node", "error")
    assert tuple(RowVersion.__dataclass_fields__) == ("id", "parent_id", "version", "status", "row")
    assert {status.value for status in RowStatus} == {"complete", "waiting", "error", "partial"}
    assert {reason.value for reason in ChangeReason} == {"node_error", "upstream_error", "not_run"}
    assert {outcome.value for outcome in WriteOutcome} == {"inserted", "updated", "skipped", "healed"}
    assert LanceDBStore.__module__ == "hypergraph.materialization._lancedb_store"
    assert SqliteTableStore.__module__ == "hypergraph.materialization._sqlite_store"

    living = "\n".join((*pages.values(), examples, human))
    for removed in (
        "include_status",
        "filter_children",
        "set_children",
        "delete_children",
        "recompute(",
        "backfill(",
        "with_runner",
        "HyperTable([",
    ):
        assert removed not in living

    api = pages["api-reference"]
    for contract in (
        "Graph.as_table",
        "RowReceipt",
        "TableReceipt",
        "WaitingRow",
        "ErroredRow",
        "PartialRow",
        "ColumnChange",
        "provenance: str",
        "result.paused",
        "result.pause.value",
        "result.pause.response_key",
        "runner=AsyncRunner()",
        "HyperTable.attach",
        "MaterializationBranch",
        "branch.sync()",
        "branch.create_index",
    ):
        assert contract in api
    assert "## Interrupts in a HyperTable" in human
    assert "row convergence, not mid-run resume" in human
    assert "cold-boot.py" in pages["getting-started"]
    assert "materialization-branches.py" in pages["getting-started"]


def test_hypertable_docs_pin_the_child_identity_refusal() -> None:
    """#499/#519: a colliding child identity is refused, and every page that
    states the uniqueness rule names the error instead of the old merge."""
    from hypergraph import ChildItemsError, DuplicateChildIdentityError

    parameters = inspect.signature(DuplicateChildIdentityError.__init__).parameters
    assert tuple(parameters) == ("self", "table", "identity", "value", "parent")
    assert all(parameters[name].kind is inspect.Parameter.KEYWORD_ONLY for name in ("table", "identity", "value", "parent"))
    assert issubclass(DuplicateChildIdentityError, ChildItemsError) and issubclass(ChildItemsError, ValueError)
    assert {"ChildItemsError", "DuplicateChildIdentityError"} <= set(_hypergraph_all())

    pages = {
        "api": _read("docs/08-hypertable/api-reference.md"),
        "getting-started": _read("docs/08-hypertable/getting-started.md"),
        "context": _read("docs/07-design/hypertable/CONTEXT.md"),
        "errors": _read("docs/06-api-reference/errors.md"),
    }
    for page in pages.values():
        assert "DuplicateChildIdentityError" in page and "ChildItemsError" in page
        assert "return only one of them" not in page
    assert "### DuplicateChildIdentityError" in pages["errors"]
    api = " ".join(pages["api"].split())
    assert "GraphConfigError` naming both fan-outs" in api
    assert "a fan-out whose child table would take the root table's own name" in api
    from hypergraph.materialization._recipe_journal import JOURNAL_TABLE

    assert f"The name `{JOURNAL_TABLE}` is reserved" in api
    assert "stays `SKIPPED` until something does" in api
    assert "child rows are restamped and retired after all" in api


def test_background_handle_docs_pin_public_contract() -> None:
    runners = _read("docs/06-api-reference/runners.md")
    guide = _read("docs/05-how-to/control-background-execution.md")
    summary = _read("docs/SUMMARY.md")
    docs_readme = _read("docs/README.md")
    events = _read("docs/06-api-reference/events.md")

    runner_sections = {
        SyncRunner: _scoped_section(_scoped_section(runners, "## SyncRunner"), "### start_run() and start_map()"),
        AsyncRunner: _scoped_section(_scoped_section(runners, "## AsyncRunner"), "### start_run() and start_map()"),
    }
    expected_returns = {
        (SyncRunner, "start_run"): "SyncHandle[RunResult]",
        (SyncRunner, "start_map"): "SyncHandle[MapResult]",
        (AsyncRunner, "start_run"): "AsyncHandle[RunResult]",
        (AsyncRunner, "start_map"): "AsyncHandle[MapResult]",
    }
    for runner_type, section in runner_sections.items():
        documented = _documented_function_defs(section)
        assert set(documented) == {"start_run", "start_map"}
        for method_name, function in documented.items():
            runtime_method = getattr(runner_type, method_name)
            assert _parameter_names(function) == tuple(inspect.signature(runtime_method).parameters)
            assert ast.unparse(function.returns) == expected_returns[(runner_type, method_name)]
            assert "error_handling" not in inspect.signature(runtime_method).parameters

    assert not hasattr(DaftRunner, "start_run")
    assert not hasattr(DaftRunner, "start_map")
    assert "does not implement `start_run()` or `start_map()`" in _scoped_section(runners, "## DaftRunner")

    handle_section = _scoped_section(runners, "## SyncHandle and AsyncHandle")
    for handle_type in (SyncHandle, AsyncHandle):
        public_members = {name for name in handle_type.__dict__ if not name.startswith("_")}
        assert public_members == {"done", "stop", "result"}
        assert isinstance(inspect.getattr_static(handle_type, "done"), property)
        assert tuple(inspect.signature(handle_type.stop).parameters) == ("self", "info")
        assert tuple(inspect.signature(handle_type.result).parameters) == ("self", "raise_on_failure")
    assert not inspect.iscoroutinefunction(SyncHandle.stop)
    assert not inspect.iscoroutinefunction(AsyncHandle.stop)
    assert not inspect.iscoroutinefunction(SyncHandle.result)
    assert inspect.iscoroutinefunction(AsyncHandle.result)
    for excluded_surface in (
        "`status`",
        "`wait()`",
        "`failure`",
        "`failures`",
        "`failed_item_indexes`",
        "`view`",
        "`inspect`",
        "`cancel()`",
        "`cancelled()`",
        "`exception()`",
        "`add_done_callback()`",
        "`running()`",
        "`__await__`",
    ):
        assert excluded_surface in handle_section

    assert MapResult.__dataclass_fields__["unstarted_item_indexes"].default == ()
    assert isinstance(inspect.getattr_static(MapResult, "requested_count"), property)
    map_result = _scoped_section(runners, "## MapResult")
    assert "unstarted_item_indexes: tuple[int, ...] = ()" in map_result
    assert "results.requested_count == len(results) + len(results.unstarted_item_indexes)" in map_result
    assert "does not fabricate" in map_result

    assert "Control Work After It Starts](05-how-to/control-background-execution.md)" in summary
    assert "Control Work After It Starts](05-how-to/control-background-execution.md)" in docs_readme
    assert "AsyncRunner.start_*()` are ordinary methods" in guide
    assert "Use a Checkpointer for Recovery, Not Handle Reconnection" in guide
    assert "instead of tunneling into `run()`" in guide
    assert "put it inside `values={...}`" in guide
    assert "complete stopped batch" not in guide
    assert "settled stopped batch" in guide
    assert "Parent `RunEndEvent` and OpenTelemetry batch counts" in guide
    assert "All existing batch counts describe real settled child outcomes" in events
    assert "no new event count field is added" in events
    assert "requested_count" not in RunEndEvent.__dataclass_fields__
    assert "unstarted_item_indexes" not in RunEndEvent.__dataclass_fields__


def test_cyclic_docs_examples_configure_entrypoints() -> None:
    readme = _read("README.md")
    hierarchical = _read("docs/03-patterns/04-hierarchical.md")

    agentic_loops = _section(readme, "### Agentic Loops")
    assert 'entrypoint="retrieve"' in agentic_loops

    assert "conversation = Graph(" in hierarchical
    assert 'entrypoint="rag"' in hierarchical
    assert '@route(targets=["generate_prompt_variants", END])' in hierarchical
    assert "variant_tester = Graph(" in hierarchical
    assert 'entrypoint="generate_prompt_variants"' in hierarchical
    assert "optimization_loop = Graph(" in hierarchical
    assert 'entrypoint="variant_tester"' in hierarchical


def test_result_docs_mirror_checkpoint_evidence() -> None:
    runners = _read("docs/06-api-reference/runners.md")

    run_result = _scoped_section(runners, "## RunResult")
    run_attributes = _scoped_section(run_result, "### Attributes")
    assert "log: RunLog | None" in run_attributes
    assert "checkpoint_ok: bool" in run_attributes
    assert "checkpoint_errors: tuple[str, ...]" in run_attributes
    assert "node_failures: tuple[FailureEvidence, ...]" in run_attributes
    assert "best-effort" in run_result
    assert "get_failure_evidence" in run_result
    assert "worker/parser/parse_order" in run_result
    assert "large values or secrets" in run_result
    assert "until the `RunResult` or raised exception" in run_result
    assert tuple(FailureEvidence.__dataclass_fields__) == (
        "node_name",
        "error",
        "inputs",
        "superstep",
        "duration_ms",
        "graph_name",
        "workflow_id",
        "item_index",
    )
    assert "node_failures" in RunResult.__dataclass_fields__
    assert isinstance(inspect.getattr_static(RunResult, "failure"), property)
    run_progressive_disclosure = _scoped_section(run_result, "### Progressive Disclosure")
    assert '"checkpoint_ok": True' in run_progressive_disclosure
    assert '"checkpoint_errors": []' in run_progressive_disclosure

    map_result = _scoped_section(runners, "## MapResult")
    assert "results.checkpoint_ok" in map_result
    assert "results.checkpoint_errors" in map_result
    assert "derived" in map_result.lower()
    map_attributes = _scoped_section(map_result, "### Attributes")
    assert "checkpoint_ok" not in map_attributes
    assert "checkpoint_errors" not in map_attributes
    assert "checkpoint_ok" not in MapResult.__dataclass_fields__
    assert "checkpoint_errors" not in MapResult.__dataclass_fields__
    assert isinstance(inspect.getattr_static(MapResult, "checkpoint_ok"), property)
    assert isinstance(inspect.getattr_static(MapResult, "checkpoint_errors"), property)


def test_streaming_chunk_event_docs_mirror_correlation_fields() -> None:
    events = _read("docs/06-api-reference/events.md")

    streaming = _scoped_section(events, "### StreamingChunkEvent")
    assert "chunk: object" in streaming
    assert "node_name: str" in streaming
    assert "graph_name: str" in streaming
    assert "`run_id`" in streaming
    assert "`workflow_id`" in streaming
    assert "`item_index`" in streaming
    assert "`parent_span_id`" in streaming
    assert "span of the emitting node" in streaming


def test_streaming_chunk_routing_recipe_documents_the_public_key() -> None:
    """The nested/concurrent routing recipe (issue #110) stays honest.

    Mirrored by ``TestChunkRouterRecipe`` in ``tests/test_stop_and_stream.py``,
    which runs this exact key against nested and mapped runs.
    """
    observe = _read("docs/05-how-to/observe-execution.md")
    events = _read("docs/06-api-reference/events.md")

    recipe = _section(observe, "### Route Interleaved Chunks From Nested Graphs and Map Items")
    flat = " ".join(recipe.split())

    # The documented key is the pair, and the recipe says why each half is needed.
    assert "(event.workflow_id, event.node_name)" in recipe
    assert "def on_streaming_chunk(self, event: StreamingChunkEvent) -> None:" in recipe
    assert "<batch>/<item>/<child>" in recipe
    assert "node's *local* name inside its own graph" in flat

    # item_index is never part of the route, and None runs are handled.
    assert "you never add `item_index` to the key" in flat
    assert "`item_index` is `None` for an ordinary `run()`" in flat

    # parent_span_id is offered, never required.
    assert "the route above does not need it" in flat

    # workflow_id is caller-supplied, so the recipe names the always-set fallback.
    assert "(event.workflow_id or event.run_id, event.node_name)" in recipe
    assert "`run()`, `map()` or `map_iter()`" in flat
    assert "it is `None` only when the caller passed nothing" in flat

    # The inherited drop policy (ADR 0002) is stated, not implied.
    assert "the oldest queued `StreamingChunkEvent` is discarded first" in flat
    assert "`handle.dropped_chunks`" in recipe
    assert "never backpressures graph execution" in flat
    assert "../03-patterns/06-streaming.md" in recipe

    # The API reference points at the same key.
    streaming = _scoped_section(events, "### StreamingChunkEvent")
    assert "`(workflow_id, node_name)`" in streaming
    assert "qualified" in streaming


def test_checkpointer_semantics_docs_mirror_high_drift_surfaces() -> None:
    checkpointers = _read("docs/06-api-reference/checkpointers.md")
    runners = _read("docs/06-api-reference/runners.md")
    events = _read("docs/06-api-reference/events.md")
    batch = _read("docs/05-how-to/batch-processing.md")

    for get_steps in (
        Checkpointer.get_steps,
        MemoryCheckpointer.get_steps,
        SqliteCheckpointer.get_steps,
        SqliteCheckpointer.steps,
        SqliteRunInspector.steps,
    ):
        assert inspect.signature(get_steps).parameters["show_internal"].default is False
    assert "show_internal=True" in checkpointers
    assert "retention carriers" in checkpointers

    list_runs = inspect.signature(Checkpointer.list_runs).parameters
    count_runs = inspect.signature(Checkpointer.count_runs).parameters
    assert {"graph_name", "since", "parent_run_id"} <= set(list_runs)
    assert list_runs["parent_run_id"].default is not None
    assert count_runs["parent_run_id"].default is not None
    assert "Omit `parent_run_id` for all runs" in checkpointers
    assert "explicit-`None`/top-level" in checkpointers

    assert RunResult.__dataclass_fields__["restored"].default is False
    assert isinstance(inspect.getattr_static(MapResult, "restored_count"), property)
    assert "restored" in get_args(get_type_hints(NodeRecord)["status"])
    assert "restored: bool" in _scoped_section(runners, "## RunResult")
    assert "restored_count" in _scoped_section(runners, "## MapResult")
    assert "fully restored map omits the average" in runners

    assert "batch_restored_items" in RunEndEvent.__dataclass_fields__
    assert "batch_restored_items: int | None" in events
    run_end_event = _scoped_section(events, "### RunEndEvent")
    assert run_end_event.index("batch_outcome: str | None") < run_end_event.index("batch_restored_items: int | None")
    assert "hypergraph.batch.restored_items" in events
    assert "Restored children" in events

    assert issubclass(WorkflowStoppedError, Exception)
    assert "WorkflowStoppedError" in runners
    assert "non-empty runtime mapping" in batch
    assert "before a new run event or persistence write" in batch

    assert "{source}-fork-{hex}" in runners
    assert "generic `run-...`" in runners
    assert "job-1-fork-a1b2c3" in checkpointers
    assert "nested source" in checkpointers

    # Pending node boundaries: the address format is shared durable
    # vocabulary (the pause slot reuses it), and the four recovery states
    # are the whole point of the record.
    boundaries = _scoped_section(checkpointers, "## Pending Node Boundaries (Internal)")
    assert "`<run_id>:<superstep>:<node_name>`" in boundaries
    assert node_address("refund-c-42", 8, "approval") in boundaries
    assert {state.name for state in BoundaryState} == {"PENDING", "COMMITTED", "SETTLED_UNRECORDED", "UNKNOWN_EFFECT"}
    for state in BoundaryState:
        assert f"`{state.name}`" in boundaries
    assert set(PendingNode.__dataclass_fields__) <= set(NodeBoundary.__dataclass_fields__) | {"state"}
    for field_name in PendingNode.__dataclass_fields__:
        assert f"`{field_name}`" in boundaries
    assert PendingNode.__dataclass_fields__["dispatched_at"].default is None
    assert PendingNode.__dataclass_fields__["settled_at"].default is None
    # The page must not say "never claims a node ran": `settled_at` says
    # exactly that. What a record never claims is what a node PRODUCED.
    assert "never claims a node ran" not in boundaries
    assert "never claims what a node *produced*" in boundaries
    assert 'the one exception, and only to "it ran"' in boundaries

    # Durable pause slots: the persisted answer contract is user-visible
    # state, and the three refusals must stay distinguishable in the docs.
    from hypergraph.checkpointers import PauseSlot
    from hypergraph.checkpointers._answer_schema import render_answer_schema

    slots = _scoped_section(checkpointers, "## Durable Pause Slots")
    assert node_address("refund-c-42", 8, "approval") in slots
    assert str(render_answer_schema(bool)) in slots
    for field_name in PauseSlot.__dataclass_fields__:
        assert f"`{field_name}`" in slots
    assert "`pause_id`" in slots
    assert isinstance(inspect.getattr_static(PauseSlot, "pause_id"), property)
    assert isinstance(inspect.getattr_static(PauseSlot, "is_open"), property)
    assert Run.__dataclass_fields__["pause_slot"].default is None
    for error_name in ("AnswerRejectedError", "PauseAlreadySettledError", "StalePauseError", "PauseSettlementError"):
        assert error_name in slots
    assert "no validator callables" in slots
    assert "not** pruned by retention" in slots


def test_inspect_mode_docs_mirror_public_contract() -> None:
    readme = _read("README.md")
    docs_readme = _read("docs/README.md")
    summary = _read("docs/SUMMARY.md")
    debug = _read("docs/05-how-to/debug-workflows.md")
    observe = _read("docs/05-how-to/observe-execution.md")
    control = _read("docs/05-how-to/control-background-execution.md")
    runners = _read("docs/06-api-reference/runners.md")
    architecture = _read("dev/ARCHITECTURE.md")
    architecture_map = _read("dev/ARCHITECTURE-MAP.md")
    checkpointers = _read("docs/06-api-reference/checkpointers.md")
    hypertable = _read("docs/08-hypertable/getting-started.md")
    pyproject = _read("pyproject.toml")

    assert "RunView" not in readme
    assert "RunView" not in observe
    assert ("[Debug Workflows](https://github.com/gilad-rubin/hypergraph/blob/master/docs/05-how-to/debug-workflows.md)") in readme
    assert "[Debug Workflows](docs/05-how-to/debug-workflows.md)" not in readme
    assert "Debug Workflows](05-how-to/debug-workflows.md)" in summary
    assert "Debug Workflows](05-how-to/debug-workflows.md)" in docs_readme

    sync_section = _scoped_section(runners, "## SyncRunner")
    async_section = _scoped_section(runners, "## AsyncRunner")
    sync_start_section = _scoped_section(sync_section, "### start_run() and start_map()")
    async_start_section = _scoped_section(async_section, "### start_run() and start_map()")
    runner_sections = {
        (SyncRunner, "run"): _scoped_section(sync_section, "### run()"),
        (SyncRunner, "map"): _scoped_section(sync_section, "### map()"),
        (SyncRunner, "start_run"): sync_start_section,
        (SyncRunner, "start_map"): sync_start_section,
        (AsyncRunner, "run"): _scoped_section(async_section, "### run()"),
        (AsyncRunner, "map"): _scoped_section(async_section, "### map()"),
        (AsyncRunner, "start_run"): async_start_section,
        (AsyncRunner, "start_map"): async_start_section,
    }
    for (runner_type, method_name), section in runner_sections.items():
        documented = _documented_function_defs(section)[method_name]
        runtime_method = getattr(runner_type, method_name)
        public_runtime_parameters = tuple(name for name in inspect.signature(runtime_method).parameters if name == "self" or not name.startswith("_"))
        assert _parameter_names(documented) == public_runtime_parameters
        inspect_parameter = next(argument for argument in documented.args.kwonlyargs if argument.arg == "inspect")
        inspect_default = documented.args.kw_defaults[documented.args.kwonlyargs.index(inspect_parameter)]
        assert isinstance(inspect_default, ast.Constant)
        assert inspect_default.value is False

    required_debug_truth = (
        "RunResult",
        "MapResult",
        "inspect=True",
        "result.inspect()",
        "batch.inspect()",
        "HYPERGRAPH_DISPLAY=plain",
        "depth 6",
        "100 mapping",
        "200 sequence",
        "200 rows",
        "20 columns",
        "20,000 characters",
        "per top-level value",
        "lower bound",
        "safely comparable",
        "JavaScript's safe integer range",
        "serialization budget exhausted",
        'values={"inspect": "graph-owned"}',
        "batch.failures",
        "failure.item_index",
        "graph.visualize()",
        "not captured; rerun with inspect=True",
    )
    for truth in required_debug_truth:
        assert truth in debug

    assert "does not require a checkpointer" in debug
    assert "restored nodes" in debug
    assert "same object identities" in debug
    assert "sensitive" in debug.lower()
    normalized_debug = " ".join(debug.split())
    assert "without a kernel" in normalized_debug
    assert "executed slash-qualified paths" in normalized_debug
    assert "`Waiting for live inspection` means the payload channel is not authenticated or live yet" in normalized_debug
    assert "`Live inspection unavailable`" in normalized_debug
    assert "latest state remains locally inspectable as a saved snapshot" in normalized_debug
    assert "instead of silently freezing a view that still claims to be live" in normalized_debug
    normalized_runners = " ".join(runners.split())
    normalized_changelog = " ".join(_read("docs/changelog.md").split())
    for notebook_delivery_docs in (normalized_debug, normalized_runners, normalized_changelog):
        assert "jupyter-server-nbmodel==0.1.1a4" in notebook_delivery_docs
        assert "best-effort" in notebook_delivery_docs
        assert "kernel environment" in notebook_delivery_docs
        assert "payload-only history" in notebook_delivery_docs
        assert "separate server environment" in notebook_delivery_docs
        normalized_delivery = notebook_delivery_docs.lower()
        assert "terminal channel" in normalized_delivery
        assert "isolated-output" in normalized_delivery
        assert "two physical outputs" in normalized_delivery
        assert "one terminal physical record" in normalized_delivery
        assert "only after the original iframe accepts" in normalized_delivery
        assert "native `<details>`" in notebook_delivery_docs
        assert "first failure of n" in normalized_delivery
        assert "exception preview" in normalized_delivery
        assert "bounded repr" in normalized_delivery
        assert "opaque repr" in normalized_delivery
        assert "exact run exception" in normalized_delivery
        assert "exact batch exception" in normalized_delivery
        assert "copy-faithful" in normalized_delivery
        assert "valid `<pre><code>`" in normalized_delivery
        assert "wrap opportunities" in normalized_delivery
        assert "status-only" in normalized_delivery
        assert 'error_handling="continue"' in notebook_delivery_docs
        assert "non-empty local `srcdoc`" in normalized_delivery
        assert "never auto-trusts" in normalized_delivery
        assert "scripts, styles, iframes" in normalized_delivery
        assert "docs/05-how-to/debug-workflows.md" in notebook_delivery_docs

    for scheduler_fallback_docs in (normalized_debug, normalized_runners, normalized_changelog):
        assert "closed `Live inspection unavailable` initial snapshot" in scheduler_fallback_docs
        assert "does not subscribe to the inspection session" in scheduler_fallback_docs
        assert "not settled execution truth" in scheduler_fallback_docs
        assert "settled truth remains available through `result.inspect()` or `batch.inspect()`" in scheduler_fallback_docs
        assert "already-terminal initial artifact remains a closed `Saved snapshot`" in scheduler_fallback_docs
        assert "late owner-thread delayed-arm rejection" in scheduler_fallback_docs
        assert "closes and detaches the live observer" in scheduler_fallback_docs
        assert "one best-effort stale `Live inspection unavailable` settlement" in scheduler_fallback_docs
        assert "rejected payload is never shown as live" in scheduler_fallback_docs
        assert "observer settlement does not change settled execution truth" in scheduler_fallback_docs
        assert "observer remains closed" in scheduler_fallback_docs

    for architecture_docs in (architecture, architecture_map):
        normalized_architecture = " ".join(architecture_docs.split())
        assert "inspection.py" in normalized_architecture
        assert "_inspect.py" in normalized_architecture
        assert "_inspect_html.py" in normalized_architecture
        assert "_inspect_serialization.py" in normalized_architecture
        assert "_inspect_transport.py" in normalized_architecture
        assert "inspect.css" in normalized_architecture
        assert "inspect.js" in normalized_architecture
        assert "inspect_transport.js" in normalized_architecture
        assert "InspectionDisplay" in normalized_architecture
        assert "current-process" in normalized_architecture
        assert "no checkpointer" in normalized_architecture
        assert "durable" in normalized_architecture
    assert 'inspect="graph-owned"' not in debug

    assert "inspect=True" in control
    assert "result.inspect()" in control
    assert "batch.inspect()" in control
    assert "do not `await runner.start_run(...)`" in control
    assert "does not expose" in control and "inspection" in control

    assert "current-process inspect view" in checkpointers
    assert "does not require a checkpointer" in checkpointers
    assert "restored nodes" in checkpointers
    assert "do not reconstruct successful inputs or outputs" in checkpointers

    for text in (readme, debug, observe, control, runners):
        assert "._repr_html_(" not in text
        assert ".artifact" not in text
        assert ".to_html(" not in text
        assert ".save(" not in text

    assert "../05-how-to/batch-processing.md" in hypertable
    assert "../05-how-to/visualize-graphs.md" in hypertable
    assert "../05-how-to/test-without-framework.md" in hypertable
    assert '"/docs/changelog.md"' in pyproject
    assert '"/CHANGELOG.md"' not in pyproject


def test_inspect_docs_pin_observational_serialization_and_background_identity() -> None:
    debug = _read("docs/05-how-to/debug-workflows.md")
    runners = _read("docs/06-api-reference/runners.md")
    changelog = _read("docs/changelog.md")

    normalized_debug = " ".join(debug.split())
    for structured_adapter in (
        "exact built-in `dict`",
        "exact built-in `list`",
        "exact built-in `tuple`",
        "ordinary dataclasses",
        "recognized Pydantic models",
        "exact NumPy `ndarray`",
        "exact pandas `DataFrame`",
    ):
        assert structured_adapter in normalized_debug
    assert "unsupported subclasses and custom protocols" in normalized_debug
    assert "whole-value bounded `repr` fallback" in normalized_debug
    assert "`repr` is Python user code" in normalized_debug
    assert "cannot prevent or undo its side effects" in normalized_debug
    assert "multiple live snapshots" in normalized_debug
    assert "raised `repr` exceptions" in normalized_debug
    assert "bounded typed placeholders" in normalized_debug
    assert "do not replace the run status" in normalized_debug
    assert "does not emit a hidden notebook output" in normalized_debug
    assert "no hidden display side effect" not in normalized_debug

    run_result = _scoped_section(runners, "## RunResult")
    run_inspect = _scoped_section(run_result, "### inspect()")
    assert "Python user code" in run_inspect
    assert "hidden notebook output" in run_inspect
    for serialization_docs in (normalized_debug, " ".join(run_inspect.split())):
        assert "private `CapturedMapping` snapshot adapter" in serialization_docs
        assert "copy.copy" in serialization_docs
        assert "copy.deepcopy" in serialization_docs
        assert "`dataclasses.asdict`" in serialization_docs
        assert "pickle" in serialization_docs
        assert "not stored as `MappingProxyType`" in serialization_docs
        assert "user-supplied `MappingProxyType`" in serialization_docs
        assert "backed by an exact `dict`" in serialization_docs
        assert "proxy backed by a custom mapping" in serialization_docs
        assert "whole-value bounded `repr` fallback" in serialization_docs
        assert "exact class identity" in serialization_docs
        assert "mutable public aliases" in serialization_docs
        assert "pandas' public API" in serialization_docs
        assert "extension-backed and Arrow-backed DataFrames" in serialization_docs
        assert "unsupported DataFrame storage" in serialization_docs
        assert "without calling DataFrame `repr`" in serialization_docs

    for result_type in (RunResult, MapResult):
        doc = inspect.getdoc(result_type.inspect)
        assert doc is not None
        assert "hidden notebook output" in doc
        assert "bounded ``repr`` fallback" in doc
        assert "Python user code" in doc

    sync_section = _scoped_section(runners, "## SyncRunner")
    async_section = _scoped_section(runners, "## AsyncRunner")
    for runner_type, section in (
        (SyncRunner, sync_section),
        (AsyncRunner, async_section),
    ):
        start_section = _scoped_section(section, "### start_run() and start_map()")
        normalized_start = " ".join(start_section.split())
        assert "generated workflow ID" in normalized_start
        assert "settled result" in normalized_start
        assert "before restored" in normalized_start
        assert "node evidence" in normalized_start
        assert "published" in normalized_start
        assert "start_map()" in normalized_start
        assert "persistence still requires an explicit" in normalized_start
        assert "workflow_id" in normalized_start

        start_doc = inspect.getdoc(runner_type.start_run)
        assert start_doc is not None
        assert "generated workflow ID" in start_doc
        assert "settled result" in start_doc
        assert "before restored" in start_doc
        assert "node evidence" in start_doc
        assert "published" in start_doc

    fixed = _scoped_section(changelog, "### Fixed")
    normalized_fixed = " ".join(fixed.split())
    assert "**Observational inspect serialization**" in normalized_fixed
    assert "**Background inspect workflow identity**" in normalized_fixed
    assert "private `CapturedMapping` snapshot adapter" in normalized_fixed
    assert "copy.copy" in normalized_fixed
    assert "copy.deepcopy" in normalized_fixed
    assert "`dataclasses.asdict`" in normalized_fixed
    assert "pickle" in normalized_fixed
    assert "not stored as `MappingProxyType`" in normalized_fixed
    assert "user-supplied `MappingProxyType`" in normalized_fixed
    assert "backed by an exact `dict`" in normalized_fixed
    assert "proxy backed by a custom mapping" in normalized_fixed
    assert "exact class identity" in normalized_fixed
    assert "mutable public aliases" in normalized_fixed
    assert "pandas' public API" in normalized_fixed
    assert "extension-backed and Arrow-backed DataFrames" in normalized_fixed
    assert "unsupported DataFrame storage" in normalized_fixed
    assert "without calling DataFrame `repr`" in normalized_fixed


def test_inspect_docs_pin_array_storage_compatibility_truth() -> None:
    debug = _read("docs/05-how-to/debug-workflows.md")
    runners = _read("docs/06-api-reference/runners.md")
    changelog = _read("docs/changelog.md")
    pyproject = _read("pyproject.toml")

    run_result = _scoped_section(runners, "## RunResult")
    run_inspect = _scoped_section(run_result, "### inspect()")
    fixed = _scoped_section(changelog, "### Fixed")

    for serialization_docs in (
        " ".join(debug.split()),
        " ".join(run_inspect.split()),
        " ".join(fixed.split()),
    ):
        assert "exact NumPy" in serialization_docs
        assert "pandas' public API (`shape`, `columns`, `iloc`)" in serialization_docs
        assert "only for the displayed corner" in serialization_docs
        assert "storage layout never decides whether a frame renders" in serialization_docs
        assert "extension-backed and Arrow-backed DataFrames" in serialization_docs
        assert "unsupported DataFrame storage" in serialization_docs
        assert "without calling DataFrame `repr`" in serialization_docs
        assert "degrades instead of failing the run" in serialization_docs
        # The private-block-manager vocabulary describes behavior that is gone.
        assert "unsupported extension-backed DataFrame" not in serialization_docs
        assert "internal storage layout" not in serialization_docs

    normalized_debug = " ".join(debug.split())
    assert "repository's `examples` dependency group" in normalized_debug
    assert "`numpy>=1.21.0`" in normalized_debug
    assert "`pandas>=1.3.0`" in normalized_debug
    assert '"numpy>=1.21.0"' in pyproject
    assert '"pandas>=1.3.0"' in pyproject

    for public_docs in (debug, runners, changelog):
        assert ".artifact" not in public_docs


def test_inspect_docs_pin_exception_labels_and_recovery_runner_truth() -> None:
    debug = _read("docs/05-how-to/debug-workflows.md")
    runners = _read("docs/06-api-reference/runners.md")
    changelog = _read("docs/changelog.md")

    run_result = _scoped_section(runners, "## RunResult")
    run_inspect = _scoped_section(run_result, "### inspect()")
    fixed = _scoped_section(changelog, "### Fixed")

    for recovery_docs in (debug, run_inspect, fixed):
        normalized = " ".join(recovery_docs.split())
        assert "complete safe exception" in normalized
        assert "**Exception preview (bounded repr)**" in normalized
        assert "original character count" in normalized
        assert "**Exception details unavailable**" in normalized
        assert "Sync snippets call `runner.run(...)` or `runner.map(...)` directly" in normalized
        assert "async snippets use `await runner.run(...)` or `await runner.map(...)`" in normalized
        assert "runner kind was not captured" in normalized
        assert 'error_handling="continue"' in normalized
        assert "settled successful result or batch" in normalized
        assert "run-boundary, batch-boundary, and start-failure" in normalized
        assert "slash-qualified failing leaf" in normalized
        assert "Each retry assignment is inside `try`/`except`" in normalized
        assert "persistent infrastructure exception" in normalized
        assert "real type and message" in normalized
        assert "from raw Python evidence" in normalized
        assert "changing `repr()` output is never identity" in normalized.lower()
        assert "object address, input value, or secret" in normalized
        assert "never invokes caller-defined equality or hashing" in normalized
        assert "workflow IDs or captured values" in normalized
        assert "captured values are correlated only by object identity" in normalized
        assert "same scalar and exception objects" in normalized
        assert "equal durations" in normalized
        assert "run boundary" in normalized and "aggregate container" in normalized
        assert "translates the original item index" in normalized
        assert "`unstarted_item_indexes`" in normalized
        assert "indexing `batch.results`" in normalized
        assert "fails closed" in normalized

    assert "Before (misleading async recovery)" in debug
    assert "After (truthful async recovery)" in debug
    assert "Before (a boundary retry can raise or print `None`)" in debug
    assert "After (the assignment and evidence read are both guarded)" in debug


def test_retry_docs_pin_public_contract() -> None:
    import dataclasses

    from hypergraph import AttemptTimeoutError, RetryPolicy, RetryWindowExpiredError
    from hypergraph import node as node_decorator

    nodes_api = _read("docs/06-api-reference/nodes.md")
    how_to = _read("docs/05-how-to/retry-transient-failures.md")
    errors_api = _read("docs/06-api-reference/errors.md")
    summary = _read("docs/SUMMARY.md")

    assert "05-how-to/retry-transient-failures.md" in summary
    assert "06-api-reference/errors.md" in summary

    # The decorator surface exposes retry=/timeout= and the docs track both.
    assert "retry" in inspect.signature(node_decorator).parameters
    assert "timeout" in inspect.signature(node_decorator).parameters
    node_section = _scoped_section(nodes_api, "## @node Decorator")
    assert "retry: RetryPolicy | None = None" in node_section
    assert "timeout: float | None = None" in node_section

    # RetryPolicy fields match the documented signature block, in order.
    policy_fields = tuple(field.name for field in dataclasses.fields(RetryPolicy))
    assert policy_fields == (
        "max_attempts",
        "retry_on",
        "retry_window",
        "initial_delay",
        "backoff_multiplier",
        "max_delay",
        "jitter",
    )
    policy_section = _scoped_section(nodes_api, "## RetryPolicy")
    for name in policy_fields:
        assert name in policy_section
    assert "including the first" in policy_section
    assert "no `retry=True` shorthand" in policy_section
    assert "min(max_delay, initial_delay * backoff_multiplier ** (n - 1))" in policy_section
    assert "exact final underlying exception" in policy_section

    # Documented defaults are the real defaults.
    defaults = RetryPolicy(max_attempts=1, retry_on=(ValueError,))
    assert defaults.retry_window is None
    assert defaults.initial_delay == 1.0
    assert defaults.backoff_multiplier == 2.0
    assert defaults.max_delay == 60.0
    assert defaults.jitter == "full"
    for pinned in ("initial_delay: float = 1.0", "backoff_multiplier: float = 2.0", "max_delay: float = 60.0"):
        assert pinned in policy_section

    carrier_section = _scoped_section(nodes_api, "## RetryAfterError")
    assert "never authorizes" in carrier_section
    assert "no jitter" in carrier_section
    assert "retry_after: float" in carrier_section

    # The how-to's example is actually runnable, with the documented outputs.
    assert "## Before / After" in how_to
    example = how_to.split("## Runnable example", 1)[1].split("```python\n", 1)[1].split("\n```", 1)[0]
    namespace: dict = {}
    exec(example, namespace)  # noqa: S102
    assert namespace["result"]["done"] == 41
    assert len(namespace["attempts"]) == 2

    timeout_section = _scoped_section(how_to, "## Bound one async attempt with `timeout`")
    for fact in ("Deadline elapsed", "Cancellation requested", "Work stopped", "Cleanup completed"):
        assert fact in timeout_section
    assert "there is deliberately no `work_stopped` field" in _read("docs/06-api-reference/checkpointers.md")
    assert "AttemptTimeoutError" in errors_api
    assert "RetryWindowExpiredError" in errors_api
    assert issubclass(AttemptTimeoutError, TimeoutError)
    assert issubclass(RetryWindowExpiredError, TimeoutError)


def test_durable_host_docs_pin_public_contract() -> None:
    """The Tier 1 local host surface stays in lockstep with its reference page."""
    from hypergraph import (
        RUN_READ_STATUS_VALUES,
        BaseRunner,
        BatchCommandReceipt,
        BatchItemReadModel,
        BatchItemView,
        BatchReadModel,
        BatchRef,
        BatchSubmitReceipt,
        BatchTolerance,
        BatchUpdate,
        BatchView,
        CommandReceipt,
        DefinitionId,
        Graph,
        Host,
        HostRuntime,
        PauseReadModel,
        RunHome,
        RunHomeClient,
        RunHomeReadModel,
        RunQuery,
        RunReadModel,
        RunRef,
        RunUpdate,
        RunView,
        SubmitReceipt,
        WaitingCondition,
        serve,
    )
    from hypergraph.host.views import TERMINAL_STATUS_VALUES

    host_api = _read("docs/06-api-reference/host.md")
    docs_index = _read("docs/README.md")

    # Reference page is indexed and documents the ownership seam.
    assert "06-api-reference/host.md" in docs_index
    assert "host.submit_sync" in host_api
    assert "WorkerLockError" in host_api
    assert "WaitingCondition" in host_api
    assert "HostRuntime" in host_api

    # Ticket 03: identity/dedup/rerun/fork surface is documented.
    assert "DefinitionId" in host_api
    assert "accepts=" in host_api
    assert "WorkflowIdConflictError" in host_api
    assert "ForkCompatibilityError" in host_api
    assert "RerunError" in host_api
    assert "client.rerun" in host_api
    assert "host.fork" in host_api
    assert "rerun_sync" in host_api
    assert "fork_sync" in host_api

    # Ticket 04: durable stop, recovery brake, and client.list surface.
    assert "client.stop" in host_api
    assert "stop_sync" in host_api
    assert "CommandReceipt" in host_api
    assert "client.list" in host_api
    assert "list_sync" in host_api
    assert "RunQuery" in host_api
    assert "recovery_cap" in host_api
    assert "RECOVERY_EXHAUSTED" in host_api

    # Wave 1: work travels as data, and unexecutable work is named.
    assert "serve_builder" in host_api
    assert "builder=" in host_api
    assert "NoServingWorkerError" in host_api
    assert "BuilderIdentityError" in host_api
    assert "dead_letter" in host_api
    for reason in ("unserved_identity", "builder_missing", "builder_identity_mismatch", "builder_failed", "start_refused"):
        assert reason in host_api, reason
    assert tuple(inspect.signature(Host.serve_builder).parameters) == ("self", "key", "builder")

    # Issue 379: products consume one generic derive-on-read UI projection.
    assert "RunHomeReadModel" in host_api
    assert "PauseReadModel" in host_api
    assert "BatchReadModel" in host_api
    assert tuple(inspect.signature(RunHomeReadModel.list_runs).parameters) == ("self", "query")
    assert tuple(inspect.signature(RunHomeReadModel.list_runs_sync).parameters) == ("self", "query")
    assert tuple(RunReadModel.__dataclass_fields__) == (
        "run_ref",
        "workflow_id",
        "definition_id",
        "status",
        "condition",
        "accepted_at",
        "started_at",
        "settled_at",
        "updated_at",
        "inputs",
        "pause",
        "retry_of",
        "forked_from",
        "dead_letter_reason",
        # `pause` is the present tense; this outlives the answer, so a
        # throughput reader can keep human deliberation out of its numbers.
        "ever_paused",
        # What a queue page asks of every row: which step (the frontier),
        # how many are ahead (claim order), and why it failed in words a
        # person may read (the class-declared public reason).
        "pending_nodes",
        "runs_ahead",
        "failure",
    )
    for field_name in ("pending_nodes", "runs_ahead", "public_reason", "repeated=False"):
        assert field_name in host_api, field_name
    assert tuple(PauseReadModel.__dataclass_fields__) == (
        "run_ref",
        "pause_id",
        "node_name",
        "node_path",
        "response_key",
        "created_at",
        "ask",
        "answer_schema",
        "options",
    )
    assert tuple(BatchReadModel.__dataclass_fields__) == (
        "batch_ref",
        "workflow_id",
        "definition_id",
        "counts",
        "items",
        "settled",
        "tolerance_tripped",
        "retry_of",
    )
    assert tuple(BatchItemReadModel.__dataclass_fields__) == ("item_key", "run_ref", "workflow_id", "word", "started")
    assert TERMINAL_STATUS_VALUES <= RUN_READ_STATUS_VALUES

    # Ticket 05: durable Batch surface — manifest, keyed outcomes, bseq.
    assert "submit_batch" in host_api
    assert "submit_batch_sync" in host_api
    assert "BatchRef" in host_api
    assert "BatchSubmitReceipt" in host_api
    assert "BatchCommandReceipt" in host_api
    assert "BatchView" in host_api
    assert "BatchUpdate" in host_api
    assert "BatchTolerance" in host_api
    assert "unstarted_items" in host_api
    assert "bseq" in host_api

    # Issue #384: one ref, followed to its arrival, with the deadline naming
    # what it was doing when it ran out.
    assert "client.follow" in host_api
    assert "FollowDeadlineExpired" in host_api

    # Ticket 13: durable pause answers — one occurrence, three refusals.
    assert "client.answer" in host_api
    assert "answer_sync" in host_api
    assert "get_run_slot" in host_api
    assert "AnswerRejectedError" in host_api
    assert "PauseAlreadySettledError" in host_api
    assert "StalePauseError" in host_api
    assert "pause_id" in host_api
    assert tuple(inspect.signature(RunHomeClient.answer).parameters) == ("self", "ref", "pause_id", "value")
    assert tuple(inspect.signature(RunHomeClient.answer_sync).parameters) == tuple(inspect.signature(RunHomeClient.answer).parameters)
    assert tuple(inspect.signature(RunHomeClient.get_run_slot).parameters) == ("self", "ref")
    assert tuple(inspect.signature(RunHomeClient.get_run_slot_sync).parameters) == ("self", "ref")

    # Ticket 14: scheduled pause answers — one occurrence, one value, one due
    # time, plus opaque command provenance. No recurrence surface.
    assert "client.schedule_answer" in host_api
    assert "schedule_answer_sync" in host_api
    assert "due_at" in host_api
    assert "source_ref" in host_api
    assert tuple(inspect.signature(RunHomeClient.schedule_answer).parameters) == ("self", "ref", "pause_id", "value", "due_at", "source_ref")
    assert tuple(inspect.signature(RunHomeClient.schedule_answer_sync).parameters) == tuple(
        inspect.signature(RunHomeClient.schedule_answer).parameters
    )

    # Definition binding and runner cloning signatures.
    assert tuple(inspect.signature(Graph.with_runner).parameters) == ("self", "runner")
    assert isinstance(Graph.bound_runner, property)
    assert tuple(inspect.signature(BaseRunner.with_checkpointer).parameters) == ("self", "checkpointer")
    assert tuple(inspect.signature(BaseRunner.has_active_run).parameters) == ("self", "workflow_id")

    # RunHome.open / serve / submit / fork / client verb signatures.
    assert tuple(inspect.signature(RunHome.open).parameters) == (
        "uri",
        "policy",
        "serializer",
        "max_active_runs",
        "max_admission_units",
    )
    assert tuple(inspect.signature(serve).parameters) == (
        "graphs",
        "home",
        "deployment_version",
        "accepts",
        "event_processors",
        # The constructor registry: the door beside serve()'s instances.
        "builders",
    )
    from hypergraph.host import Host

    # `worker_id` is what makes a SUPERVISED restart reclaim its own claims at
    # once instead of waiting out their lease, so it has to be nameable by the
    # deployment rather than derived from the process.
    # `max_active_runs` is the cap the runtime writes into the Home it opens —
    # a process that lets the runtime own the Home has no other place to
    # declare it, since `serve()`'s caller opened the Home themselves.
    assert tuple(inspect.signature(HostRuntime).parameters) == (
        "path",
        "deployment_version",
        "event_processors",
        "worker_id",
        "max_active_runs",
        "max_admission_units",
    )
    assert tuple(inspect.signature(HostRuntime.open).parameters) == ("self",)
    # The seam an embedding application observes durable execution through: the
    # runners that execute durable Runs are built by the library, so the Host
    # takes the processors rather than one runner carrying them.
    assert "event_processors" in host_api
    assert tuple(inspect.signature(HostRuntime.serving).parameters) == ("self", "graph")
    # Registering and working are separable now that a Home admits several
    # workers: a process that only submits must not become an executor of
    # everything it submits just to hold the Definition it submits against.
    assert tuple(inspect.signature(HostRuntime.registering).parameters) == ("self", "graph")
    assert tuple(inspect.signature(HostRuntime.registering_builder).parameters) == ("self", "key", "builder")
    assert tuple(inspect.signature(HostRuntime.close).parameters) == ("self",)
    assert isinstance(HostRuntime.client, property)
    # A ref is a (home uri, id) pair and an application persists only the id,
    # so the uri has to be readable back from the thing that owns the Home —
    # otherwise every embedding app keeps the same string in a second place.
    # Read-only on both, and reading it must not force the runtime's lazy open.
    assert isinstance(HostRuntime.uri, property)
    assert HostRuntime.uri.fset is None
    assert isinstance(RunHomeClient.home_uri, property)
    assert RunHomeClient.home_uri.fset is None
    assert "runtime.uri" in host_api
    assert "home_uri" in host_api
    assert tuple(inspect.signature(Host.add_definition).parameters) == ("self", "graph")

    # Graph-first submission (#342): the served Graph object IS the selector,
    # resolved by its own pinned identity. A Definition-name string is not.
    assert tuple(inspect.signature(Host.submit).parameters) == (
        "self",
        "graph",
        "values",
        "workflow_id",
        "start_at",
        "source_ref",
        "recovery_cap",
        # The recorded constructor address, so a worker that never held this
        # Definition can rebuild it. Never a second selector: the pinned
        # identity still decides what executes.
        "builder",
        # The SUBJECT this run is about (#405), where workflow_id is the
        # submission's own name. At most one LIVE run holds a key, enforced
        # in the acceptance transaction. Deliberately absent from
        # submit_batch: a Batch's exclusive identity is its workflow_id.
        "exclusive_key",
    )
    assert tuple(inspect.signature(Host.submit_sync).parameters) == tuple(inspect.signature(Host.submit).parameters)
    # Batch submission reuses runner map's expansion vocabulary and freezes
    # it into the manifest; identity names the input that IS the item key.
    # Deliberately absent: max_concurrency (Host admission owns durable
    # concurrency) and error_handling (BatchTolerance owns durable failure).
    assert tuple(inspect.signature(Host.submit_batch).parameters) == (
        "self",
        "graph",
        "values",
        "identity",
        "map_over",
        "map_mode",
        "admission_cost",
        "workflow_id",
        "tolerance",
        "start_at",
        "source_ref",
        "recovery_cap",
        "builder",
    )
    assert tuple(inspect.signature(Host.submit_batch_sync).parameters) == tuple(inspect.signature(Host.submit_batch).parameters)
    assert tuple(inspect.signature(Host.fork).parameters) == ("self", "ref", "into", "reason", "source_ref")
    assert tuple(inspect.signature(Host.fork_sync).parameters) == tuple(inspect.signature(Host.fork).parameters)
    # `lease_ttl` is the one knob leases added: how long a claim stays this
    # worker's before anybody may adopt it. There is deliberately no
    # `exclusive=` or `lock=` beside it — a Run Home admits several workers
    # now, and the arbitration is per-submission, not per-Home.
    assert tuple(inspect.signature(Host.work_forever).parameters) == ("self", "worker_id", "poll_interval", "drain_timeout", "lease_ttl")
    assert tuple(inspect.signature(RunHomeClient.get).parameters) == ("self", "ref")
    assert tuple(inspect.signature(RunHomeClient.get_sync).parameters) == ("self", "ref")
    # `until` names WHICH arrival ends the stream, over a closed two-value
    # vocabulary: "settled" (accounted for good) and "resting" (also arrives
    # once the rest is parked on a person, so a human gate cannot hold a
    # watch open forever — issue #386). Deliberately not a caller-supplied
    # predicate: a third answer is one the store cannot evaluate.
    assert tuple(inspect.signature(RunHomeClient.watch).parameters) == ("self", "ref", "after", "poll_interval", "until")
    # `follow` waits for the SAME two arrivals and returns the view they
    # arrived at, so it takes `until` and nothing else about the stream:
    # cursors and poll cadence belong to a caller folding facts, not to one
    # asking for the outcome. `deadline` is in SECONDS (issue #384) —
    # `watch_submissions` keeps minutes because it is an operator session.
    assert tuple(inspect.signature(RunHomeClient.follow).parameters) == ("self", "ref", "until", "deadline")
    # rerun takes item_keys for the Batch form and never an input override.
    # source_ref is audit provenance, recorded on the new submission like
    # submit/stop/fork record it — never a work-definition input. `fresh`
    # (issue #407) says whether the repeat re-executes or inherits the
    # source's completed steps; it is not an input and not a fork.
    assert tuple(inspect.signature(RunHomeClient.rerun).parameters) == ("self", "ref", "item_keys", "source_ref", "fresh")
    assert tuple(inspect.signature(RunHomeClient.rerun_sync).parameters) == tuple(inspect.signature(RunHomeClient.rerun).parameters)
    assert tuple(inspect.signature(RunHomeClient.stop).parameters) == ("self", "ref", "info", "source_ref")
    assert tuple(inspect.signature(RunHomeClient.stop_sync).parameters) == tuple(inspect.signature(RunHomeClient.stop).parameters)
    assert tuple(inspect.signature(RunHomeClient.list).parameters) == ("self", "query")
    assert tuple(inspect.signature(RunHomeClient.list_sync).parameters) == tuple(inspect.signature(RunHomeClient.list).parameters)
    assert tuple(inspect.signature(RunHomeClient.inputs).parameters) == ("self", "ref")
    assert tuple(inspect.signature(RunHomeClient.inputs_sync).parameters) == tuple(inspect.signature(RunHomeClient.inputs).parameters)

    # Inert refs and read models: identity only, typed waiting vocabulary.
    assert tuple(RunRef.__dataclass_fields__) == ("home", "run_id")
    assert tuple(SubmitReceipt.__dataclass_fields__) == ("run_ref", "workflow_id", "duplicate")
    assert tuple(CommandReceipt.__dataclass_fields__) == ("run_ref", "verb", "duplicate")
    # `key` and `run_ids` are the RunQuery fields answered store-side
    # (#405/#392 H5): both are indexed columns, so "who holds this subject"
    # and "these Runs" are narrowed reads rather than a full scan filtered in
    # Python. `repeated` folds rerun lineage: False lists only the newest
    # repeat of each Run.
    assert tuple(RunQuery.__dataclass_fields__) == (
        "definition",
        "status",
        "waiting",
        "older_than",
        "limit",
        "batch",
        "key",
        "repeated",
        "run_ids",
    )
    assert tuple(DefinitionId.__dataclass_fields__) == ("name", "deployment_version", "structural_hash")
    assert tuple(RunView.__dataclass_fields__) == (
        "run_ref",
        "workflow_id",
        "definition_name",
        "status",
        "waiting",
        "definition_id",
        "retry_of",
        "forked_from",
        "created_at",
        "completed_at",
    )
    assert tuple(RunUpdate.__dataclass_fields__) == ("cursor", "durable", "kind", "payload", "timestamp")

    # Batch surface: inert ref, receipts, tolerance, keyed view, updates.
    assert tuple(BatchRef.__dataclass_fields__) == ("home", "batch_id")
    assert tuple(BatchSubmitReceipt.__dataclass_fields__) == ("batch_ref", "workflow_id", "duplicate")
    assert tuple(BatchCommandReceipt.__dataclass_fields__) == ("batch_ref", "verb", "duplicate")
    assert tuple(BatchTolerance.__dataclass_fields__) == ("max_failed", "max_failed_percent")
    assert tuple(BatchView.__dataclass_fields__) == (
        "batch_ref",
        "workflow_id",
        "definition_id",
        "counts",
        "items",
        "outcomes",
        "unstarted_items",
        "abandoned_items",
        "settled",
        "tolerance_tripped",
        "retry_of",
    )
    assert tuple(BatchItemView.__dataclass_fields__) == ("item_key", "run_ref", "workflow_id", "status", "waiting", "outcome", "started")
    assert tuple(BatchUpdate.__dataclass_fields__) == ("cursor", "durable", "kind", "payload", "timestamp")
    assert {member.name for member in WaitingCondition} == {
        "QUEUED",
        "SCHEDULED",
        "PAUSED",
        "VERSION_INCOMPATIBLE",
        "ADMISSION_LIMITED",
        "RECOVERY_EXHAUSTED",
        "DEAD_LETTER",
    }
    for verb in ("stop", "result", "status"):
        assert not hasattr(RunRef, verb), f"RunRef must stay inert; found {verb}"
        assert not hasattr(BatchRef, verb), f"BatchRef must stay inert; found {verb}"

    # The reference page names the whole typed waiting vocabulary.
    for member in WaitingCondition:
        assert member.name in host_api

    # Ticket 12: the two admission controls are documented, and never as one.
    from hypergraph import ProcessLocalLimiter

    assert "max_active_runs" in host_api
    assert "ADMISSION_LIMITED" in host_api
    assert "ProcessLocalLimiter" in host_api
    assert "provider_limit" in host_api
    assert isinstance(RunHome.max_active_runs, property)
    assert RunHome.max_active_runs.fset is not None, "the active-Run cap must be tunable at runtime"
    assert isinstance(RunHome.max_admission_units, property)
    assert RunHome.max_admission_units.fset is not None, "the weighted budget must be tunable at runtime"
    assert tuple(inspect.signature(Graph.with_provider_limit).parameters) == ("self", "provider_limit")
    assert isinstance(Graph.provider_limit, property)
    assert tuple(inspect.signature(ProcessLocalLimiter.__init__).parameters) == ("self", "max_in_flight")
    nodes_api = _read("docs/06-api-reference/nodes.md")
    graph_api = _read("docs/06-api-reference/graph.md")
    assert "## ProcessLocalLimiter" in nodes_api
    assert "with_provider_limit" in graph_api
    # The permit budget must never be spelled like a runner concurrency option.
    assert "max_concurrent" not in nodes_api
    assert "max_concurrent" not in host_api
    # The provider budget names its sibling controls instead of leaving the
    # reader to guess how @stateful(max_concurrency=...) relates to it.
    assert "### Related concurrency controls" in nodes_api
    assert "@stateful(max_concurrency=...)" in nodes_api
    # Excluded overflow strategies stay out of the public surface AND the docs.
    for excluded in ("cancel_oldest", "cancel_newest", "admission_key"):
        assert excluded not in host_api
        assert excluded not in " ".join(_hypergraph_all())
