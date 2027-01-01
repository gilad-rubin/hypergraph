"""Persisted materialization branches over one HyperTable root."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Generator, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from hypergraph import Graph
from hypergraph.exceptions import ReplayMismatchError
from hypergraph.graph import GraphConfigError
from hypergraph.materialization._branch_registry import (
    ArtifactRecord,
    BranchRecord,
    GrainRecord,
    OutputRecord,
    load_branch_records,
    save_branch_record,
)
from hypergraph.materialization._commit import dedup_child_rows, dedup_rows, require_stored_key_type, write_generation
from hypergraph.materialization._exclude import DigestedValue
from hypergraph.materialization._fingerprint import NONE_DIGEST, OMITTED_DIGEST, ColumnStamp, ValueDigest, recorded_values
from hypergraph.materialization._indexes import BranchIndexBinding, IndexPolicy
from hypergraph.materialization._provenance import (
    FanOutSource,
    MadeItems,
    Provenance,
    RebuildChildren,
    normalize_child_items,
    normalize_value,
    split_boundary_provenance,
    stamped_provenance,
)
from hypergraph.materialization._recipe_journal import RecipeJournal
from hypergraph.materialization._schema import (
    PARENT_LINK_COLUMN,
    PROVENANCE_PREFIX,
    QUESTION_COLUMN,
    RECIPE_COLUMN,
    ColumnSpec,
    TableSpec,
    analyze_table,
    table_fan_outs,
)
from hypergraph.materialization._table_store import RowPredicate
from hypergraph.materialization._types import RowReceipt, RowStatus, TableReceipt, TableStatus, WriteOutcome
from hypergraph.materialization._write_actions import RunGraph, WriteOperation
from hypergraph.materialization._writes import read_stop, stopped_receipt

if TYPE_CHECKING:
    from hypergraph.materialization._hypertable import HyperTable


def _digest(*parts: Any) -> str:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _run_values(result: Any) -> dict[str, Any]:
    if hasattr(result, "values") and isinstance(result.values, dict):
        return result.values
    if isinstance(result, dict):
        return result
    return {}


def _namespace(name: str) -> str:
    readable = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "branch"
    return f"{readable[:32]}_{_digest(name)[:8]}"


@dataclass(frozen=True)
class MaterializedArtifact:
    """One stored column or child table reached by a Materialization Branch."""

    table: str
    column: str | None
    lineage: str
    references: int

    @property
    def shared(self) -> bool:
        """Whether more than one persisted plan currently reaches the artifact."""

        return self.references > 1


@dataclass(frozen=True)
class _LogicalGrain:
    key: str
    spec: TableSpec
    lineage: str
    column_lineages: dict[str, str]
    column_recipes: dict[str, str | None]
    boundary_node: Any | None = None


@dataclass(frozen=True)
class _Layout:
    source_graph: Graph
    root_graph: Graph
    spec: TableSpec
    components: dict[str, Any]
    provenance: Provenance
    grains: tuple[_LogicalGrain, ...]

    def grain(self, key: str) -> _LogicalGrain:
        for grain in self.grains:
            if grain.key == key:
                return grain
        raise KeyError(key)


def _node_lineage(provenance: Provenance, node: Any, known: Mapping[str, str], output: str) -> str:
    inputs = []
    for name in getattr(node, "inputs", ()):
        if name in provenance.components:
            continue
        inputs.append((name, known.get(name, _digest("external", name))))
    return _digest("column", output, provenance.node_recipe(node), sorted(inputs))


def _column_lineages(provenance: Provenance, spec: TableSpec, seeds: dict[str, str]) -> tuple[dict[str, str], dict[str, str | None]]:
    lineages = dict(seeds)
    recipes: dict[str, str | None] = {name: None for name in seeds}
    for node in provenance.nodes_in_dependency_order(spec):
        for column in provenance.node_columns(node, spec):
            producers = provenance.column_producers(column)
            producer_lineages = [_node_lineage(provenance, producer, lineages, column.name) for producer in producers]
            lineages[column.name] = _digest("producers", sorted(producer_lineages))
            recipes[column.name] = provenance.column_recipe(column)
    return lineages, recipes


def _build_layout(graph: Graph, identity: str, root_name: str) -> _Layout:
    if not isinstance(graph, Graph):
        raise TypeError(
            "HyperTable.attach() requires graph=Graph(...).\n\n"
            f"Received: {type(graph).__name__}\n\n"
            "How to fix: pass the configured derivation Graph returned by the recipe space."
        )
    components = dict(graph._bound)
    graph_nodes = list(graph.nodes.values()) if isinstance(graph.nodes, dict) else []
    if not graph_nodes:
        raise GraphConfigError(
            "HyperTable.attach() requires a graph with derivation nodes.\n\n"
            f"Graph: {graph.name or 'unnamed'}\n\n"
            "How to fix: pass the complete configured search-index recipe Graph."
        )
    mapped = table_fan_outs(graph, identity)
    if mapped:
        root_graph = Graph([node for node in graph_nodes if node not in mapped], name=graph.name)
        root_bindings = {key: value for key, value in components.items() if key in set(root_graph.inputs.all)}
        if root_bindings:
            root_graph = root_graph.bind(root_bindings)
    else:
        root_graph = graph
    spec = analyze_table(root_graph, identity, components, mapped, name=root_name)
    provenance = Provenance(root_graph, spec, components, {})

    root_seed = {
        identity: _digest("root-identity", root_name, identity),
        **{column.name: _digest("root-source", root_name, column.name) for column in spec.columns if column.role == "source"},
    }
    root_lineages, root_recipes = _column_lineages(provenance, spec, root_seed)
    root_grain = _LogicalGrain(
        key="root",
        spec=spec,
        lineage=_digest("root-grain", root_name, identity),
        column_lineages=root_lineages,
        column_recipes=root_recipes,
    )
    grains = [root_grain]
    for child_spec in spec.children:
        boundary = provenance.boundary_node(child_spec)
        if child_spec.map_input is None or (boundary is None and not child_spec.from_source):
            raise GraphConfigError(
                "HyperTable.attach() could not resolve a child-grain boundary.\n\n"
                f"Child table: {child_spec.name!r}\n\n"
                "How to fix: produce the dict of mapped items from one named graph node before map_over()."
            )
        boundary_lineage = (
            _digest("root-source", root_name, child_spec.map_input)
            if boundary is None
            else _node_lineage(provenance, boundary, root_lineages, child_spec.map_input)
        )
        grain_lineage = _digest("child-grain", root_grain.lineage, boundary_lineage, child_spec.identity)
        child_seed = {
            child_spec.identity: _digest("child-identity", grain_lineage, child_spec.identity),
            **{column.name: _digest("child-source", grain_lineage, column.name) for column in child_spec.columns if column.role == "source"},
        }
        child_lineages, child_recipes = _column_lineages(provenance, child_spec, child_seed)
        grains.append(
            _LogicalGrain(
                key=f"child:{child_spec.name}",
                spec=child_spec,
                lineage=grain_lineage,
                column_lineages=child_lineages,
                column_recipes=child_recipes,
                boundary_node=boundary,
            )
        )
    return _Layout(graph, root_graph, spec, components, provenance, tuple(grains))


def _base_plan(layout: _Layout) -> dict[str, GrainRecord]:
    grains: dict[str, GrainRecord] = {}
    for grain in layout.grains:
        grains[grain.key] = GrainRecord(
            logical_table=grain.spec.name,
            physical_table=grain.spec.name,
            lineage=grain.lineage,
            identity=grain.spec.identity,
            map_input=grain.spec.map_input,
            boundary_physical=grain.spec.map_input,
            columns={
                logical: ArtifactRecord(
                    physical=logical,
                    lineage=lineage,
                    recipe=grain.column_recipes.get(logical),
                    role=next((column.role for column in grain.spec.columns if column.name == logical), "identity"),
                )
                for logical, lineage in grain.column_lineages.items()
            },
        )
    return grains


def _artifact_catalog(
    base: Mapping[str, GrainRecord], branches: Mapping[str, BranchRecord]
) -> tuple[dict[tuple[str, str], tuple[ArtifactRecord, str]], dict[str, GrainRecord]]:
    artifacts: dict[tuple[str, str], tuple[ArtifactRecord, str]] = {}
    grains: dict[str, GrainRecord] = {}
    for plan in (base, *(record.grains for record in branches.values())):
        for grain in plan.values():
            grains.setdefault(grain.lineage, grain)
            for column in grain.columns.values():
                artifacts.setdefault((grain.lineage, column.lineage), (column, grain.physical_table))
    return artifacts, grains


def _require_stored_items(layout: _Layout, base: Mapping[str, GrainRecord]) -> None:
    """Refuse a branch fan-out over a dict that no step returns when the table's child rows do not hold its items."""
    held = {grain.lineage: grain.columns for grain in base.values()}
    for grain in layout.grains:
        if not grain.spec.from_source:
            continue
        columns = held.get(grain.lineage)
        missing = [] if columns is None else [column.name for column in grain.spec.columns if column.role == "source" and column.name not in columns]
        if columns is not None and not missing:
            continue
        reason = "it has none from that dict under that identity" if columns is None else f"they hold no {', '.join(missing)}"
        raise GraphConfigError(
            f"HyperTable.attach() has no stored items for map_over({grain.spec.map_input!r}, identity={grain.spec.identity!r}).\n\n"
            f"No step of the branch graph returns {grain.spec.map_input!r}, so its items come from the table's child rows, and {reason}.\n\n"
            "How to fix: map over the same name with the same identity as the table's own graph, and read only item fields that its child graph reads."
        )


def _allocate_name(logical: str, attachment_id: str, used: set[str]) -> str:
    candidate = f"{logical}__{_namespace(attachment_id)}"
    if candidate not in used:
        return candidate
    return f"{candidate}_{_digest(logical, attachment_id)[:8]}"


def _new_branch_record(
    layout: _Layout,
    attachment_id: str,
    outputs: Mapping[str, str],
    base: Mapping[str, GrainRecord],
    branches: Mapping[str, BranchRecord],
) -> BranchRecord:
    artifacts, known_grains = _artifact_catalog(base, branches)
    used_tables = {grain.physical_table for grain in known_grains.values()}
    used_columns: dict[str, set[str]] = {}
    for artifact, table in artifacts.values():
        used_columns.setdefault(table, set()).add(artifact.physical)

    planned_grains: dict[str, GrainRecord] = {}
    for logical_grain in layout.grains:
        existing_grain = known_grains.get(logical_grain.lineage)
        if logical_grain.key == "root":
            physical_table = layout.spec.name
            boundary_physical = None
        elif existing_grain is not None:
            physical_table = existing_grain.physical_table
            boundary_physical = existing_grain.boundary_physical
        else:
            physical_table = _allocate_name(logical_grain.spec.name, attachment_id, used_tables)
            used_tables.add(physical_table)
            root_columns = used_columns.setdefault(layout.spec.name, set())
            boundary_physical = _allocate_name(str(logical_grain.spec.map_input), attachment_id, root_columns)
            root_columns.add(boundary_physical)
        physical_columns = used_columns.setdefault(physical_table, set())
        columns: dict[str, ArtifactRecord] = {}
        for logical, lineage in logical_grain.column_lineages.items():
            match = artifacts.get((logical_grain.lineage, lineage))
            if match is not None:
                physical = match[0].physical
            elif (logical_grain.key != "root" and existing_grain is None) or logical == logical_grain.spec.identity:
                physical = logical
            else:
                physical = _allocate_name(logical, attachment_id, physical_columns)
            physical_columns.add(physical)
            columns[logical] = ArtifactRecord(
                physical=physical,
                lineage=lineage,
                recipe=logical_grain.column_recipes.get(logical),
                role=next((column.role for column in logical_grain.spec.columns if column.name == logical), "identity"),
            )
        planned_grains[logical_grain.key] = GrainRecord(
            logical_table=logical_grain.spec.name,
            physical_table=physical_table,
            lineage=logical_grain.lineage,
            identity=logical_grain.spec.identity,
            map_input=logical_grain.spec.map_input,
            boundary_physical=boundary_physical,
            columns=columns,
        )

    resolved_outputs: dict[str, OutputRecord] = {}
    for alias, logical in outputs.items():
        matches = [(key, column) for key, grain in planned_grains.items() if (column := grain.columns.get(logical)) is not None]
        if len(matches) != 1:
            locations = [f"{key}.{logical}" for key, _column in matches] or ["none"]
            raise GraphConfigError(
                "HyperTable.attach() output does not resolve to one materialized column.\n\n"
                f"Output: {alias!r} -> {logical!r}\nResolved locations: {', '.join(locations)}\n\n"
                "How to fix: choose a unique source or derived column from the configured recipe."
            )
        grain_key, column = matches[0]
        resolved_outputs[alias] = OutputRecord(grain=grain_key, logical=logical, artifact=column)

    signature = _digest(
        "materialization-branch-v1",
        [(key, grain.lineage, sorted((name, column.lineage) for name, column in grain.columns.items())) for key, grain in planned_grains.items()],
        sorted((alias, output.grain, output.logical, output.artifact.lineage) for alias, output in resolved_outputs.items()),
    )
    return BranchRecord(1, attachment_id, layout.spec.name, signature, resolved_outputs, planned_grains)


class BranchPolicy:
    """Attach or reopen persisted branches for one analyzed HyperTable."""

    def __init__(self, root: HyperTable) -> None:
        self._root = root

    def attach(self, name: str, graph: Graph, outputs: Mapping[str, str]) -> MaterializationBranch:
        if not name:
            raise GraphConfigError(
                "HyperTable.attach() requires a stable attachment name.\n\n"
                "Received an empty name.\n\n"
                "How to fix: pass the stable Search Index id, not its display label."
            )
        if not outputs:
            raise GraphConfigError(
                "HyperTable.attach() requires terminal outputs.\n\n"
                "Received no output bindings.\n\n"
                "How to fix: pass outputs={'text': 'chunk_text', 'vector': 'vector'}."
            )
        if not self._root._store.supports_manifests():
            raise NotImplementedError(
                f"{type(self._root._store).__name__} cannot persist Materialization Branches.\n\n"
                "The store does not support manifests (save_manifest/load_manifest), where a branch is recorded.\n\n"
                "How to fix: implement both manifest hooks or use LanceDBStore with a local path."
            )
        layout = _build_layout(graph, self._root._identity, self._root.table_name)
        base_layout = _build_layout(self._root.graph, self._root._identity, self._root.table_name)
        base = _base_plan(base_layout)
        _require_stored_items(layout, base)
        branches = load_branch_records(self._root._store, self._root.table_name)
        candidate = _new_branch_record(layout, name, outputs, base, branches)
        existing = branches.get(name)
        if existing is not None:
            if existing.signature != candidate.signature:
                raise GraphConfigError(
                    "A Materialization Branch with this name already has a different recipe.\n\n"
                    f"Branch: {name!r}\n\n"
                    "How to fix: reopen it with the original complete recipe, or attach the changed recipe under a new stable id."
                )
            record = existing
        else:
            save_branch_record(self._root._store, self._root.table_name, candidate)
            record = candidate
        return MaterializationBranch(self._root, layout, record, base)


class MaterializationBranch:
    """A persisted lineage plan rooted in a HyperTable's current source rows."""

    def __init__(
        self,
        root: HyperTable,
        layout: _Layout,
        record: BranchRecord,
        base: dict[str, GrainRecord],
    ) -> None:
        self._root = root
        self._layout = layout
        self._record = record
        self._base = base
        self._journal = RecipeJournal(root._store)

    @property
    def name(self) -> str:
        return self._record.name

    def _plans(self) -> tuple[dict[str, GrainRecord], ...]:
        registered = load_branch_records(self._root._store, self._root.table_name)
        return (self._base, *(record.grains for record in registered.values()))

    def _reference_count(self, lineage: str, table: str, column: str | None) -> int:
        references = 0
        for plan in self._plans():
            if column is None:
                references += any(grain.physical_table == table and grain.lineage == lineage for grain in plan.values())
            else:
                seen = {(grain.physical_table, artifact.physical, artifact.lineage) for grain in plan.values() for artifact in grain.columns.values()}
                references += (table, column, lineage) in seen
        return references

    def artifacts(self) -> tuple[MaterializedArtifact, ...]:
        """Project every column and child-table artifact reachable by this branch."""

        artifacts: list[MaterializedArtifact] = []
        output_columns = {(output.grain, output.logical) for output in self._record.outputs.values()}
        for grain_key, grain in self._record.grains.items():
            if grain_key != "root":
                artifacts.append(
                    MaterializedArtifact(
                        grain.physical_table,
                        None,
                        grain.lineage,
                        self._reference_count(grain.lineage, grain.physical_table, None),
                    )
                )
            for logical, column in grain.columns.items():
                if column.role in ("identity", "internal"):
                    continue
                if grain_key == "root" and column.role == "source" and (grain_key, logical) not in output_columns:
                    continue
                artifacts.append(
                    MaterializedArtifact(
                        grain.physical_table,
                        column.physical,
                        column.lineage,
                        self._reference_count(column.lineage, grain.physical_table, column.physical),
                    )
                )
        return tuple(artifacts)

    def output(self, name: str) -> MaterializedArtifact:
        """Resolve one declared terminal output to its physical artifact."""

        try:
            output = self._record.outputs[name]
        except KeyError as error:
            known = ", ".join(sorted(self._record.outputs)) or "none"
            raise KeyError(
                "unknown Materialization Branch output.\n\n"
                f"Requested: {name!r}\nAvailable: {known}\n\n"
                "How to fix: pass one of the aliases declared in attach(outputs=...)."
            ) from error
        grain = self._record.grains[output.grain]
        table = grain.physical_table
        column = output.artifact.physical
        lineage = output.artifact.lineage
        return MaterializedArtifact(table, column, lineage, self._reference_count(lineage, table, column))

    def _physical_name(self, grain_key: str, logical: str) -> str:
        return self._record.grains[grain_key].columns[logical].physical

    def _logical_values(self, grain: _LogicalGrain, grain_key: str, row: Mapping[str, Any]) -> dict[str, Any]:
        """A row's values by logical name. One whose readers hashed its digest is a ``DigestedValue``, also where the row has none.
        A field that its mapped item left out is absent."""
        values: dict[str, Any] = {}
        for logical in grain.column_lineages:
            physical = self._physical_name(grain_key, logical)
            value = normalize_value(row.get(physical))
            stamp = ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{physical}"))
            if stamp is not None and stamp.digest == OMITTED_DIGEST:
                continue
            if stamp is not None and stamp.digest is not None:
                values[logical] = DigestedValue(stamp.digest) if value is None else DigestedValue(stamp.digest, value)
            elif value is not None:
                values[logical] = value
        return {**values, **self._root._provenance_policy.recorded_fan_outs(row)} if grain_key == "root" else values

    def _record_recipe(self, node: Any) -> None:
        for entry in self._layout.provenance.recipe_entries(node):
            self._journal.record(entry.hash, entry.kind, entry.payload)

    def _is_current(
        self, grain: _LogicalGrain, column: ColumnSpec, provenance: str | None, values: Mapping[str, object], row: Mapping[str, object]
    ) -> bool:
        """Whether the row's stamp of ``column`` is from a step that ran for ``values``. The row may not hold what it returned."""
        expected = self._layout.provenance.split_provenance(column.name, values, grain.spec) or provenance
        recorded = stamped_provenance(row.get(f"{PROVENANCE_PREFIX}{self._physical_name(grain.key, column.name)}"))
        return provenance is not None and recorded == expected

    def _is_fresh(
        self, grain: _LogicalGrain, column: ColumnSpec, provenance: str | None, values: Mapping[str, object], row: Mapping[str, object]
    ) -> bool:
        """Whether the row holds what the step of ``column`` returned for ``values``, a ``None`` that its stamp tells of included."""
        physical = self._physical_name(grain.key, column.name)
        stamp = ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{physical}"))
        has_value = row.get(physical) is not None or (stamp is not None and stamp.digest == NONE_DIGEST)
        return has_value and self._is_current(grain, column, provenance, values, row)

    def _converge_columns(
        self,
        grain: _LogicalGrain,
        grain_key: str,
        existing: Mapping[str, Any],
        values: dict[str, Any],
    ) -> Generator[RunGraph, Any, tuple[dict[str, Any], bool]]:
        """The changes that bring a row's columns up to date, and whether a stop ended them early.

        ``ReplayMismatchError`` when a value that the row knows only by its digest does not come out the same: the columns
        that the row keeps can have been made from the earlier one."""
        changes: dict[str, Any] = {}
        recorded = dict(values)
        records = self._layout.provenance.record_columns(grain.spec)
        for node in self._layout.provenance.nodes_in_dependency_order(grain.spec):
            provenance = self._layout.provenance.node_provenance(node, values, grain.spec)
            columns = self._layout.provenance.node_columns(node, grain.spec)
            fresh = {column.name for column in columns if self._is_fresh(grain, column, provenance, values, existing)}
            if provenance is not None and len(fresh) == len(columns):
                values.update({name: recorded[name] for name in fresh})
                continue
            if provenance is None or self._layout.provenance.lacks_fan_out_list(self._layout.provenance.node_params(node), values, grain.spec):
                raise RuntimeError(
                    "Materialization Branch cannot derive a column from the stored lineage.\n\n"
                    f"Node: {node.name!r}\n\n"
                    "How to fix: keep every required recipe input as a source or derived column in the branch graph."
                )
            unfilled = {
                column.name: value.digest
                for column in columns
                if isinstance(value := recorded.get(column.name), DigestedValue)
                and value.is_missing
                and self._is_current(grain, column, provenance, values, existing)
            }
            for name, digest in unfilled.items():
                if digest.kind == "opaque":
                    raise self._replay_mismatch(grain, name, values, is_comparable=False)
            graph = self._layout.provenance.column_graph(node)
            node_inputs = self._layout.provenance.node_inputs(node, values, grain.spec)
            inputs = self._root._write_planner.run_inputs(graph, node_inputs, values.get(self._root._identity))
            result = yield RunGraph(graph, inputs)
            if read_stop(graph, result) is not None:
                return changes, True
            returned = _run_values(result)
            digested = self._layout.provenance.digest_outputs(returned, recorded, grain.spec)
            for name, digest in unfilled.items():
                value = digested.get(name)
                if not isinstance(value, DigestedValue) or value.digest != digest:
                    raise self._replay_mismatch(grain, name, values, is_comparable=True)
            outputs = recorded_values(returned, records)
            written = [column for column in columns if column.name in outputs and not (unfilled and column.name in fresh)]
            for column in written:
                value = normalize_value(outputs[column.name])
                digested_value = digested[column.name]
                values[column.name] = replace(digested_value, value=value) if isinstance(digested_value, DigestedValue) else value
                changes[self._physical_name(grain_key, column.name)] = value
            for column in written:
                stamp = self._layout.provenance.column_stamp(column, provenance, values, grain.spec)
                changes[f"{PROVENANCE_PREFIX}{self._physical_name(grain_key, column.name)}"] = stamp
            self._record_recipe(node)
        return changes, False

    def _replay_mismatch(self, grain: _LogicalGrain, column: str, values: Mapping[str, object], *, is_comparable: bool) -> ReplayMismatchError:
        return ReplayMismatchError(
            table=self._record.grains[grain.key].physical_table,
            id=values[grain.spec.identity],
            column=column,
            is_comparable=is_comparable,
            is_child=grain.key != "root",
        )

    def _physical_spec(self, grain: _LogicalGrain, grain_key: str) -> TableSpec:
        plan = self._record.grains[grain_key]
        boundary_names = {
            child.spec.map_input: self._record.grains[child.key].boundary_physical for child in self._layout.grains if child.key != "root"
        }
        columns: list[ColumnSpec] = []
        seen: set[str] = set()
        for column in grain.spec.columns:
            name = column.name
            if column.role in ("identity", "source", "derived", "answer"):
                name = self._physical_name(grain_key, column.name)
            elif column.name.startswith(PROVENANCE_PREFIX):
                logical = column.name[len(PROVENANCE_PREFIX) :]
                if logical in plan.columns:
                    name = f"{PROVENANCE_PREFIX}{self._physical_name(grain_key, logical)}"
                elif logical in boundary_names:
                    name = f"{PROVENANCE_PREFIX}{boundary_names[logical]}"
            if name in seen:
                continue
            seen.add(name)
            columns.append(
                ColumnSpec(
                    name=name,
                    role=column.role,
                    produced_by=column.produced_by,
                    content_key=column.content_key,
                    arrow_type=column.arrow_type,
                )
            )
        return TableSpec(
            name=plan.physical_table,
            identity=grain.spec.identity,
            columns=columns,
            parent_link=grain.spec.parent_link,
            child_graph=grain.spec.child_graph,
            map_input=grain.spec.map_input,
        )

    def _ensure_storage(self) -> None:
        physical = {grain.key: self._physical_spec(grain, grain.key) for grain in self._layout.grains}
        children = [spec for key, spec in physical.items() if key != "root"]
        self._root._declared_columns.invalidate(self._root.table_name)
        self._root._declared_columns.ensure(self._root.table_name)
        self._root._store.open(self._root._spec, children)
        for spec in physical.values():
            current = set(self._root._store.column_names(spec.name))
            additions = {column.name: column.arrow_type for column in spec.columns if column.name not in current}
            if additions:
                self._root._store.evolve_schema(spec.name, additions)

    def _source_item(self, grain: _LogicalGrain, row: Mapping[str, object]) -> dict[str, object]:
        """The mapped item that a child row came from, as far as the row tells."""
        values = self._logical_values(grain, grain.key, row)
        item: dict[str, object] = {}
        for column in grain.spec.columns:
            if column.role not in ("identity", "source"):
                continue
            physical = self._physical_name(grain.key, column.name)
            stamp = ColumnStamp.parse(row.get(f"{PROVENANCE_PREFIX}{physical}"))
            if physical in row and (stamp is None or stamp.digest != OMITTED_DIGEST):
                item[column.name] = values.get(column.name)
        return item

    def _find_needed_fields(self, grain: _LogicalGrain, rows: list[dict[str, object]]) -> dict[object, dict[str, ValueDigest]]:
        """By child identity, the item fields that the branch's steps may read and the row does not hold: they were left out of
        the table when the row was derived."""
        provenance, graph = self._layout.provenance, grain.spec.child_graph
        needed: dict[object, dict[str, ValueDigest]] = {}
        for row in rows:
            values = self._logical_values(grain, grain.key, row)
            fields = {column.name: values.get(column.name) for column in provenance.item_columns(grain.spec)}
            missing = {name: value.digest for name, value in fields.items() if isinstance(value, DigestedValue) and value.is_missing}
            if not missing:
                continue
            stale = set(self._stale_columns(grain, grain.key, row))
            makers = {node.name for node in graph.nodes.values() if stale.intersection(node.data_outputs)}
            read = {name for step in provenance.node_names_downstream(makers, graph) for name in graph.nodes[step].inputs}
            if found := {name: digest for name, digest in missing.items() if name in read}:
                needed[values[grain.spec.identity]] = found
        return needed

    def _fill_items(
        self, grain: _LogicalGrain, items: list[dict[str, object]], rows: list[dict[str, object]], children: RebuildChildren, parent: object
    ) -> list[dict[str, object]]:
        """``items`` with the fields that their stored rows need, from the dict that the boundary returned in this sync."""
        identity = grain.spec.identity
        stored = {item[identity]: item for item in (self._source_item(grain, row) for row in rows)}
        filled: list[dict[str, object]] = []
        for item in items:
            needed = children.needed.get(item[identity], {})
            fields = self._layout.provenance.fill_item(stored[item[identity]], children, parent) if needed else {}
            filled.append({**item, **{name: fields[name] for name in needed}})
        return filled

    def _write_root(self, existing: Mapping[str, Any], changes: Mapping[str, Any], write_gen: int) -> None:
        row = {key: normalize_value(value) for key, value in existing.items()}
        row.update(changes)
        row["_write_gen"] = write_gen
        self._root._store.write_rows(self._root.table_name, [row])
        self._root._store.delete_rows(
            self._root.table_name,
            [
                (self._root._identity, "eq", existing[self._root._identity]),
                ("_write_gen", "lt", write_gen),
            ],
        )

    def _converge_child(
        self,
        grain: _LogicalGrain,
        item: dict[str, Any],
        parent_id: Any,
        write_gen: int,
        superseded: list[tuple[str, RowPredicate]],
    ) -> Generator[RunGraph, Any, tuple[bool, bool]]:
        """Bring one child row up to date: whether it was written, and whether a stop left it as it was.

        The generations it replaces are added to ``superseded`` for the caller to delete once the root row is done."""
        plan = self._record.grains[grain.key]
        table_name = plan.physical_table
        identity = grain.spec.identity
        identity_value = item.get(identity, "")
        rows = self._root._store.read_rows(
            table_name,
            [(PARENT_LINK_COLUMN, "eq", parent_id), (identity, "eq", identity_value)],
        )
        existing = max(rows, key=write_generation) if rows else None
        if existing is not None and len(rows) > 1:
            superseded.append((table_name, self._older_generations(parent_id, identity, identity_value, write_generation(existing))))
        logical_values = dict(item)
        if existing is not None:
            filled = {name: value for name, value in item.items() if isinstance(value, DigestedValue) and not value.is_missing}
            logical_values.update({**self._logical_values(grain, grain.key, existing), **filled})
        changes, stopped = yield from self._converge_columns(grain, grain.key, existing or {}, logical_values)
        if stopped or (not changes and existing is not None):
            return False, stopped
        if existing is None:
            row: dict[str, Any] = {
                identity: identity_value,
                PARENT_LINK_COLUMN: parent_id,
                "_row_fingerprint": self._layout.provenance.child_fingerprint(
                    {column.name: item[column.name] for column in grain.spec.columns if column.role == "source" and column.name in item},
                    grain.spec,
                ),
                RECIPE_COLUMN: self._layout.provenance.current_child_recipe_fingerprint(grain.spec),
                "_status": RowStatus.COMPLETE.stored_value,
                "_error": None,
                QUESTION_COLUMN: None,
            }
            recorded = recorded_values(item, self._layout.provenance.record_columns(grain.spec))
            for column in grain.spec.columns:
                if column.role == "source" and column.name in recorded:
                    row[self._physical_name(grain.key, column.name)] = recorded[column.name]
        else:
            row = {key: normalize_value(value) for key, value in existing.items()}
            records = self._layout.provenance.record_columns(grain.spec)
            for name, value in recorded_values({name: value.read() for name, value in filled.items()}, records).items():
                row[self._physical_name(grain.key, name)] = normalize_value(value)
        row.update(changes)
        row["_write_gen"] = write_gen
        self._root._store.write_rows(table_name, [row])
        superseded.append((table_name, self._older_generations(parent_id, identity, identity_value, write_gen)))
        return True, False

    @staticmethod
    def _older_generations(parent_id: Any, identity: str, identity_value: Any, write_gen: int) -> RowPredicate:
        return [(PARENT_LINK_COLUMN, "eq", parent_id), (identity, "eq", identity_value), ("_write_gen", "lt", write_gen)]

    def _sync_plan(self) -> WriteOperation:
        self._ensure_storage()
        root_rows = dedup_rows(self._root._store.read_rows(self._root.table_name), self._root._identity)
        root_grain = self._layout.grain("root")
        receipts: list[RowReceipt] = []
        deleted = 0
        root_gen = self._root._store.max_write_gen(self._root.table_name) + 1
        child_gens: dict[str, int] = {}
        key_types_checked: set[str] = set()
        for root_row in root_rows:
            parent_id = root_row[self._root._identity]
            values = self._logical_values(root_grain, "root", root_row)
            try:
                changes, stopped = yield from self._converge_columns(root_grain, "root", root_row, values)
            except ReplayMismatchError as error:
                receipts.append(self._root._write_planner.raise_or_report_mismatch(parent_id, error))
                continue
            wrote = bool(changes)
            boundary_stamps: dict[str, dict[str, str]] = {}
            selected: list[tuple[_LogicalGrain, str, list[dict[str, Any]], list[dict[str, Any]]]] = []
            mismatch: ReplayMismatchError | None = None
            returned_by: dict[str, dict[str, object]] = {}
            for grain in self._layout.grains:
                if grain.key == "root":
                    continue
                if stopped:
                    break
                plan = self._record.grains[grain.key]
                table_name = plan.physical_table
                child_rows = dedup_child_rows(
                    self._root._store.read_rows(table_name, [(PARENT_LINK_COLUMN, "eq", parent_id)]),
                    grain.spec.identity,
                )
                provenance = None if grain.spec.from_source else self._layout.provenance.node_provenance(grain.boundary_node, values)
                stored = root_row.get(f"{PROVENANCE_PREFIX}{plan.boundary_physical}")
                stored_provenance, stored_count = split_boundary_provenance(stored)
                is_fresh = grain.spec.from_source or (stored_provenance == provenance and stored_count == len(child_rows))
                needed = self._find_needed_fields(grain, child_rows)
                returned = {} if grain.boundary_node is None else returned_by.get(grain.boundary_node.name, {})
                if is_fresh:
                    items = [self._source_item(grain, row) for row in child_rows]
                    if isinstance(source := values.get(str(grain.spec.map_input)), FanOutSource):
                        items = source.drop_omitted(items, grain.spec.identity)
                if grain.boundary_node is not None and (not is_fresh or self._layout.provenance.can_fill(needed)):
                    boundary_params = self._layout.provenance.node_params(grain.boundary_node)
                    if provenance is None or self._layout.provenance.lacks_fan_out_list(boundary_params, values):
                        raise RuntimeError(f"Materialization Branch boundary {grain.spec.map_input!r} is missing stored inputs")
                    if grain.boundary_node.name not in returned_by:
                        boundary_graph = self._layout.provenance.column_graph(grain.boundary_node)
                        boundary_inputs = self._layout.provenance.node_inputs(grain.boundary_node, values)
                        result = yield RunGraph(boundary_graph, self._root._write_planner.run_inputs(boundary_graph, boundary_inputs, parent_id))
                        stopped = read_stop(boundary_graph, result) is not None
                        if stopped:
                            break
                        returned = returned_by[grain.boundary_node.name] = _run_values(result)
                    if not is_fresh:
                        items = list(normalize_child_items(returned, grain.spec, parent=parent_id))
                        stamp = self._layout.provenance.boundary_provenance_value(provenance, len(items))
                        boundary_stamps[grain.key] = {f"{PROVENANCE_PREFIX}{plan.boundary_physical}": stamp}
                        self._record_recipe(grain.boundary_node)
                if needed:
                    made = MadeItems.of(grain.spec.map_input, returned.get(str(grain.spec.map_input)))
                    children = RebuildChildren(grain.spec, needed, made)
                    try:
                        items = self._fill_items(grain, items, child_rows, children, parent_id)
                    except ReplayMismatchError as error:
                        mismatch = error
                        break
                require_stored_key_type(self._root._store, table_name, grain.spec, parent_id, key_types_checked)
                selected.append((grain, table_name, child_rows, items))
            # Every grain's items were normalized before the first child write,
            # so a refused fan-out leaves this root row untouched (#499).
            superseded: list[tuple[str, RowPredicate]] = []
            retired: list[tuple[str, RowPredicate]] = []
            for grain, table_name, child_rows, items in selected:
                if stopped or mismatch is not None:
                    break
                child_gen = child_gens.setdefault(table_name, self._root._store.max_write_gen(table_name) + 1)
                incoming_ids: set[str] = set()
                for item in items:
                    incoming_ids.add(str(item.get(grain.spec.identity, "")))
                    try:
                        child_wrote, stopped = yield from self._converge_child(grain, item, parent_id, child_gen, superseded)
                    except ReplayMismatchError as error:
                        mismatch = error
                        break
                    wrote = child_wrote or wrote
                    if stopped:
                        break
                if mismatch is not None:
                    break
                stamps = boundary_stamps.get(grain.key, {})
                if stopped:
                    changes.update(dict.fromkeys(stamps))
                    break
                changes.update(stamps)
                for row in child_rows:
                    if str(row.get(grain.spec.identity, "")) not in incoming_ids:
                        retired.append((table_name, [(PARENT_LINK_COLUMN, "eq", parent_id), (grain.spec.identity, "eq", row[grain.spec.identity])]))
                        wrote = True
            if mismatch is not None or (stopped and self._root._on_error == "raise"):
                for _grain, table_name, _child_rows, _items in selected:
                    if table_name in child_gens:
                        written: RowPredicate = [(PARENT_LINK_COLUMN, "eq", parent_id), ("_write_gen", "eq", child_gens[table_name])]
                        self._root._store.delete_rows(table_name, written)
                if mismatch is not None:
                    receipts.append(self._root._write_planner.raise_or_report_mismatch(parent_id, mismatch))
                else:
                    receipts.append(stopped_receipt(parent_id, WriteOutcome.SKIPPED))
                continue
            for table_name, older in superseded:
                self._root._store.delete_rows(table_name, older)
            deleted += sum(self._root._store.delete_rows(table_name, gone) > 0 for table_name, gone in retired)
            if changes:
                self._write_root(root_row, changes, root_gen)
            outcome = WriteOutcome.UPDATED if wrote or changes else WriteOutcome.SKIPPED
            receipts.append(stopped_receipt(parent_id, outcome) if stopped else RowReceipt(str(parent_id), outcome, RowStatus.COMPLETE))
        return TableReceipt(tuple(receipts), deleted=deleted)

    def sync(self) -> TableReceipt | Awaitable[TableReceipt]:
        """Derive missing or stale branch artifacts from the root's current rows."""

        operation = self._sync_plan()
        if self._root._is_async_runner():
            return self._root._drive_async(operation)
        return self._root._drive_sync(operation)

    def _stale_columns(self, grain: _LogicalGrain, grain_key: str, row: Mapping[str, Any]) -> tuple[str, ...]:
        values = self._logical_values(grain, grain_key, row)
        stale: list[str] = []
        for node in self._layout.provenance.nodes_in_dependency_order(grain.spec):
            provenance = self._layout.provenance.node_provenance(node, values, grain.spec)
            columns = self._layout.provenance.node_columns(node, grain.spec)
            stale.extend(column.name for column in columns if not self._is_fresh(grain, column, provenance, values, row))
        return tuple(stale)

    def status(self) -> TableStatus:
        """Project branch readiness and freshness without executing the graph."""

        root_rows = dedup_rows(self._root._store.read_rows(self._root.table_name), self._root._identity)
        root_grain = self._layout.grain("root")
        root_stale_ids: list[str] = []
        root_stale_columns: dict[str, int] = {}
        child_statuses: list[TableStatus] = []
        for grain in self._layout.grains:
            if grain.key == "root":
                continue
            plan = self._record.grains[grain.key]
            rows = dedup_child_rows(self._root._store.read_rows(plan.physical_table), grain.spec.identity)
            stale_ids: list[str] = []
            stale_columns: dict[str, int] = {}
            errored_ids: list[str] = []
            for row in rows:
                identity_value = str(row.get(grain.spec.identity, ""))
                if RowStatus.of_stored(row) is RowStatus.ERROR:
                    errored_ids.append(identity_value)
                    continue
                child_stale_names = self._stale_columns(grain, grain.key, row)
                if child_stale_names:
                    stale_ids.append(identity_value)
                    for column in child_stale_names:
                        stale_columns[column] = stale_columns.get(column, 0) + 1
            child_statuses.append(
                TableStatus(
                    table=plan.physical_table,
                    total=len(rows),
                    fresh=len(rows) - len(stale_ids) - len(errored_ids),
                    stale=len(stale_ids),
                    errored=len(errored_ids),
                    stale_ids=tuple(sorted(stale_ids)),
                    errored_ids=tuple(sorted(errored_ids)),
                    stale_columns=tuple(sorted(stale_columns.items())),
                )
            )
        for row in root_rows:
            identity_value = str(row.get(self._root._identity, ""))
            values = self._logical_values(root_grain, "root", row)
            root_stale_names = list(self._stale_columns(root_grain, "root", row))
            for grain in self._layout.grains:
                if grain.key == "root":
                    continue
                plan = self._record.grains[grain.key]
                stored_provenance, stored_count = split_boundary_provenance(row.get(f"{PROVENANCE_PREFIX}{plan.boundary_physical}"))
                provenance = stored_provenance if grain.spec.from_source else self._layout.provenance.node_provenance(grain.boundary_node, values)
                child_count = len(
                    dedup_child_rows(
                        self._root._store.read_rows(plan.physical_table, [(PARENT_LINK_COLUMN, "eq", row[self._root._identity])]),
                        grain.spec.identity,
                    )
                )
                if provenance is None or stored_provenance != provenance or stored_count != child_count:
                    root_stale_names.append(str(grain.spec.map_input))
            if root_stale_names:
                root_stale_ids.append(identity_value)
                for column in root_stale_names:
                    root_stale_columns[column] = root_stale_columns.get(column, 0) + 1
        return TableStatus(
            table=self._root.table_name,
            total=len(root_rows),
            fresh=len(root_rows) - len(root_stale_ids),
            stale=len(root_stale_ids),
            errored=0,
            stale_ids=tuple(sorted(root_stale_ids)),
            stale_columns=tuple(sorted(root_stale_columns.items())),
            children=tuple(child_statuses),
        )

    def create_index(self, name: str, *, rows: Any = None) -> dict[str, Any]:
        """Persist a Query Index Spec over the branch's declared terminal outputs."""

        vector = self.output("vector")
        text = self.output("text") if "text" in self._record.outputs else None
        assert vector.column is not None
        if text is not None and text.table != vector.table:
            raise GraphConfigError(
                "Materialization Branch query outputs are on different grains.\n\n"
                f"Text: {text.table}.{text.column}\nVector: {vector.table}.{vector.column}\n\n"
                "How to fix: bind text and vector outputs from the same terminal grain."
            )
        output = self._record.outputs["vector"]
        root_spec = self._root._spec
        assert root_spec is not None
        indexes = IndexPolicy(self._root._store, root_spec, self._root._provenance_policy, self._root._declared_columns)
        return indexes.create(
            name,
            on=vector.table,
            rows=rows,
            text=text.column if text is not None else None,
            vector=vector.column,
            _branch=BranchIndexBinding(
                branch=self.name,
                on=vector.table,
                recipe_fingerprint=output.artifact.recipe,
                artifact_lineage=vector.lineage,
            ),
        )
