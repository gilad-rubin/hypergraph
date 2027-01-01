"""Graph class for hypergraph."""

from __future__ import annotations

import functools
import hashlib
import types
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin

import networkx as nx

from hypergraph.graph._conflict import validate_output_conflicts
from hypergraph.graph._helpers import sources_of
from hypergraph.graph.addressing import get_edge_produced_values
from hypergraph.graph.input_spec import InputSpec, _compute_active_scope, _data_only_subgraph, compute_input_spec
from hypergraph.graph.validation import GraphConfigError, validate_gate_targets, validate_graph
from hypergraph.limits import ProcessLocalLimiter
from hypergraph.nodes.base import HyperNode

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from hypergraph.events.processor import EventProcessor
    from hypergraph.events.types import PlannedNode
    from hypergraph.materialization import HyperTable, TableStore
    from hypergraph.nodes.graph_node import GraphNode
    from hypergraph.runners import BaseRunner
    from hypergraph.viz.debug import VizDebugger


def _validate_trace_io(trace_io: bool) -> bool:
    """Reject non-bool ``trace_io``; never coerce it.

    ``bool("false")`` is ``True``, so coercing would let a config string turn
    payload capture ON. This is a privacy control, so it fails loudly instead —
    matching the node-level ``@node(trace_io=...)`` check.
    """
    if not isinstance(trace_io, bool):
        raise TypeError(f"trace_io must be True or False, got {trace_io!r}.")
    return trace_io


def _ambiguous_producer_message(param: str, consumer: str, producers: list[str]) -> str:
    """Build a human-readable error for ambiguous implicit wiring."""
    # ASCII diagram showing competing producers
    pad = max(len(p) for p in producers)
    lines = []
    for i, p in enumerate(producers):
        connector = "├" if i < len(producers) - 1 else "└"
        if len(producers) == 2:
            connector = "┐" if i == 0 else "┘"
        lines.append(f"  {p:<{pad}} ──({param})──{connector}")

    target = f"──> {consumer}({param})"
    mid = len(lines) // 2
    diagram_lines = []
    for i, line in enumerate(lines):
        if i == mid:
            diagram_lines.append(f"{line}{target}")
        else:
            diagram_lines.append(f"{line}")

    diagram = "\n".join(diagram_lines)

    return (
        f"Input '{param}' on node '{consumer}' has {len(producers)} competing producers "
        f"and auto-wiring can't pick one.\n\n"
        f"{diagram}\n\n"
        f"How to fix:\n"
        f"  - Add explicit edges to declare the intended dependency, OR\n"
        f"  - Add ordering (emit/wait_for) so one producer is shadowed, OR\n"
        f"  - Rename output channels to avoid the conflict."
    )


def _build_hierarchical_id(node_name: str, parent_id: str | None) -> str:
    """Build hierarchical ID: root nodes keep bare name, nested get 'parent/child'."""
    if parent_id is None:
        return node_name
    return f"{parent_id}/{node_name}"


def _unique_outputs(nodes: Iterable[HyperNode]) -> tuple[str, ...]:
    """Collect outputs from nodes, deduplicating while preserving order.

    GraphNodes wrapping mutex branches can list the same output multiple
    times (e.g., skip_path and process_path both produce 'result').
    """
    all_outputs = [o for n in nodes for o in n.outputs]
    return tuple(dict.fromkeys(all_outputs))


def _identity_map_item_fields(map_node: HyperNode, producer: HyperNode) -> tuple[str, ...]:
    """Field names of an identity-mode mapped node's item schema.

    Prefers the explicit ``schema=`` recorded by ``map_over``; falls back to
    the producer's ``dict[K, Item]`` return annotation. The identity comes
    first: the dict's key supplies it. Imported lazily: the
    helpers are stdlib-only, and identity-mode map nodes only ever come from
    the HyperTable idiom, so materialization is present whenever this runs.
    """
    from hypergraph.materialization._schema import item_schema_fields, return_type

    config = getattr(map_node, "_map_config", None) or {}
    schema = config.get("schema")
    if schema is None:
        try:
            schema = return_type(producer)
        except Exception:
            return ()
    fields = item_schema_fields(schema)
    return tuple(dict.fromkeys((config["identity"], *fields))) if fields else ()


def _item_inputs(node: HyperNode, siblings: Iterable[HyperNode]) -> frozenset[str]:
    """Inputs of ``node`` that ``map_over(identity=...)`` items supply: the identity and the fields their type declares.
    With no declared type, every input the mapped graph leaves open, since a table reads each from the item."""
    graph = getattr(node, "graph", None)
    if graph is None:
        return frozenset()
    supplied = set(graph._item_supplied_inputs())
    config = getattr(node, "_map_config", None) or {}
    if config.get("identity"):
        from hypergraph.materialization._schema import item_schema_fields

        fields: set[str] = set()
        for param in getattr(node, "_map_over", None) or ():
            producer = next((sibling for sibling in siblings if sibling is not node and param in sibling.outputs), None)
            fields.update(item_schema_fields(config.get("schema") or (producer.get_output_type(param) if producer else None)))
        supplied |= {config["identity"], *(fields or graph.inputs.all)}
    return frozenset(address for address in node.inputs if supplied.issuperset(node.map_inputs_to_params({address: None})))


def _add_identity_fanout_edges(G: nx.DiGraph, nodes: list[HyperNode], lookup: dict[str, str]) -> None:
    """Synthesize the fan-out edge for identity-mode mapped nodes in one scope.

    An identity-mode mapped GraphNode (a HyperTable child recipe) names a
    SIBLING's output as its map source, and its per-item inputs are fed from
    the mapped rows rather than through name-matched ports — so auto-wiring
    records no edge and the flat graph (the canonical viz representation)
    would draw the fan-out node as an unreachable island. This synthesizes
    the same ``is_map``/``map_fields`` edge shape ``HyperTable.visualize``
    stamps, at EVERY flatten scope, so a table mounted inside another graph
    (``MaterializationNode.nested_graph``) keeps its fan-out story too.
    """
    for map_node in nodes:
        config = getattr(map_node, "_map_config", None) or {}
        if not config.get("identity"):
            continue
        target_id = lookup.get(map_node.name, map_node.name)
        if target_id not in G.nodes:
            continue
        for param in getattr(map_node, "_map_over", None) or ():
            producer = next(
                (
                    sibling
                    for sibling in nodes
                    if sibling is not map_node and param in tuple(getattr(sibling, "data_outputs", None) or sibling.outputs)
                ),
                None,
            )
            if producer is None:
                continue
            src_id = lookup.get(producer.name, producer.name)
            if src_id not in G.nodes:
                continue
            if G.has_edge(src_id, target_id):
                # Merge, matching the extra_edges / _add_explicit_data_edges
                # convention: the mapped node may already have a real edge
                # from this producer for another value. A non-data edge
                # (wait_for ordering) is promoted to data — the fan-out IS a
                # data dependency, and the ordering it carried is implied.
                existing = G[src_id][target_id].get("value_names", [])
                G[src_id][target_id]["value_names"] = list(dict.fromkeys([*existing, param]))
                G[src_id][target_id]["is_map"] = True
                G[src_id][target_id]["edge_type"] = "data"
            else:
                G.add_edge(src_id, target_id, edge_type="data", value_names=[param], is_map=True)
            fields = _identity_map_item_fields(map_node, producer)
            if fields:
                G[src_id][target_id]["map_fields"] = list(fields)


def _format_type_hint(type_hint: Any) -> str:
    """Format a type annotation for human-readable summaries."""
    if type_hint is type(None):
        return "None"

    if get_origin(type_hint) is Annotated:
        return _format_type_hint(get_args(type_hint)[0])

    origin = get_origin(type_hint)
    if origin in (types.UnionType, Union):
        return " | ".join(_format_type_hint(arg) for arg in get_args(type_hint))

    if origin is not None:
        origin_name = getattr(origin, "__name__", str(origin).replace("typing.", ""))
        args = get_args(type_hint)
        if not args:
            return origin_name
        formatted_args = ", ".join(_format_type_hint(arg) for arg in args)
        return f"{origin_name}[{formatted_args}]"

    if hasattr(type_hint, "__name__"):
        return type_hint.__name__

    return str(type_hint).replace("typing.", "")


class Graph:
    """Define a computation graph from nodes.

    Graph is a pure structure definition - it describes what nodes exist and how
    they connect.

    By default, edges are inferred automatically: if node A produces output "x"
    and node B has input "x", an edge A→B is created.

    For cyclic graphs with shared output names, use ``edges`` to declare
    topology explicitly::

        Graph([a, b, c], edges=[(a, b), (b, c), (c, a)])

    Attributes:
        name: Optional graph name (required for nesting via as_node)
        nodes: Map of node name → HyperNode
        outputs: All output names produced by nodes
        leaf_outputs: Outputs from terminal nodes (no downstream destinations)
        inputs: InputSpec describing required and optional parameters plus bound values
        has_cycles: True if graph contains cycles
        has_async_nodes: True if any FunctionNode is async
        strict_types: If True, type validation between nodes is enabled
        definition_hash: Merkle-tree hash of graph structure (for caching)
        default_event_processors: Event processors carried by this graph
            (see with_processors); runners merge them in front of call-site
            event_processors

    Example:
        >>> @node(output_name="doubled")
        ... def double(x: int) -> int:
        ...     return x * 2
        >>> @node(output_name="result")
        ... def add_one(doubled: int) -> int:
        ...     return doubled + 1
        >>> g = Graph([double, add_one])
        >>> g.inputs.required
        ('x',)
        >>> g.outputs
        ('doubled', 'result')
    """

    def __init__(
        self,
        nodes: list[HyperNode],
        *,
        edges: list[tuple] | None = None,
        entrypoint: str | HyperNode | list[str | HyperNode] | tuple[str | HyperNode, ...] | None = None,
        name: str | None = None,
        strict_types: bool = False,
        shared: str | list[str] | tuple[str, ...] | None = None,
        trace_io: bool = False,
    ) -> None:
        """Create a graph from nodes.

        Args:
            nodes: List of HyperNode objects
            edges: Explicit edge declarations. Each edge is a tuple of
                ``(source, target)`` or ``(source, target, values)`` where
                source/target are node names (str) or node objects, and values
                is a str or list of str specifying which outputs flow on the
                edge. If omitted on a 2-tuple, values are auto-detected from
                the intersection of source outputs and target inputs. Edges
                with no matching values become ordering-only edges.
                When ``edges`` is provided WITHOUT ``shared``, auto-inference
                is disabled and the declared edges are the only data edges
                (explicit mode). When ``shared`` is also provided, auto-inference
                still runs for non-shared params and the declared edges are
                added on top, typically as ordering-only edges (additive mode).
                See :doc:`/05-how-to/declare-edges-explicitly`.
            entrypoint: Convenience shortcut for ``with_entrypoint(...)``.
                Accepts a node name/object or a list/tuple of node names/objects
                and applies the same validation and semantics as
                ``with_entrypoint``.
            name: Optional graph name for nesting
            strict_types: If True, validate type compatibility between connected
                         nodes at graph construction time. Calls _validate_types()
                         which raises GraphConfigError on missing annotations or
                         type mismatches. Default is False (no type checking).
            shared: Parameter names that are shared state across the graph.
                Accepts a single parameter name or a list/tuple of names.
                Shared params are excluded from auto-wiring (no data edges
                inferred) and allow multiple producers without conflict.
                Nodes read the latest value from run state. The user must
                provide ordering via ``edges`` or ``emit/wait_for``.
                Shared params are required at ``run()`` time unless bound.
            trace_io: Default for every node in this graph: attach node inputs
                and outputs to their observability spans. A node that declares
                its own ``trace_io=True/False`` overrides this; a node leaving
                it ``None`` follows this default. Off by default. Metadata
                only — it does not change graph structure, ``definition_hash``,
                or anything a durable record stores.
        """
        self.name = name
        self._trace_io = _validate_trace_io(trace_io)
        self._strict_types = strict_types
        self._shared = self._normalize_shared(shared)
        self._bound: dict[str, Any] = {}
        self._selected: tuple[str, ...] | None = None
        self._default_event_processors: tuple[EventProcessor, ...] = ()
        self._bound_runner: Any = None
        self._provider_limit: ProcessLocalLimiter | None = None
        self._nodes = self._build_nodes_dict(nodes)
        self._validate_shared_params()
        self._entrypoints = self._normalize_constructor_entrypoints(entrypoint)
        self._explicit_edges = self._normalize_edges(edges) if edges is not None else None
        # Precondition for _build_graph: its mutex expansion walks nx.descendants()
        # from every gate target, so each target must name a real node first --
        # otherwise a typo surfaces as a raw NetworkXError instead of this error.
        validate_gate_targets(self._nodes)
        self._nx_graph = self._build_graph(nodes)
        self._cached_hash: str | None = None
        self._cached_structural_hash: str | None = None
        self._controlled_by: dict[str, list[str]] | None = None
        self._execution_plan: tuple[PlannedNode, ...] | None = None
        self._validate()
        # Eagerly compute inputs so bind-conflict validation fires at build time.
        _ = self.inputs

    def _normalize_constructor_entrypoints(
        self,
        entrypoint: str | HyperNode | list[str | HyperNode] | tuple[str | HyperNode, ...] | None,
    ) -> tuple[str, ...] | None:
        """Normalize constructor ``entrypoint=`` into validated tuple form."""
        if entrypoint is None:
            return None

        if isinstance(entrypoint, (str, HyperNode)):
            node_names = (entrypoint.name,) if isinstance(entrypoint, HyperNode) else (entrypoint,)
        elif isinstance(entrypoint, (list, tuple)):
            node_names = tuple(name.name if isinstance(name, HyperNode) else name for name in entrypoint)  # type: ignore[assignment]
        else:
            raise GraphConfigError("entrypoint must be a node name (str), node object, or a list/tuple of node names/objects")

        if not node_names:
            raise GraphConfigError("entrypoint cannot be empty")

        self._validate_entrypoint_names(node_names)
        return tuple(dict.fromkeys(node_names))

    def _normalize_shared(self, shared: str | list[str] | tuple[str, ...] | None) -> frozenset[str]:
        """Normalize constructor ``shared=`` into a deduplicated frozenset."""
        if shared is None:
            return frozenset()

        if isinstance(shared, str):
            names = (shared,)
        elif isinstance(shared, (list, tuple)):
            names = tuple(shared)  # type: ignore[assignment]
        else:
            raise GraphConfigError("shared must be a parameter name (str) or a list/tuple of parameter names")

        for name in names:
            if not isinstance(name, str):
                raise GraphConfigError(f"shared parameter names must be strings, got {type(name).__name__}")

        return frozenset(dict.fromkeys(names))

    def _validate_shared_params(self) -> None:
        """Validate that shared param names actually exist as outputs in the graph."""
        if not self._shared:
            return
        all_outputs: set[str] = set()
        data_outputs: set[str] = set()
        for node in self._nodes.values():
            all_outputs.update(node.outputs)
            data_outputs.update(node.data_outputs)
        unknown = sorted(self._shared - all_outputs)
        if unknown:
            raise GraphConfigError(f"shared params {unknown} are not produced by any node.\nAvailable outputs: {sorted(all_outputs)}")
        emit_only = sorted(
            name
            for name in self._shared
            if name not in data_outputs or any(name in node.outputs and name not in node.data_outputs for node in self._nodes.values())
        )
        if emit_only:
            raise GraphConfigError(
                f"shared params {emit_only} must be produced by data outputs only, not by an emit-only signal.\n"
                f"Available data outputs: {sorted(data_outputs)}"
            )

    def _validate_shared_connectivity(self, G: nx.DiGraph, nodes: list[HyperNode]) -> None:
        """Validate that shared params don't leave the graph disconnected.

        After auto-wiring with shared params excluded, some nodes may become
        unreachable. Report the gap so the user can add ordering edges.
        """
        undirected = G.to_undirected()
        components = list(nx.connected_components(undirected))
        if len(components) <= 1:
            return

        # Build a readable description of each island
        islands: list[str] = []
        for component in sorted(components, key=lambda c: min(c)):
            # Show edges within this island
            edges_in = []
            for u, v, data in G.edges(data=True):
                if u in component and v in component:
                    value_names = data.get("value_names", [])
                    label = f"({', '.join(value_names)})" if value_names else ""
                    edge_type = data.get("edge_type", "data")
                    style = " (control)" if edge_type == "control" else ""
                    edges_in.append(f"    {u} -> {v}{' ' + label if label else ''}{style}")

            node_list = sorted(component)
            edge_desc = "\n".join(edges_in) if edges_in else "    (no edges)"
            islands.append(f"  [{', '.join(node_list)}]\n{edge_desc}")

        raise GraphConfigError(
            f"Graph is disconnected after auto-wiring with shared={sorted(self._shared)}.\n\n"
            f"These groups of nodes have no edges connecting them:\n\n" + "\n\n".join(islands) + "\n\n"
            "How to fix:\n"
            "  Add edges=[(node_a, node_b), ...] or emit/wait_for to connect them."
        )

    def _validate_entrypoint_names(self, node_names: tuple[str, ...]) -> None:
        """Validate entrypoint node names and ensure they are non-gate nodes."""
        from hypergraph.nodes.gate import GateNode

        for name in node_names:
            if not isinstance(name, str):
                raise GraphConfigError(f"Entry point names must be strings, got {type(name).__name__}")

            if name not in self._nodes:
                raise GraphConfigError(
                    f"Unknown entry point node: '{name}'\n\n  -> '{name}' is not in the graph\n  -> Available nodes: {sorted(self._nodes.keys())}"
                )
            if isinstance(self._nodes[name], GateNode):
                raise GraphConfigError(
                    f"Cannot use gate '{name}' as entry point\n\n"
                    f"  -> Gates control routing, they cannot be entry points\n\n"
                    f"How to fix:\n"
                    f"  Use a non-gate node as the entry point"
                )

    @property
    def controlled_by(self) -> dict[str, list[str]]:
        """Map of node_name -> list of controlling gate names."""
        if self._controlled_by is None:
            self._controlled_by = self._compute_controlled_by()
        return self._controlled_by

    def execution_plan(self) -> tuple[PlannedNode, ...]:
        """What this graph MAY do, in execution order, before it does any of it.

        The topology is settled at construction, so this needs no run: a
        topological ordering of the nodes, each marked ``certain`` when
        nothing gates it and merely possible when a gate or route controls
        it (:attr:`controlled_by`). A progress surface renders the certain
        ones as work still to come and the rest distinctly — a node behind a
        route may never run at all, and drawing it as pending would be a
        promise the graph never made.

        A cycle (an agentic loop's back edge) has no topological order; its
        nodes still appear, in construction order, because "which nodes
        exist" stays answerable when "in what order" does not.

        Returns:
            One :class:`~hypergraph.events.types.PlannedNode` per node.
        """
        if self._execution_plan is None:
            self._execution_plan = self._compute_execution_plan()
        return self._execution_plan

    def _compute_execution_plan(self) -> tuple[PlannedNode, ...]:
        from hypergraph.events.types import PlannedNode

        try:
            order = list(nx.topological_sort(self._nx_graph))
        except nx.NetworkXUnfeasible:
            order = []
        seen = set(order)
        order += [name for name in self._nodes if name not in seen]
        return tuple(
            PlannedNode(
                name=name,
                certain=not self.controlled_by.get(name),
                fans_out=getattr(self._nodes[name], "map_config", None) is not None,
            )
            for name in order
            if name in self._nodes
        )

    def _compute_controlled_by(self) -> dict[str, list[str]]:
        from hypergraph.nodes.gate import END, GateNode

        controlled_by: dict[str, list[str]] = {}
        for node in self._nodes.values():
            if isinstance(node, GateNode):
                for target in node.targets:
                    if target is not END and target in self._nodes:
                        controlled_by.setdefault(target, []).append(node.name)
        return controlled_by

    @property
    def nodes(self) -> dict[str, HyperNode]:
        """Map of node name -> node object."""
        return dict(self._nodes)  # Return copy to prevent mutation

    def iter_nodes(self) -> Iterable[HyperNode]:
        """Iterate over all nodes without copying the internal dict."""
        return self._nodes.values()

    @property
    def strict_types(self) -> bool:
        """Whether type validation is enabled for this graph.

        When True, type compatibility between connected nodes is validated
        at graph construction time via _validate_types().
        """
        return self._strict_types

    @property
    def nx_graph(self) -> nx.DiGraph:
        """Underlying NetworkX graph."""
        return self._nx_graph

    @property
    def outputs(self) -> tuple[str, ...]:
        """All unique output names produced by nodes."""
        return _unique_outputs(self._nodes.values())

    @property
    def leaf_outputs(self) -> tuple[str, ...]:
        """Unique outputs from leaf nodes (no downstream destinations)."""
        leaves = [self._nodes[name] for name in self._nodes if self._nx_graph.out_degree(name) == 0]
        return _unique_outputs(leaves)

    @functools.cached_property
    def inputs(self) -> InputSpec:
        """Graph input specification (cached per instance)."""
        return compute_input_spec(
            self._nodes,
            self._nx_graph,
            self._bound,
            entrypoints=self._entrypoints,
            selected=self._selected,
        )

    @functools.cached_property
    def self_producers(self) -> dict[str, set[str]]:
        """Map output_name → set of node names that produce it.

        Used by the staleness detector: a node skips staleness checks for
        outputs it produces itself, even when other nodes in the same cycle
        also produce that output. This prevents infinite loops in accumulator
        patterns like ``add_response(messages) -> messages``.

        Cyclic re-execution should instead be driven by gates (``@route``).
        """
        output_sources = self._collect_output_sources(list(self._nodes.values()))
        return {output: set(sources) for output, sources in output_sources.items()}

    @functools.cached_property
    def downstream_produced(self) -> dict[str, frozenset[str]]:
        """Map node_name → frozenset of params produced by descendants only.

        In a DAG, when ALL producers of a param are descendants (downstream)
        of the consuming node, their writes should not trigger re-execution —
        the natural execution order is consumer-first, producer-second, and
        the producer's output is the final value, not a signal to loop.

        Only computed for acyclic graphs; returns empty for cyclic ones
        (where staleness is driven by gates instead).
        """
        if self.has_cycles:
            return {}

        from hypergraph.graph.input_spec import _data_only_subgraph

        data_graph = _data_only_subgraph(self._nx_graph)
        result: dict[str, frozenset[str]] = {}
        for node_name in data_graph.nodes():
            node = self._nodes.get(node_name)
            if node is None:
                continue
            descendants = nx.descendants(data_graph, node_name)
            exempt = frozenset(param for param in node.inputs if (producers := self.self_producers.get(param)) and producers <= descendants)
            if exempt:
                result[node_name] = exempt
        return result

    @functools.cached_property
    def sole_producers(self) -> dict[str, str]:
        """Map output_name → node_name for outputs with exactly one producer.

        Convenience accessor; prefer ``self_producers`` for staleness checks.
        """
        return {output: next(iter(nodes)) for output, nodes in self.self_producers.items() if len(nodes) == 1}

    @functools.cached_property
    def input_data_producers(self) -> dict[str, dict[str, frozenset[str]]]:
        """Map node_name -> input_name -> producers on incoming DATA/ORDERING edges.

        In explicit-edge graphs, this captures exactly which producers are
        wired to each input. The runner uses it to avoid marking a node stale
        when an identically named value changes via a non-wired producer.

        For shared params, the explicit edge becomes ordering-only (data flows
        through state). We include ordering-edge predecessors that produce a
        shared param consumed by the target, so the staleness check can
        distinguish "my upstream updated messages" from "some downstream node
        updated messages".
        """
        producer_map: dict[str, dict[str, set[str]]] = {}
        for src, dst, data in self._nx_graph.edges(data=True):
            edge_type = data.get("edge_type")
            if edge_type == "data":
                for value_name in data.get("value_names", []):
                    producer_map.setdefault(dst, {}).setdefault(value_name, set()).add(src)
            elif edge_type == "ordering" and self._shared:
                # Ordering edges from shared params: src produces a shared
                # param that dst consumes — record as a legitimate producer.
                src_outputs = set(self._nodes[src].outputs)
                dst_inputs = set(self._nodes[dst].inputs)
                for param in src_outputs & dst_inputs & self._shared:
                    producer_map.setdefault(dst, {}).setdefault(param, set()).add(src)

        frozen: dict[str, dict[str, frozenset[str]]] = {}
        for node_name, inputs in producer_map.items():
            frozen[node_name] = {input_name: frozenset(names) for input_name, names in inputs.items()}
        return frozen

    @functools.cached_property
    def explicit_predecessors(self) -> dict[str, frozenset[str]]:
        """Map node_name -> direct predecessors declared via explicit edges.

        Only populated for graphs built with ``edges=[...]``. This captures the
        user-declared topology directly from constructor edge specs (data and
        ordering declarations alike), and is used by scheduler readiness checks
        to enforce predecessor-driven startup semantics.
        """
        if self._explicit_edges is None:
            return {}

        predecessors: dict[str, set[str]] = {}
        for src, dst, _value_names in self._explicit_edges:
            predecessors.setdefault(dst, set()).add(src)

        return {node_name: frozenset(sources) for node_name, sources in predecessors.items()}

    @property
    def has_explicit_edges(self) -> bool:
        """Whether the graph was built in explicit-edges mode."""
        return self._explicit_edges is not None

    def _get_edge_produced_values(self) -> set[str]:
        """Get all value names that are produced by data edges."""
        return get_edge_produced_values(self._nx_graph)

    def _get_emit_only_outputs(self) -> set[str]:
        """Get outputs that are only emitted (ordering signals, not data)."""
        data_outputs: set[str] = set()
        all_outputs: set[str] = set()
        for node in self._nodes.values():
            data_outputs.update(node.data_outputs)
            all_outputs.update(node.outputs)
        return all_outputs - data_outputs

    def _sources_of(self, output: str) -> list[str]:
        """Get all nodes that produce the given output."""
        return sources_of(output, self._nodes)

    def _build_nodes_dict(self, nodes: list[HyperNode]) -> dict[str, HyperNode]:
        """Build nodes dict, raising immediately on duplicate names."""
        result: dict[str, HyperNode] = {}
        for node in nodes:
            if node.name in result:
                raise GraphConfigError(
                    f"Duplicate node name: '{node.name}'\n\n"
                    f"  -> First defined: {result[node.name]}\n"
                    f"  -> Also defined: {node}\n\n"
                    f"How to fix: Rename one of the nodes"
                )
            result[node.name] = node
        return result

    def _collect_output_sources(self, nodes: list[HyperNode]) -> dict[str, list[str]]:
        """Collect all nodes that produce each output name.

        Returns a mapping from output name to list of node names that produce it.
        Used for detecting duplicate outputs before validating mutex exclusivity.
        """
        output_sources: dict[str, list[str]] = {}
        for node in nodes:
            for output in node.outputs:
                output_sources.setdefault(output, []).append(node.name)
        return output_sources

    def _normalize_edges(
        self,
        edges: list[tuple],
    ) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
        """Normalize edge specs to frozen (source, target, value_names) triples.

        Supports:
        - 2-tuple: (source, target) — values inferred from output/input overlap
        - 3-tuple: (source, target, values) — explicit value names

        Source/target can be node name strings or HyperNode objects.
        """
        normalized: list[tuple[str, str, tuple[str, ...]]] = []
        for edge in edges:
            if not isinstance(edge, tuple) or len(edge) not in (2, 3):
                raise GraphConfigError(
                    f"Edge must be a 2-tuple or 3-tuple, got {type(edge).__name__} with {len(edge) if isinstance(edge, tuple) else '?'} elements"
                )

            src_raw, dst_raw = edge[0], edge[1]
            src = src_raw.name if isinstance(src_raw, HyperNode) else src_raw
            dst = dst_raw.name if isinstance(dst_raw, HyperNode) else dst_raw

            if src not in self._nodes:
                raise GraphConfigError(f"Edge references unknown source node '{src}'")
            if dst not in self._nodes:
                raise GraphConfigError(f"Edge references unknown target node '{dst}'")

            if len(edge) == 3:
                values = edge[2]
                if isinstance(values, str):
                    values = [values]
                src_outputs = set(self._nodes[src].outputs)
                dst_inputs = set(self._nodes[dst].inputs)
                for v in values:
                    if v not in src_outputs:
                        raise GraphConfigError(f"Edge ({src}, {dst}): '{v}' is not an output of '{src}'. Outputs: {self._nodes[src].outputs}")
                    if v not in dst_inputs:
                        raise GraphConfigError(f"Edge ({src}, {dst}): '{v}' is not an input of '{dst}'. Inputs: {self._nodes[dst].inputs}")
                # Shared params become ordering-only (data flows through state)
                value_names = tuple(v for v in dict.fromkeys(values) if v not in self._shared)
            else:
                # Infer from intersection (preserve target input order)
                # Shared params excluded — they don't create data edges
                src_outputs = set(self._nodes[src].outputs)
                value_names = tuple(v for v in self._nodes[dst].inputs if v in src_outputs and v not in self._shared)
                # Empty intersection is allowed — creates ordering-only edge

            normalized.append((src, dst, value_names))

        return tuple(normalized)

    def _add_explicit_data_edges(
        self,
        G: nx.DiGraph,
        normalized_edges: tuple[tuple[str, str, tuple[str, ...]], ...],
    ) -> None:
        """Add user-declared edges to the graph.

        Edges with values get edge_type="data". Edges with no values
        (empty intersection) get edge_type="ordering" (structural dependency).
        """
        from collections import defaultdict

        data_edges: dict[tuple[str, str], list[str]] = defaultdict(list)
        ordering_pairs: set[tuple[str, str]] = set()

        for src, dst, value_names in normalized_edges:
            if value_names:
                data_edges[(src, dst)].extend(value_names)
            else:
                ordering_pairs.add((src, dst))

        # Add data edges (dedup value_names per pair, union with existing)
        for (src, dst), names in data_edges.items():
            deduped = list(dict.fromkeys(names))
            if G.has_edge(src, dst) and G[src][dst].get("edge_type") == "data":
                existing = G[src][dst].get("value_names", [])
                merged = list(dict.fromkeys(existing + deduped))
                G[src][dst]["value_names"] = merged
            else:
                G.add_edge(src, dst, edge_type="data", value_names=deduped)

        # Add ordering-only edges (skip if data edge already exists)
        for src, dst in ordering_pairs:
            if not G.has_edge(src, dst):
                G.add_edge(src, dst, edge_type="ordering", value_names=[])

    def _build_graph(self, nodes: list[HyperNode]) -> nx.DiGraph:
        """Build NetworkX DiGraph from nodes.

        Construction makes two independent choices: whether to infer data
        edges from matching output/input names, and whether to add the
        user-declared edges. Declared edges without shared params disable
        inference (``edges=[]`` counts as declared: it means "no edges");
        with shared params, inference stays on for non-shared values and
        declared edges land on top.
        """
        G = nx.DiGraph()
        self._add_nodes_to_graph(G, nodes)

        output_to_sources = self._collect_output_sources(nodes)
        # Shared params allow multiple producers — exclude from conflict checks
        conflict_sources = {k: v for k, v in output_to_sources.items() if k not in self._shared} if self._shared else output_to_sources

        infer_data_edges = self._explicit_edges is None or bool(self._shared)
        add_declared_edges = self._explicit_edges is not None

        if infer_data_edges:
            self._add_data_edges(G, nodes, output_to_sources)
        if add_declared_edges:
            assert self._explicit_edges is not None
            self._add_explicit_data_edges(G, self._explicit_edges)
        self._add_control_edges(G, nodes)
        self._add_ordering_edges(G, nodes, output_to_sources)
        # Conflict validation trusts declared topology only when inference
        # is off; with inference on, contested name-matches need auto-mode
        # analysis even if declared edges were also added.
        validate_output_conflicts(G, nodes, conflict_sources, explicit_edges=not infer_data_edges)

        if self._shared:
            self._validate_shared_connectivity(G, nodes)

        return G

    def _add_nodes_to_graph(self, G: nx.DiGraph, nodes: list[HyperNode]) -> None:
        """Add nodes with flattened attributes to the graph."""
        for node in nodes:
            attrs = node.nx_attrs
            attrs["parent"] = None  # Root-level nodes
            G.add_node(node.name, **attrs)

    def _add_data_edges(
        self,
        G: nx.DiGraph,
        nodes: list[HyperNode],
        output_to_sources: dict[str, list[str]],
    ) -> None:
        """Infer implicit data edges by realizable producer->consumer handoff.

        For each consumer input name, all matching producers are considered.
        Then producer-shadow elimination is applied:
        remove producer ``u -> v (p)`` iff every valid alternate path by which
        ``p`` could flow from ``u`` to ``v`` passes through another producer of
        ``p`` first.

        Ambiguous cycle inputs are rejected when multiple non-shadowed
        producers remain for the same ``(consumer, input_name)`` pair.
        """
        from collections import defaultdict

        # Build producer candidates per (consumer, input_name).
        # Shared params are excluded — they flow through run state, not edges.
        by_input: dict[tuple[str, str], list[str]] = {}
        for consumer in nodes:
            for param in consumer.inputs:
                if param in self._shared:
                    continue
                producers = [producer for producer in output_to_sources.get(param, [])]
                if producers:
                    by_input[(consumer.name, param)] = list(dict.fromkeys(producers))

        if not by_input:
            return

        by_input = self._apply_shadow_elimination(nodes, by_input, output_to_sources)
        self._validate_no_cycle_input_ambiguity(nodes, by_input)

        # Group value names by (source, target) pair because DiGraph supports
        # one edge per pair.
        edge_values: dict[tuple[str, str], list[str]] = defaultdict(list)
        for (consumer, param), producers in by_input.items():  # type: ignore[assignment]
            for producer in producers:
                edge_values[(producer, consumer)].append(param)  # type: ignore[index]

        G.add_edges_from(
            (
                src,
                dst,
                {
                    "edge_type": "data",
                    "value_names": list(dict.fromkeys(names)),
                },
            )
            for (src, dst), names in edge_values.items()
        )

    def _add_control_edges(
        self,
        G: nx.DiGraph,
        nodes: list[HyperNode],
    ) -> None:
        """Add control edges from gate nodes to their targets.

        Control edges indicate routing relationships but don't carry data.
        """
        from hypergraph.nodes.gate import END, GateNode

        for node in nodes:
            if not isinstance(node, GateNode):
                continue

            for target in node.targets:
                if target is END:
                    continue  # END is not a node
                if target in G.nodes and not G.has_edge(node.name, target):
                    # Only add control edge if no data edge exists
                    G.add_edge(node.name, target, edge_type="control")

    def _add_ordering_edges(
        self,
        G: nx.DiGraph,
        nodes: list[HyperNode],
        output_to_sources: dict[str, list[str]],
    ) -> None:
        """Add ordering edges for wait_for dependencies.

        Ordering edges connect each producer of a wait_for value to the
        consumer node. They carry no data but express execution order.
        Only added if no data or control edge already exists between the pair.
        """
        for node in nodes:
            for name in node.wait_for:
                producers = output_to_sources.get(name, [])
                if not producers:
                    continue  # Validation catches missing producers
                for producer in producers:
                    if producer == node.name:
                        continue  # Skip self-loops
                    if not G.has_edge(producer, node.name):
                        G.add_edge(
                            producer,
                            node.name,
                            edge_type="ordering",
                            value_names=[name],
                        )

    def _apply_shadow_elimination(
        self,
        nodes: list[HyperNode],
        by_input: dict[tuple[str, str], list[str]],
        output_to_sources: dict[str, list[str]],
    ) -> dict[tuple[str, str], list[str]]:
        """Remove shadowed producer candidates from implicit input wiring.

        Shadow rule:
        For consumer input ``p``, producer edge ``u -> v (p)`` is removed iff:
        1) ``u -> v`` has at least one alternate execution path
           (excluding the direct candidate edge), and
        2) every such path passes through another producer of ``p`` first.
        """
        candidate_graph = nx.DiGraph()
        candidate_graph.add_nodes_from(node.name for node in nodes)
        for (consumer, _param), producers in by_input.items():
            for producer in producers:
                candidate_graph.add_edge(producer, consumer)
        self._add_candidate_control_and_ordering_edges(candidate_graph, nodes, output_to_sources)
        invalid_nodes_by_consumer = self._invalid_shadow_path_nodes_by_consumer(nodes)

        pruned: dict[tuple[str, str], list[str]] = {}
        for key, producers in by_input.items():
            consumer, param = key
            if len(producers) <= 1:
                pruned[key] = producers
                continue

            kept = [
                producer
                for producer in producers
                if not self._is_shadowed_producer(
                    candidate_graph=candidate_graph,
                    producer=producer,
                    consumer=consumer,
                    competing_producers=set(producers),
                    invalid_path_nodes=invalid_nodes_by_consumer.get(consumer),
                )
            ]

            if kept:
                pruned[key] = kept
            else:
                raise GraphConfigError(_ambiguous_producer_message(param, consumer, sorted(producers)))

        return pruned

    def _invalid_shadow_path_nodes_by_consumer(self, nodes: list[HyperNode]) -> dict[str, set[str]]:
        """Nodes that should not be traversed in shadow-path checks per consumer.

        For gate consumers, paths that route through the gate's own targets are
        not considered valid evidence of upstream shadowing. Those targets are
        activated by the gate decision itself and would otherwise create
        circular self-justifying paths (gate -> target ... -> gate).
        """
        from hypergraph.nodes.gate import END, GateNode

        invalid: dict[str, set[str]] = {}
        for node in nodes:
            if not isinstance(node, GateNode):
                continue
            blocked = {target for target in node.targets if target is not END and target != node.name}
            if blocked:
                invalid[node.name] = blocked
        return invalid

    def _is_shadowed_producer(
        self,
        *,
        candidate_graph: nx.DiGraph,
        producer: str,
        consumer: str,
        competing_producers: set[str],
        invalid_path_nodes: set[str] | None = None,
    ) -> bool:
        """Whether producer->consumer is shadowed by other producers.

        Edge ``producer -> consumer`` is shadowed when every alternate path from
        producer to consumer (excluding the direct edge) must pass through at
        least one other competing producer first.
        """
        others = competing_producers - {producer}
        if not others:
            return False

        blocked = set(invalid_path_nodes or ())

        has_alt_path = self._has_path_avoiding_nodes(
            candidate_graph,
            producer,
            consumer,
            blocked_nodes=blocked,
            skip_edge=(producer, consumer),
        )
        if not has_alt_path:
            return False

        has_path_without_others = self._has_path_avoiding_nodes(
            candidate_graph,
            producer,
            consumer,
            blocked_nodes=blocked | (others - {consumer}),
            skip_edge=(producer, consumer),
        )
        return not has_path_without_others

    def _add_candidate_control_and_ordering_edges(
        self,
        graph: nx.DiGraph,
        nodes: list[HyperNode],
        output_to_sources: dict[str, list[str]],
    ) -> None:
        """Add control/order precedence edges used for cycle-context detection."""
        from hypergraph.nodes.gate import END, GateNode

        node_names = {node.name for node in nodes}

        for node in nodes:
            if isinstance(node, GateNode):
                for target in node.targets:
                    if target is END or target not in node_names:
                        continue
                    graph.add_edge(node.name, target)

            for wait_name in node.wait_for:
                for producer in output_to_sources.get(wait_name, []):
                    if producer != node.name:
                        graph.add_edge(producer, node.name)

    def _validate_no_cycle_input_ambiguity(
        self,
        nodes: list[HyperNode],
        by_input: dict[tuple[str, str], list[str]],
    ) -> None:
        """Reject cycle inputs that still have multiple producer candidates."""
        from hypergraph.nodes.gate import GateNode

        node_by_name = {node.name: node for node in nodes}
        candidate_graph = nx.DiGraph()
        candidate_graph.add_nodes_from(node.name for node in nodes)
        for (consumer, _param), producers in by_input.items():
            for producer in producers:
                candidate_graph.add_edge(producer, consumer)

        cycle_nodes: set[str] = set()
        for component in nx.strongly_connected_components(candidate_graph):
            comp = set(component)
            if len(comp) > 1 or any(candidate_graph.has_edge(n, n) for n in comp):
                cycle_nodes.update(comp)

        for (consumer, param), producers in by_input.items():
            if consumer not in cycle_nodes:
                continue
            if isinstance(node_by_name.get(consumer), GateNode):
                continue
            external_producers = [p for p in producers if p != consumer]
            if len(external_producers) <= 1:
                continue
            raise GraphConfigError(_ambiguous_producer_message(param, consumer, sorted(external_producers)))

    def _has_path_avoiding_nodes(
        self,
        graph: nx.DiGraph,
        source: str,
        target: str,
        *,
        blocked_nodes: set[str],
        skip_edge: tuple[str, str] | None = None,
    ) -> bool:
        """Return True if a path exists while avoiding blocked nodes."""
        from collections import deque

        queue: deque[str] = deque([source])
        visited: set[str] = {source}

        while queue:
            node_name = queue.popleft()
            for nxt in graph.successors(node_name):
                if skip_edge is not None and (node_name, nxt) == skip_edge:
                    continue
                if nxt in blocked_nodes and nxt != target:
                    continue
                if nxt == target:
                    return True
                if nxt in visited:
                    continue
                visited.add(nxt)
                queue.append(nxt)

        return False

    def bind(self, _values: dict[str, Any] | None = None, /, **values: Any) -> Graph:
        """Bind default values. Returns new Graph (immutable).

        Accepts graph input names in the current configured scope. A namespaced
        GraphNode input may be addressed with either its resolved address or a
        nested dict:

            graph.bind(A={"x": v})       # nested-dict kwarg (recommended)
            graph.bind({"A.x": v})       # positional dict with resolved address
            inner.bind(x=v)              # bind on the inner Graph itself

        Bound values act as pre-filled run() values -- overridable at run time
        (an override emits a UserWarning). If you want to bind a value that
        would normally be produced upstream, first slice the graph with
        ``with_entrypoint()`` / ``select()`` so that value becomes a true
        graph input.

        One graph owns a binding. To lift a value a nested graph binds, unbind
        it there before nesting, then bind it here:

            Graph([inner.unbind("x").as_node()]).bind(x=v)

        Raises:
            ValueError: If a key is not a valid graph input in the current scope.
            GraphConfigError: If a nested graph in the current scope already
                binds the same address, even to the same value.
        """
        from hypergraph.graph.addressing import flatten_subgraph_addressing, format_did_you_mean

        merged: dict[str, Any] = {}
        if _values is not None:
            merged.update(_values)
        if values:
            overlap = sorted(set(merged) & set(values))
            if overlap:
                raise ValueError(f"Bind keys provided in both positional dict and kwargs: {overlap}. Use one source per key.")
            merged.update(values)

        canonical = flatten_subgraph_addressing(merged, self)

        valid_names = set(self.inputs.all)
        output_names = set(self.outputs)

        for key in canonical:
            if key not in valid_names:
                if key in output_names:
                    raise ValueError(
                        f"Cannot bind '{key}': bind() only accepts graph inputs in the current scope.\n\n"
                        f"  -> '{key}' is an output of the active graph, not an input\n\n"
                        f"How to fix:\n"
                        f"  Slice the graph first so '{key}' becomes an input, then bind it:\n"
                        f"    graph = graph.with_entrypoint('<downstream_node>').bind({key}=...)\n"
                        f"  You can also use Graph(..., entrypoint='<downstream_node>') when constructing the graph."
                    )
                suggestion = format_did_you_mean(key, valid_names)
                hint = f" {suggestion}" if suggestion else ""
                raise ValueError(f"Cannot bind '{key}': not a graph input in the current scope.{hint} Valid inputs: {sorted(valid_names)}")

        new_graph = self._shallow_copy()
        new_graph._bound = {**self._bound, **canonical}
        _ = new_graph.inputs
        return new_graph

    def _with_enclosing_values(self, values: dict[str, Any]) -> Graph:
        """Return this graph holding values an enclosing graph's definition supplies to it."""
        if not values:
            return self
        held = self._shallow_copy()
        held._bound.update(values)
        spec = self.inputs
        held.inputs = InputSpec(
            required=tuple(name for name in spec.required if name not in values),
            optional=(*spec.optional, *(name for name in spec.required if name in values)),
            bound={**spec.bound, **values},
        )
        return held

    def unbind(self, *keys: str) -> Graph:
        """Remove specific bindings. Returns new Graph."""
        new_graph = self._shallow_copy()
        new_graph._bound = {k: v for k, v in self._bound.items() if k not in keys}
        return new_graph

    def select(self, *names: str) -> Graph:
        """Set default output selection. Returns new Graph (immutable).

        Controls which outputs are returned by runner.run() and which outputs
        are visible when this graph is used as a nested node via as_node().

        Also narrows execution to the nodes needed for the selected outputs:
        a node that feeds none of them does not run, even when all of its
        inputs are provided, and ``graph.inputs`` lists only the parameters
        of the nodes left in scope. The one widening: a needed gate keeps all
        of its targets, everything downstream of them, and whatever those
        nodes need, in scope, since the route is chosen at run time. Pruning
        is at this graph's node level: a needed nested graph runs its inner
        graph in full unless that graph has its own ``select``. To also skip
        upstream producers and supply their values directly, use
        ``with_entrypoint()``.

        Args:
            *names: Output names to include. Must be valid graph outputs.

        Returns:
            New Graph with default selection set.

        Raises:
            ValueError: If any name is not a graph output.
            GraphConfigError: If entrypoints are configured and a selected
                output's producer is not reachable from them.

        Example:
            >>> graph = Graph([embed, retrieve, generate]).select("answer")
            >>> result = runner.run(graph, inputs)
            >>> assert list(result.keys()) == ["answer"]

            >>> # As nested node, only "answer" is visible to the parent graph
            >>> outer = Graph([graph.as_node(), postprocess])
        """
        from hypergraph.graph.addressing import format_did_you_mean

        all_outputs = set(self.outputs)
        invalid = [n for n in names if n not in all_outputs]
        if invalid:
            # One clause per rejected name: select() reports the whole list at
            # once, so an unkeyed suggestion would read as the answer for all
            # of them.
            clauses = [f"\n  - {name!r}: {clause}" for name in invalid if (clause := format_did_you_mean(name, all_outputs))]
            raise ValueError(f"Cannot select {invalid}: not graph outputs. Valid outputs: {self.outputs}" + "".join(clauses))
        if len(names) != len(set(names)):
            raise ValueError(f"select() requires unique output names. Received: {names}")

        new_graph = self._shallow_copy()
        new_graph._selected = names
        new_graph._validate_selection_reachable()
        return new_graph

    def _validate_selection_reachable(self) -> None:
        """Reject entrypoint+select combinations that cannot produce the selection.

        Only meaningful when BOTH dimensions are configured: entrypoints narrow
        the active scope to forward-reachable nodes, and a selected output whose
        producers all fall outside that scope could never be produced. Uses the
        canonical active-scope computation (never a second reachability walk).
        """
        if self._selected is None or self._entrypoints is None:
            return

        active_nodes, _ = _compute_active_scope(
            self._nodes,
            self._nx_graph,
            entrypoints=self._entrypoints,
            selected=None,
        )
        producible = {output for node in active_nodes.values() for output in node.outputs}
        unreachable = [name for name in self._selected if name not in producible]
        if not unreachable:
            return

        unreachable_str = ", ".join(f"'{name}'" for name in unreachable)
        entrypoints_str = ", ".join(f"'{name}'" for name in self._entrypoints)
        raise GraphConfigError(
            f"Selected output(s) {unreachable_str} cannot be produced from entrypoint(s) {entrypoints_str}.\n\n"
            f"  -> Every producer of {unreachable_str} is upstream of the configured entrypoints,\n"
            f"     so it would never execute.\n"
            f"  -> Outputs producible from these entrypoints: {sorted(producible)}\n\n"
            f"How to fix:\n"
            f"  - Select one of the producible outputs, OR\n"
            f"  - Move the entrypoint upstream so the producer is included, OR\n"
            f"  - Drop the entrypoint/select that excludes the producer."
        )

    def add_nodes(self, *nodes: HyperNode) -> Graph:
        """Add nodes to graph. Returns new Graph (immutable).

        Equivalent to rebuilding the graph with the combined node list, then
        replaying entrypoints/bind/select and carried event processors.
        Configured entrypoints are preserved, so the execution scope stays
        narrowed after adding nodes.

        Raises GraphConfigError if graph was constructed with explicit edges,
        or if the rebuilt graph is structurally invalid (e.g., conflicting
        producers, or a replayed selection that the preserved entrypoints
        cannot produce).
        Raises ValueError if existing bindings become invalid after
        adding nodes (e.g., a bound key becomes emit-only).
        Fix: call unbind() before add_nodes().
        """
        if self._explicit_edges is not None:
            raise GraphConfigError(
                "Cannot use add_nodes() on a graph with explicit edges.\nCreate a new Graph with the complete node and edge lists instead."
            )

        if not nodes:
            return self

        all_nodes = list(self._nodes.values()) + list(nodes)
        new_graph = Graph(
            all_nodes,
            name=self.name,
            entrypoint=list(self._entrypoints) if self._entrypoints else None,
            strict_types=self._strict_types,
            shared=sorted(self._shared) if self._shared else None,
            trace_io=self._trace_io,
        )
        new_graph._default_event_processors = self._default_event_processors
        new_graph._bound_runner = self._bound_runner
        new_graph._provider_limit = self._provider_limit

        if self._bound:
            valid_names = set(new_graph.inputs.all)
            invalid = [k for k in self._bound if k not in valid_names]
            if invalid:
                raise ValueError(
                    f"Cannot replay bind after add_nodes: {invalid} no longer valid. Call unbind({', '.join(repr(k) for k in invalid)}) first."
                )
            new_graph._bound = dict(self._bound)
            new_graph.__dict__.pop("inputs", None)

        if self._selected is not None:
            new_graph = new_graph.select(*self._selected)

        return new_graph

    @property
    def selected(self) -> tuple[str, ...] | None:
        """Default output selection, or None if all outputs are returned."""
        return self._selected

    def with_entrypoint(self, *node_names: str | HyperNode) -> Graph:
        """Set execution entry points. Returns new Graph (immutable).

        Entry points define where execution enters the graph. Upstream
        nodes are excluded — their outputs become direct user inputs.

        Works for both DAGs and cycles:
        - DAG: entry point determines where computation starts
        - Cycle: entry point determines cycle bootstrap requirements

        Chainable: ``graph.with_entrypoint("A").with_entrypoint("B")``

        Args:
            *node_names: One or more node names/objects to use as entry points.

        Returns:
            New Graph with entry points configured.

        Raises:
            GraphConfigError: If node doesn't exist or is a gate, or if a
                previously selected output becomes unreachable from the
                configured entrypoints.

        Example:
            >>> # Skip upstream, provide intermediate values directly
            >>> g = Graph([root, process, output])
            >>> g2 = g.with_entrypoint("process")
            >>> g2.inputs.required  # only process's unproduced inputs
        """
        if not node_names:
            raise GraphConfigError("entrypoint cannot be empty")

        normalized_names = tuple(name.name if isinstance(name, HyperNode) else name for name in node_names)
        self._validate_entrypoint_names(normalized_names)

        new_graph = self._shallow_copy()
        existing = self._entrypoints or ()
        new_graph._entrypoints = tuple(dict.fromkeys(existing + normalized_names))
        new_graph._validate_selection_reachable()
        return new_graph

    @property
    def entrypoints_config(self) -> tuple[str, ...] | None:
        """Configured entry points, or None if all nodes are active."""
        return self._entrypoints

    def with_processors(self, *processors: EventProcessor) -> Graph:
        """Attach default event processors. Returns new Graph (immutable).

        Carried processors travel with the graph: every runner merges them in
        front of any call-site processors —
        ``[*graph.default_event_processors, *event_processors]`` — so carrying
        processors never replaces what a caller passes, and vice versa.
        Accumulative and chainable: each call appends to the processors the
        graph already carries.

        Like call-site processors, carried processors observe only and are
        failure-isolated: a raising processor is logged and never breaks the
        run.

        Args:
            *processors: ``EventProcessor`` instances to carry.

        Returns:
            New Graph carrying ``(*existing, *processors)``.

        Raises:
            TypeError: If an argument is not an ``EventProcessor``.

        Example:
            >>> instrumented = graph.with_processors(OpenTelemetryProcessor())
            >>> SyncRunner().run(instrumented, {"x": 1})  # spans exported
        """
        from hypergraph.events.processor import EventProcessor

        for processor in processors:
            if not isinstance(processor, EventProcessor):
                raise TypeError(
                    f"with_processors() expects EventProcessor instances, got {type(processor).__name__}. "
                    "Subclass hypergraph.events.EventProcessor (or TypedEventProcessor)."
                )

        new_graph = self._shallow_copy()
        new_graph._default_event_processors = (*self._default_event_processors, *processors)
        return new_graph

    @property
    def default_event_processors(self) -> tuple[EventProcessor, ...]:
        """Event processors carried by this graph, merged into every run."""
        return self._default_event_processors

    def with_runner(self, runner: BaseRunner) -> Graph:
        """Bind a runner to this graph for durable-host serving. Returns new Graph (immutable).

        The binding is metadata only: it does not change graph structure,
        ``structural_hash``, or direct runner execution. ``serve()`` reads it
        to decide which runner executes this Definition in the host worker,
        and clones the runner onto the Run Home's checkpointer — the supplied
        runner instance is never mutated.

        Args:
            runner: A runner instance (e.g., ``SyncRunner()``, ``AsyncRunner()``).

        Returns:
            New Graph carrying the runner binding.

        Raises:
            TypeError: If ``runner`` is None or not runner-like. ``serve()``
                performs the strict ``BaseRunner`` check; the graph facade
                deliberately does not import runners at runtime (issue #264),
                matching ``GraphNode.with_runner``.

        Example:
            >>> triage = triage_graph.with_runner(SyncRunner())
            >>> host = serve(triage, home=RunHome.open("file:./runs.db"))
        """
        if runner is None or not hasattr(runner, "run"):
            raise TypeError(
                f"with_runner() expects a runner instance, got {type(runner).__name__}. Pass a runner such as SyncRunner() or AsyncRunner()."
            )
        new_graph = self._shallow_copy()
        new_graph._bound_runner = runner
        return new_graph

    @property
    def bound_runner(self) -> BaseRunner | None:
        """The runner bound via ``with_runner()``, or None when unbound (read-only)."""
        return self._bound_runner

    def with_provider_limit(self, provider_limit: ProcessLocalLimiter) -> Graph:
        """Cap how many of this graph's function nodes run at once. Returns new Graph (immutable).

        This is a work budget over a scarce process-local resource (GPU,
        local model, subprocess pool, DB connections) — never the durable
        host's active-Run cap (``RunHome.max_active_runs``), which counts
        Runs a worker executes, and not an HTTP provider's API quota, which
        belongs at the client's transport where each attempt is admitted.
        The limiter is a shared object: two concurrent Runs of this graph
        draw on the same permits, which is what a per-call runner budget
        cannot express.

        The binding is metadata only: it does not change graph structure,
        ``structural_hash``, or Definition identity. Nested graphs **are**
        covered: a graph run inside ``as_node()`` inherits this budget, and
        its own ``with_provider_limit`` composes as a narrower one on top —
        so moving a node into a nested graph never drops it out of the
        budget. Waiting for a permit is neither a failure nor a retry
        attempt.

        Args:
            provider_limit: A :class:`~hypergraph.limits.ProcessLocalLimiter`.

        Returns:
            New Graph carrying the provider-resource budget.

        Raises:
            TypeError: If ``provider_limit`` is not a ``ProcessLocalLimiter``.

        Example:
            >>> budget = ProcessLocalLimiter(max_in_flight=4)
            >>> graph = graph.with_provider_limit(budget)
        """
        if not isinstance(provider_limit, ProcessLocalLimiter):
            raise TypeError(
                f"with_provider_limit() expects a ProcessLocalLimiter, got {type(provider_limit).__name__}.\n\n"
                "How to fix:\n"
                "  Share one limiter across the work that holds the same scarce\n"
                "  process-local resource: graph.with_provider_limit(ProcessLocalLimiter(max_in_flight=4))"
            )
        new_graph = self._shallow_copy()
        new_graph._provider_limit = provider_limit
        return new_graph

    @property
    def provider_limit(self) -> ProcessLocalLimiter | None:
        """The graph-scope provider budget, or None when unset (read-only)."""
        return self._provider_limit

    def with_trace_io(self, trace_io: bool = True) -> Graph:
        """Set the graph-level input/output span-capture default. Returns new Graph.

        Same precedence as the constructor argument: a node's own explicit
        ``trace_io`` wins, otherwise this default applies. Metadata only — no
        effect on structure, ``definition_hash``, or durable records.

        Args:
            trace_io: The default to apply to nodes that do not declare one.

        Returns:
            New Graph carrying the default.

        Raises:
            TypeError: If ``trace_io`` is not a bool.

        Example:
            >>> graph = graph.with_trace_io()  # doctest: +SKIP
        """
        new_graph = self._shallow_copy()
        new_graph._trace_io = _validate_trace_io(trace_io)
        return new_graph

    @property
    def trace_io(self) -> bool:
        """The graph-level input/output span-capture default (read-only)."""
        return self._trace_io

    @property
    def has_cycles(self) -> bool:
        """True if graph contains cycles."""
        return not nx.is_directed_acyclic_graph(self._nx_graph)

    @property
    def has_async_nodes(self) -> bool:
        """True if any node requires async execution."""
        return any(node.is_async for node in self._nodes.values())

    @property
    def has_gates(self) -> bool:
        """True if any node is a gate (RouteNode or IfElseNode)."""
        return any(node.is_gate for node in self._nodes.values())

    @property
    def has_interrupts(self) -> bool:
        """True if any node is an interrupt node."""
        return any(node.is_interrupt for node in self._nodes.values())

    @property
    def interrupt_nodes(self) -> list:
        """Ordered list of interrupt node instances."""
        return [node for node in self._nodes.values() if node.is_interrupt]

    @property
    def definition_hash(self) -> str:
        """Merkle-tree hash of graph structure (cached)."""
        if self._cached_hash is None:
            self._cached_hash = self._compute_definition_hash()
        return self._cached_hash

    @property
    def code_hash(self) -> str:
        """Code-sensitive hash used by caching and change observability.

        This includes node definition hashes (function/code sensitive).
        """
        return self.definition_hash

    @property
    def structural_hash(self) -> str:
        """Hash of graph topology and node signatures (excluding function code)."""
        if self._cached_structural_hash is None:
            self._cached_structural_hash = self._compute_structural_hash()
        return self._cached_structural_hash

    def _compute_definition_hash(self) -> str:
        """Recursive Merkle-tree style hash.

        Hash includes:
        - Node names and their definition hashes (sorted for determinism)
        - Graph edges (data dependencies)

        Hash excludes:
        - Bindings (runtime values, not structure)
        - Node order in list (sorted by name)
        """
        # 1. Collect node hashes (sorted for determinism)
        node_hashes = []
        for node in sorted(self._nodes.values(), key=lambda n: n.name):
            # All nodes have definition_hash (universal capability on HyperNode)
            node_hashes.append(f"{node.name}:{node.definition_hash}")

        # 2. Include structure (edges)
        edges = sorted((u, v, ",".join(data.get("value_names", []))) for u, v, data in self._nx_graph.edges(data=True))
        edge_str = str(edges)

        # 3. Combine and hash
        combined = "|".join(node_hashes) + "|" + edge_str
        return hashlib.sha256(combined.encode()).hexdigest()

    def _compute_structural_hash(self) -> str:
        """Compute hash for resume compatibility checks.

        Includes node identity/topology and declared interfaces, but excludes
        function source code so bug-fix edits do not force forking. Each node
        reports its own ``structural_signature``; this method only composes
        those with the edge topology.
        """
        node_signatures = [node.structural_signature for node in sorted(self._nodes.values(), key=lambda n: n.name)]
        edges = sorted((u, v, ",".join(data.get("value_names", []))) for u, v, data in self._nx_graph.edges(data=True))
        edge_str = str(edges)
        return hashlib.sha256(("|".join(node_signatures) + "|" + edge_str).encode()).hexdigest()

    def _shallow_copy(self) -> Graph:
        """Create a shallow copy of this graph.

        Preserves: name, strict_types, nodes, nx_graph, cached_hash
        Creates new: _bound dict (to allow independent modifications)
        Clears: cached inputs (depends on _bound, _selected, _entrypoints)
        """
        import copy

        new_graph = copy.copy(self)
        new_graph._bound = dict(self._bound)
        # Clear cached_property values that depend on _bound / _selected / _entrypoints
        new_graph.__dict__.pop("inputs", None)
        # _selected, _entrypoints, and _default_event_processors are immutable
        # tuples (or None), safe to share via copy.copy — mutators assign fresh
        # tuples on the copy, never mutate in place.
        # All other attributes preserved: _strict_types, _nodes, _nx_graph, _cached_hash
        return new_graph

    def _validate(self) -> None:
        """Run all build-time validations."""
        # Note: Duplicate node names caught in _build_nodes_dict()
        # Note: Duplicate outputs caught in validate_output_conflicts()
        validate_graph(self._nodes, self._nx_graph, self.name, self._strict_types)
        if self.has_cycles and self._entrypoints is None:
            raise GraphConfigError(
                "Cyclic graphs require an explicit entrypoint.\n\n"
                "How to fix:\n"
                "  graph = graph.with_entrypoint('<node_name>')\n"
                "  # or Graph(..., entrypoint='<node_name>')"
            )

    def as_node(
        self,
        *,
        name: str | None = None,
        namespaced: bool = False,
        runner: Any = None,
        complete_on_stop: bool = False,
    ) -> GraphNode:
        """Wrap graph as node for composition. Returns new GraphNode.

        Args:
            name: Optional node name. If not provided, uses graph.name.
            namespaced: When True, project this graph-node boundary's inputs
                and outputs under the resolved graph-node name.
            runner: Optional runner to delegate execution to. When set,
                the parent runner's GraphNode executor uses this runner
                instead of itself for this subgraph.
            complete_on_stop: When True, the inner graph finishes all
                remaining supersteps after a stop signal instead of
                breaking immediately. This allows partial results to
                flow through downstream nodes before stopping.

        Returns:
            GraphNode wrapping this graph

        Raises:
            ValueError: If name is None and graph.name is None
        """
        from hypergraph.nodes.graph_node import GraphNode

        node = GraphNode(self, name=name, namespaced=namespaced)
        node._complete_on_stop = complete_on_stop
        if runner is not None:
            return node.with_runner(runner)
        return node

    def as_table(
        self,
        *,
        identity: str,
        store: TableStore,
        runner: BaseRunner | None = None,
        page_max_concurrency: int = 16,
        on_error: Literal["raise", "store"] = "raise",
        name: str | None = None,
        keep_history: bool = False,
        exclude: Collection[str] = (),
    ) -> HyperTable:
        """Persist this graph as an incremental table.

        When ``runner`` is None, materialization supplies the default
        (a ``SyncRunner``) — the graph facade does not import runners.

        ``keep_history=True`` keeps every version of every row, child rows
        included: read them with ``as_of=`` and ``versions()``. It needs a
        store that keeps history (``SqliteTableStore``) and a table that is new.

        ``exclude`` names step outputs the table does not store, as
        ``column`` or ``table.column``, like ``@node(ephemeral=True)``, and
        fields of the items that a step returns for ``map_over``. Later
        steps read them, and a step that needs one again has it made again.
        """
        from hypergraph.materialization import HyperTable

        return HyperTable(
            self,
            identity=identity,
            store=store,
            runner=runner,
            page_max_concurrency=page_max_concurrency,
            on_error=on_error,
            name=name,
            keep_history=keep_history,
            exclude=exclude,
        )

    def _item_supplied_inputs(self) -> frozenset[str]:
        """This graph's inputs that only mapped items supply (``map_over(identity=...)``), at any depth."""
        active_nodes, _ = _compute_active_scope(self._nodes, self._nx_graph, entrypoints=self._entrypoints, selected=self._selected)
        takers = [(node, _item_inputs(node, self._nodes.values())) for node in active_nodes.values()]
        return frozenset(param for param in self.inputs.all if all(param in items for node, items in takers if param in node.inputs))

    def _row_supplied_dicts(self, active_nodes: dict[str, HyperNode]) -> tuple[str, ...]:
        """The names ``map_over(identity=...)`` steps map over that no step returns: each row of a table brings that dict."""
        configs = [getattr(node, "map_execution_config", None) for node in active_nodes.values()]
        names = dict.fromkeys(name for config in configs if config is not None and config.identity for name in config.params)
        return tuple(name for name in names if all(name not in node.outputs for node in self._nodes.values()))

    def describe(self, *, show_types: bool = True) -> str:
        """Return a compact human-readable summary of the configured graph."""
        active_nodes, active_subgraph = _compute_active_scope(
            self._nodes,
            self._nx_graph,
            entrypoints=self._entrypoints,
            selected=self._selected,
        )
        lines = [f"# {self.name or 'unnamed'}", "  Inputs:"]
        active_input_names = set(self.inputs.all)
        bound_in_scope = tuple(name for name in self.inputs.bound if name in active_input_names)
        bound_names = set(bound_in_scope)

        row_supplied = self._row_supplied_dicts(active_nodes)
        item_supplied = self._item_supplied_inputs() | set(row_supplied)
        required_inputs = (*(param for param in self.inputs.required if param not in item_supplied), *row_supplied)
        if required_inputs:
            formatted = ", ".join(self._describe_input(param, active_nodes, show_types=show_types) for param in required_inputs)
            lines.append(f"    required: {formatted}")
        optional_inputs = tuple(param for param in self.inputs.optional if param not in bound_names | item_supplied)
        if optional_inputs:
            formatted = ", ".join(self._describe_input(param, active_nodes, show_types=show_types) for param in optional_inputs)
            lines.append(f"    optional: {formatted}")
        if bound_in_scope:
            lines.append(f"    bound: {', '.join(bound_in_scope)}")
        if len(lines) == 2:
            lines.append("    none")

        node_order = self._linear_node_order(active_nodes, active_subgraph)
        active_outputs = _unique_outputs(active_nodes.values())
        if node_order and all(len(active_nodes[name].outputs) == 1 for name in node_order):
            outputs = " → ".join(self._describe_output(active_nodes[name].outputs[0], active_nodes, show_types=show_types) for name in node_order)
            nodes = " → ".join(node_order)
        else:
            outputs = ", ".join(self._describe_output(output, active_nodes, show_types=show_types) for output in active_outputs) or "none"
            nodes = ", ".join(active_nodes) or "none"

        lines.append(f"  Outputs: {outputs}")
        lines.append(f"  Nodes: {nodes}")
        return "\n".join(lines)

    def _describe_input(self, param: str, nodes: dict[str, HyperNode], *, show_types: bool) -> str:
        """Format one graph input, including merged type hints when available."""
        if not show_types:
            return param

        formatted_types: list[str] = []
        for node in nodes.values():
            if param not in node.inputs or param in _item_inputs(node, self._nodes.values()):
                continue
            input_type = node.get_input_type(param)
            if input_type is None:
                continue
            formatted = _format_type_hint(input_type)
            if formatted not in formatted_types:
                formatted_types.append(formatted)

        if not formatted_types:
            return param
        return f"{param} ({' | '.join(formatted_types)})"

    def _describe_output(self, output: str, nodes: dict[str, HyperNode], *, show_types: bool) -> str:
        """Format one graph output, including merged producer type hints."""
        if not show_types:
            return output

        formatted_types: list[str] = []
        for node in nodes.values():
            if output not in node.outputs:
                continue
            output_type = node.get_output_type(output)
            if output_type is None:
                continue
            formatted = _format_type_hint(output_type)
            if formatted not in formatted_types:
                formatted_types.append(formatted)

        if not formatted_types:
            return output
        return f"{output} ({' | '.join(formatted_types)})"

    def _linear_node_order(
        self,
        nodes: dict[str, HyperNode],
        nx_graph: nx.DiGraph,
    ) -> tuple[str, ...] | None:
        """Return node order for a simple linear data-flow chain, else None."""
        if not nodes:
            return ()
        if len(nodes) == 1:
            return tuple(nodes)

        data_graph = _data_only_subgraph(nx_graph)
        if not nx.is_directed_acyclic_graph(data_graph):
            return None
        if not nx.is_weakly_connected(data_graph):
            return None
        if data_graph.number_of_edges() != len(nodes) - 1:
            return None

        sources = [name for name in data_graph if data_graph.in_degree(name) == 0]
        sinks = [name for name in data_graph if data_graph.out_degree(name) == 0]
        if len(sources) != 1 or len(sinks) != 1:
            return None
        if any(data_graph.in_degree(name) > 1 or data_graph.out_degree(name) > 1 for name in data_graph):
            return None
        return tuple(nx.topological_sort(data_graph))

    def __repr__(self) -> str:
        from hypergraph._utils import plural

        n_nodes = len(self._nodes)
        n_edges = self._nx_graph.number_of_edges()
        props = []
        if self.has_cycles:
            props.append("cycles")
        if self.has_async_nodes:
            props.append("async")
        if self.has_interrupts:
            props.append("interrupts")
        prop_str = f" | {', '.join(props)}" if props else " | no cycles"
        name = self.name or "unnamed"
        processors_str = f" · {plural(len(self._default_event_processors), 'processor')}" if self._default_event_processors else ""
        return f"Graph: {name} | {plural(n_nodes, 'node')} | {plural(n_edges, 'edge')}{prop_str}{processors_str}"

    def _repr_html_(self) -> str | None:
        from hypergraph._repr import _code, html_detail, html_panel, html_table, plain_reprs, status_badge, theme_wrap, widget_state_key
        from hypergraph._utils import plural

        if plain_reprs():
            return None

        n_nodes = len(self._nodes)
        n_edges = self._nx_graph.number_of_edges()
        name = self.name or "unnamed"

        # Node table
        headers = ["Node", "Type", "Inputs", "Outputs"]
        rows = []
        for node_name, node in self._nodes.items():
            node_type = type(node).__name__
            inputs = ", ".join(_code(i) for i in node.inputs[:6])
            if len(node.inputs) > 6:
                inputs += f" (+{len(node.inputs) - 6})"
            outputs = ", ".join(_code(o) for o in node.outputs[:6])
            if len(node.outputs) > 6:
                outputs += f" (+{len(node.outputs) - 6})"
            rows.append([_code(node_name), node_type, inputs or "—", outputs or "—"])

        table_html = html_table(headers, rows)

        # Properties
        props = []
        if self.has_cycles:
            props.append(status_badge("active").replace("active", "cycles"))
        if self.has_async_nodes:
            props.append(status_badge("cached").replace("cached", "async"))
        if self.has_interrupts:
            props.append(status_badge("paused").replace("paused", "interrupts"))
        if not props:
            props.append(status_badge("completed").replace("completed", "DAG"))
        prop_html = " ".join(props)

        body = f"{prop_html} &nbsp; <b>{plural(n_edges, 'edge')}</b><br><br>{table_html}"

        # Collapsible visualization (if viz module is available)
        try:
            widget = self.visualize()
            if hasattr(widget, "_repr_html_"):
                viz_html = widget._repr_html_()
                body += html_detail("Show interactive graph", viz_html, state_key="interactive-graph")
        except (ImportError, Exception):
            pass

        return theme_wrap(
            html_panel(f"Graph: {name} ({plural(n_nodes, 'node')})", body),
            state_key=widget_state_key("graph", name, self.structural_hash),
        )

    def visualize(
        self,
        *,
        depth: int = 0,
        theme: str = "auto",
        show_types: bool = True,
        separate_outputs: bool = False,
        show_inputs: bool | None = None,
        show_bounded_inputs: bool | None = None,
        simplify: bool = True,
        show_external_inputs: bool | None = None,
        filepath: str | None = None,
        fit: Literal["readable", "whole"] = "readable",
    ) -> Any:
        """Create an interactive visualization of this graph.

        Renders the graph using React Flow with Dagre layout
        in a Jupyter/VSCode notebook. Works offline with all assets bundled.

        Args:
            depth: How many levels of nested graphs to expand (default: 0)
            theme: "dark", "light", or "auto" to detect from environment
            show_types: Whether to show type annotations on nodes
            separate_outputs: Whether to render outputs as separate DATA nodes
            show_inputs: Whether to draw input boxes (default: False). Hidden
                inputs appear on demand: hovering or tapping a step shows its
                inputs as ghost pills. Toggleable from the widget toolbar.
            show_bounded_inputs: Whether bound inputs appear, faded and dashed,
                as input boxes and in the ghosts (default: True)
            simplify: Hide data and input edges that a longer path already
                implies — given ``A → B → C``, a direct ``A → C`` is dropped,
                and an input feeding the whole chain keeps only its earliest
                consumer (default: True).
                Toggleable from the widget toolbar.
            show_external_inputs: Deprecated alias for show_inputs
            filepath: Path to save HTML file (default: None, display in notebook).
                A ``.png`` path saves a picture of the whole graph instead
                (needs ``playwright`` and its chromium).
            fit: ``"readable"`` (default) opens fitted, never below readable
                text; ``"whole"`` always shows every step, however small

        Returns:
            A cell-output object when displayed in a notebook, otherwise None
            (the file is written to ``filepath``).

        Example:
            >>> graph = Graph(nodes=[double, add_one])
            >>> graph.visualize()  # Displays interactive graph
            >>> graph.visualize(theme="light", show_types=True)
            >>> graph.visualize(filepath="graph.html")  # Save to HTML file
            >>> graph.visualize(filepath="graph.png")  # Save a picture of the whole graph
        """
        from hypergraph.viz import visualize as viz_func
        from hypergraph.viz.widget import _resolve_input_visibility

        show_inputs, show_bounded_inputs = _resolve_input_visibility(show_inputs, show_bounded_inputs, show_external_inputs)

        return viz_func(
            self,
            depth=depth,
            theme=theme,
            show_types=show_types,
            separate_outputs=separate_outputs,
            show_inputs=show_inputs,
            show_bounded_inputs=show_bounded_inputs,
            simplify=simplify,
            filepath=filepath,
            fit=fit,
        )

    def to_mermaid(
        self,
        *,
        depth: int = 0,
        show_types: bool = True,
        separate_outputs: bool = False,
        simplify: bool = True,
        direction: str = "TD",
        colors: dict[str, dict[str, str]] | None = None,
    ) -> Any:
        """Generate a Mermaid flowchart diagram for this graph.

        Returns a ``MermaidDiagram`` that auto-renders in Jupyter/VS Code
        notebooks and converts to raw Mermaid source via ``str()`` or
        ``print()``.

        Args:
            depth: How many levels of nested graphs to expand (default: 0)
            show_types: Whether to show type annotations in labels
            separate_outputs: Whether to render outputs as separate DATA nodes
            simplify: Hide data and input edges that a longer path already
                implies — given ``A → B → C``, a direct ``A → C`` is dropped,
                and an input feeding the whole chain keeps only its earliest
                consumer (default: True)
            direction: Flowchart direction — "TD", "TB", "LR", "RL", "BT"
            colors: Custom color overrides per node class, e.g.
                ``{"function": {"fill": "#fff", "stroke": "#000"}}``

        Returns:
            MermaidDiagram — renders in notebooks, ``str()`` gives raw source.

        Example:
            >>> graph.to_mermaid()            # renders in notebook
            >>> print(graph.to_mermaid())      # raw Mermaid source
            >>> graph.to_mermaid().source       # access source directly
        """
        from hypergraph.viz.mermaid import to_mermaid

        return to_mermaid(
            self.to_flat_graph(),
            depth=depth,
            show_types=show_types,
            separate_outputs=separate_outputs,
            simplify=simplify,
            direction=direction,
            colors=colors,
        )

    def to_flat_graph(self, *, extra_edges: list[tuple[str, str, tuple[str, ...]]] | None = None) -> nx.DiGraph:
        """Create a flattened NetworkX graph with all nested nodes.

        Returns a new DiGraph where:
        - All nodes (root + nested) are in one graph
        - Node attributes include `parent` for hierarchy
        - Node IDs are hierarchical to prevent collisions (e.g., "pipeline1/process")
        - Edges include both root-level and nested edges
        - Graph attributes include `input_spec`, `output_to_sources`, and
          configured execution entrypoints (if any)

        This is the canonical representation used by visualization and analysis
        (``viz``, ``to_mermaid``, ``GraphDebugger``) — never by the runners. So
        ``extra_edges`` is a viz-only affordance: it injects edges the auto-wiring
        cannot infer because the value flows through a mechanism outside the graph
        wiring. ``HyperTable.visualize`` uses it to draw the parent→mapped-child
        fan-out edge, whose column is fed by the derive lane (via
        ``child_spec.map_input``), not by a name-matched input port on the mapped
        GraphNode. Each entry is ``(source_id, target_id, value_names)`` using the
        same hierarchical ids and data-edge shape as real edges.
        """
        G = nx.DiGraph()
        self._flatten_nodes(G, list(self._nodes.values()), parent=None)
        self._flatten_edges(G)
        if extra_edges:
            for src_id, tgt_id, value_names in extra_edges:
                if src_id not in G.nodes or tgt_id not in G.nodes:
                    continue
                if G.has_edge(src_id, tgt_id):
                    # Merge into the existing edge (same convention as
                    # _add_explicit_data_edges) instead of dropping the
                    # fan-out label: the mapped node may already have a real
                    # edge from this producer for another value.
                    existing = G[src_id][tgt_id].get("value_names", [])
                    G[src_id][tgt_id]["value_names"] = list(dict.fromkeys([*existing, *value_names]))
                    G[src_id][tgt_id]["is_map"] = True
                else:
                    G.add_edge(src_id, tgt_id, edge_type="data", value_names=list(value_names), is_map=True)

        # Build output_to_sources mapping (supports mutex outputs with multiple sources)
        output_to_sources: dict[str, list[str]] = {}
        for node_id, attrs in G.nodes(data=True):
            for output in attrs.get("outputs", ()):
                if output not in output_to_sources:
                    output_to_sources[output] = []
                output_to_sources[output].append(node_id)

        # Add graph-level attributes
        input_spec = self.inputs
        G.graph["input_spec"] = {
            "required": input_spec.required,
            "optional": input_spec.optional,
            "bound": dict(input_spec.bound),
        }
        G.graph["output_to_sources"] = output_to_sources
        G.graph["configured_entrypoints"] = list(self._entrypoints or ())
        G.graph["shared"] = sorted(self._shared) if self._shared else []
        return G

    def _flatten_nodes(
        self,
        G: nx.DiGraph,
        nodes: list[HyperNode],
        parent: str | None,
    ) -> None:
        """Recursively add nodes to graph with parent relationships.

        Uses hierarchical IDs to prevent collisions across nested graphs:
        - Root nodes: bare name (e.g., "process")
        - Nested nodes: "parent/child" (e.g., "pipeline1/process")
        """
        for node in nodes:
            node_id = _build_hierarchical_id(node.name, parent)
            attrs = node.nx_attrs
            attrs["parent"] = parent
            attrs["original_name"] = node.name  # Store for lookups
            G.add_node(node_id, **attrs)

            inner = node.nested_graph
            if inner is not None:
                self._flatten_nodes(G, list(inner.nodes.values()), parent=node_id)

    def _build_name_to_id_lookup(self, G: nx.DiGraph, parent_id: str | None) -> dict[str, str]:
        """Build a lookup from original node names to hierarchical IDs for a scope.

        Args:
            G: The flattened graph with hierarchical IDs
            parent_id: The parent container ID (None for root level)

        Returns:
            Dict mapping original_name -> hierarchical_id for nodes in this scope
        """
        lookup: dict[str, str] = {}
        for node_id, attrs in G.nodes(data=True):
            if attrs.get("parent") == parent_id:
                original_name = attrs.get("original_name", node_id)
                lookup[original_name] = node_id
        return lookup

    def _flatten_edges(self, G: nx.DiGraph) -> None:
        """Add all edges (root + nested) to the flattened graph.

        Translates node names to hierarchical IDs for proper edge routing.
        """
        # Build lookup for root-level nodes
        root_lookup = self._build_name_to_id_lookup(G, None)

        # Add root-level edges with translated IDs
        for src, tgt, data in self._nx_graph.edges(data=True):
            src_id = root_lookup.get(src, src)
            tgt_id = root_lookup.get(tgt, tgt)
            G.add_edge(src_id, tgt_id, **data)

        _add_identity_fanout_edges(G, list(self._nodes.values()), root_lookup)

        # Recursively add edges from nested graphs
        for node in self._nodes.values():
            node_id = root_lookup.get(node.name, node.name)
            self._add_nested_edges(G, node, node_id)

    def _add_nested_edges(self, G: nx.DiGraph, node: HyperNode, parent_id: str) -> None:
        """Recursively add edges from nested graphs.

        Args:
            G: The flattened graph
            node: The container node
            parent_id: The hierarchical ID of the container
        """
        inner = node.nested_graph
        if inner is None:
            return

        # Build lookup for this container's children
        child_lookup = self._build_name_to_id_lookup(G, parent_id)

        # Add edges with translated IDs
        for src, tgt, data in inner.nx_graph.edges(data=True):
            src_id = child_lookup.get(src, src)
            tgt_id = child_lookup.get(tgt, tgt)
            G.add_edge(src_id, tgt_id, **data)

        _add_identity_fanout_edges(G, list(inner.nodes.values()), child_lookup)

        # Recurse into children
        for child_node in inner.nodes.values():
            child_id = child_lookup.get(child_node.name, child_node.name)
            self._add_nested_edges(G, child_node, child_id)

    def debug_viz(self) -> VizDebugger:
        """Get a debugger for this graph's visualization.

        Returns a VizDebugger instance for tracing nodes/edges and finding issues.

        Returns:
            VizDebugger instance

        Example:
            >>> debugger = graph.debug_viz()
            >>> info = debugger.trace_node("my_node")
            >>> print(f"Points from: {info.incoming_edges}")
            >>> print(f"Points to: {info.outgoing_edges}")
            >>> issues = debugger.find_issues()
        """
        from hypergraph.viz.debug import VizDebugger

        return VizDebugger(self)
