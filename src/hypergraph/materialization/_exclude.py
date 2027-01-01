"""The step outputs and mapped-item fields a HyperTable does not store: which ones they are, and how a write plans with a
value no row holds."""

from __future__ import annotations

import difflib
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from functools import cached_property
from typing import Literal

import networkx as nx

from hypergraph.graph import Graph, GraphConfigError
from hypergraph.materialization._fingerprint import ValueDigest
from hypergraph.materialization._schema import TableSpec, is_reserved_name, item_schema_fields
from hypergraph.nodes import GraphNode
from hypergraph.nodes.base import HyperNode


class _Missing(Enum):
    MISSING = "missing"


_MISSING: Literal[_Missing.MISSING] = _Missing.MISSING


@dataclass(frozen=True, slots=True, eq=False)
class DigestedValue:
    """A value whose readers hashed its digest: the row does not store it, or did not when they ran.
    ``replayed_digest`` is the digest of the ``value`` a step made again for this write, when it is not ``digest``."""

    digest: ValueDigest
    value: object = _MISSING
    replayed_digest: ValueDigest | None = None

    @property
    def is_missing(self) -> bool:
        """Whether only its digest is known, so a step that reads it needs it made again."""
        return self.value is _MISSING and self.digest.kind in ("value", "opaque", "unknown")

    def read(self) -> object:
        if self.is_missing:
            raise RuntimeError(f"a write plan read a value the row does not hold ({self.digest})")
        return None if self.value is _MISSING else self.value


def storable_value(value: object) -> object:
    """What a column that is stored keeps of a run's output: ``None`` for a value this write did not make or did not check."""
    if not isinstance(value, DigestedValue):
        return value
    return None if value.is_missing or value.replayed_digest is not None else value.read()


def require_stored(verb: str, spec: TableSpec, names: Iterable[str]) -> None:
    """Refuse a call that names a column the table does not store."""
    hidden = sorted(spec.excluded.intersection(names))
    if hidden:
        raise ValueError(
            f"{verb} names a column that table {spec.name!r} does not store.\n\n"
            f"Columns: {', '.join(hidden)}\n\n"
            "exclude= or ephemeral=True leaves it out of the table, so no row holds its value.\n\n"
            f"How to fix: leave {hidden[0]!r} out of this call. To store it, take it out of exclude= and drop ephemeral=True, "
            f"then fill the older rows with rederive({hidden[0]!r}, missing_only=True)."
        )


def stored_spec(spec: TableSpec) -> TableSpec:
    """The table as a store sees it: without the columns no row holds."""
    if not spec.excluded and not any(child.excluded for child in spec.children):
        return spec
    return replace(spec, columns=[column for column in spec.columns if column.stored], children=[stored_spec(child) for child in spec.children])


def exclude_names(exclude: Collection[str]) -> list[str]:
    """``as_table(exclude=...)`` as a list. One bare string would read as its letters, so it is refused."""
    if isinstance(exclude, str):
        raise TypeError(f"as_table() takes exclude as a list of names.\n\nReceived: {exclude!r}\n\nHow to fix: pass exclude=[{exclude!r}].")
    names = list(exclude)
    if wrong := [name for name in names if not isinstance(name, str)]:
        raise TypeError(
            f"as_table() takes exclude as a list of names.\n\nReceived: {wrong[0]!r} in it\n\nHow to fix: name each column as a str, e.g. exclude=['raw']."
        )
    return names


def ephemeral_columns(graph: Graph) -> set[str]:
    """What the graph's ephemeral steps make, at any depth, without the dicts that ``map_over`` takes."""
    mapped = {
        param
        for node in graph.nodes.values()
        if isinstance(node, GraphNode) and node.map_execution_config
        for param in node.map_execution_config.params
    }
    return {output for node in graph.nodes.values() for output in node.ephemeral_outputs} - mapped


def contains_interrupt(node: HyperNode) -> bool:
    """Whether the node asks a person, itself or in a graph nested in it. A mounted table asks in a row of its own."""
    return node.is_interrupt or (isinstance(node, GraphNode) and any(contains_interrupt(inner) for inner in node.graph.nodes.values()))


def contains_gate(node: HyperNode) -> bool:
    """Whether the node is a gate, or has one in a graph nested in it, which can keep it from returning all its outputs."""
    return node.is_gate or (isinstance(node, GraphNode) and any(contains_gate(inner) for inner in node.graph.nodes.values()))


@dataclass(frozen=True)
class _TablePorts:
    """One table's names as its graph gives them, before any of them is a column with a type. A child table has the name of the
    dict it maps over, which a step makes unless each row brings it."""

    name: str
    identity: str
    graph: Graph
    fan_outs: frozenset[str] = frozenset()
    brought: frozenset[str] = frozenset()
    item_fields: frozenset[str] = frozenset()
    lineage: frozenset[str] = frozenset()
    bound: frozenset[str] = frozenset()
    map_input: str | None = None
    is_map_input_brought: bool = False

    @cached_property
    def producers(self) -> dict[str, list[HyperNode]]:
        producers: dict[str, list[HyperNode]] = {}
        for node in self.graph.nodes.values():
            for output in node.data_outputs:
                producers.setdefault(output, []).append(node)
        return producers

    @cached_property
    def names(self) -> frozenset[str]:
        return frozenset({self.identity, *self.producers, *self.graph.inputs.all, *self.brought, *self.item_fields, *self.lineage})

    @cached_property
    def replayable_fields(self) -> frozenset[str]:
        """The fields of the mapped items that no step of this graph makes, and that the step behind the dict can make again."""
        kept = {self.identity, *self.lineage, *self.bound, *self.producers}
        return frozenset() if self.is_map_input_brought else self.item_fields - kept

    def refusal(self, name: str) -> tuple[str, str] | None:
        """Why ``name`` cannot be left out, and what else to do. ``None`` when a step can make it again."""
        producers = self.producers.get(name, ())
        instead = "and leave out a step's output instead"
        if name == self.identity:
            return f"{name!r} is the identity, which names the rows.", instead
        if name in self.lineage:
            return f"map_over(lineage=...) finds the row an item continues by its {name!r}.", instead
        if name in self.replayable_fields:
            return None
        if name in self.item_fields and self.is_map_input_brought:
            return (
                f"{name!r} is a field of the items of {self.map_input!r}, which each row brings. Only the child rows hold that dict, "
                "so no step can make the field again."
            ), instead
        if name in self.graph.inputs.all or name in self.brought:
            source = "a step makes it, and the graph takes it as an input too" if producers else "it is an input of the graph"
            return f"A row is derived from its stored inputs, and {source}.", instead
        if any(node.is_gate for node in producers):
            return f"{name!r} is a gate's decision, which tells the next write which steps did not run.", instead
        if any(node.is_interrupt for node in producers):
            return f"{name!r} is a person's answer, which no step can make again.", instead
        asking = next((node.name for node in producers if contains_interrupt(node)), None)
        if asking is not None:
            return f"Step {asking!r} asks a person a question in its graph, so it cannot make {name!r} again alone.", "or ask it outside that graph"
        return None

    def require_stored_before_interrupts(self, excluded: Collection[str]) -> None:
        """Refuse a value left out before a question and read at it or after it: an answer runs only the steps from the question on."""
        graph = self.graph.nx_graph
        for question in (node for node in self.graph.nodes.values() if contains_interrupt(node)):
            after = {question.name, *nx.descendants(graph, question.name)}
            for reader in after:
                for name in self.graph.nodes[reader].inputs:
                    makers = [f"Step {producer.name!r} makes" for producer in self.producers.get(name, ()) if producer.name not in after]
                    if name in self.replayable_fields:
                        makers = ["The mapped item brings"]
                    if name in excluded and makers:
                        raise GraphConfigError(
                            f"as_table() cannot leave out {name!r} of table {self.name!r}.\n\n"
                            f"{makers[0]} it before the question {question.name!r}, and step {reader!r} reads it "
                            f"{'to ask' if reader == question.name else 'after the answer'}. The answer can come days later, in another "
                            "write, and no row would hold the value by then.\n\n"
                            f"How to fix: store {name!r}, or make what {reader!r} needs from it in a step before the question."
                        )


def _table_ports(graph: Graph, fan_outs: Sequence[GraphNode], identity: str, name: str | None, bound: Collection[str]) -> list[_TablePorts]:
    made = {output for node in graph.nodes.values() for output in node.data_outputs}
    mapped: set[str] = set()
    children: list[_TablePorts] = []
    for fan_out in fan_outs:
        config = fan_out.map_execution_config
        if config is None or config.identity is None:
            continue
        mapped.update(config.params)
        (map_input,) = config.params
        declared = [node.get_output_type(param) for param in config.params for node in graph.nodes.values() if param in node.data_outputs]
        fields = {field for schema in (config.schema, *declared) for field in item_schema_fields(schema)}
        lineage = (getattr(fan_out, "_map_config", None) or {}).get("lineage") or ()
        children.append(
            _TablePorts(
                name=config.identity.replace("_id", ""),
                identity=config.identity,
                graph=fan_out.graph,
                item_fields=frozenset(fields | set(fan_out.graph.inputs.all) - set(fan_out.graph.inputs.bound)),
                lineage=frozenset(lineage),
                bound=frozenset({*bound, *fan_out.graph.inputs.bound}),
                map_input=map_input,
                is_map_input_brought=map_input not in made,
            )
        )
    root = _TablePorts(
        name=name or identity.replace("_id", ""), identity=identity, graph=graph, fan_outs=frozenset(mapped & made), brought=frozenset(mapped - made)
    )
    return [root, *children]


def _resolve_column(given: str, tables: Sequence[_TablePorts]) -> tuple[_TablePorts, str]:
    """The table and the column that one entry of ``exclude=`` names, as ``column`` or as ``table.column``."""
    holding = [table for table in tables if given in table.names]
    selected = [(table, column) for table in tables if given.startswith(f"{table.name}.") and (column := given[len(table.name) + 1 :]) in table.names]
    if len(holding) + len(selected) == 1:
        return (holding[0], given) if holding else selected[0]
    if holding and selected:
        raise GraphConfigError(
            f"as_table(exclude=...) cannot tell which column {given!r} is.\n\n"
            f"Table {holding[0].name!r} has a column named {given!r}, and {given!r} also reads as column {selected[0][1]!r} of table "
            f"{selected[0][0].name!r}.\n\n"
            "How to fix: rename one of the two outputs."
        )
    if len(holding) > 1 or len(selected) > 1:
        places = [f"{table.name}.{given}" for table in holding] or [f"{column!r} of {table.name!r}" for table, column in selected]
        raise GraphConfigError(
            f"as_table(exclude=...) cannot tell which column {given!r} is.\n\n"
            f"More than one table has it: {', '.join(places)}.\n\n"
            + (f"How to fix: name its table too, e.g. exclude=[{places[0]!r}]." if holding else "How to fix: rename one of the tables.")
        )
    if is_reserved_name(given.rpartition(".")[2]):
        raise GraphConfigError(
            f"as_table() cannot leave out {given!r}.\n\n"
            "The table keeps that column for itself, and never shows it.\n\n"
            "How to fix: name an output of one of the graph's steps."
        )
    outputs = {name: f"{table.name}.{name}" for table in tables for name in (*table.producers, *table.replayable_fields)}
    close = difflib.get_close_matches(given, [*outputs, *outputs.values()], n=1)
    raise GraphConfigError(
        f"as_table(exclude=...) names {given!r}, which no step makes.\n\n"
        f"Step outputs: {', '.join(sorted(outputs.values())) or 'none'}\n\n"
        + (f"How to fix: did you mean {close[0]!r}?" if close else "How to fix: name one of those outputs.")
    )


def resolve_exclusions(
    graph: Graph, fan_outs: Sequence[GraphNode], *, identity: str, name: str | None, exclude: Collection[str] = (), bound: Collection[str] = ()
) -> dict[str, frozenset[str]]:
    """By table, the columns it does not store: what ``exclude`` names, and what ephemeral steps make. ``bound`` names are recipe.

    A dict that a step makes for ``map_over`` is never a column, so naming it changes nothing. Its items' fields are."""
    tables = _table_ports(graph, fan_outs, identity, name, bound)
    chosen: dict[str, dict[str, str]] = {table.name: {} for table in tables}
    for given in exclude:
        table, column = _resolve_column(given, tables)
        chosen[table.name].setdefault(column, f"take {given!r} out of exclude=")
    for table in tables:
        for node in table.graph.nodes.values():
            for output in node.ephemeral_outputs:
                chosen[table.name].setdefault(output, f"drop ephemeral=True from step {node.name!r}")
    excluded: dict[str, frozenset[str]] = {}
    for table in tables:
        columns = {column: remedy for column, remedy in chosen[table.name].items() if column not in table.fan_outs}
        for column, remedy in columns.items():
            refused = table.refusal(column)
            if refused is not None:
                reason, alternative = refused
                raise GraphConfigError(
                    f"as_table() cannot leave out {column!r} of table {table.name!r}.\n\n{reason}\n\nHow to fix: {remedy}, {alternative}."
                )
        table.require_stored_before_interrupts(columns)
        excluded[table.name] = frozenset(columns)
    return excluded
