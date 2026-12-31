"""HyperTable provenance policy and pure reconcile planning.

This module owns the recipe/value-chain decisions that decide which stored
columns can be reused and which graph node must run next.  It deliberately has
no store or runner dependency: callers capture physical state, feed runner
results back into the immutable reconcile state, and apply writes elsewhere.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any, Literal

import networkx as nx

from hypergraph import Graph
from hypergraph._utils import component_settings_payload
from hypergraph.materialization._commit import distinct_child_identities
from hypergraph.materialization._fingerprint import (
    _component_config_hashes,
    _plain_value_payload,
    _provenance_input,
    combine_recipe_fingerprints,
    compute_child_fingerprint,
    compute_column_provenance,
    compute_node_definition_hash,
    compute_payload_hash,
    compute_recipe_fingerprint,
    compute_row_fingerprint,
    compute_table_recipe_fingerprint,
    graph_bound_payloads,
    nested_bound_payloads,
    recorded_values,
)
from hypergraph.materialization._recipe_journal import (
    KIND_BOUND_VALUE,
    KIND_COMPONENT_CONFIG,
    KIND_NODE_SOURCE,
)
from hypergraph.materialization._schema import (
    PROVENANCE_PREFIX,
    RECIPE_COLUMN,
    TableSpec,
    graph_bound_names,
    input_names,
    is_internal_column,
    node_func,
    record_columns,
)
from hypergraph.nodes.gate import END, IfElseNode

_Items = tuple[tuple[str, Any], ...]

#: What a column's provenance is set to so that its node re-runs: never equal to
#: a provenance, and not the None of a row that never recorded one.
STALE_PROVENANCE = "stale"


def _freeze(values: Mapping[str, Any]) -> _Items:
    return tuple(values.items())


def _thaw(values: _Items) -> dict[str, Any]:
    return dict(values)


def normalize_value(value: Any) -> Any:
    """Convert numpy/arrow scalars into the public Python representation."""
    if sys.modules.get("numpy") is None:  # numpy is optional, and a numpy value cannot exist unless numpy was imported
        return value
    import numpy as np  # the import statement, not the sys.modules entry, waits out another thread's import in progress

    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    return value


def split_boundary_provenance(value: Any) -> tuple[str | None, int | None]:
    """Parse ``<provenance>#<child-count>`` stored at a fan-out boundary."""
    if not isinstance(value, str) or "#" not in value:
        return None, None
    provenance, _, count = value.rpartition("#")
    try:
        return provenance, int(count)
    except ValueError:
        return None, None


def iter_child_specs(spec: TableSpec) -> Iterator[TableSpec]:
    """Every child TableSpec below ``spec``, at any depth."""
    for child in spec.children:
        yield child
        yield from iter_child_specs(child)


def find_boundary_node(graph: Any, child_spec: TableSpec) -> Any:
    """Find the root node that produces a child's mapped-items column."""
    if not child_spec.map_input:
        return None
    nodes = graph.nodes if isinstance(graph.nodes, dict) else {}
    for node in nodes.values():
        if child_spec.map_input in (node.data_outputs if hasattr(node, "data_outputs") else ()):
            return node
    return None


@dataclass(frozen=True, slots=True)
class RecipeEntry:
    """One durable recipe-journal entry planned without touching the journal."""

    hash: str
    kind: str
    payload: str


@dataclass(frozen=True, slots=True)
class RebuildChildren:
    """Reuse child source rows because their fan-out boundary is fresh."""

    spec: TableSpec


@dataclass(frozen=True, slots=True)
class DerivedChildren:
    """Use the item list returned by a newly executed fan-out boundary."""

    spec: TableSpec
    items: tuple[Any, ...]


ChildSelection = RebuildChildren | DerivedChildren


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """The complete, runner-neutral outcome of column reconciliation."""

    outputs: _Items
    provenances: tuple[tuple[str, str], ...]
    children: tuple[ChildSelection, ...]

    def output_values(self) -> dict[str, Any]:
        return _thaw(self.outputs)

    def provenance_values(self) -> dict[str, str]:
        return dict(self.provenances)


@dataclass(frozen=True, slots=True)
class ReconcileState:
    """Immutable progress through derived nodes and child boundaries.

    ``graph`` is the graph the nodes are cut from — the root graph, or a
    child's ``child_graph`` when a child row is being reconciled. It is
    supplied by the caller rather than read off ``self`` because a routed
    slice of a child row must be cut from the child's graph.

    The three ``routed_*`` fields carry one routed run forward: after the
    gate's slice has run, every node it settled is named in ``routed_scope``
    and is settled from ``routed_outputs`` without asking the runner again.
    """

    spec: TableSpec
    existing: _Items
    values: _Items
    incoming_names: tuple[str, ...]
    outputs: _Items
    provenances: tuple[tuple[str, str], ...]
    nodes: tuple[Any, ...]
    node_index: int
    boundary_counts: tuple[tuple[str, int], ...]
    boundary_index: int
    children: tuple[ChildSelection, ...]
    graph: Any
    routed_scope: frozenset[str] = frozenset()
    routed_outputs: _Items = ()
    routed_executed: frozenset[str] = frozenset()
    #: The row was derived under today's child recipe: a node it recorded no provenance for is judged by its inputs.
    recorded_under_today: bool = False


@dataclass(frozen=True, slots=True)
class RunNode:
    """A single unavoidable runner call requested by the pure planner."""

    node: Any
    inputs: _Items
    provenance: str
    kind: Literal["column", "boundary"]
    child_spec: TableSpec | None = None

    def input_values(self) -> dict[str, Any]:
        return _thaw(self.inputs)


@dataclass(frozen=True, slots=True)
class RunRoutedGraph:
    """A gate, not a node, decides the next columns: run the gate's slice.

    ``request`` is the node step this run stands in for — the node is routed,
    so it cannot be run alone, but the settle that follows it is exactly the
    settle that node would have had. ``scope`` names every node this single
    run settles, so the planner can advance the rest of them without asking
    the runner again.
    """

    request: RunNode
    graph: Any
    inputs: _Items
    scope: frozenset[str]

    @property
    def node(self) -> Any:
        return self.request.node

    @property
    def provenance(self) -> str:
        return self.request.provenance

    def input_values(self) -> dict[str, Any]:
        return _thaw(self.inputs)


@dataclass(frozen=True, slots=True)
class ReconcileUnavailable:
    """Stored values cannot support column-scoped reconciliation."""


@dataclass(frozen=True, slots=True)
class ReconcileComplete:
    """The planner needs no further runner calls."""

    result: ReconcileResult


ReconcileStep = RunNode | RunRoutedGraph | ReconcileUnavailable | ReconcileComplete


class Provenance:
    """Cohesive recipe and value-chain policy for one analyzed HyperTable."""

    def __init__(
        self,
        graph: Any,
        spec: TableSpec,
        components: Mapping[str, Any],
        column_graphs: dict[int, Any],
    ) -> None:
        self.graph = graph
        self.spec = spec
        self.components = components
        self._column_graphs = column_graphs
        self._mounted_payloads_cache: dict[str, list[str]] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._bound_by_node: dict[int, tuple[Mapping[str, Any], frozenset[str]]] | None = None
        self._answer_graphs: dict[frozenset[str], Any] = {}
        self._routed_graphs: dict[tuple[str, str], Any] = {}

    def derived_columns(self, spec: TableSpec | None = None) -> list[Any]:
        target = spec or self.spec
        return [column for column in target.columns if column.role in ("derived", "answer")]

    @staticmethod
    def column_producers(column: Any) -> tuple[Any, ...]:
        producer = column.produced_by
        return producer if isinstance(producer, tuple) else (producer,)

    @staticmethod
    def node_params(node: Any) -> Mapping[str, bool]:
        """A node's input addresses, each with whether it has a default to fall back on."""
        if hasattr(node, "inputs"):
            return {address: node.has_default_for(address) for address in node.inputs}
        parameters = inspect.signature(node_func(node)).parameters
        return {name: parameter.default is not inspect.Parameter.empty for name, parameter in parameters.items()}

    def node_columns(self, node: Any, spec: TableSpec | None = None) -> list[Any]:
        return [column for column in self.derived_columns(spec) if any(producer is node for producer in self.column_producers(column))]

    def producing_node(self, column: str) -> Any:
        for column_spec in self.derived_columns():
            if column_spec.name == column:
                return self.column_producers(column_spec)[0]
        raise KeyError(f"{column!r} is not a derived column")

    def nodes_in_dependency_order(self, spec: TableSpec | None = None) -> tuple[Any, ...]:
        derived = self.derived_columns(spec)
        nodes: list[Any] = []
        seen: set[int] = set()
        for column in derived:
            for producer in self.column_producers(column):
                if id(producer) not in seen:
                    seen.add(id(producer))
                    nodes.append(producer)
        derived_names = {column.name for column in derived}
        placed: set[str] = set()
        ordered: list[Any] = []
        remaining = list(nodes)
        while remaining:
            progressed = False
            for node in list(remaining):
                dependencies = {name for name in self.node_params(node) if name in derived_names}
                if dependencies <= placed:
                    ordered.append(node)
                    placed.update(column.name for column in self.node_columns(node, spec))
                    remaining.remove(node)
                    progressed = True
            if not progressed:
                ordered.extend(remaining)
                break
        return tuple(ordered)

    def _bindings(self, node: Any) -> tuple[Mapping[str, Any], frozenset[str]]:
        """``(values visible at or above this node, every name it must not be handed)``.

        Only the ROOT graph's bindings ever reach ``self.components``. A graph
        mounted as a child — or nested inside one — carries its own
        ``bind(...)`` values, and to a node under it those are
        indistinguishable from a root binding: recipe, never a stored source
        input to be fed back from the row.

        The two halves answer different questions and must not be conflated.
        VALUES are what can be hashed and re-bound, so they come from the graphs
        at or ABOVE the node (the nearest graph wins on a shared name: with one
        owner per address, the outer value of that name is another input's,
        see ``Provenance.bind_child_components``). NAMES are what the node must
        never receive as a run value, and that set is strictly larger: a
        ``GraphNode`` still advertises in ``inputs`` a name its own subgraph
        binds. The child-table schema no longer builds a column for such a name
        (``graph_bound_names`` gates it out in ``_analyze_map_over``), but a
        store written before that fix still holds the dead column full of
        NULLs, and feeding one back would override the real binding at run time
        and derive the row from ``None``. Each graph's ``inputs.bound`` already
        reports every name bound anywhere beneath it, under the parent-facing
        address the node and the column both use.
        """
        if self._bound_by_node is None:
            by_node: dict[int, tuple[Mapping[str, Any], frozenset[str]]] = {}

            def walk(graph: Any, inherited: Mapping[str, Any], inherited_names: frozenset[str]) -> None:
                if graph is None or not hasattr(graph, "iter_nodes"):
                    return
                visible = {**inherited, **(getattr(graph, "_bound", None) or {})}
                names = inherited_names | frozenset(visible) | graph_bound_names(graph)
                for inner in graph.iter_nodes():
                    by_node[id(inner)] = (visible, names)
                    walk(getattr(inner, "graph", None), visible, names)

            root_names = frozenset(self.components)
            walk(self.graph, self.components, root_names)
            for child in iter_child_specs(self.spec):
                walk(child.child_graph, self.components, root_names)
            self._bound_by_node = by_node
        return self._bound_by_node.get(id(node), (self.components, frozenset(self.components)))

    def visible_bound(self, node: Any) -> Mapping[str, Any]:
        """Bound VALUES visible to a node from the graphs at or above it."""
        return self._bindings(node)[0]

    def bound_names(self, node: Any) -> frozenset[str]:
        """Every name bound at, above, or anywhere BELOW a node — none is an input."""
        return self._bindings(node)[1]

    def record_columns(self, spec: TableSpec | None = None) -> Mapping[str, Any]:
        """The Arrow types of a table's declared model and dataclass columns, by name."""
        target = spec or self.spec
        if target.name not in self._records:
            self._records[target.name] = record_columns(target)
        return self._records[target.name]

    def _hashed_inputs(self, inputs: Mapping[str, Any], spec: TableSpec) -> dict[str, Any]:
        """Source inputs as a row fingerprint reads them: a declared record alike before and after it is stored."""
        records = self.record_columns(spec)
        recorded = recorded_values(inputs, records)
        return {name: _provenance_input(value) if name in records and value is not None else value for name, value in recorded.items()}

    def node_provenance(self, node: Any, values: Mapping[str, Any], spec: TableSpec | None = None) -> str | None:
        params = self.node_params(node)
        visible, bound = self._bindings(node)
        components = {name: value for name, value in visible.items() if name in params}
        inputs: dict[str, Any] = {}
        for name, has_default in params.items():
            # A name bound below the node has no value here to hash, but it is
            # recipe all the same — ``compute_node_recipe_hash`` already folds
            # it in — so it is neither an input nor a missing required one.
            if name in bound:
                continue
            producer = self.fan_out_lists(spec).get(name)
            if producer is not None:
                upstream = self.node_provenance(producer, values)
                if upstream is None:
                    return None
                inputs[name] = upstream
            elif name in values:
                inputs[name] = values[name]
            elif name in self.fan_out_lists(spec) or not has_default:
                return None
        recorded = recorded_values(inputs, self.record_columns(spec))
        return compute_column_provenance(node, recorded, _component_config_hashes(components))

    def fan_out_lists(self, spec: TableSpec | None = None) -> Mapping[str, Any]:
        """The ``map_over`` lists, which no row stores, each with the step whose provenance stands for it.
        ``None``: no step returns it, or several can."""
        return self._root_fan_out_lists if spec is None or spec is self.spec else {}

    @cached_property
    def _root_fan_out_lists(self) -> dict[str, Any]:
        producers: dict[str, Any] = {}
        for name in {child.map_input for child in self.spec.children if child.map_input}:
            returning = [node for node in self.graph.nodes.values() if name in node.data_outputs]
            producers[name] = returning[0] if len(returning) == 1 else None
        return producers

    def lacks_fan_out_list(self, names: Collection[str], values: Mapping[str, Any], spec: TableSpec | None = None) -> bool:
        """Whether a run that takes ``names`` needs a ``map_over`` list that ``values``, read from a row, cannot give it."""
        return any(name in self.fan_out_lists(spec) and name not in values for name in names)

    def reads_fan_out_list(self, column: str) -> bool:
        """Whether the step that makes ``column`` reads a ``map_over`` list, whose stamp waits for the inputs of the list's own step."""
        return self.lacks_fan_out_list(self.node_params(self.producing_node(column)), {})

    def run_input_names(self, graph: Any, spec: TableSpec | None = None) -> set[str]:
        """What a run of ``graph`` takes from a row: its required inputs, and the row's identity even where it has a default."""
        open_names = set(graph.inputs.all) - set(graph.inputs.bound)
        return input_names(graph.inputs.required) | ({(spec or self.spec).identity} & open_names)

    def node_recipe(self, node: Any) -> str:
        params = self.node_params(node)
        components = {name: value for name, value in self.visible_bound(node).items() if name in params}
        return compute_recipe_fingerprint(node, _component_config_hashes(components))

    def column_recipe(self, column: Any) -> str:
        """Recipe identity of a derived COLUMN: its producer's recipe — or, for a
        routed union column with several producers, the order-free combination
        of every producer's recipe, so a change in ANY branch flips it."""
        producers = self.column_producers(column)
        if len(producers) == 1:
            return self.node_recipe(producers[0])
        return combine_recipe_fingerprints([self.node_recipe(producer) for producer in producers])

    def mounted_payloads(self, spec: TableSpec | None = None) -> list[str]:
        """Bound-value payloads of every graph mounted as a CHILD table below ``spec``.

        A ``map_over`` GraphNode is lifted out of the root graph when the table
        is analyzed, so the root graph alone cannot see a value bound on the
        child. Without these the root row fingerprint never moves for a child
        recipe change and ``sync()`` reports SKIPPED while the child rows read
        as drifted — identity saying one thing and execution doing another.
        """
        target = spec or self.spec
        cached = self._mounted_payloads_cache.get(target.name)
        if cached is None:
            cached = [f"{child.name}/{part}" for child in iter_child_specs(target) for part in graph_bound_payloads(child.child_graph)]
            self._mounted_payloads_cache[target.name] = cached
        return cached

    def root_fingerprint(self, graph_inputs: Mapping[str, Any]) -> str:
        return compute_row_fingerprint(self.graph, dict(self.components), self._hashed_inputs(graph_inputs, self.spec), self.mounted_payloads())

    def child_fingerprint(self, child_inputs: Mapping[str, Any], child_spec: TableSpec) -> str:
        return compute_child_fingerprint(
            child_spec.child_graph,
            dict(self.components),
            self._hashed_inputs(child_inputs, child_spec),
            self.mounted_payloads(child_spec),
        )

    def table_stamps_recipe(self) -> bool:
        return bool(self.derived_columns() or self.spec.children)

    def current_recipe_fingerprint(self) -> str:
        return compute_table_recipe_fingerprint(self.graph, dict(self.components), mounted_payloads=self.mounted_payloads())

    def current_child_recipe_fingerprint(self, child_spec: TableSpec) -> str:
        child_graph = child_spec.child_graph
        valid_inputs = set(child_graph.inputs.all) if child_graph is not None and hasattr(child_graph.inputs, "all") else set()
        return compute_table_recipe_fingerprint(child_graph, dict(self.components), valid_inputs, self.mounted_payloads(child_spec))

    def row_missing_stamp(self, row: Mapping[str, Any], recipe_column: str) -> bool:
        stamp = row.get(recipe_column)
        return self.table_stamps_recipe() and (not isinstance(stamp, str) or not stamp)

    def recipe_entries(self, node: Any) -> tuple[RecipeEntry, ...]:
        func = node_func(node)
        # Identity is the node's construction-time hash; the func is kept only
        # for the readable source text (a functionless GraphNode reads as its
        # repr — never as "None").
        entries = [RecipeEntry(compute_node_definition_hash(node), KIND_NODE_SOURCE, self.node_source(func if func is not None else node))]
        params = self.node_params(node)
        for name, component in self.visible_bound(node).items():
            if name not in params:
                continue
            payload, kind = self.component_payload(component)
            if payload is not None:
                entries.append(RecipeEntry(compute_payload_hash(payload), kind, payload))
        # A GraphNode's recipe also covers what its inner graphs bind: those
        # values never appear in its own signature, so without this the journal
        # cannot resolve a subgraph stamp back to the prompt text behind it.
        for payload in sorted(nested_bound_payloads(node)):
            entries.append(RecipeEntry(compute_payload_hash(payload), KIND_BOUND_VALUE, payload))
        return tuple(entries)

    @staticmethod
    def node_source(func: Any) -> str:
        try:
            return inspect.getsource(func)
        except (OSError, TypeError):
            return repr(func)

    @staticmethod
    def component_payload(component: Any) -> tuple[str | None, str]:
        settings = component_settings_payload(component)
        if settings is not None:
            return settings, KIND_COMPONENT_CONFIG
        plain = _plain_value_payload(component)
        if plain is not None:
            return plain, KIND_BOUND_VALUE
        return None, KIND_BOUND_VALUE

    def column_graph(self, node: Any) -> Any:
        graph = self._column_graphs.get(id(node))
        if graph is None:
            label = getattr(node_func(node), "__name__", None) or getattr(node, "name", "column")
            graph = self._rebind(Graph([node], name=f"{self.spec.name}__{label}"), self.visible_bound(node))
            self._column_graphs[id(node)] = graph
        return graph

    def node_inputs(self, node: Any, values: Mapping[str, Any]) -> dict[str, Any]:
        bound = self.bound_names(node)
        return {name: values[name] for name in self.node_params(node) if name not in bound and name in values}

    # -- graph slicing -------------------------------------------------------
    #
    # Three of a HyperTable's write paths need a *part* of the table's graph,
    # not the whole of it: resuming an answer runs the interrupt and everything
    # below it, a routed reconcile runs a gate and everything it can reach, and
    # a column reconcile runs one node. All three are cuts of the same graph
    # decided from the same recipe knowledge, so they are cut here (cached, and
    # re-bound to the table's components) rather than in the write plan.

    @staticmethod
    def _rebind(graph: Any, values: Mapping[str, Any]) -> Any:
        """``graph`` with the ``values`` it reads, except where it or a graph nested in it binds its own."""
        open_names = set(graph.inputs.all) - set(graph.inputs.bound)
        bindings = {name: value for name, value in values.items() if name in open_names}
        return graph.bind(bindings) if bindings else graph

    def bind_child_components(self, child_graph: Any) -> Any:
        """Bind the table's components into a child graph that accepts them."""
        return self._rebind(child_graph, self.components)

    def node_names_downstream(self, roots: set[str], graph: Any | None = None) -> set[str]:
        """``roots`` plus every node reachable from them."""
        target_graph = graph or self.graph
        selected = set(roots)
        pending = list(roots)
        while pending:
            node_name = pending.pop()
            for successor in target_graph.nx_graph.successors(node_name):
                if successor not in selected:
                    selected.add(successor)
                    pending.append(successor)
        return selected

    def question_names(self, answer_names: Collection[str]) -> set[str]:
        """The interrupts that own ``answer_names``."""
        questions = {
            producer.name
            for column in self.spec.columns
            if column.role == "answer" and column.name in answer_names
            for producer in self.column_producers(column)
        }
        if not questions:
            raise RuntimeError(
                "HyperTable could not locate the interrupt that owns an answer column.\n\n"
                f"Answer columns: {', '.join(sorted(answer_names))}\n\n"
                "How to fix: keep each answer_name on an interrupt node in the graph passed to as_table()."
            )
        return questions

    def answer_graph(self, questions: set[str], row: Mapping[str, Any]) -> Any:
        """The slice an answer runs: its ``questions``, the steps after them, those a question kept from running, and those that
        return a ``map_over`` list one of them reads. What the gates of ``row`` turned off is left out."""
        downstream = self.node_names_downstream(questions)
        selected = self._with_list_steps(downstream | self._steps_never_run(row))
        reached = set(self.graph.nodes)
        previous = None
        while previous != (reached, selected):
            previous = (reached, selected)
            reached = questions | {name for name in reached if self._is_reached(name, reached, selected, row)}
            selected = questions | {name for name in selected & reached if name in downstream or self._has_required_neighbors(name, selected)}
        key = frozenset(selected)
        if key not in self._answer_graphs:
            self._answer_graphs[key] = self._rebind(
                Graph([node for node in self.graph.iter_nodes() if node.name in selected], name=f"{self.spec.name}__answer"),
                self.components,
            )
        return self._answer_graphs[key]

    def _steps_never_run(self, row: Mapping[str, Any]) -> set[str]:
        """Steps ``row`` records nothing of, neither a value nor a stamp, and questions it holds no answer to."""
        answers = {column.name for column in self.spec.columns if column.role == "answer"}
        missing = {
            name
            for name in [*(column.name for column in self.derived_columns()), *self.fan_out_lists()]
            if self.column_is_null(row.get(name)) and (name in answers or row.get(f"{PROVENANCE_PREFIX}{name}") is None)
        }
        steps = {node.name for node in self.graph.iter_nodes() if missing.intersection(node.data_outputs)}
        without_output = {node.name for node in self.graph.iter_nodes() if not node.data_outputs}
        return steps | {name for name in without_output if steps.intersection(self.graph.nx_graph.predecessors(name))}

    def _list_steps(self, names: Collection[str]) -> set[str]:
        """The steps that return the ``map_over`` lists among ``names``."""
        lists = self.fan_out_lists().keys() & set(names)
        return {node.name for node in self.graph.iter_nodes() if lists.intersection(node.data_outputs)}

    def _with_list_steps(self, selected: set[str]) -> set[str]:
        """``selected`` plus the steps that return the ``map_over`` lists it reads, which no stored row can supply."""
        nodes = self.graph.nodes
        closed = set(selected)
        pending = list(selected)
        while pending:
            added = self._list_steps(self.node_params(nodes[pending.pop()])) - closed
            closed |= added
            pending.extend(added)
        return closed

    def _has_required_neighbors(self, name: str, selected: set[str]) -> bool:
        """Whether ``selected`` holds what a graph with this step must hold: the targets of a gate, the signals of a wait."""
        nodes = self.graph.nodes
        node = nodes[name]
        targets = set(node.targets) - {END} if node.is_gate else set()
        signals = {output for other in selected for output in nodes[other].outputs} if node.wait_for else set()
        return targets <= selected and signals.issuperset(node.wait_for)

    def _is_turned_off(self, name: str, selected: set[str], row: Mapping[str, Any]) -> bool:
        """Whether every gate of this step decided against it. A gate in ``selected`` decides in the run; for any other, ``row`` has the decision."""
        gates = self.graph.controlled_by.get(name, ())
        return bool(gates) and not any(gate in selected or self._decision_includes(gate, name, row) for gate in gates)

    def _is_reached(self, name: str, reached: set[str], selected: set[str], row: Mapping[str, Any]) -> bool:
        """Whether a run of the whole graph gets to this step: no gate turns it off, and what it reads is stored or made by a step
        in ``reached``. An input with a default is waited for too, unless a gate turned its step off."""
        if self._is_turned_off(name, selected, row):
            return False
        if any(gate in selected for gate in self.graph.controlled_by.get(name, ())):
            return True
        node = self.graph.nodes[name]
        bound = self.bound_names(node)
        for param, has_default in self.node_params(node).items():
            producers = {other.name for other in self.graph.iter_nodes() if param in other.data_outputs}
            if param in bound or not producers or producers & reached or not self.column_is_null(row.get(param)):
                continue
            if not has_default or not all(self._is_turned_off(producer, selected, row) for producer in producers):
                return False
        return True

    def _decision_includes(self, gate_name: str, target: str, row: Mapping[str, Any]) -> bool:
        """Whether the decision ``row`` holds of a gate lets ``target`` run."""
        gate = self.graph.nodes[gate_name]
        decision = normalize_value(row.get(gate.data_outputs[0]))
        if self.column_is_null(decision):
            return False
        if isinstance(gate, IfElseNode):
            decision = gate.when_true if decision else gate.when_false
        return target in decision if isinstance(decision, list) else target == decision

    def reusable_answers(self, existing: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
        """Stored answers a run of the whole graph can take as given, because their question's inputs did not change.
        A question after another step is asked again: that run makes what the question shows anew."""
        answers: dict[str, Any] = {}
        for node in self.graph.iter_nodes():
            if not node.is_interrupt or any(self.graph.nx_graph.predecessors(node.name)):
                continue
            provenance = self.node_provenance(node, values)
            if provenance is not None and self.node_is_fresh(node, provenance, existing):
                answers.update({column.name: normalize_value(existing[column.name]) for column in self.node_columns(node)})
        return answers

    def routing_gate(self, node: Any, graph: Any) -> Any | None:
        """The nearest gate at or above ``node``, if its execution is routed."""
        if getattr(node, "is_gate", False):
            return node
        seen = {node.name}
        frontier = [node.name]
        while frontier:
            predecessors: list[str] = []
            for name in frontier:
                predecessors.extend(graph.nx_graph.predecessors(name))
            predecessors = [name for name in predecessors if name not in seen]
            for name in predecessors:
                candidate = graph.nodes[name]
                if getattr(candidate, "is_gate", False):
                    return candidate
            seen.update(predecessors)
            frontier = predecessors
        return None

    def routed_graph(self, gate: Any, source: Any, table_name: str) -> Any | None:
        """The slice a gate decides: the gate and everything it can reach. ``None`` when that holds a loop,
        which stored values cannot start part way: only a run of the whole graph enters it where it begins."""
        cache_key = (table_name, gate.name)
        if cache_key in self._routed_graphs:
            return self._routed_graphs[cache_key]
        selected = self.node_names_downstream({gate.name}, source)
        if not nx.is_directed_acyclic_graph(source.nx_graph.subgraph(selected)):
            self._routed_graphs[cache_key] = None
            return None
        graph = self._rebind(
            Graph(
                [node for name, node in source.nodes.items() if name in selected],
                name=f"{table_name}__{gate.name}",
            ),
            {**self.components, **source._bound},
        )
        self._routed_graphs[cache_key] = graph
        return graph

    @staticmethod
    def stored_values(row: Mapping[str, Any]) -> dict[str, Any]:
        return {name: normalize_value(value) for name, value in row.items() if not is_internal_column(name)}

    def node_is_fresh(self, node: Any, provenance: str, existing: Mapping[str, Any], spec: TableSpec | None = None) -> bool:
        return all(
            existing.get(f"_provenance_{column.name}") == provenance and not self.column_is_null(existing.get(column.name))
            for column in self.node_columns(node, spec)
        )

    def unrecorded_but_fresh(self, node: Any, provenance: str, existing: Mapping[str, Any], spec: TableSpec | None = None) -> bool:
        """A node the row holds values but no provenance for, whose inputs are the ones the row was derived from.

        A child row derived before its graph's own bound values entered
        provenance recorded none for the nodes that read them. Its values are
        trusted exactly as its fingerprint skip already trusts them: only on a
        row stamped with today's recipe (``recorded_under_today``), and only
        when the node's inputs, read back from the row, are today's. A column
        staled on purpose holds ``STALE_PROVENANCE``, never None, so it is
        never taken for one.
        """
        columns = self.node_columns(node, spec)
        if not columns or any(
            existing.get(f"{PROVENANCE_PREFIX}{column.name}") is not None or self.column_is_null(existing.get(column.name)) for column in columns
        ):
            return False
        return self.node_provenance(node, self.stored_values(existing), spec) == provenance

    def recorded_under_today(self, spec: TableSpec, existing: Mapping[str, Any]) -> bool:
        """Whether a CHILD row carries today's child recipe stamp; a root row never qualifies."""
        stamp = existing.get(RECIPE_COLUMN)
        if not isinstance(stamp, str) or not stamp or spec.parent_link is None:
            return False
        return stamp == self.current_child_recipe_fingerprint(spec)

    def boundary_node(self, child_spec: TableSpec) -> Any:
        return find_boundary_node(self.graph, child_spec)

    def boundary_provenance_value(self, provenance: str, items: Any, identity: str) -> str:
        """Record what the freshness check will count: child rows, not items."""
        count = distinct_child_identities(items, identity) if isinstance(items, list) else 0
        return f"{provenance}#{count}"

    def child_source_inputs(self, row: Mapping[str, Any], child_spec: TableSpec) -> dict[str, Any]:
        return {
            column.name: normalize_value(row[column.name])
            for column in child_spec.columns
            if column.role == "source" and column.content_key and column.name in row
        }

    def source_inputs(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Reconstruct root graph inputs from stored source columns."""
        return {column.name: normalize_value(row[column.name]) for column in self.spec.columns if column.role == "source" and column.name in row}

    @staticmethod
    def column_is_null(value: Any) -> bool:
        import math

        return value is None or (isinstance(value, float) and math.isnan(value))

    def row_converged(self, row: Mapping[str, Any]) -> bool:
        values = self.stored_values(row)
        for node in self.nodes_in_dependency_order():
            provenance = self.node_provenance(node, values)
            for column in self.node_columns(node):
                if provenance is None or self.column_is_null(row.get(column.name)) or row.get(f"_provenance_{column.name}") != provenance:
                    return False
        return True

    def start_reconcile(
        self,
        spec: TableSpec,
        existing: Mapping[str, Any],
        incoming_values: Mapping[str, Any],
        boundary_counts: Mapping[str, int] | None = None,
        *,
        graph: Any,
    ) -> ReconcileState:
        values = self.stored_values(existing)
        values.update(incoming_values)
        return ReconcileState(
            spec=spec,
            existing=_freeze(existing),
            values=_freeze(values),
            incoming_names=tuple(incoming_values),
            outputs=(),
            provenances=(),
            nodes=self.nodes_in_dependency_order(spec),
            node_index=0,
            boundary_counts=tuple((boundary_counts or {}).items()),
            boundary_index=0,
            children=(),
            graph=graph,
            recorded_under_today=self.recorded_under_today(spec, existing),
        )

    def next_reconcile_step(self, state: ReconcileState) -> tuple[ReconcileState, ReconcileStep]:
        current = state
        while current.node_index < len(current.nodes):
            node = current.nodes[current.node_index]
            values = _thaw(current.values)
            existing = _thaw(current.existing)
            provenance = self.node_provenance(node, values, current.spec)
            if provenance is None:
                return current, ReconcileUnavailable()
            if getattr(node, "is_interrupt", False):
                answer_columns = self.node_columns(node, current.spec)
                if answer_columns and all(column.name in current.incoming_names for column in answer_columns):
                    current = self._advance_column(
                        current,
                        node,
                        provenance,
                        {column.name: values[column.name] for column in answer_columns},
                    )
                    continue
            # Before freshness, not after: a node the last routed run already
            # settled must never be asked whether its STORED stamp is fresh —
            # the value it now carries was produced moments ago and has not
            # been stored yet.
            if node.name in current.routed_scope:
                current = self._settle_routed(current, node, provenance)
                continue
            fresh = self.node_is_fresh(node, provenance, existing, current.spec) or (
                current.recorded_under_today and self.unrecorded_but_fresh(node, provenance, existing, current.spec)
            )
            if not fresh:
                if self._needs_whole_graph(current, node, values, existing):
                    return current, ReconcileUnavailable()
                return self._run_or_route(
                    current,
                    RunNode(
                        node=node,
                        inputs=_freeze(self.node_inputs(node, values)),
                        provenance=provenance,
                        kind="column",
                    ),
                    values,
                )
            node_outputs = {column.name: normalize_value(existing[column.name]) for column in self.node_columns(node, current.spec)}
            current = self._advance_column(current, node, provenance, node_outputs)

        while current.boundary_index < len(current.spec.children):
            child_spec = current.spec.children[current.boundary_index]
            boundary = self.boundary_node(child_spec)
            if boundary is None or any(boundary in self.column_producers(column) for column in self.derived_columns()):
                return current, ReconcileUnavailable()
            values = _thaw(current.values)
            provenance = self.node_provenance(boundary, values, current.spec)
            if provenance is None:
                return current, ReconcileUnavailable()
            existing = _thaw(current.existing)
            stored = existing.get(f"_provenance_{child_spec.map_input}")
            if self._boundary_is_fresh(current, child_spec, provenance, existing):
                current = replace(
                    current,
                    provenances=(*current.provenances, (child_spec.map_input, stored)),
                    boundary_index=current.boundary_index + 1,
                    children=(*current.children, RebuildChildren(child_spec)),
                )
                continue
            if self._needs_whole_graph(current, boundary, values, existing):
                return current, ReconcileUnavailable()
            return self._run_or_route(
                current,
                RunNode(
                    node=boundary,
                    inputs=_freeze(self.node_inputs(boundary, values)),
                    provenance=provenance,
                    kind="boundary",
                    child_spec=child_spec,
                ),
                values,
            )

        return current, ReconcileComplete(
            ReconcileResult(
                outputs=current.outputs,
                provenances=current.provenances,
                children=current.children,
            )
        )

    @staticmethod
    def _boundary_is_fresh(state: ReconcileState, child_spec: TableSpec, provenance: str, existing: Mapping[str, Any]) -> bool:
        stored_provenance, stored_count = split_boundary_provenance(existing.get(f"{PROVENANCE_PREFIX}{child_spec.map_input}"))
        return stored_provenance == provenance and stored_count == dict(state.boundary_counts).get(child_spec.name, 0)

    def _needs_whole_graph(self, state: ReconcileState, stale: Any, values: Mapping[str, Any], existing: Mapping[str, Any]) -> bool:
        """Whether a step that reads a ``map_over`` list, which only the whole graph makes, must run or runs after ``stale``.
        Asked before ``stale`` runs, so no step runs here and then again with the whole graph."""
        if not self.fan_out_lists(state.spec):
            return False
        running: set[str] = set()
        starts = {(self.routing_gate(stale, state.graph) or stale).name}
        while not starts <= running:
            running |= self.node_names_downstream(starts, state.graph)
            starts = {gate.name for name in running if (gate := self.routing_gate(state.graph.nodes[name], state.graph)) is not None}
        steps = [(node, None) for node in state.nodes] + [(self.boundary_node(child_spec), child_spec) for child_spec in state.spec.children]
        for node, child_spec in steps:
            if node is None or not self.lacks_fan_out_list(self.node_params(node), values, state.spec):
                continue
            provenance = self.node_provenance(node, values, state.spec)
            if provenance is None or node.name in running:
                return True
            fresh = (
                self.node_is_fresh(node, provenance, existing, state.spec)
                if child_spec is None
                else self._boundary_is_fresh(state, child_spec, provenance, existing)
            )
            if not fresh:
                return True
        return False

    def retain_unaffected_columns(self, state: ReconcileState, running: Collection[str]) -> ReconcileState:
        """``state``, which a question paused at the steps ``running``, plus the stored columns and fan-outs that are still current:
        those after neither ``running`` nor another step that must run."""
        values, existing = _thaw(state.values), _thaw(state.existing)
        outputs, provenances, changed = _thaw(state.outputs), dict(state.provenances), set(running)
        for node in state.nodes[state.node_index :]:
            provenance = self.node_provenance(node, values, state.spec)
            if node.name in self.node_names_downstream(changed, state.graph):
                continue
            if provenance is None or not self.node_is_fresh(node, provenance, existing, state.spec):
                changed.add(node.name)
                continue
            for column in self.node_columns(node, state.spec):
                outputs[column.name] = normalize_value(existing[column.name])
                provenances[column.name] = provenance
        for child_spec in state.spec.children:
            boundary = self.boundary_node(child_spec)
            if boundary is None or boundary.name in self.node_names_downstream(changed, state.graph):
                continue
            provenance = self.node_provenance(boundary, values, state.spec)
            if provenance is not None and self._boundary_is_fresh(state, child_spec, provenance, existing):
                provenances[child_spec.map_input] = existing[f"{PROVENANCE_PREFIX}{child_spec.map_input}"]
        return replace(state, outputs=_freeze(outputs), provenances=tuple(provenances.items()))

    def _run_or_route(
        self,
        state: ReconcileState,
        request: RunNode,
        values: Mapping[str, Any],
    ) -> tuple[ReconcileState, ReconcileStep]:
        """Ask for one node, or — when a gate decides it — for the gate's slice."""
        gate = self.routing_gate(request.node, state.graph)
        if gate is None:
            return state, request
        graph = self.routed_graph(gate, state.graph, state.spec.name)
        if graph is None or self.lacks_fan_out_list(graph.inputs.all, values, state.spec):
            return state, ReconcileUnavailable()
        remaining = {node.name for node in state.nodes[state.node_index :]}
        return state, RunRoutedGraph(
            request=request,
            graph=graph,
            inputs=_freeze({name: values[name] for name in self.run_input_names(graph, state.spec) if name in values}),
            scope=frozenset(self.node_names_downstream({gate.name}, state.graph) & remaining),
        )

    def apply_routed_result(
        self,
        state: ReconcileState,
        request: RunRoutedGraph,
        run_outputs: Mapping[str, Any],
        executed: frozenset[str] | set[str],
    ) -> ReconcileState:
        """Settle the node the routed run was reached for, and arm the rest.

        The node that triggered the gate is settled with its OWN provenance,
        unlike every other node in the scope (see ``_settle_routed``). That
        asymmetry is today's stored behaviour and is preserved deliberately.
        """
        settled = self.apply_reconcile_result(
            state,
            request.request,
            run_outputs if request.node.name in executed else {},
        )
        return replace(
            settled,
            routed_scope=request.scope - {request.node.name},
            routed_outputs=_freeze(run_outputs),
            routed_executed=frozenset(executed),
        )

    def _settle_routed(self, state: ReconcileState, node: Any, provenance: str) -> ReconcileState:
        """Settle one node the last routed run already covered.

        A node the gate routed AWAY from did not run, so it keeps whatever the
        stored row had; where its column has several producers, the stamp
        already recorded for that column wins, so a union column is not
        restamped with the provenance of a branch that produced nothing.
        """
        executed = node.name in state.routed_executed
        if not executed:
            provenances = dict(state.provenances)
            shared = [
                provenances[column.name]
                for column in self.node_columns(node, state.spec)
                if len(self.column_producers(column)) > 1 and column.name in provenances
            ]
            if shared:
                provenance = shared[0]
        current = replace(state, routed_scope=state.routed_scope - {node.name})
        return self._advance_column(current, node, provenance, _thaw(current.routed_outputs) if executed else {})

    def apply_reconcile_result(
        self,
        state: ReconcileState,
        request: RunNode,
        node_outputs: Mapping[str, Any],
    ) -> ReconcileState:
        if request.kind == "column":
            return self._advance_column(state, request.node, request.provenance, node_outputs)
        child_spec = request.child_spec
        if child_spec is None:
            raise RuntimeError("boundary reconcile request is missing its child table spec")
        raw_items = node_outputs.get(child_spec.map_input)
        items = raw_items if isinstance(raw_items, list) else []
        return replace(
            state,
            provenances=(
                *state.provenances,
                (child_spec.map_input, self.boundary_provenance_value(request.provenance, items, child_spec.identity)),
            ),
            boundary_index=state.boundary_index + 1,
            children=(*state.children, DerivedChildren(child_spec, tuple(items))),
        )

    def _advance_column(
        self,
        state: ReconcileState,
        node: Any,
        provenance: str,
        node_outputs: Mapping[str, Any],
    ) -> ReconcileState:
        values = _thaw(state.values)
        outputs = _thaw(state.outputs)
        provenances = dict(state.provenances)
        for column in self.node_columns(node, state.spec):
            if column.name in node_outputs:
                outputs[column.name] = node_outputs[column.name]
                values[column.name] = node_outputs[column.name]
            provenances[column.name] = provenance
        return replace(
            state,
            values=_freeze(values),
            outputs=_freeze(outputs),
            provenances=tuple(provenances.items()),
            node_index=state.node_index + 1,
        )
