"""HyperTable provenance policy and pure reconcile planning.

This module owns the recipe/value-chain decisions that decide which stored
columns can be reused and which graph node must run next.  It deliberately has
no store or runner dependency: callers capture physical state, feed runner
results back into the immutable reconcile state, and apply writes elsewhere.
"""

from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Literal

import networkx as nx

from hypergraph import Graph
from hypergraph._utils import component_settings_payload
from hypergraph.exceptions import ChildItemsError, DuplicateChildIdentityError, ReplayMismatchError
from hypergraph.materialization._commit import normalize_to_dict
from hypergraph.materialization._exclude import DigestedValue, contains_gate, contains_interrupt
from hypergraph.materialization._fingerprint import (
    NULL_DIGEST,
    OMITTED_DIGEST,
    SKIPPED_DIGEST,
    UNKNOWN_DIGEST,
    ColumnStamp,
    ValueDigest,
    _component_config_hashes,
    _plain_value_payload,
    _provenance_input,
    combine_recipe_fingerprints,
    compute_child_fingerprint,
    compute_column_provenance,
    compute_fan_out_fingerprint,
    compute_node_definition_hash,
    compute_payload_hash,
    compute_recipe_fingerprint,
    compute_row_fingerprint,
    compute_table_recipe_fingerprint,
    digest_again,
    digest_value,
    graph_bound_payloads,
    is_same_value,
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
    ColumnSpec,
    TableSpec,
    graph_bound_names,
    input_names,
    is_internal_column,
    node_func,
    record_columns,
)
from hypergraph.materialization._types import RowStatus
from hypergraph.nodes.base import HyperNode
from hypergraph.nodes.gate import GateNode, IfElseNode

_Items = tuple[tuple[str, Any], ...]

#: What a column's provenance is set to so that its node re-runs: never equal to
#: a provenance, and not the None of a row that never recorded one.
STALE_PROVENANCE = "stale"


def stale_stamp(stamp: object) -> str:
    """``stamp`` so that its node re-runs. It keeps the digest of the value, which tells whether the next one differs."""
    parsed = ColumnStamp.parse(stamp)
    return STALE_PROVENANCE if parsed is None or parsed.digest is None else str(replace(parsed, provenance="0" * 64))


def stamped_provenance(stamp: object) -> str | None:
    """The provenance in a stored ``_provenance_<column>`` cell, without the digest beside it."""
    parsed = ColumnStamp.parse(stamp)
    return None if parsed is None else parsed.provenance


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
    if isinstance(value, (np.floating, np.integer, np.str_)):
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


def _replace_stamp_provenance(stamp: object, old: str | None, new: str | None) -> object:
    """A stamp made for the provenance ``old`` as one for ``new``, with the count or the digest beside it. Any other stays."""
    recorded, count = split_boundary_provenance(stamp)
    if None in (old, new):
        return stamp
    if count is not None and recorded == old:
        return f"{new}#{count}"
    parsed = ColumnStamp.parse(stamp)
    return str(replace(parsed, provenance=new)) if parsed is not None and parsed.provenance == old else stamp


@dataclass(frozen=True, slots=True)
class FanOutSource:
    """The dict a row brings for ``map_over`` when no step returns it. Child rows keep it; the row keeps its ``stamp``,
    a fingerprint and a count. ``value`` and ``items`` (by child table) are ``None`` and empty when a write left it out."""

    stamp: str
    value: Mapping[object, object] | None = None
    items: Mapping[str, tuple[dict[str, object], ...]] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        return self.stamp.rpartition("#")[0]

    @property
    def count(self) -> int:
        return int(self.stamp.rpartition("#")[2])

    def beside_child_rows(self) -> tuple[list[int], list[str], dict[str, list[str]]] | None:
        """The key order, the item fields its child rows do not hold, and by key the fields given as null.
        ``None`` when a step made the dict, which records none of them."""
        _, separator, beside = self.fingerprint.partition(":")
        if not separator:
            return None
        order, unstored, *null_fields = json.loads(beside)
        return order, unstored, null_fields[0] if null_fields else {}

    def drop_omitted(self, items: Collection[dict[str, object]], identity: str) -> list[dict[str, object]]:
        """Items read back from child rows, without each ``None`` the dict did not give: the item left that field out."""
        beside = self.beside_child_rows()
        null_fields = {} if beside is None else beside[2]
        return [
            {name: value for name, value in item.items() if value is not None or name in null_fields.get(str(item[identity]), ())} for item in items
        ]


def normalize_child_items(values: Mapping[str, object], child_spec: TableSpec, *, parent: object) -> tuple[dict[str, object], ...]:
    """The child items in a run's outputs, or in the row that brings the dict, in the dict's order, each holding its key.

    Every path from such a dict to child rows goes through here before its first child run or write."""
    identity, name = child_spec.identity, child_spec.map_input
    from_source = child_spec.from_source

    def refusal(problem: str, fix: str) -> ChildItemsError:
        return ChildItemsError(table=child_spec.name, identity=identity, parent=str(parent), problem=problem, fix=fix)

    give_dict = (
        f"pass {name}={{{identity}: item, ...}} with the row, or {name}={{}} when it has no items."
        if from_source
        else f"return {{{identity}: item, ...}} from that step, or {{}} when it has no items."
    )
    if from_source and name not in values:
        raise refusal(f"got no {name!r}, which no step returns,", give_dict)
    value = {} if name is None else values.get(name, {})
    if not isinstance(value, dict):
        origin = f"as {name!r}" if from_source else f"from the step that returns {name!r}"
        raise refusal(f"got a {type(value).__name__}, not a dict, {origin}", give_dict)
    keys = [normalize_value(key) for key in value]
    texts: set[str] = set()
    for key in keys:
        if key is None or key == "" or key != key:
            raise refusal(f"got the key {key!r}, which names no row,", f"give every item a {identity}.")
        if str(key) in texts:
            raise DuplicateChildIdentityError(table=child_spec.name, identity=identity, value=str(key), parent=str(parent))
        texts.add(str(key))
    items: list[dict[str, object]] = []
    for key, item in zip(keys, value.values(), strict=True):
        if type(key) is not child_spec.key_type:
            held, given = child_spec.key_type.__name__, type(key).__name__
            raise refusal(
                f"got the {given} key {key!r} for {identity}, a column of {held},",
                f"pass {held} keys, or declare the type the keys have where a step of the child graph takes them: {identity}: int or {identity}: str."
                if from_source
                else f"return {held} keys, or annotate the step's return type with the type its keys have: dict[int, Item] or dict[str, Item].",
            )
        try:
            fields = normalize_to_dict(item)
        except (TypeError, ValueError):
            raise refusal(
                f"got a {type(item).__name__} as the item of {identity}={key!r}",
                "make each item a dict, a dataclass or a Pydantic model whose fields are the child graph's inputs.",
            ) from None
        own = normalize_value(fields.get(identity, key))
        if type(own) is not type(key) or own != key:
            raise refusal(
                f"got an item whose {identity} is {own!r} under the key {key!r}",
                f"make the two the same, or leave {identity} out of the item: the key already names the row.",
            )
        if from_source:
            fields = {field_name: normalize_value(field_value) for field_name, field_value in fields.items()}
        items.append({**fields, identity: key})
    return tuple(items)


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


NeededFields = Mapping[object, Mapping[str, ValueDigest]]


@dataclass(frozen=True, slots=True)
class MadeItems:
    """What a step returned for ``map_over`` when it ran again, each item beside its key under the text of that key."""

    name: str
    value: object
    by_text: Mapping[str, list[tuple[object, object]]]

    @classmethod
    def of(cls, name: str | None, value: object) -> MadeItems:
        by_text: dict[str, list[tuple[object, object]]] = {}
        for key, item in value.items() if isinstance(value, dict) else ():
            by_text.setdefault(str(normalize_value(key)), []).append((key, item))
        return cls(str(name), value, by_text)

    def read(self, key: object, identity: str) -> tuple[dict[str, object] | None, str]:
        """The fields of the item under ``key``, or ``None`` and what is wrong with it."""
        if not isinstance(self.value, dict):
            return None, f"{self.name!r} is a {type(self.value).__name__}, not a dict"
        found = self.by_text.get(str(key), [])
        typed = [item for given, item in found if type(normalize_value(given)) is type(key)]
        if not typed:
            other = f"the {type(normalize_value(found[0][0])).__name__} key {found[0][0]!r}, not {key!r}" if found else f"no item {key!r}"
            return None, f"{self.name!r} holds {other}"
        try:
            fields = normalize_to_dict(typed[0])
        except (TypeError, ValueError):
            return None, f"the item {key!r} of {self.name!r} is a {type(typed[0]).__name__}, which has no named fields"
        own = normalize_value(fields.get(identity, key))
        if type(own) is not type(key) or own != key:
            return None, f"the item {key!r} of {self.name!r} names itself {own!r}"
        return fields, ""


@dataclass(frozen=True, slots=True)
class RebuildChildren:
    """Reuse child source rows because their fan-out boundary is fresh. ``needed``: by child identity, the item fields its steps
    may read and its row lacks. ``replayed``: the dict the boundary returned again for them, unless it had a ``failure``."""

    spec: TableSpec
    needed: NeededFields = field(default_factory=dict)
    replayed: MadeItems | None = None
    failure: BaseException | None = None


@dataclass(frozen=True, slots=True)
class DerivedChildren:
    """Use the items returned by a newly executed fan-out boundary."""

    spec: TableSpec
    items: tuple[dict[str, object], ...]


@dataclass(frozen=True, slots=True)
class GivenChildren:
    """Use the items this write brought: no step returns them, so none ran for them."""

    spec: TableSpec
    items: tuple[dict[str, object], ...]


ChildSelection = RebuildChildren | DerivedChildren | GivenChildren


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

    The three ``routed_*`` fields carry this write's runs forward: after a
    gate's slice, or a step that returns a dict for ``map_over``, has run, every
    node it settled is named in ``routed_scope`` and is settled from
    ``routed_outputs`` without asking the runner again.

    ``slices`` are the gates' slices this write runs, decided before its first
    step runs; ``None`` until then. ``blocked`` are the steps only a run of the
    whole graph can run: when ``is_final``, no such run follows, so they stop
    the reconcile once one has to run, not already when one may have to.
    ``postponed`` are the questions moved after the steps that do not need their answers, in the order they ask.
    ``replays`` holds, by step, what it returned when it ran again only for a value the row does not hold.
    ``child_rows`` are the stored rows of each child table that a step fills, ``needed_fields`` what ``RebuildChildren``
    calls ``needed``, and ``failed_replays`` the error, by ``map_over`` input, of a step that ran again for child rows.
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
    slices: tuple[Graph, ...] | None = None
    blocked: frozenset[str] = frozenset()
    postponed: tuple[str, ...] = ()
    is_final: bool = False
    #: The row was derived under today's child recipe: a node it recorded no provenance for is judged by its inputs.
    recorded_under_today: bool = False
    replays: _Items = ()
    child_rows: Mapping[str, Collection[Mapping[str, object]]] = field(default_factory=dict)
    needed_fields: Mapping[str, NeededFields] = field(default_factory=dict)
    failed_replays: tuple[tuple[str, BaseException], ...] = ()


@dataclass(frozen=True, slots=True)
class RunNode:
    """A single unavoidable runner call requested by the pure planner.

    A ``replay`` runs ``node`` again because ``needed_by``, or a row of ``child_spec``, reads a value that is not stored."""

    node: Any
    inputs: _Items
    provenance: str
    kind: Literal["column", "boundary", "replay"]
    child_spec: TableSpec | None = None
    needed_by: HyperNode | None = None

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
        self._answer_graphs: dict[tuple[str, ...], Any] = {}
        self._routed_graphs: dict[tuple[str, frozenset[str], frozenset[str]], Graph | None] = {}
        self._remaining_graphs: dict[frozenset[str], Graph] = {}
        self._split_columns: dict[str, dict[str, list[HyperNode]]] = {}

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
        """Source inputs as a row fingerprint reads them: a declared record alike before and after it is stored, and a value the
        row keeps a digest of as that digest."""
        digests = {name: str(value.digest) for name, value in inputs.items() if isinstance(value, DigestedValue)}
        records = {**self.record_columns(spec), **record_columns(spec, stored=False)}
        recorded = recorded_values({name: value for name, value in inputs.items() if name not in digests}, records)
        return digests | {name: _provenance_input(value) if name in records and value is not None else value for name, value in recorded.items()}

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
            value = values.get(name)
            if isinstance(value, FanOutSource):
                inputs[name] = value.fingerprint
            elif isinstance(value, DigestedValue) and value.digest.kind != "skipped":
                inputs[name] = str(value.digest)
            elif producer is not None:
                upstream = self.node_provenance(producer, values)
                if upstream is None:
                    return None
                inputs[name] = upstream
            elif name in values and not (has_default and self._is_turned_off_output(name, values, spec)):
                inputs[name] = str(value.digest) if isinstance(value, DigestedValue) else value
            elif name in self.fan_out_lists(spec) or not has_default:
                return None
        recorded = recorded_values(inputs, self.record_columns(spec))
        return compute_column_provenance(node, recorded, _component_config_hashes(components))

    def split_columns(self, spec: TableSpec | None = None) -> Mapping[str, list[HyperNode]]:
        """The columns that a step with no gate makes and a later step can replace, each with all its producers: no gate's slice holds them all."""
        target = spec or self.spec
        if target.name not in self._split_columns:
            graph = self.graph if target.child_graph is None else target.child_graph
            names = {column.name for column in self.derived_columns(target)}
            makers = {name: [node for node in graph.nodes.values() if name in node.data_outputs] for name in names}
            self._split_columns[target.name] = {
                name: nodes for name, nodes in makers.items() if len(nodes) > 1 and any(self.routing_gate(node, graph) is None for node in nodes)
            }
        return self._split_columns[target.name]

    def split_provenance(self, column: str, values: Mapping[str, object], spec: TableSpec | None = None) -> str | None:
        """The stamp of a split column, ``None`` for any other. It covers every producer: a change in any can change the one value the row keeps."""
        producers = self.split_columns(spec).get(column)
        if producers is None:
            return None
        known = {**dict.fromkeys(derived.name for derived in self.derived_columns(spec)), **values}
        return combine_recipe_fingerprints(self.node_provenance(node, known, spec) or "" for node in producers)

    def is_settled(self, column: str, values: Mapping[str, object], ran: Collection[str], spec: TableSpec | None = None) -> bool:
        """Whether a run that ended early, after ``ran``, is done with ``column``: no producer of a split one still had to run."""
        producers = self.split_columns(spec).get(column)
        if producers is None:
            return True
        graph = self.graph if spec is None or spec.child_graph is None else spec.child_graph
        return {node.name for node in producers} <= {*ran, *self._turned_off_steps(graph, values)}

    def fan_out_lists(self, spec: TableSpec | None = None) -> Mapping[str, Any]:
        """The dicts ``map_over`` maps over, which no row stores, each with the step whose provenance stands for it.
        ``None``: no step returns it, so the row brings it (``FanOutSource``), or several can."""
        return self._root_fan_out_lists if spec is None or spec is self.spec else {}

    @cached_property
    def _root_fan_out_lists(self) -> dict[str, Any]:
        producers: dict[str, Any] = {}
        for name in {child.map_input for child in self.spec.children if child.map_input}:
            returning = [node for node in self.graph.nodes.values() if name in node.data_outputs]
            producers[name] = returning[0] if len(returning) == 1 else None
        return producers

    def lacks_fan_out_list(self, names: Collection[str], values: Mapping[str, Any], spec: TableSpec | None = None) -> bool:
        """Whether a run that takes ``names`` needs a dict ``map_over`` maps over that ``values``, read from a row, cannot give it."""
        return any(name in self.fan_out_lists(spec) and name not in values for name in names)

    def run_input_names(self, graph: Any, spec: TableSpec | None = None) -> set[str]:
        """What a run of ``graph`` takes from a row: its required inputs, and, even where they have a default, its identity and the dicts it brings."""
        target = spec or self.spec
        open_names = set(graph.inputs.all) - set(graph.inputs.bound)
        return input_names(graph.inputs.required) | ({target.identity, *target.source_fan_outs} & open_names)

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
            step = node
            if getattr(node, "wait_for", ()):
                step = node._copy()
                step._wait_for = ()
            graph = self._rebind(Graph([step], name=f"{self.spec.name}__{label}"), self.visible_bound(node))
            self._column_graphs[id(node)] = graph
        return graph

    def node_inputs(self, node: Any, values: Mapping[str, object], spec: TableSpec | None = None) -> dict[str, object]:
        bound = self.bound_names(node)
        return {
            name: values[name]
            for name, has_default in self.node_params(node).items()
            if name not in bound and name in values and not (has_default and self._is_turned_off_output(name, values, spec))
        }

    def _is_turned_off_output(self, name: str, values: Mapping[str, object], spec: TableSpec | None = None) -> bool:
        """Whether gates turned off every step that returns ``name``, so a run leaves it to the reader's default.
        A ``None`` that a step returned is a value: a step in a loop can have run before its gate ended it."""
        if not self.column_is_null(values[name]):
            return False
        graph = self.graph if spec is None or spec.child_graph is None else spec.child_graph
        makers = {step for step, node in graph.nodes.items() if name in node.data_outputs}
        return bool(makers) and makers <= self._turned_off_steps(graph, values) and not any(self._is_in_loop(step, graph) for step in makers)

    def _is_in_loop(self, step: str, graph: Graph) -> bool:
        return step in self.node_names_downstream(set(graph.nx_graph.successors(step)), graph)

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

    def answer_graph(self, answer_names: set[str]) -> Any:
        """The slice that re-runs the interrupts owning ``answer_names``, downward."""
        key = tuple(sorted(answer_names))
        cached = self._answer_graphs.get(key)
        if cached is not None:
            return cached

        roots: set[str] = set()
        for column in self.spec.columns:
            if column.role != "answer" or column.name not in answer_names:
                continue
            for producer in self.column_producers(column):
                roots.add(producer.name)
        selected = self.node_names_downstream(roots)
        if not selected:
            raise RuntimeError(
                "HyperTable could not locate the interrupt that owns an answer column.\n\n"
                f"Answer columns: {', '.join(key)}\n\n"
                "How to fix: keep each answer_name on an interrupt node in the graph passed to as_table()."
            )

        graph = self._rebind(
            Graph(
                [node for name, node in self.graph.nodes.items() if name in selected],
                name=f"{self.spec.name}__answer",
            ),
            self.components,
        )
        self._answer_graphs[key] = graph
        return graph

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

    def routed_graph(self, gates: frozenset[str], source: Graph, table_name: str, without: frozenset[str] = frozenset()) -> Graph | None:
        """The slice ``gates`` decide: they and everything they can reach, except the steps in ``without``. ``None`` when only
        a run of the whole graph can start it: it holds a loop, which stored values cannot enter part way, or waits for a step
        outside it."""
        cache_key = (table_name, gates, without)
        if cache_key in self._routed_graphs:
            return self._routed_graphs[cache_key]
        selected = self.node_names_downstream(set(gates), source) - without
        nodes = [node for name, node in source.nodes.items() if name in selected]
        waits_outside = {output for node in nodes for output in node.wait_for} - {output for node in nodes for output in node.outputs}
        if waits_outside or not nx.is_directed_acyclic_graph(source.nx_graph.subgraph(selected)):
            self._routed_graphs[cache_key] = None
            return None
        graph = self._rebind(
            Graph(
                nodes,
                name="__".join([table_name, *sorted(gates)]),
            ),
            {**self.components, **source._bound},
        )
        self._routed_graphs[cache_key] = graph
        return graph

    def remaining_graph(self, values: Mapping[str, object], existing: Mapping[str, object]) -> tuple[Graph, dict[str, object]]:
        """The whole graph without the up-to-date steps before a question the row asked, and the stored outputs of those steps.
        A step that ran again could return something else than the question was about."""
        excluded = frozenset(self._steps_before_questions(values, existing))
        if not excluded:
            return self.graph, {}
        if excluded not in self._remaining_graphs:
            nodes = [node for name, node in self.graph.nodes.items() if name not in excluded]
            self._remaining_graphs[excluded] = self._rebind(
                Graph(nodes, name=f"{self.spec.name}__remaining"),
                {**self.components, **self.graph._bound},
            )
        columns = {column.name for name in excluded for column in self.node_columns(self.graph.nodes[name])}
        return self._remaining_graphs[excluded], {name: values[name] for name in columns}

    def _steps_before_questions(self, values: Mapping[str, object], existing: Mapping[str, object]) -> set[str]:
        excluded: set[str] = set()
        if not nx.is_directed_acyclic_graph(self.graph.nx_graph):
            return excluded
        for column in self._answer_columns():
            if not self._question_is_unchanged(column, values, existing):
                continue
            upstream = self._upstream_nodes(self.column_producers(column)[0], self.graph)
            if all(self._node_is_unchanged(node, values, existing) for node in upstream):
                steps = {node.name for node in upstream if not node.is_gate and not node.is_interrupt}
                excluded = self._add_exclusive_gates(excluded | steps) or excluded
        return excluded

    def _add_exclusive_gates(self, steps: set[str]) -> set[str] | None:
        """``steps`` and the gates that lead only to them. ``None`` when the rest of the graph cannot run without them:
        a gate chooses between the two, or a node waits for one of them."""
        nodes = self.graph.nodes
        targets = {name: {target for target in node.targets if target in nodes} for name, node in nodes.items() if node.is_gate}
        excluded = set(steps)
        while gates := {name for name, choices in targets.items() if name not in excluded and choices and choices <= excluded}:
            excluded |= gates
        if any(choices & excluded for name, choices in targets.items() if name not in excluded):
            return None
        awaited = {output for name, node in nodes.items() if name not in excluded for output in node.wait_for}
        return None if any(awaited & set(nodes[name].outputs) for name in excluded) else excluded

    def reusable_answers(
        self,
        graph: Graph,
        values: Mapping[str, object],
        existing: Mapping[str, object],
        provided: Collection[str] = (),
        settled: Collection[str] = (),
    ) -> dict[str, object]:
        """The answers a run of ``graph`` takes instead of asking: one whose question cannot come out differently in that run,
        and one ``provided`` now, unless the row has this question already and the run makes again what it is about, or the reply
        is outdated. A step before the question that ``graph`` leaves out has to be up to date, or ``settled`` earlier in this
        write."""
        answers: dict[str, object] = {}
        for column in self._answer_columns():
            question = self.column_producers(column)[0]
            if question.name not in graph.nodes:
                continue
            upstream = self._upstream_nodes(question, graph)
            outside = [node for node in self._upstream_nodes(question, self.graph) if node.name not in graph.nodes and node.name not in settled]
            steps = {node.name for node in upstream if not node.is_gate and not node.is_interrupt}
            is_reusable = (
                self._question_is_unchanged(column, values, existing)
                and not steps
                and question not in upstream
                and not self.column_is_null(values.get(column.name))
                and self._is_chosen(question, existing)
                and all(self._node_is_unchanged(node, values, existing) for node in upstream)
                and all(self._is_recorded_for(node, values, existing) for node in outside)
            )
            reruns_question = not steps <= self.node_names_downstream({question.name}, graph)
            is_recorded = existing.get(f"{PROVENANCE_PREFIX}{column.name}") is not None
            is_outdated = (reruns_question and is_recorded) or self._is_outdated_reply(column, values, existing)
            if is_reusable or (column.name in provided and not is_outdated):
                answers[column.name] = values[column.name]
        return answers

    def _answer_columns(self) -> list[ColumnSpec]:
        return [column for column in self.spec.columns if column.role == "answer"]

    def _upstream_nodes(self, node: HyperNode, graph: Graph) -> list[HyperNode]:
        """Every node that runs before ``node`` in ``graph``, which is one of them when it is in a loop."""
        direct = set(graph.nx_graph.predecessors(node.name))
        return [self.graph.nodes[name] for name in direct.union(*(nx.ancestors(graph.nx_graph, name) for name in direct))]

    def _question_is_unchanged(self, column: ColumnSpec, values: Mapping[str, object], existing: Mapping[str, object]) -> bool:
        """Whether an answer column's question reads what it read when the row recorded it."""
        producers = self.column_producers(column)
        provenance = self.node_provenance(producers[0], values) if len(producers) == 1 else None
        return provenance is not None and existing.get(f"{PROVENANCE_PREFIX}{column.name}") == provenance

    def _is_outdated_reply(self, column: ColumnSpec, values: Mapping[str, object], existing: Mapping[str, object]) -> bool:
        """Whether the row waits without this answer, and its question reads something else in ``values`` than what the row
        showed. Another answer does not count: one write can give both."""
        if RowStatus.of_stored(existing) is not RowStatus.WAITING or not self.column_is_null(existing.get(column.name)):
            return False
        question, answers = self.column_producers(column)[0], {answer.name for answer in self._answer_columns()}
        is_asked = existing.get(f"{PROVENANCE_PREFIX}{column.name}") is not None
        stored = {name: value for name, value in self.stored_values(existing).items() if is_asked or not self.column_is_null(value)}
        shown = {**values, **{name: value for name, value in stored.items() if name not in answers}}
        return self.node_provenance(question, values) != self.node_provenance(question, shown)

    def turned_off_answers(self, values: Mapping[str, object], existing: Mapping[str, object], fresh: bool = False) -> set[str]:
        """The answers in ``values`` to questions that the row's gates turned off, and that no change in ``values`` can turn on.
        The gate that ends a loop turns off no question: the loop's steps ran before it, and what follows the loop reads them.
        A ``fresh`` run takes the stored answers, so there a loop that reads something else now can turn a question on; another
        write asks such a question again."""
        stored = self.stored_values(existing)
        values = {**stored, **values}
        ended = self._turned_off_steps(self.graph, existing)
        off = self._turned_off_steps(self.graph, existing, {name for name in ended if self._is_in_loop(name, self.graph)})
        questions = {column.name: self.column_producers(column)[0] for column in self._answer_columns() if column.name in values}

        def is_unchanged(step: HyperNode) -> bool:
            if step.name not in ended:
                return self._is_recorded_for(step, values, existing)
            return not fresh or step.name in off or self.node_provenance(step, values) == self.node_provenance(step, stored)

        return {
            name
            for name, question in questions.items()
            if question.name in off and all(is_unchanged(step) for step in self._upstream_nodes(question, self.graph))
        }

    def refusal_graph(self, taken: Collection[str], refused: Collection[str], existing: Mapping[str, object]) -> tuple[Graph, set[str]]:
        """What is left to run when a write changes only answers and the row's gates turned off the questions of ``refused``: the
        steps after the ``taken`` answers and after a refused one that the row still stores, without those that stay turned off.
        Also the columns that only such turned-off steps make."""
        nodes = self.graph.nodes
        questions = {column.name: self.column_producers(column)[0].name for column in self._answer_columns()}
        changing = self.node_names_downstream({questions[name] for name in taken})
        after_refused = self.node_names_downstream({questions[name] for name in refused})
        replaced = self.node_names_downstream({questions[name] for name in refused if not self.column_is_null(existing.get(name))})
        gates = [node for name, node in nodes.items() if node.is_gate and name not in changing]
        decisions = {output: existing.get(output) for gate in gates for output in gate.data_outputs}
        looped = {name for name in nodes if name not in after_refused and self._is_in_loop(name, self.graph)}
        off = self._turned_off_steps(self.graph, decisions, looped)
        selected = changing | replaced
        graph = Graph([node for name, node in nodes.items() if name in selected - off], name=f"{self.spec.name}__answer")
        made = {output for name, node in nodes.items() if name not in off for output in node.data_outputs}
        cleared = {output for name in selected & off for output in nodes[name].data_outputs} - made
        return self._rebind(graph, {**self.components, **self.graph._bound}), cleared

    def _is_recorded_for(self, node: HyperNode, values: Mapping[str, object], existing: Mapping[str, object]) -> bool:
        """Whether every column ``node`` has on the row was derived from ``values``."""
        provenance = self.node_provenance(node, values)
        return provenance is not None and self.node_is_fresh(node, provenance, values, existing)

    def _node_is_unchanged(self, node: HyperNode, values: Mapping[str, object], existing: Mapping[str, object]) -> bool:
        """Whether the row stores everything ``node`` returns for ``values``, and ``node`` ran for it."""
        stored = {column.name for column in self.node_columns(node) if column.stored and not self.column_is_null(existing.get(column.name))}
        return stored >= set(node.data_outputs) and self._is_recorded_for(node, values, existing) and self._is_chosen(node, existing)

    def _is_chosen(self, node: HyperNode, existing: Mapping[str, object]) -> bool:
        """Whether the row's stored gate decisions lead to ``node``; an answer stays on a row whose gate turned its question off."""
        gates = [self.graph.nodes[name] for name in self.graph.controlled_by.get(node.name, ())]
        return not gates or any(self._gate_chose(gate, node.name, normalize_value(existing.get(gate.data_outputs[0]))) for gate in gates)

    @staticmethod
    def _gate_chose(gate: GateNode, name: str, decision: object) -> bool:
        if isinstance(gate, IfElseNode):
            return isinstance(decision, bool) and name == (gate.when_true if decision else gate.when_false)
        return name in decision if isinstance(decision, list) else name == decision

    def _turned_off_steps(self, graph: Graph, decisions: Mapping[str, object], ran: Collection[str] = ()) -> set[str]:
        """The steps that the gates' ``decisions`` keep from running: no gate chose them, or nothing is left to make what they need or wait for.
        A step that ``ran`` before its gate decided is not one of them."""

        def is_unchosen(gate: str, name: str) -> bool:
            decision = normalize_value(decisions.get(graph.nodes[gate].data_outputs[0]))
            return gate in turned_off or (decision is not None and not self._gate_chose(graph.nodes[gate], name, decision))

        def is_turned_off(name: str) -> bool:
            node, gates = graph.nodes[name], graph.controlled_by.get(name, ())
            needed = {*node.wait_for, *(address for address in node.inputs if not node.has_default_for(address))}
            makers = [{step for step in graph.nx_graph.predecessors(name) if needs in graph.nodes[step].outputs} for needs in needed]
            return bool(gates and all(is_unchosen(gate, name) for gate in gates)) or any(steps and steps <= turned_off for steps in makers)

        turned_off: set[str] = set()
        while found := {name for name in graph.nodes if name not in turned_off and name not in ran and is_turned_off(name)}:
            turned_off |= found
        return turned_off

    def _is_left_out(self, state: ReconcileState, node: HyperNode, provenance: str) -> bool:
        """Whether a turned-off step makes nothing in this write, so what it left empty is no work to do. A step after one that is
        turned off may still run: it counts only when a finished run left it empty for the same inputs."""
        existing, columns = _thaw(state.existing), self.node_columns(node, state.spec)
        off = self._turned_off_steps(state.graph, existing)
        if not columns or node.name not in self.node_names_downstream(off, state.graph):
            return False
        if getattr(node, "graph", None) is not None and node.name not in off:
            return False
        split = {column.name: self.split_provenance(column.name, _thaw(state.values), state.spec) for column in columns}
        stamps = {column.name: stamped_provenance(existing.get(f"{PROVENANCE_PREFIX}{column.name}")) for column in columns}
        return all(
            stamps[column.name] == stamp
            if (stamp := split[column.name]) is not None
            else self.is_empty(column, existing) and (node.name in off or stamps[column.name] == provenance)
            for column in columns
        )

    def stored_values(self, row: Mapping[str, object], spec: TableSpec | None = None) -> dict[str, object]:
        """A stored row's public values, and the dicts a root row was stored with. A value its readers hashed the digest of is a
        ``DigestedValue``, also where the row does not hold it."""
        values = {name: normalize_value(value) for name, value in row.items() if not is_internal_column(name)}
        if spec is not None:
            for column in self.item_columns(spec):
                values.pop(column.name, None)
            values.update(self.stored_item_fields(row, spec))
        for column in self.derived_columns(spec):
            stamp = ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{column.name}"))
            if stamp is not None and stamp.digest is not None:
                value = values.get(column.name)
                values[column.name] = DigestedValue(stamp.digest) if self.column_is_null(value) else DigestedValue(stamp.digest, value)
            elif not column.stored:
                values.setdefault(column.name, None)
        return {**values, **self.recorded_fan_outs(row)} if spec is None or spec is self.spec else values

    def is_empty(self, column: ColumnSpec, row: Mapping[str, object]) -> bool:
        """Whether a stored row has no value of ``column``. Where the row keeps a digest, only a step that a gate turned off
        left none: a hidden value and a returned ``None`` are values."""
        stamp = ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{column.name}"))
        if stamp is not None and stamp.digest is not None:
            return stamp.digest.kind == "skipped"
        return not column.stored or self.column_is_null(row.get(column.name))

    def column_stamp(self, column: ColumnSpec, provenance: str | None, values: Mapping[str, object], spec: TableSpec | None = None) -> str | None:
        """What a row stores in ``_provenance_<column>``. It names the digest exactly when ``values`` gives the readers one."""
        own = self.split_provenance(column.name, values, spec) or provenance
        value = values.get(column.name)
        if own is None or (column.stored and not isinstance(value, DigestedValue)):
            return own
        return str(ColumnStamp(own, value.digest if isinstance(value, DigestedValue) else SKIPPED_DIGEST))

    def digest_outputs(
        self, outputs: Mapping[str, object], recorded: Mapping[str, object] | None = None, spec: TableSpec | None = None
    ) -> dict[str, object]:
        """A run's ``outputs``, with a ``DigestedValue`` for each column no row holds, and for each that ``recorded``, the
        values of the stored row, has one for. The same value keeps the digest it had."""
        digested = dict(outputs)
        for column in self.derived_columns(spec):
            before = None if recorded is None else recorded.get(column.name)
            if column.name not in outputs or (column.stored and not isinstance(before, DigestedValue)):
                continue
            value = outputs[column.name]
            same = digest_again(value, before.digest, column.arrow_type) if isinstance(before, DigestedValue) else digest_value(value)
            digested[column.name] = DigestedValue(same, value)
        return digested

    def restated(self, row: dict[str, object], spec: TableSpec | None = None) -> dict[str, object]:
        """``row`` as if derived without the excluded columns it still holds. A reader whose stamp matches their values gets
        the stamp for their digests; one that does not match is stale and stays so."""
        if spec is not None:
            for column in self.item_columns(spec):
                if not column.stored and self._recorded_digest(column, row) is None:
                    row = self._restate_item_field(column, row, spec)
        pending = [column for column in self.derived_columns(spec) if not column.stored and self._has_undigested_value(column, row)]
        if not pending:
            return row
        restated = dict(row)
        for column in pending:
            values = self.stored_values(restated, spec)
            value = values[column.name]
            digest = digest_value(value)
            before = self._expected_provenances(values, spec)
            after = self._expected_provenances({**values, column.name: DigestedValue(digest, value)}, spec)
            for name, provenance in before.items():
                cell = f"{PROVENANCE_PREFIX}{name}"
                restated[cell] = _replace_stamp_provenance(restated.get(cell), provenance, after[name])
            own = f"{PROVENANCE_PREFIX}{column.name}"
            restated[own] = str(ColumnStamp(str(restated[own]), digest))
        return restated

    @staticmethod
    def item_columns(spec: TableSpec) -> list[ColumnSpec]:
        """The fields of its mapped item that a child row is derived from. A root table has none."""
        return [] if spec.parent_link is None else [column for column in spec.columns if column.role == "source" and column.content_key]

    @staticmethod
    def _recorded_digest(column: ColumnSpec, row: Mapping[str, object] | None) -> ValueDigest | None:
        stamp = None if row is None else ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{column.name}"))
        return None if stamp is None else stamp.digest

    def stored_item_fields(self, row: Mapping[str, object], spec: TableSpec) -> dict[str, object]:
        """The mapped item's fields that a child row tells of. One its steps hashed the digest of is a ``DigestedValue``, also
        where the row does not hold it, and one the item left out is absent."""
        fields: dict[str, object] = {}
        for column in self.item_columns(spec):
            digest, value = self._recorded_digest(column, row), normalize_value(row.get(column.name))
            if digest is None and not column.stored and value is None:
                digest = UNKNOWN_DIGEST
            if digest == OMITTED_DIGEST or (digest is None and column.name not in row):
                continue
            if digest is not None:
                value = DigestedValue(digest) if value is None else DigestedValue(digest, value)
            fields[column.name] = value
        return fields

    def digest_item(self, item: Mapping[str, object], recorded: Mapping[str, object] | None, spec: TableSpec) -> dict[str, object]:
        """A mapped ``item`` with a ``DigestedValue`` for each field no row holds, and for each that the child row ``recorded``
        keeps a digest of. The same value keeps the digest it had."""
        digested = dict(item)
        for column in self.item_columns(spec):
            before = self._recorded_digest(column, recorded)
            if column.name not in item or isinstance(item[column.name], DigestedValue) or (column.stored and before is None):
                continue
            value = item[column.name]
            digested[column.name] = DigestedValue(digest_value(value) if before is None else digest_again(value, before, column.arrow_type), value)
        return digested

    def item_stamps(self, item: Mapping[str, object], recorded: Mapping[str, object] | None, spec: TableSpec) -> dict[str, str]:
        """What a child row stores in ``_provenance_<field>`` for each field of ``item``, as ``digest_item`` returned it, whose
        digest it keeps. The provenance names the field: the dict's step can return another dict with the same item in it."""
        stamps: dict[str, str] = {}
        for column in self.item_columns(spec):
            value = item.get(column.name)
            is_omitted = column.name not in item and not (column.stored and self._recorded_digest(column, recorded) is None)
            digest = OMITTED_DIGEST if is_omitted else value.digest if isinstance(value, DigestedValue) else UNKNOWN_DIGEST
            if digest != UNKNOWN_DIGEST:
                stamps[column.name] = self._item_stamp(column, digest, spec)
        return stamps

    @staticmethod
    def _item_stamp(column: ColumnSpec, digest: ValueDigest, spec: TableSpec) -> str:
        return str(ColumnStamp(compute_payload_hash(f"{spec.map_input}.{column.name}"), digest))

    def _restate_item_field(self, column: ColumnSpec, row: dict[str, object], spec: TableSpec) -> dict[str, object]:
        """A child row that recorded no digest of an excluded field, with the digest of the value it still holds, and the stamps
        and fingerprint for it. A NULL is a field the item left out when a stamp tells so, ``NULL_DIGEST`` when its steps read it
        as ``None``, and the row stays as it is when no stamp tells."""
        name, held = column.name, normalize_value(row.get(column.name))
        given = self._undigested_values(row, spec)
        empty = {field.name for field in self.item_columns(spec) if given.get(field.name) is None}
        filled = {key: value for key, value in given.items() if key not in empty}
        if held is None:
            others = [{key: value for key, value in values.items() if key != name} for values in (given, filled)]
            choices = [choice for values in others for choice in ((OMITTED_DIGEST, values), (NULL_DIGEST, {**values, name: None}))]
        else:
            choices = [(digest_value(held), given), (digest_value(held), filled)]
        found = next((choice for choice in choices if self._was_made_from(choice[1], name, row, spec)), None if held is None else choices[0])
        if found is None:
            return row
        digest, values = found
        digested = {key: value for key, value in values.items() if key != name}
        if digest != OMITTED_DIGEST:
            digested[name] = DigestedValue(digest, held)
        restated = {**row, f"{PROVENANCE_PREFIX}{name}": self._item_stamp(column, digest, spec)}
        before, after = self._expected_provenances(values, spec), self._expected_provenances(digested, spec)
        for reader, provenance in before.items():
            cell = f"{PROVENANCE_PREFIX}{reader}"
            restated[cell] = _replace_stamp_provenance(restated.get(cell), provenance, after[reader])
        if row.get("_row_fingerprint") == self._item_fingerprint(values, spec):
            restated["_row_fingerprint"] = self._item_fingerprint(digested, spec)
        return restated

    def _was_made_from(self, values: Mapping[str, object], field_name: str, row: Mapping[str, object], spec: TableSpec) -> bool:
        """Whether a child row's fingerprint, or the stamp of a step that reads the field, was made with ``values``."""
        if row.get("_row_fingerprint") == self._item_fingerprint(values, spec):
            return True
        readers = [node for node in self.nodes_in_dependency_order(spec) if field_name in self.node_params(node)]
        return any(self._is_recorded_reader(node, values, row, spec) for node in readers)

    def _is_recorded_reader(self, node: HyperNode, values: Mapping[str, object], row: Mapping[str, object], spec: TableSpec) -> bool:
        provenance = self.node_provenance(node, values, spec)
        cells = [(column.name, row.get(f"{PROVENANCE_PREFIX}{column.name}")) for column in self.node_columns(node, spec)]
        return provenance is not None and any(
            stamped_provenance(cell) == (self.split_provenance(name, values, spec) or provenance) for name, cell in cells
        )

    def _undigested_values(self, row: Mapping[str, object], spec: TableSpec) -> dict[str, object]:
        """``stored_values`` of a child row, with the ``None`` it shows for each excluded field that it recorded nothing of."""
        values = self.stored_values(row, spec)
        return {name: None if isinstance(value, DigestedValue) and value.digest == UNKNOWN_DIGEST else value for name, value in values.items()}

    def _item_fingerprint(self, values: Mapping[str, object], spec: TableSpec) -> str:
        return self.child_fingerprint({column.name: values[column.name] for column in self.item_columns(spec) if column.name in values}, spec)

    def _has_undigested_value(self, column: ColumnSpec, row: Mapping[str, object]) -> bool:
        """Whether the row still holds a value of ``column``, and its readers hashed that value and not a digest."""
        stamp = ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{column.name}"))
        return stamp is not None and stamp.digest is None and not self.column_is_null(row.get(column.name))

    def _expected_provenances(self, values: Mapping[str, object], spec: TableSpec | None) -> dict[str, str | None]:
        """By column, and by ``map_over`` input, the provenance its step has for ``values``."""
        expected: dict[str, str | None] = {}
        for node in self.nodes_in_dependency_order(spec):
            provenance = self.node_provenance(node, values, spec)
            for column in self.node_columns(node, spec):
                expected[column.name] = self.split_provenance(column.name, values, spec) or provenance
        for child_spec in self.spec.children if spec is None or spec is self.spec else ():
            boundary = self.boundary_node(child_spec)
            if boundary is not None and child_spec.map_input is not None:
                expected[child_spec.map_input] = self.node_provenance(boundary, values, spec)
        return expected

    def recorded_fan_outs(self, row: Mapping[str, object]) -> dict[str, FanOutSource]:
        """The dicts a stored root row brought, by their stamps alone. A row whose dict was refused has none."""
        stamps = {name: row.get(f"{PROVENANCE_PREFIX}{name}") for name in self.spec.source_fan_outs}
        return {
            name: FanOutSource(stamp) for name, stamp in stamps.items() if isinstance(stamp, str) and split_boundary_provenance(stamp)[1] is not None
        }

    def fan_out_sources(self, item: Mapping[str, object], existing: Mapping[str, object] | None, *, parent: object) -> dict[str, FanOutSource]:
        """The dict each row has to bring: the one in ``item``, else the one ``existing`` was stored with.
        ``ChildItemsError`` when there is neither, or when it cannot become child rows."""
        recorded = {} if existing is None else self.recorded_fan_outs(existing)
        sources: dict[str, FanOutSource] = {}
        for name in self.spec.source_fan_outs:
            brought = item.get(name)
            if isinstance(brought, FanOutSource):
                sources[name] = brought
            elif name not in item and name in recorded:
                sources[name] = recorded[name]
            else:
                sources[name] = self._read_fan_out(name, item, parent)
        return sources

    def fan_out_specs(self, name: str) -> list[TableSpec]:
        """The child tables of a dict that each row brings."""
        return [child for child in self.spec.children if child.from_source and child.map_input == name]

    def _read_fan_out(self, name: str, item: Mapping[str, object], parent: object) -> FanOutSource:
        specs = self.fan_out_specs(name)
        items = {spec.name: normalize_child_items(item, spec, parent=parent) for spec in specs}
        first, identities = specs[0], {spec.identity for spec in specs}
        contents = {
            child[first.identity]: {field_name: value for field_name, value in child.items() if field_name not in identities}
            for child in items[first.name]
        }
        stored = {column.name for spec in specs for column in spec.columns if column.role == "source"}
        stamp = self.boundary_provenance_value(compute_fan_out_fingerprint(contents, stored), len(contents))
        return FanOutSource(stamp, dict(zip(contents, item[name].values(), strict=True)), items)

    def node_is_fresh(
        self, node: HyperNode, provenance: str, values: Mapping[str, object], existing: Mapping[str, object], spec: TableSpec | None = None
    ) -> bool:
        return all(self.column_is_fresh(column, provenance, values, existing, spec) for column in self.node_columns(node, spec))

    def column_is_fresh(
        self, column: ColumnSpec, provenance: str, values: Mapping[str, object], existing: Mapping[str, object], spec: TableSpec | None = None
    ) -> bool:
        """Whether a stored row has a value of ``column`` that its step made for ``values``."""
        recorded = stamped_provenance(existing.get(f"{PROVENANCE_PREFIX}{column.name}"))
        return recorded == (self.split_provenance(column.name, values, spec) or provenance) and not self.is_empty(column, existing)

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
        if not columns or any(existing.get(f"{PROVENANCE_PREFIX}{column.name}") is not None or self.is_empty(column, existing) for column in columns):
            return False
        return self.node_provenance(node, self.stored_values(existing, spec), spec) == provenance

    def recorded_under_today(self, spec: TableSpec, existing: Mapping[str, Any]) -> bool:
        """Whether a CHILD row carries today's child recipe stamp; a root row never qualifies."""
        stamp = existing.get(RECIPE_COLUMN)
        if not isinstance(stamp, str) or not stamp or spec.parent_link is None:
            return False
        return stamp == self.current_child_recipe_fingerprint(spec)

    def split_current_children(
        self, rows: Collection[dict[str, object]], child_spec: TableSpec
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Stored child rows: the complete ones derived under today's recipe, which a fresh fan-out leaves where they are, and
        the others."""
        recipe = self.current_child_recipe_fingerprint(child_spec) if rows else None
        current: list[dict[str, object]] = []
        others: list[dict[str, object]] = []
        for row in rows:
            is_current = RowStatus.of_stored(row) is RowStatus.COMPLETE and row.get(RECIPE_COLUMN) == recipe
            (current if is_current else others).append(row)
        return current, others

    def read_back_item(self, item: Mapping[str, object], row: dict[str, object], child_spec: TableSpec) -> dict[str, object]:
        """``item``, as the columns of a child row hold it, with what the row's stamps tell of its fields."""
        row = self.restated(row, child_spec)
        fields = {column.name for column in self.item_columns(child_spec)}
        return {**{name: value for name, value in item.items() if name not in fields}, **self.stored_item_fields(row, child_spec)}

    def _find_needed_fields(self, rows: Collection[dict[str, object]], child_spec: TableSpec) -> NeededFields:
        """By child identity, the item fields that deriving a stored child row may read and the row does not hold."""
        columns = self.item_columns(child_spec)
        if not rows or all(column.stored and all(self._recorded_digest(column, row) is None for row in rows) for column in columns):
            return {}
        found: dict[object, Mapping[str, ValueDigest]] = {}
        for row in self.split_current_children(rows, child_spec)[1]:
            if needed := self._needed_item_fields(self.restated(row, child_spec), child_spec):
                found[normalize_value(row[child_spec.identity])] = needed
        return found

    def _needed_item_fields(self, row: Mapping[str, object], child_spec: TableSpec) -> dict[str, ValueDigest]:
        """The fields that the steps which may run for a child row read, themselves or to make another value again that the row
        does not hold: every one it does not hold when its whole graph may run. Naming too many is safe, too few is not."""
        fields, graph = self.stored_item_fields(row, child_spec), child_spec.child_graph
        missing = {name: value.digest for name, value in fields.items() if isinstance(value, DigestedValue) and value.is_missing}
        if not missing or RowStatus.of_stored(row) is not RowStatus.COMPLETE or any(contains_interrupt(node) for node in graph.nodes.values()):
            return missing
        assumed = {name: DigestedValue(missing[name], None) if name in missing else value for name, value in fields.items()}
        state = self.start_reconcile(child_spec, row, {child_spec.identity: row[child_spec.identity], **assumed}, graph=graph)
        values, stale = _thaw(state.values), self._stale_steps(state)
        if not stale:
            return {}
        try:
            planned = self._plan_slices(state)
        except ReplayMismatchError:
            return missing
        if planned is None or any(self.node_provenance(graph.nodes[name], values, child_spec) is None for name in stale):
            return missing
        running = self.node_names_downstream(stale, graph).union(*(routed.nodes for routed in planned.slices or ()))
        if any(graph.nodes[name].nested_graph is not None and contains_gate(graph.nodes[name]) for name in running):
            return missing
        pending, read = list(running), set()
        while pending:
            for name in graph.nodes[pending.pop()].inputs:
                if name not in read and self._is_missing(values.get(name)):
                    pending.extend(producer.name for producer in self._producers(name, graph))
                read.add(name)
        return {name: digest for name, digest in missing.items() if name in read}

    def boundary_node(self, child_spec: TableSpec) -> Any:
        return find_boundary_node(self.graph, child_spec)

    @staticmethod
    def boundary_provenance_value(provenance: str, count: int) -> str:
        """A fan-out boundary's stamp: its provenance and how many child rows it has, which every freshness check counts."""
        return f"{provenance}#{count}"

    def child_source_inputs(self, row: Mapping[str, Any], child_spec: TableSpec) -> dict[str, Any]:
        """What a child row was derived from, in the form its fingerprint hashed: a value, or the digest the row keeps of it."""
        fields = self.stored_item_fields(row, child_spec)
        return {name: None if isinstance(value, DigestedValue) and value.digest == UNKNOWN_DIGEST else value for name, value in fields.items()}

    def source_inputs(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """Reconstruct what a root row was derived from: its source columns, and the fingerprint of each dict it brought."""
        columns = {column.name: normalize_value(row[column.name]) for column in self.spec.columns if column.role == "source" and column.name in row}
        return {**columns, **{name: source.fingerprint for name, source in self.recorded_fan_outs(row).items()}}

    @staticmethod
    def column_is_null(value: Any) -> bool:
        import math

        if isinstance(value, DigestedValue):
            return value.digest.kind == "skipped"
        return value is None or (isinstance(value, float) and math.isnan(value))

    def row_converged(self, row: Mapping[str, Any]) -> bool:
        values = self.stored_values(row)
        for node in self.nodes_in_dependency_order():
            provenance = self.node_provenance(node, values)
            if provenance is None or not self.node_is_fresh(node, provenance, values, row):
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
        is_final: bool = False,
        child_rows: Mapping[str, Collection[dict[str, object]]] | None = None,
    ) -> ReconcileState:
        """The start of a row's reconcile, from its stored values and the incoming ones, and what its ``child_rows`` need. A child
        item is whole, so a source field it leaves out takes the step's default, not the stored row's value."""
        rows_by_table = child_rows or {}
        values = self.stored_values(existing, spec)
        if self.split_columns(spec):
            values = {**dict.fromkeys(column.name for column in self.derived_columns(spec)), **values}
        if spec.parent_link is not None:
            for column in spec.columns:
                if column.role == "source":
                    values.pop(column.name, None)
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
            is_final=is_final,
            recorded_under_today=self.recorded_under_today(spec, existing),
            child_rows=rows_by_table,
            needed_fields={child.name: self._find_needed_fields(rows_by_table.get(child.name, ()), child) for child in spec.children},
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
            if self._takes_answer(current, node):
                answers = {column.name: values[column.name] for column in self.node_columns(node, current.spec)}
                current = self._advance_column(current, node, provenance, answers)
                continue
            # Before freshness, not after: a node the last routed run already
            # settled must never be asked whether its STORED stamp is fresh —
            # the value it now carries was produced moments ago and has not
            # been stored yet.
            if node.name in current.routed_scope:
                current = self._settle_routed(current, node, provenance)
                continue
            if not self._is_up_to_date(current, node, provenance):
                if current.slices is None:
                    planned = self._plan_slices(current)
                    if planned is None:
                        return current, ReconcileUnavailable()
                    current = planned
                    continue
                postponed = self._postpone_question(current, node)
                if postponed is not None:
                    current = postponed
                    continue
                resolved, replay = self._resolve_missing_inputs(current, node)
                if replay is not None:
                    return current, replay
                if resolved is not current:
                    current = resolved
                    continue
                return self._run_or_route(
                    current,
                    RunNode(
                        node=node,
                        inputs=_freeze(self.node_inputs(node, values, current.spec)),
                        provenance=provenance,
                        kind="column",
                    ),
                    values,
                )
            names = [column.name for column in self.node_columns(node, current.spec)]
            node_outputs = {
                name: value if isinstance(value := values.get(name), DigestedValue) else normalize_value(existing.get(name)) for name in names
            }
            current = self._advance_column(current, node, provenance, node_outputs)

        while current.boundary_index < len(current.spec.children):
            child_spec = current.spec.children[current.boundary_index]
            if child_spec.from_source:
                current = self._settle_source(current, child_spec)
                continue
            boundary = self.boundary_node(child_spec)
            if boundary is None or any(column.stored for column in self.node_columns(boundary, current.spec)):
                return current, ReconcileUnavailable()
            values = _thaw(current.values)
            provenance = self.node_provenance(boundary, values, current.spec)
            if provenance is None:
                return current, ReconcileUnavailable()
            request = RunNode(
                node=boundary,
                inputs=_freeze(self.node_inputs(boundary, values, current.spec)),
                provenance=provenance,
                kind="boundary",
                child_spec=child_spec,
            )
            if boundary.name in current.routed_scope:
                current = self.apply_reconcile_result(current, request, _thaw(current.routed_outputs))
                continue
            existing = _thaw(current.existing)
            stored = existing.get(f"_provenance_{child_spec.map_input}")
            is_replay = self._awaits_replay(current, child_spec)
            if self._boundary_is_fresh(current, child_spec, provenance, existing) and not is_replay:
                current = replace(
                    current,
                    provenances=(*current.provenances, (child_spec.map_input, stored)),
                    boundary_index=current.boundary_index + 1,
                    children=(*current.children, self._rebuilt_children(current, child_spec)),
                )
                continue
            if boundary.name in _thaw(current.replays):
                current = self.apply_reconcile_result(current, request, _thaw(current.replays)[boundary.name])
                continue
            if current.slices is None:
                planned = self._plan_slices(current)
                if planned is None:
                    return current, ReconcileUnavailable()
                current = planned
                continue
            if is_replay and self._is_fan_out_fresh(child_spec.map_input, current):
                known = {**values, **self._replayed_fan_outs(current)}
                return current, replace(self._next_replay(str(child_spec.map_input), known, current, boundary), child_spec=child_spec)
            resolved, replay = self._resolve_missing_inputs(current, boundary)
            if replay is not None:
                return current, replay
            if resolved is not current:
                current = resolved
                continue
            return self._run_or_route(current, request, values)

        return current, ReconcileComplete(
            ReconcileResult(
                outputs=current.outputs,
                provenances=current.provenances,
                children=current.children,
            )
        )

    def _awaits_replay(self, state: ReconcileState, child_spec: TableSpec) -> bool:
        """Whether rows of a child table need fields that only its dict, made again, can give."""
        boundary, needed = self.boundary_node(child_spec), state.needed_fields.get(child_spec.name, {})
        is_made = boundary.name in _thaw(state.replays) or child_spec.map_input in dict(state.failed_replays)
        return not is_made and self.can_fill(needed)

    @staticmethod
    def can_fill(needed: NeededFields) -> bool:
        """Whether a dict made again can give any child row all the fields it needs."""
        return any(all(digest.kind != "opaque" for digest in fields.values()) for fields in needed.values())

    def _rebuilt_children(self, state: ReconcileState, child_spec: TableSpec) -> RebuildChildren:
        needed = state.needed_fields.get(child_spec.name)
        if not needed:
            return RebuildChildren(child_spec)
        made = _thaw(state.replays).get(self.boundary_node(child_spec).name, {})
        failure = dict(state.failed_replays).get(str(child_spec.map_input))
        return RebuildChildren(child_spec, needed, MadeItems.of(child_spec.map_input, made.get(child_spec.map_input)), failure)

    @staticmethod
    def _settle_source(state: ReconcileState, child_spec: TableSpec) -> ReconcileState:
        """The child rows of a dict the row brings: from this write's dict, or the stored ones when the write left it out."""
        source = _thaw(state.values)[child_spec.map_input]
        children = RebuildChildren(child_spec) if source.value is None else GivenChildren(child_spec, source.items[child_spec.name])
        return replace(
            state,
            provenances=(*state.provenances, (child_spec.map_input, source.stamp)),
            boundary_index=state.boundary_index + 1,
            children=(*state.children, children),
        )

    def _takes_answer(self, state: ReconcileState, node: HyperNode) -> bool:
        """Whether this write answers ``node``'s question. A reply to the question the row waits for does not count when what
        the question reads has changed since: that question is asked again."""
        columns = self.node_columns(node, state.spec)
        if not node.is_interrupt or not columns or any(column.name not in state.incoming_names for column in columns):
            return False
        existing, values = _thaw(state.existing), _thaw(state.values)
        return not any(self._is_outdated_reply(column, values, existing) for column in columns)

    def _is_up_to_date(self, state: ReconcileState, node: HyperNode, provenance: str) -> bool:
        existing, values = _thaw(state.existing), _thaw(state.values)
        if self.node_is_fresh(node, provenance, values, existing, state.spec):
            return True
        if state.recorded_under_today and self.unrecorded_but_fresh(node, provenance, existing, state.spec):
            return True
        return bool(self.split_columns(state.spec)) and self._is_left_out(state, node, provenance)

    @staticmethod
    def _boundary_is_fresh(state: ReconcileState, child_spec: TableSpec, provenance: str, existing: Mapping[str, Any]) -> bool:
        stored_provenance, stored_count = split_boundary_provenance(existing.get(f"{PROVENANCE_PREFIX}{child_spec.map_input}"))
        return stored_provenance == provenance and stored_count == dict(state.boundary_counts).get(child_spec.name, 0)

    def _plan_slices(self, state: ReconcileState) -> ReconcileState | None:
        """``state`` with the gates' slices this write runs. ``None`` when only a run of the whole graph makes every step run
        once, on what the row is going to store. Asked before the first step runs, so none runs here and again with the whole graph.
        Steps outside the slices run first: a slice holds everything its gates lead to, so none of them reads one. A slice also
        holds every gate that leads to a step another of its gates chooses, or to another producer of a column it makes. A slice
        with a question runs after those without: a pause ends the write, and the answer runs only what follows the question."""
        graph, values = state.graph, _thaw(state.values)
        gates = [node for node in graph.nodes.values() if node.is_gate]
        reach = {gate.name: self.node_names_downstream({gate.name}, graph) for gate in gates}
        stale = self._stale_steps(state)
        changing = self.node_names_downstream(stale, graph)
        if any(self._requires_full_run(boundary, changing, state) for boundary, _ in self._boundaries(state)):
            return None
        waiting_children = [child for boundary, child in self._boundaries(state) if boundary.name not in stale and self._awaits_replay(state, child)]
        if not all(self._can_replay_boundary(str(child.map_input), stale, changing, state) for child in waiting_children):
            return None
        made = {output for node in graph.nodes.values() for output in node.data_outputs}
        makers = [{name for name, node in graph.nodes.items() if output in node.data_outputs} for output in made]
        rival_producers = [names for names in makers if len(names) > 1]
        idle, decided = self._steps_apart_from_gates(state, reach, changing) if self.split_columns(state.spec) else (set(), set())
        changing -= idle
        selected: set[str] = set()
        for name in sorted(graph.nodes, key=lambda name: sum(name in steps for steps in reach.values())):
            if name in changing - decided and not any(name in reach[gate] for gate in selected):
                gate = self.routing_gate(graph.nodes[name], graph)
                selected |= {gate.name} if gate is not None else set()

        turned_off: dict[str, set[str]] = {}
        for gate in gates:
            decision = normalize_value(values.get(gate.data_outputs[0]))
            targets = {target for target in gate.targets if target in graph.nodes and not self._gate_chose(gate, target, decision)}
            turned_off[gate.name] = self.node_names_downstream(targets, graph)
        undecided = selected
        while undecided:
            uncovered = {name: steps for name, steps in turned_off.items() if name not in selected}
            undecided = {name for name, steps in uncovered.items() if any(name not in reach[gate] and steps & reach[gate] for gate in selected)}
            inside = {step for gate in selected for step in reach[gate]}
            gated = {step for step in inside if inside.intersection(graph.controlled_by.get(step, ()))}
            rivals = {step for names in rival_producers if names & inside for step in names - inside}
            joining = {name for name in uncovered if gated.intersection(graph.nodes[name].targets) or rivals & reach[name]}
            undecided |= joining - inside
            selected |= undecided

        outer = [name for name in reach if name in selected and not any(name in reach[gate] and gate not in reach[name] for gate in selected)]
        overlaps = nx.Graph((gate, other) for gate in outer for other in outer if reach[gate] & reach[other])
        groups = [frozenset(group) for group in nx.connected_components(overlaps)]
        slices = [routed for group in groups if (routed := self.routed_graph(group, graph, state.spec.name)) is not None]
        if len(slices) < len(groups):
            return None
        slices.sort(key=lambda routed: any(node.is_interrupt for node in routed.nodes.values()))
        remade = {output for name in changing for output in graph.nodes[name].data_outputs}
        running = {name for name in changing if name in stale or remade.intersection(graph.nodes[name].inputs)}
        alone = running.difference(*(routed.nodes for routed in slices))
        running.update(*(routed.nodes for routed in slices))
        waiting = {name for name in alone if graph.nodes[name].wait_for}
        listed = {output for boundary, _ in self._boundaries(state) if boundary.name in changing for output in boundary.outputs}
        ungated = waiting.difference(*reach.values())
        blocked = {name for name in waiting if name in stale & ungated or listed.intersection(graph.nodes[name].wait_for)}
        blocked.update(*(names for names in rival_producers if names & running and not any(names <= set(routed.nodes) for routed in slices)))
        certain = stale.union(*(routed.nodes for routed in slices if stale & set(routed.nodes)))
        first_steps = [*(graph.nodes[name] for name in alone), *(next(iter(routed.nodes.values())) for routed in slices)]
        runs = [(step, *self._run_inputs_and_steps(step, slices, state)) for step in first_steps]
        blocked.update(*(steps for _, names, steps in runs if not self._can_replay_inputs(names, certain, state, changing)))
        blocked.update(*(routed.nodes for routed in slices if blocked & set(routed.nodes)))
        avoids_whole_run = bool(waiting or self.split_columns(state.spec))
        if blocked & (certain if state.is_final else running) or (avoids_whole_run and self._answers_a_remade_question(state, running)):
            return None
        if not all(self._can_replay_opaque_inputs(step, names, steps, running, certain, state) for step, names, steps in runs):
            return None
        depth = {name: len(nx.ancestors(graph.nx_graph, name)) for name in alone} if waiting else {}
        run_order = dict.fromkeys(changing, 1)
        for place, routed in enumerate(slices, start=2):
            run_order.update(dict.fromkeys(routed.nodes, place))
        unsettled = sorted(state.nodes[state.node_index :], key=lambda node: (run_order.get(node.name, 0), depth.get(node.name, 0)))
        nodes = (*state.nodes[: state.node_index], *unsettled)
        readers = [node for node in (*nodes, *(boundary for boundary, _ in self._boundaries(state))) if node.name in run_order]
        reads = {name for names in (*map(self.node_params, readers), *(routed.inputs.all for routed in slices)) for name in names}
        fan_outs = [name for name in reads if name in self.fan_out_lists(state.spec) and self._is_unheld(name, values, state.spec)]
        if not self._can_replay_inputs(fan_outs, certain, state, changing):
            return None
        return replace(state, nodes=nodes, slices=tuple(slices), blocked=frozenset(blocked))

    def _requires_full_run(self, boundary: HyperNode, changing: Collection[str], state: ReconcileState) -> bool:
        """Whether a step that fills child tables and makes columns too needs a run of the whole graph, which gives its items and
        its columns at once. One whose columns are all excluded needs it only when it has to run."""
        columns = self.node_columns(boundary, state.spec)
        return any(column.stored for column in columns) or (bool(columns) and boundary.name in changing)

    def _run_inputs_and_steps(self, step: HyperNode, slices: Collection[Graph], state: ReconcileState) -> tuple[set[str], frozenset[str]]:
        """What the run that settles ``step`` takes from the row, and the steps of that run: ``step``, or its gates' whole slice."""
        values = _thaw(state.values)
        routed = next((routed for routed in slices if step.name in routed.nodes), None)
        if routed is None:
            return self._read_names(step, values, state.spec), frozenset({step.name})
        names = set(routed.inputs.all) - set(routed.inputs.bound)
        return {name for name in names if name in values or self._is_unheld(name, values, state.spec)}, frozenset(routed.nodes)

    def _read_names(self, step: HyperNode, values: Mapping[str, object], spec: TableSpec) -> set[str]:
        """What a run of ``step`` alone takes: the values of the row, and each dict for ``map_over`` that no row stores."""
        return {*self.node_inputs(step, values, spec), *(name for name in self.node_params(step) if self._is_unheld(name, values, spec))}

    def _is_unheld(self, name: str, values: Mapping[str, object], spec: TableSpec) -> bool:
        """Whether ``name`` is a value that the row does not hold, or a dict for ``map_over``, that nothing made yet in this write."""
        return self._is_missing(values.get(name)) or (name in self.fan_out_lists(spec) and name not in values)

    @staticmethod
    def _is_missing(value: object) -> bool:
        return isinstance(value, DigestedValue) and value.is_missing

    @staticmethod
    def _is_replay_changed(value: object) -> bool:
        return isinstance(value, DigestedValue) and value.replayed_digest is not None

    @staticmethod
    def _producers(name: str, graph: Graph) -> list[HyperNode]:
        return [node for node in graph.nodes.values() if name in node.data_outputs]

    def _can_replay_inputs(self, names: Collection[str], running: Collection[str], state: ReconcileState, changing: Collection[str] = ()) -> bool:
        """Whether each value of ``names`` that the row does not hold comes from a step that is ``running`` or can run alone. A
        dict for ``map_over`` has to be the one the child rows hold, so its step may not be one of the ``changing`` ones."""
        values, existing = _thaw(state.values), _thaw(state.existing)
        pending, seen = list(names), set()
        while pending:
            name = pending.pop()
            if name in seen or not self._is_unheld(name, values, state.spec):
                continue
            seen.add(name)
            producers, is_fan_out = self._producers(name, state.graph), name in self.fan_out_lists(state.spec)
            if not is_fan_out and any(producer.name in running for producer in producers):
                continue
            if len(producers) != 1 or producers[0].wait_for or self._is_in_loop(producers[0].name, state.graph):
                return False
            provenance = self.node_provenance(producers[0], values, state.spec)
            if is_fan_out:
                is_current = producers[0].name not in changing and self._is_fan_out_fresh(name, state) and self._is_fan_out_comparable(name, state)
            else:
                is_current = provenance is not None and stamped_provenance(existing.get(f"{PROVENANCE_PREFIX}{name}")) == provenance
            if not is_current:
                return False
            pending.extend(self._read_names(producers[0], values, state.spec))
        return True

    def _can_replay_boundary(self, name: str, running: Collection[str], changing: Collection[str], state: ReconcileState) -> bool:
        """Whether the step that returns the dict ``name`` can run again alone, for child rows that need fields of its items."""
        producers = self._producers(name, state.graph)
        if len(producers) != 1 or producers[0].wait_for or self._is_in_loop(producers[0].name, state.graph):
            return False
        return self._can_replay_inputs(self._read_names(producers[0], _thaw(state.values), state.spec), running, state, changing)

    def _is_fan_out_fresh(self, name: str | None, state: ReconcileState) -> bool:
        """Whether every child table that maps over ``name`` holds the rows of the dict its step returns for this row."""
        values, existing = _thaw(state.values), _thaw(state.existing)
        boundaries = [(boundary, child) for boundary, child in self._boundaries(state) if child.map_input == name]
        provenances = [(child, self.node_provenance(boundary, values, state.spec)) for boundary, child in boundaries]
        is_turned_off = any(boundary.name in self._turned_off_steps(state.graph, existing) for boundary, _ in boundaries)
        return not is_turned_off and all(
            provenance is not None and self._boundary_is_fresh(state, child, provenance, existing) for child, provenance in provenances
        )

    def _is_fan_out_comparable(self, name: str, state: ReconcileState) -> bool:
        """Whether a dict made again can be told from the one the child rows hold. An item field, or a value the dict is made
        from, of a type that cannot be compared leaves that open, and so does a NULL that an older child graph did not read."""
        inputs = self.node_inputs(self._producers(name, state.graph)[0], _thaw(state.values), state.spec).values()
        digests = [value.digest for value in inputs if isinstance(value, DigestedValue) and value.is_missing]
        for child in (child for child in state.spec.children if child.map_input == name):
            columns, rows = self.item_columns(child), state.child_rows.get(child.name, ())
            digests.extend(digest for row in rows for column in columns if (digest := self._recorded_digest(column, row)) is not None)
            for row in self.split_current_children(rows, child)[1]:
                if any(column.stored and row.get(column.name) is None and self._recorded_digest(column, row) is None for column in columns):
                    return False
        return all(digest.kind != "opaque" for digest in digests)

    def _can_replay_opaque_inputs(
        self,
        step: HyperNode,
        names: Collection[str],
        steps: Collection[str],
        running: Collection[str],
        certain: Collection[str],
        state: ReconcileState,
    ) -> bool:
        """Whether ``step`` may get a replayed value that nothing can compare. ``ReplayMismatchError`` when a kept column was made
        from the earlier one. ``False`` when that is not certain yet, and a run of the whole graph can follow."""
        values = _thaw(state.values)
        for name in sorted(names):
            value = values.get(name)
            if not isinstance(value, DigestedValue) or not value.is_missing or value.digest.kind != "opaque":
                continue
            producer = self._producers(name, state.graph)[0]
            if producer.name in certain:
                continue
            dependent = self._find_retained_dependent(producer, {*running, *steps}, state)
            if dependent is not None:
                raise self._replay_mismatch(name, dependent, step, state)
            if not state.is_final and self._find_retained_dependent(producer, {*certain, *steps}, state) is not None:
                return False
        return True

    def _find_retained_dependent(self, producer: HyperNode, running: Collection[str], state: ReconcileState) -> str | None:
        """What the row keeps from an earlier run of ``producer``: another output of it that is stored, or the column of a step that
        reads one and is not ``running``. ``None`` when another result can take its place."""
        columns, existing = {column.name: column for column in self.node_columns(producer, state.spec)}, _thaw(state.existing)
        for output in producer.data_outputs:
            if output not in columns or (columns[output].stored and not self.column_is_null(existing.get(output))):
                return output
        steps = dict.fromkeys([*state.nodes, *(boundary for boundary, _ in self._boundaries(state))])
        readers = [node for node in steps if node is not producer and not set(producer.data_outputs).isdisjoint(node.inputs)]
        return next((self._column_label(reader, state) for reader in readers if reader.name not in running), None)

    def _column_label(self, step: HyperNode, state: ReconcileState) -> str:
        """The column that stands for ``step`` in an error: a stored one when it has one."""
        columns = sorted(self.node_columns(step, state.spec), key=lambda column: not column.stored)
        return columns[0].name if columns else step.data_outputs[0]

    def _replay_mismatch(self, name: str, dependent: str, step: HyperNode, state: ReconcileState) -> ReplayMismatchError:
        values = _thaw(state.values)
        value = values[name]
        return ReplayMismatchError(
            table=state.spec.name,
            id=values[state.spec.identity],
            column=name,
            dependent=dependent,
            is_sibling=dependent in self._producers(name, state.graph)[0].data_outputs,
            reader=self._column_label(step, state),
            is_comparable=not isinstance(value, DigestedValue) or value.digest.kind != "opaque",
            is_child=state.spec.parent_link is not None,
        )

    def _resolve_missing_inputs(self, state: ReconcileState, step: HyperNode) -> tuple[ReconcileState, RunNode | None]:
        """Before ``step`` runs: the replay that makes a value it reads and the row does not hold, the deepest first. After the
        last one, ``state`` with each value that came out differently accepted, or ``ReplayMismatchError``."""
        if step.name in state.blocked:
            return state, None
        names, steps = self._run_inputs_and_steps(step, state.slices or (), state)
        values = _thaw(state.values)
        missing = next((name for name in sorted(names) if self._is_unheld(name, values, state.spec)), None)
        if missing is None:
            for name in sorted(names):
                if self._is_replay_changed(_thaw(state.values).get(name)):
                    state = self._accept_replayed_value(state, name, step, steps)
            return state, None
        made = self._replayed_fan_outs(state)
        if missing in made:
            return self._accept_replayed_fan_out(state, missing, step), None
        if not self._can_replay_inputs([missing], (), state):
            return replace(state, blocked=state.blocked | steps), None
        replay = self._next_replay(missing, {**values, **made}, state, step)
        unchecked = next((name for name in sorted(self.node_params(replay.node)) if name in made and name not in values), None)
        return (state, replay) if unchecked is None else (self._accept_replayed_fan_out(state, unchecked, step), None)

    def _next_replay(self, missing: str, values: Mapping[str, object], state: ReconcileState, needed_by: HyperNode) -> RunNode:
        """The run that makes ``missing`` again, or first a value it is made from that ``values`` do not hold either."""
        while True:
            producer = self._producers(missing, state.graph)[0]
            upstream = next(
                (read for read in sorted(self._read_names(producer, values, state.spec)) if self._is_unheld(read, values, state.spec)), None
            )
            if upstream is None:
                provenance = str(self.node_provenance(producer, values, state.spec))
                inputs = _freeze(self.node_inputs(producer, values, state.spec))
                return RunNode(node=producer, inputs=inputs, provenance=provenance, kind="replay", needed_by=needed_by)
            missing = upstream

    def _replayed_fan_outs(self, state: ReconcileState) -> dict[str, object]:
        """The dicts for ``map_over`` that a step returned when it ran again in this write."""
        made = _thaw(state.replays)
        return {name: made[node.name].get(name) for name, node in self.fan_out_lists(state.spec).items() if node is not None and node.name in made}

    def _accept_replayed_fan_out(self, state: ReconcileState, name: str, step: HyperNode) -> ReconcileState:
        """``state`` with the dict that ``step`` reads, made again. ``ReplayMismatchError`` when it is not the one that the child
        rows hold, as far as they tell: they stay as they are."""
        values, made = _thaw(state.values), self._replayed_fan_outs(state)[name]
        before = nx.ancestors(state.graph.nx_graph, self._producers(name, state.graph)[0].name)
        is_remade = any(self._is_replay_changed(values.get(output)) for step in before for output in state.graph.nodes[step].data_outputs)
        for child_spec in (child for child in state.spec.children if child.map_input == name):
            changed = self._find_fan_out_change(made, state.child_rows.get(child_spec.name, ()), child_spec, is_remade=is_remade)
            if changed is not None:
                raise ReplayMismatchError(
                    table=state.spec.name,
                    id=values[state.spec.identity],
                    column=name,
                    is_comparable=True,
                    is_child=False,
                    reader=self._column_label(step, state),
                    outcome=f"and this time {changed}",
                    child_table=child_spec.name,
                )
        return replace(state, values=_freeze({**values, name: made}))

    def _find_fan_out_change(self, made: object, rows: Collection[dict[str, object]], child_spec: TableSpec, *, is_remade: bool) -> str | None:
        """What tells a dict made again from the one that the rows of a child table came from, ``None`` when nothing does.
        ``is_remade``: a value the dict is made from came out differently, so a field that no row tells of counts too."""
        name, recorded = child_spec.map_input, {column.name for column in self.item_columns(child_spec)}
        items = MadeItems.of(name, made)
        for row in rows:
            row = self.restated(row, child_spec)
            key = normalize_value(row[child_spec.identity])
            fields, problem = items.read(key, child_spec.identity)
            if fields is None:
                return problem
            stored = self.stored_item_fields(row, child_spec)
            for column in self.item_columns(child_spec):
                if not self._is_same_field(column, stored, fields):
                    return f"the item {key!r} of {name!r} has another {column.name!r}"
            if is_remade and (unrecorded := sorted(fields.keys() - recorded - {child_spec.identity})):
                return f"it is made from another value, and no row tells whether {unrecorded[0]!r} of its items is the same"
        if not isinstance(made, dict):
            return f"{name!r} is a {type(made).__name__}, not a dict"
        return None if len(made) == len(rows) else f"{name!r} holds {len(made)} items, not {len(rows)}"

    @staticmethod
    def _is_same_field(column: ColumnSpec, stored: Mapping[str, object], made: Mapping[str, object]) -> bool:
        """Whether an item made again has the value of a field that ``stored`` fields of a child row tell of. A NULL, also one
        that a row recorded as ``NULL_DIGEST``, does not tell ``None`` from NaN or a field left out."""
        if column.name not in stored:
            return column.name not in made
        value = stored[column.name]
        if value is None or (isinstance(value, DigestedValue) and value.digest == NULL_DIGEST):
            return Provenance.column_is_null(made.get(column.name))
        if isinstance(value, DigestedValue):
            is_known = value.digest != UNKNOWN_DIGEST
            return not is_known or (column.name in made and is_same_value(made[column.name], value.digest, column.arrow_type))
        return column.name in made and is_same_value(made[column.name], digest_value(value), column.arrow_type)

    def fill_item(self, item: Mapping[str, object], children: RebuildChildren, parent: object) -> dict[str, object]:
        """``item``, read back from a child row, with the fields its steps need, from the dict made again. ``ReplayMismatchError``
        when one is not what the row's other values and notes came with, and the ``failure`` of the step that makes the dict."""
        spec, key = children.spec, item[children.spec.identity]
        needed = children.needed.get(key)
        if needed is None:
            return dict(item)

        def refusal(column: str, outcome: str | None) -> ReplayMismatchError:
            is_comparable = outcome is not None
            return ReplayMismatchError(
                table=spec.name, id=key, column=column, is_comparable=is_comparable, is_child=True, outcome=outcome, parent=parent
            )

        uncompared = sorted(name for name, digest in needed.items() if digest.kind == "opaque")
        if uncompared:
            raise refusal(uncompared[0], None)
        if children.failure is not None:
            raise children.failure
        if children.replayed is None:
            raise RuntimeError(f"a write plan needs {spec.map_input!r} again for rows of table {spec.name!r}, and nothing made it")
        fields, problem = children.replayed.read(key, spec.identity)
        if fields is None:
            raise refusal(sorted(needed)[0], f"and this time {problem}")
        filled = dict(item)
        for column in self.item_columns(spec):
            digest, is_given = needed.get(column.name), column.name in fields
            if digest is None:
                continue
            if digest == UNKNOWN_DIGEST:
                changed = next((other.name for other in self.item_columns(spec) if not self._is_same_field(other, item, fields)), None)
                if changed is not None:
                    raise refusal(column.name, f"and this time the item {key!r} of {spec.map_input!r} has another {changed!r}")
            elif not is_given:
                raise refusal(column.name, f"and this time the item {key!r} of {spec.map_input!r} has no {column.name!r}")
            elif not is_same_value(fields[column.name], digest, column.arrow_type):
                raise refusal(column.name, "and this time it came out differently")
            filled.pop(column.name, None)
            if is_given:
                filled[column.name] = DigestedValue(digest_value(fields[column.name]) if digest == UNKNOWN_DIGEST else digest, fields[column.name])
        return filled

    def _accept_replayed_value(self, state: ReconcileState, name: str, step: HyperNode, running: frozenset[str]) -> ReconcileState:
        """``state`` with the replayed value of ``name`` in place of the one the row knew, and the same for the values it was made
        from. ``ReplayMismatchError`` when the row keeps a column made from the earlier one."""
        producer = self._producers(name, state.graph)[0]
        replays, values = _thaw(state.replays), _thaw(state.values)
        matching = {node for node, results in replays.items() if not any(self._is_replay_changed(values.get(output)) for output in results)}
        stale = self._stale_steps(state)
        certain = stale.union(*(routed.nodes for routed in state.slices or () if stale & set(routed.nodes)))
        dependent = self._find_retained_dependent(producer, {*running, *matching, *certain}, state)
        if dependent is not None:
            raise self._replay_mismatch(name, dependent, step, state)
        for source, value in self.node_inputs(producer, values, state.spec).items():
            if self._is_replay_changed(value):
                state = self._accept_replayed_value(state, source, producer, running | {producer.name})
        values, outputs, provenances = _thaw(state.values), _thaw(state.outputs), dict(state.provenances)
        for column in self.node_columns(producer, state.spec):
            value, result = values.get(column.name), replays[producer.name].get(column.name)
            if isinstance(value, DigestedValue):
                digest = value.replayed_digest or digest_again(result, value.digest, column.arrow_type)
                values[column.name] = DigestedValue(digest, result)
                if column.name in outputs:
                    outputs[column.name] = values[column.name]
        for node in (producer, *(state.graph.nodes[replayed] for replayed in matching)):
            provenance = self.node_provenance(node, values, state.spec)
            for column in self.node_columns(node, state.spec):
                provenances[column.name] = str(self.column_stamp(column, provenance, values, state.spec))
        return replace(state, values=_freeze(values), outputs=_freeze(outputs), provenances=tuple(provenances.items()))

    def fail_replay(self, state: ReconcileState, child_spec: TableSpec, error: BaseException) -> ReconcileState:
        """``state`` after a step raised when it ran again for rows of a child table: they fail, and nothing else does."""
        return replace(state, failed_replays=(*state.failed_replays, (str(child_spec.map_input), error)))

    def apply_replay(self, state: ReconcileState, request: RunNode, node_outputs: Mapping[str, object]) -> ReconcileState:
        """``state`` with the values a replay returned, for the rest of the write. The row's stamps stay as they are."""
        values, outputs = _thaw(state.values), _thaw(state.outputs)
        for column in self.node_columns(request.node, state.spec):
            value = values.get(column.name)
            if not isinstance(value, DigestedValue) or not value.is_missing:
                continue
            result = node_outputs.get(column.name)
            digest = digest_again(result, value.digest, column.arrow_type) if column.name in node_outputs else SKIPPED_DIGEST
            values[column.name] = DigestedValue(value.digest, result, None if digest == value.digest else digest)
            if column.name in outputs:
                outputs[column.name] = values[column.name]
        replays = (*state.replays, (request.node.name, dict(node_outputs)))
        return replace(state, values=_freeze(values), outputs=_freeze(outputs), replays=replays)

    def _postpone_question(self, state: ReconcileState, question: HyperNode) -> ReconcileState | None:
        """``state`` with a question no gate decides, which is about to ask, after every step that needs no answer to it or to one
        postponed before. ``None`` when it is the next to ask. Only the question's turn shows that it takes no answer. Two
        things stay as they are: the steps that fill a ``map_over`` child table do not run before the question, and a question
        inside a nested graph is not postponed."""
        if not question.is_interrupt or question.name in state.blocked or any(question.name in routed.nodes for routed in state.slices or ()):
            return None
        postponed = tuple(dict.fromkeys((*state.postponed, question.name)))
        unanswered = frozenset(self.node_names_downstream(set(postponed), state.graph))
        slices = tuple(self._slice_before(routed, unanswered, state) for routed in state.slices or ())
        place: dict[str, int] = {}
        for index, name in reversed(list(enumerate(postponed, start=1))):
            held = self.node_names_downstream({name}, state.graph)
            held.update(*(routed.nodes for routed in slices if held & set(routed.nodes)))
            place.update(dict.fromkeys(held, index))
        unsettled = sorted(state.nodes[state.node_index :], key=lambda node: place.get(node.name, 0))
        if unsettled[0] is question:
            return None
        return replace(state, nodes=(*state.nodes[: state.node_index], *unsettled), slices=slices, postponed=postponed)

    def postponed_question(self, state: ReconcileState) -> RunNode | None:
        """The run that asks the first postponed question, for a write that a later question is about to pause."""
        question = next((node for node in state.nodes if node.name in state.postponed[:1]), None)
        values = _thaw(state.values)
        provenance = None if question is None else self.node_provenance(question, values, state.spec)
        if question is None or provenance is None:
            return None
        return RunNode(node=question, inputs=_freeze(self.node_inputs(question, values, state.spec)), provenance=provenance, kind="column")

    def _slice_before(self, routed: Graph, unanswered: frozenset[str], state: ReconcileState) -> Graph:
        """``routed`` without the steps that need an answer still missing, unless one of its gates chooses such a step."""
        gates = frozenset(name for name, node in routed.nodes.items() if node.is_gate)
        later = unanswered & set(routed.nodes)
        if not later or any(later.intersection((name, *routed.nodes[name].targets)) for name in gates):
            return routed
        return self.routed_graph(gates, state.graph, state.spec.name, later) or routed

    def _answers_a_remade_question(self, state: ReconcileState, running: Collection[str]) -> bool:
        """Whether this write answers a question the row has already, and runs a step before it again: the answer is not for what
        that step returns now, and a run of the whole graph asks again."""
        existing = _thaw(state.existing)
        for question in (node for node in state.nodes if node.is_interrupt):
            names = [column.name for column in self.node_columns(question, state.spec)]
            is_answered = all(name in state.incoming_names and existing.get(f"{PROVENANCE_PREFIX}{name}") is not None for name in names)
            if names and is_answered and any(step.name in running and not step.is_gate for step in self._upstream_nodes(question, state.graph)):
                return True
        return False

    def _steps_apart_from_gates(self, state: ReconcileState, reach: Mapping[str, set[str]], changing: set[str]) -> tuple[set[str], set[str]]:
        """The steps that need no run of the gates above them, because this write changes none of those gates: the ones that stay
        turned off, and the ones that run alone. A step after one that is turned off has to hold a value, which shows that it runs."""
        graph, existing = state.graph, _thaw(state.existing)
        columns = {node.name: self.node_columns(node, state.spec) for node in state.nodes}
        boundaries = {boundary.name for boundary, _ in self._boundaries(state)}
        empty = {name for name, held in columns.items() if all(self.is_empty(column, existing) for column in held)}
        off = self._turned_off_steps(graph, existing)
        answered = self.node_names_downstream({name for name, node in graph.nodes.items() if node.is_interrupt}, graph)
        unproven = self.node_names_downstream(off, graph) & (empty | boundaries | answered)
        redecided = {step for gate in changing & reach.keys() for step in reach[gate]}
        shared = {node.name for node in graph.nodes.values() for output in node.data_outputs if len(graph.self_producers.get(output, ())) > 1}
        return (off & empty) - redecided - shared, (columns.keys() | boundaries) - unproven - redecided - shared

    def _stale_steps(self, state: ReconcileState) -> set[str]:
        """The steps not settled yet whose stored result this write cannot keep."""
        values, existing = _thaw(state.values), _thaw(state.existing)
        stale: set[str] = set()
        for node in state.nodes[state.node_index :]:
            provenance = self.node_provenance(node, values, state.spec)
            if provenance is None or not (self._takes_answer(state, node) or self._is_up_to_date(state, node, provenance)):
                stale.add(node.name)
        for boundary, child_spec in self._boundaries(state):
            provenance = self.node_provenance(boundary, values, state.spec)
            if provenance is None or not self._boundary_is_fresh(state, child_spec, provenance, existing):
                stale.add(boundary.name)
        return stale

    def _boundaries(self, state: ReconcileState) -> list[tuple[HyperNode, TableSpec]]:
        """The steps that return the items of the child tables, each with its table."""
        found = [(self.boundary_node(child_spec), child_spec) for child_spec in state.spec.children]
        return [(boundary, child_spec) for boundary, child_spec in found if boundary is not None and boundary.name in state.graph.nodes]

    def _run_or_route(
        self,
        state: ReconcileState,
        request: RunNode,
        values: Mapping[str, Any],
    ) -> tuple[ReconcileState, ReconcileStep]:
        """Ask for one node, or — when a gate decides it — for the gate's slice, whose results replace all that its steps had."""
        if request.node.name in state.blocked:
            return state, ReconcileUnavailable()
        graph = next((routed for routed in state.slices or () if request.node.name in routed.nodes), None)
        if graph is None:
            return state, request
        settled, remaining = state.nodes[: state.node_index], state.nodes[state.node_index :]
        inputs = {name: values[name] for name in self.run_input_names(graph, state.spec) if name in values}
        inputs.update({name: value for name, value in state.outputs if name in graph.inputs.optional})
        inputs.update({name: values[name] for name in self.fan_out_lists(state.spec) if name in values and name in graph.inputs.optional})
        if state.spec is self.spec:
            inputs.update(self.reusable_answers(graph, values, _thaw(state.existing), settled={node.name for node in settled}))
        replaced = {column.name for node in settled if node.name in graph.nodes for column in self.node_columns(node, state.spec)}
        return replace(state, outputs=tuple(item for item in state.outputs if item[0] not in replaced)), RunRoutedGraph(
            request=request,
            graph=graph,
            inputs=_freeze(inputs),
            scope=frozenset(node.name for node in (*remaining, *(boundary for boundary, _ in self._boundaries(state))) if node.name in graph.nodes),
        )

    def apply_routed_result(
        self,
        state: ReconcileState,
        request: RunRoutedGraph,
        run_outputs: Mapping[str, Any],
        executed: frozenset[str] | set[str],
    ) -> ReconcileState:
        """Settle the node the routed run was reached for and what the run made of the nodes settled before it, and arm the rest.
        A column the run returned nothing for is empty now, except a stored answer: one this write gives to a question that the
        run turned off is refused. Child tables are settled again: one may have to follow this run.

        The node that triggered the gate is settled with its OWN provenance,
        unlike every other node in the scope (see ``_settle_routed``). That
        asymmetry is today's stored behaviour and is preserved deliberately.
        """
        ran = [node for node in state.nodes if node.name in request.graph.nodes]
        columns = [column.name for node in ran for column in self.node_columns(node, state.spec) if column.role == "derived"]
        off = self._turned_off_steps(request.graph, run_outputs)
        questions = [column.name for node in ran if node.is_interrupt and node.name in off for column in self.node_columns(node, state.spec)]
        refused = dict.fromkeys(name for name in questions if name in state.incoming_names)
        state = replace(
            state,
            values=_freeze({**_thaw(state.values), **{name: None for name in columns if name not in run_outputs}, **refused}),
            outputs=_freeze({**_thaw(state.outputs), **refused}),
            incoming_names=tuple(name for name in state.incoming_names if name not in refused),
        )
        run_values = {**_thaw(state.values), **run_outputs}
        for node in state.nodes[: state.node_index]:
            if node.name in executed and (provenance := self.node_provenance(node, run_values, state.spec)) is not None:
                state = replace(self._advance_column(state, node, provenance, run_outputs), node_index=state.node_index)
        settled = self.apply_reconcile_result(
            state,
            request.request,
            run_outputs if request.node.name in executed else {},
        )
        return replace(
            settled,
            boundary_index=0,
            children=(),
            routed_scope=state.routed_scope | request.scope,
            routed_outputs=_freeze({**_thaw(state.routed_outputs), **run_outputs}),
            routed_executed=state.routed_executed | frozenset(executed),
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
                stamped_provenance(provenances[column.name])
                for column in self.node_columns(node, state.spec)
                if len(self.column_producers(column)) > 1 and column.name in provenances
            ]
            if shared and shared[0] is not None:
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
            advanced = self._advance_column(state, request.node, request.provenance, node_outputs)
            if any(request.node.name in routed.nodes for routed in state.slices or ()):
                return advanced
            unreturned = {column.name for column in self.node_columns(request.node, state.spec)} - node_outputs.keys()
            return replace(advanced, values=tuple(item for item in advanced.values if item[0] not in unreturned))
        child_spec = request.child_spec
        if child_spec is None:
            raise RuntimeError("boundary reconcile request is missing its child table spec")
        items = normalize_child_items(node_outputs, child_spec, parent=_thaw(state.values)[state.spec.identity])
        return replace(
            state,
            provenances=(
                *state.provenances,
                (child_spec.map_input, self.boundary_provenance_value(request.provenance, len(items))),
            ),
            boundary_index=state.boundary_index + 1,
            children=(*state.children, DerivedChildren(child_spec, items)),
            routed_scope=state.routed_scope | {request.node.name},
            routed_outputs=_freeze({**_thaw(state.routed_outputs), **node_outputs}),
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
            values.setdefault(column.name, None)
            provenances[column.name] = str(self.column_stamp(column, provenance, values, state.spec))
        return replace(
            state,
            values=_freeze(values),
            outputs=_freeze(outputs),
            provenances=tuple(provenances.items()),
            node_index=state.node_index + 1,
        )
