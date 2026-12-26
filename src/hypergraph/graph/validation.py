"""Graph validation logic.

This module contains all build-time validation for Graph construction.
"""

from __future__ import annotations

import keyword
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import networkx as nx

from hypergraph._typing import is_type_compatible
from hypergraph.graph.addressing import format_did_you_mean

if TYPE_CHECKING:
    from hypergraph.nodes.base import HyperNode


class GraphConfigError(Exception):
    """Raised when graph configuration is invalid."""

    pass


def validate_graph(
    nodes: dict[str, HyperNode],
    nx_graph: nx.DiGraph,
    graph_name: str | None,
    strict_types: bool,
) -> None:
    """Run all build-time validations on a graph.

    Args:
        nodes: Map of node name -> HyperNode
        nx_graph: The NetworkX directed graph
        graph_name: Optional graph name
        strict_types: Whether to validate type compatibility
    """
    _validate_graph_name(graph_name)
    _validate_reserved_names(nodes)
    _validate_valid_identifiers(nodes)
    _validate_no_duplicate_node_outputs(nodes)
    _validate_consistent_defaults(nodes)
    # Cheap and idempotent: Graph.__init__ already ran this before building the
    # nx graph, but the exported validate_graph stays a complete build-time
    # validation for callers who invoke it directly.
    validate_gate_targets(nodes)
    _validate_no_gate_self_loop(nodes)
    _validate_multi_target_output_conflicts(nodes)
    _validate_interrupt_return_annotations(nodes)
    _validate_no_interrupt_in_map_over(nodes)
    _validate_no_cache_on_non_function_nodes(nodes)
    _validate_wait_for_references(nodes)
    if strict_types:
        _validate_types(nodes, nx_graph)


def _validate_graph_name(graph_name: str | None) -> None:
    """Graph names cannot contain reserved path separators."""
    reserved_chars = {".", "/"}
    if graph_name is not None:
        for char in reserved_chars:
            if char in graph_name:
                raise GraphConfigError(
                    f"Invalid graph name: '{graph_name}'\n\n"
                    f"  -> Graph names cannot contain '{char}'\n\n"
                    f"How to fix:\n"
                    f"  Use underscores or hyphens instead"
                )


def _validate_valid_identifiers(nodes: dict[str, HyperNode]) -> None:
    """Node and output names must be valid Python identifiers (not keywords)."""
    from hypergraph.nodes.gate import GateNode
    from hypergraph.nodes.graph_node import GraphNode

    for node in nodes.values():
        # Skip GraphNode - it uses graph name validation (allows hyphens)
        if isinstance(node, GraphNode):
            continue
        if not node.name.isidentifier():
            raise GraphConfigError(
                f"Invalid node name: '{node.name}'\n\n"
                f"  -> Names must be valid Python identifiers\n\n"
                f"How to fix:\n"
                f"  Use letters, numbers, underscores only"
            )
        if keyword.iskeyword(node.name):
            raise GraphConfigError(
                f"Invalid node name: '{node.name}'\n\n"
                f"  -> '{node.name}' is a Python keyword and cannot be used\n\n"
                f"How to fix:\n"
                f"  Use a different name (e.g., '{node.name}_node' or '{node.name}_func')"
            )
        for output in node.outputs:
            if not output.isidentifier():
                raise GraphConfigError(
                    f"Invalid output name: '{output}' (from node '{node.name}')\n\n  -> Output names must be valid Python identifiers"
                )
            if keyword.iskeyword(output):
                raise GraphConfigError(
                    f"Invalid output name: '{output}' (from node '{node.name}')\n\n"
                    f"  -> '{output}' is a Python keyword and cannot be used\n\n"
                    f"How to fix:\n"
                    f"  Use a different name (e.g., '{output}_value' or '{output}_result')"
                )
            if output.startswith("_"):
                is_gate_internal_output = isinstance(node, GateNode) and output == f"_{node.name}"
                if not is_gate_internal_output:
                    raise GraphConfigError(
                        f"Invalid output name: '{output}' (from node '{node.name}')\n\n"
                        f"  -> Output names starting with '_' are reserved for internal use\n\n"
                        f"How to fix:\n"
                        f"  Remove the leading underscore (e.g., '{output.lstrip('_')}')"
                    )


def _validate_no_duplicate_node_outputs(nodes: dict[str, HyperNode]) -> None:
    """A single node cannot expose the same output name more than once."""
    for node in nodes.values():
        seen: set[str] = set()
        for output in node.outputs:
            if output in seen:
                raise GraphConfigError(f"Duplicate output name '{output}' on node '{node.name}'")
            seen.add(output)


def _validate_consistent_defaults(nodes: dict[str, HyperNode]) -> None:
    """Shared input parameters must have ALL-or-NONE consistent defaults."""
    param_info = _collect_param_default_info(nodes)

    for param, info_list in param_info.items():
        if len(info_list) < 2:
            continue
        _check_defaults_consistency(param, info_list)


def _collect_param_default_info(
    nodes: dict[str, HyperNode],
) -> dict[str, list[tuple[bool, Any, str]]]:
    """Collect signature default info for each parameter across all nodes.

    Only checks actual function signature defaults, not bound values from
    graph.bind(). This ensures validation only checks for consistent defaults
    in function signatures, not configuration values.

    GraphNode inputs are already projected into parent-facing addresses by the
    GraphNode boundary, so they participate in this scope using those names.
    """
    param_info: dict[str, list[tuple[bool, Any, str]]] = defaultdict(list)
    for node in nodes.values():
        for param in node.inputs:
            # Check for signature defaults only (excludes bound values)
            has_default = node.has_signature_default_for(param)
            if has_default:
                # Get signature default value (not bound value)
                default_value = node.get_signature_default_for(param)
                param_info[param].append((True, default_value, node.name))
            else:
                param_info[param].append((False, None, node.name))
    return param_info


def _check_defaults_consistency(param: str, info_list: list[tuple[bool, Any, str]]) -> None:
    """Check that defaults are consistent for a shared parameter."""
    with_default = [(v, n) for has, v, n in info_list if has]
    without_default = [n for has, v, n in info_list if not has]

    if with_default and without_default:
        raise GraphConfigError(
            f"Inconsistent defaults for '{param}'\n\n"
            f"  -> Nodes with default: {', '.join(n for _, n in with_default)}\n"
            f"  -> Nodes without default: {', '.join(without_default)}\n\n"
            f"How to fix:\n"
            f"  Add the same default to all nodes, or use graph.bind()"
        )

    _check_default_values_match(param, with_default)


def _check_default_values_match(param: str, with_default: list[tuple[Any, str]]) -> None:
    """Check that all default values for a parameter are identical."""
    if len(with_default) <= 1:
        return

    first_value, first_node = with_default[0]
    for value, node_name in with_default[1:]:
        if not _values_equal(first_value, value):
            raise GraphConfigError(
                f"Inconsistent defaults for '{param}'\n\n"
                f"  -> Node '{first_node}' has default: {first_value!r}\n"
                f"  -> Node '{node_name}' has default: {value!r}\n\n"
                f"How to fix:\n"
                f"  Use the same default in both nodes"
            )


def _values_equal(a: Any, b: Any) -> bool:
    """Compare two values: identity first, then content.

    Falls back to False if the comparison fails or answers with anything but one truth value.
    """
    if a is b:
        return True
    try:
        if type(a) is type(b) and _is_array_or_table(a):
            return _same_cells(a, b)
        equal = a == b
        return not hasattr(equal, "__iter__") and bool(equal)
    except Exception:
        return False


def _is_array_or_table(value: Any) -> bool:
    """Whether a value's ``==`` answers per cell, as numpy arrays and pandas tables do."""
    kind = type(value)
    if kind.__eq__ is object.__eq__:
        return False
    return callable(getattr(kind, "equals", None)) or (hasattr(kind, "shape") and callable(getattr(kind, "all", None)))


def _same_cells(a: Any, b: Any) -> bool:
    """Whether two arrays or tables of one type hold the same cells; NaN matches NaN."""
    if hasattr(a, "equals"):
        return bool(a.equals(b))
    return a.shape == b.shape and bool(((a == b) | ((a != a) & (b != b))).all())


def _validate_types(nodes: dict[str, HyperNode], nx_graph: nx.DiGraph) -> None:
    """Validate type compatibility between connected nodes.

    Checks each edge (source_node -> target_node) for:
    1. Conflicting annotations behind a GraphNode boundary port
    2. Missing type annotations (raises error if either side is missing)
    3. Type mismatches (raises error if types are incompatible)

    Only called when strict_types=True.
    """
    for source_name, target_name, edge_data in nx_graph.edges(data=True):
        value_names = edge_data.get("value_names")
        if not value_names:
            continue

        source_node = nodes[source_name]
        target_node = nodes[target_name]

        for value_name in value_names:
            _validate_no_boundary_type_conflict(source_node, target_node, value_name)

            # Get types using universal capability methods
            output_type = source_node.get_output_type(value_name)
            input_type = target_node.get_input_type(value_name)

            # Check for missing annotations
            if output_type is None:
                raise GraphConfigError(
                    f"Missing type annotation in strict_types mode\n\n"
                    f"  -> Node '{source_name}' output '{value_name}' has no type annotation\n\n"
                    f"How to fix:\n"
                    f"  Add type annotation: def {source_name}(...) -> ReturnType"
                )

            if input_type is None:
                raise GraphConfigError(
                    f"Missing type annotation in strict_types mode\n\n"
                    f"  -> Node '{target_name}' parameter '{value_name}' has no type annotation\n\n"
                    f"How to fix:\n"
                    f"  Add type annotation: def {target_name}({value_name}: YourType) -> ReturnType"
                )

            # Check type compatibility
            if not is_type_compatible(output_type, input_type):
                raise GraphConfigError(
                    f"Type mismatch between nodes\n\n"
                    f"  -> Node '{source_name}' output '{value_name}' has type: {output_type}\n"
                    f"  -> Node '{target_name}' input '{value_name}' expects type: {input_type}\n\n"
                    f"How to fix:\n"
                    f"  Either change the type annotation on one of the nodes, or add a\n"
                    f"  conversion node between them."
                )


def _validate_no_boundary_type_conflict(
    source_node: HyperNode,
    target_node: HyperNode,
    value_name: str,
) -> None:
    """Reject GraphNode boundary ports whose inner annotations disagree.

    Without strict mode, a heterogeneous boundary port deterministically
    reports the first annotated inner node in sorted inner-node-name order.
    In strict mode that ambiguity is an error: name both inner nodes and
    both types so the user can align them.
    """
    from hypergraph.nodes.graph_node import GraphNode

    if isinstance(source_node, GraphNode):
        conflicts = source_node.boundary_output_type_conflicts(value_name)
        if conflicts:
            _raise_boundary_type_conflict(source_node.name, "output", value_name, conflicts)

    if isinstance(target_node, GraphNode):
        conflicts = target_node.boundary_input_type_conflicts(value_name)
        if conflicts:
            _raise_boundary_type_conflict(target_node.name, "input", value_name, conflicts)


def _raise_boundary_type_conflict(
    graph_node_name: str,
    port_role: str,
    value_name: str,
    conflicts: tuple[tuple[str, Any], ...],
) -> None:
    lines = "\n".join(f"  -> inner node '{inner_name}' declares: {annotation}" for inner_name, annotation in conflicts)
    raise GraphConfigError(
        f"Conflicting type annotations for {port_role} '{value_name}' on GraphNode '{graph_node_name}' in strict_types mode\n\n"
        f"{lines}\n\n"
        f"How to fix:\n"
        f"  Align the annotations on the inner nodes, or rename the ports so\n"
        f"  each {port_role} has a single type."
    )


# =============================================================================
# Interrupt Validation Functions
# =============================================================================


def _validate_interrupt_return_annotations(nodes: dict[str, HyperNode]) -> None:
    """Interrupt handlers must declare the structural ask/answer seam."""
    from hypergraph.nodes.interrupt import InterruptNode

    for node in nodes.values():
        if not isinstance(node, InterruptNode):
            continue
        annotation = node.ask_annotation
        if annotation is not None and hasattr(annotation, "answer_type"):
            continue

        found = "no return annotation" if annotation is None else repr(annotation)
        raise GraphConfigError(
            f"Invalid return annotation for InterruptNode '{node.name}'\n\n"
            f"  -> Interrupt handlers must return an ask-like payload whose class\n"
            f"     exposes answer_type (the type accepted by answer_name)\n"
            f"  -> Found: {found}\n\n"
            f"How to fix:\n"
            f"  Annotate the handler with your question class, for example:\n"
            f"  @interrupt(answer_name={node.answer_name!r})\n"
            f"  def {node.name}(...) -> Choice: ..."
        )


def _validate_no_interrupt_in_map_over(nodes: dict[str, HyperNode]) -> None:
    """GraphNodes with map_over cannot wrap graphs containing InterruptNodes."""
    from hypergraph.nodes.graph_node import GraphNode

    for node in nodes.values():
        if not isinstance(node, GraphNode):
            continue
        if not (hasattr(node, "map_config") and node.map_config):
            continue
        if not node.graph.has_interrupts:
            continue
        interrupt_names = [n.name for n in node.graph.interrupt_nodes]
        raise GraphConfigError(
            f"GraphNode '{node.name}' has map_over but wrapped graph contains "
            f"InterruptNode(s): {', '.join(interrupt_names)}. "
            f"Interrupts are incompatible with map execution."
        )


# =============================================================================
# Gate Validation Functions
# =============================================================================


def _validate_reserved_names(nodes: dict[str, HyperNode]) -> None:
    """Node names cannot be reserved words like 'END'."""
    for name in nodes:
        if name == "END":
            raise GraphConfigError(
                "Invalid node name: 'END'\n\n"
                "  -> 'END' is reserved for the routing sentinel\n\n"
                "How to fix: Use a different name (e.g., 'end_node', 'finish')"
            )


def validate_gate_targets(nodes: dict[str, HyperNode]) -> None:
    """Validate that all gate targets exist in the graph (or are END)."""
    from hypergraph.nodes.gate import END, GateNode

    for node in nodes.values():
        if not isinstance(node, GateNode):
            continue

        for target in node.targets:
            if target is END:
                continue  # END is always valid
            if target not in nodes:
                msg = (
                    f"Gate '{node.name}' targets unknown node '{target}'\n\n"
                    f"  -> Target '{target}' is not in the graph\n"
                    f"  -> Available nodes: {sorted(nodes.keys())}\n\n"
                    f"How to fix:\n"
                    f"  1. Add a node named '{target}' to the graph, OR\n"
                    f"  2. Remove '{target}' from the gate's targets"
                )
                suggestion = format_did_you_mean(target, nodes.keys())
                if suggestion:
                    msg += f"\n\n  {suggestion}"
                raise GraphConfigError(msg)


def _validate_no_gate_self_loop(nodes: dict[str, HyperNode]) -> None:
    """Gates cannot route to themselves."""
    from hypergraph.nodes.gate import GateNode

    for node in nodes.values():
        if not isinstance(node, GateNode):
            continue

        if node.name in node.targets:
            raise GraphConfigError(
                f"Gate '{node.name}' cannot target itself\n\n"
                f"  -> targets include '{node.name}'\n\n"
                f"How to fix:\n"
                f"  Create a separate node for the retry logic and route to it"
            )


def _validate_no_cache_on_non_function_nodes(nodes: dict[str, HyperNode]) -> None:
    """Disallow cache=True on GraphNode.

    GraphNodes should cache individual inner nodes instead.
    GateNodes are allowed — the routing function's return value is cached,
    and the runner restores the routing decision on cache hit.
    """
    from hypergraph.nodes.graph_node import GraphNode

    for node in nodes.values():
        if isinstance(node, GraphNode) and node.cache:
            raise GraphConfigError(
                f"Node '{node.name}' has cache=True but is a GraphNode\n\n"
                f"  -> Caching is not supported on GraphNode\n\n"
                f"How to fix:\n"
                f"  Remove cache=True from '{node.name}'"
            )


def _validate_wait_for_references(nodes: dict[str, HyperNode]) -> None:
    """Validate that wait_for values reference existing outputs or emits.

    Each wait_for name must match an output (including emit) of some node
    in the graph. Otherwise, the node would wait forever.
    """
    all_outputs: set[str] = set()
    for node in nodes.values():
        all_outputs.update(node.outputs)

    for node in nodes.values():
        for name in node.wait_for:
            if name not in all_outputs:
                suggestion = format_did_you_mean(name, all_outputs)
                msg = (
                    f"Node '{node.name}' has wait_for='{name}' but no node produces it\n\n"
                    f"  -> '{name}' is not an output or emit of any node in the graph\n"
                    f"  -> Available outputs: {sorted(all_outputs)}\n\n"
                    f"How to fix:\n"
                    f"  1. Add emit='{name}' to the producer node, OR\n"
                    f"  2. Fix the wait_for name"
                )
                if suggestion:
                    msg += f"\n\n  {suggestion}"
                raise GraphConfigError(msg)


def _validate_multi_target_output_conflicts(nodes: dict[str, HyperNode]) -> None:
    """Validate that multi_target gates don't have targets sharing outputs.

    For multi_target=True, we can't know which targets will run, so if
    two targets produce the same output name, it's an error (could overwrite).

    For multi_target=False (default), exactly one target runs, so same
    output names are allowed (mutually exclusive).
    """
    from hypergraph.nodes.gate import END, RouteNode

    for node in nodes.values():
        if not isinstance(node, RouteNode):
            continue
        if not node.multi_target:
            continue  # Mutex - no validation needed

        # Check for duplicate outputs among targets
        output_producers: dict[str, list[str]] = {}
        for target_name in node.targets:
            if target_name is END:
                continue
            target = nodes.get(target_name)
            if target is None:
                continue
            for output in target.outputs:
                output_producers.setdefault(output, []).append(target_name)

        for output, producers in output_producers.items():
            if len(producers) > 1:
                raise GraphConfigError(
                    f"Multi-target gate '{node.name}' has targets sharing output '{output}'\n\n"
                    f"  -> Targets producing '{output}': {producers}\n"
                    f"  -> multi_target=True means multiple targets can run in parallel\n\n"
                    f"How to fix:\n"
                    f"  - Rename outputs so each target produces unique names, OR\n"
                    f"  - Use multi_target=False if targets are mutually exclusive"
                )
