"""Schema analysis for HyperTable.

Turns a graph + identity (+ any ``map_over`` child nodes) into a ``TableSpec``:
the physical columns each table materializes. This is a pure transform —
``analyze_table`` reads the graph's inputs/outputs and never touches a store.

It is also the single source of truth for the reserved / internal column names
that the read path strips and that build-time validation rejects.
"""

from __future__ import annotations

import dataclasses
import inspect
import types
import typing
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import BaseModel, RootModel

from hypergraph.graph import GraphConfigError

# --- Reserved / internal column names (one source of truth) ---

FINGERPRINT_COLUMNS = ("_row_fingerprint", "_write_gen")
STATUS_COLUMNS = ("_status", "_error")
QUESTION_COLUMN = "_question"
# Per-column change entries for a PARTIAL row: which derived columns a
# failure nulled and why, plus one per failed fan-out boundary naming its
# map_over input (not a derived column). Additive — old stores gain the
# column via idempotent schema evolution the first time a partial row is written.
CHANGES_COLUMN = "_changes"
PARENT_LINK_COLUMN = "_parent_id"
PROVENANCE_PREFIX = "_provenance_"
# The per-row RECIPE-ONLY stamp (node code + component configs + bound plain
# values, NO input values) written at derive time. Additive: old stores gain
# the column via idempotent schema evolution on first stamped write; rows
# without it read as drifted-UNKNOWN, never as current (see RecipeDrift).
RECIPE_COLUMN = "_recipe_fingerprint"

# Names a user may not give an identity/source/derived column. A reserved name is
# any framework-managed column plus the parent link.
RESERVED_NAMES = frozenset({*FINGERPRINT_COLUMNS, *STATUS_COLUMNS, PARENT_LINK_COLUMN, RECIPE_COLUMN, QUESTION_COLUMN, CHANGES_COLUMN})


def is_reserved_name(name: str) -> bool:
    return name in RESERVED_NAMES or name.startswith(PROVENANCE_PREFIX)


def is_internal_column(name: str) -> bool:
    """Internal columns are stripped from public rows (status is handled separately)."""
    return (
        name in FINGERPRINT_COLUMNS
        or name in STATUS_COLUMNS
        or name in (PARENT_LINK_COLUMN, RECIPE_COLUMN, QUESTION_COLUMN, CHANGES_COLUMN)
        or name.startswith(PROVENANCE_PREFIX)
    )


def check_public_columns(columns: Collection[str] | None) -> None:
    """Refuse a ``rows(columns=...)`` list that is one bare string or names a column HyperTable keeps for itself."""
    if isinstance(columns, str):
        raise TypeError(f"rows() takes columns as a list of names.\n\nReceived: {columns!r}\n\nHow to fix: pass columns=[{columns!r}].")
    internal = [name for name in columns or () if is_internal_column(name)]
    if internal:
        raise ValueError(
            "rows() returns public columns only.\n\n"
            f"Internal columns: {', '.join(internal)}\n\n"
            "How to fix: leave them out; status(), errors(), partial() and waiting() report what they hold."
        )


# --- Column / table specs ---


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    role: str  # identity, source, derived, parent_link, internal
    produced_by: Any = None
    content_key: bool = False
    arrow_type: Any = None


@dataclass(frozen=True)
class TableSpec:
    name: str
    identity: str
    columns: list[ColumnSpec] = field(default_factory=list)
    children: list[TableSpec] = field(default_factory=list)
    parent_link: str | None = None
    child_graph: Any = None
    map_input: str | None = None
    #: Child grains only: the item fields a new row shares with the row it continues (``map_over(lineage=...)``).
    lineage: tuple[str, ...] = ()
    boundary_input_names: Mapping[str, str] = field(default_factory=dict)


def record_columns(spec: TableSpec) -> dict[str, Any]:
    """The columns declared as a model, a dataclass or a list of them, by name, with their Arrow types."""
    return {column.name: column.arrow_type for column in spec.columns if _holds_struct(column.arrow_type)}


def _holds_struct(arrow_type: Any) -> bool:
    import pyarrow as pa

    while arrow_type is not None and pa.types.is_list(arrow_type):
        arrow_type = arrow_type.value_type
    return arrow_type is not None and pa.types.is_struct(arrow_type)


# --- Graph introspection helpers ---


def node_func(node: Any) -> Any:
    """A node's underlying callable, whichever attribute exposes it."""
    return getattr(node, "func", None) or getattr(node, "_func", None)


def input_names(value: Any) -> set[str]:
    """Normalize an InputSpec field (tuple of names or name->type dict) to a name set."""
    return set(value) if isinstance(value, tuple) else set(value.keys())


def graph_bound_names(graph: Any) -> frozenset[str]:
    """Every name bound anywhere inside a graph, by its parent-facing address.

    ``InputSpec`` already surfaces a nested graph's bindings under the boundary
    address the enclosing graph addresses them by, so this is one read, not a
    second reachability walk.

    A bound name is recipe, never data: it is why such a name is neither a
    child source column nor a value a node may be handed at run time.
    """
    try:
        return frozenset(graph.inputs.bound)
    except (AttributeError, TypeError):  # pragma: no cover - non-Graph stand-ins in unit tests
        return frozenset()


def dead_bound_names(spec: TableSpec) -> frozenset[str]:
    """Names a store written before #447 may still hold a dead child column for.

    A name the child graph binds is recipe, so ``_analyze_map_over`` builds no
    column for it and nothing can write a value into one. Two same-named things
    are NOT that residue and must keep working:

    * a column the spec itself declares (a child node whose ``output_name``
      happens to match a name bound deeper down) — it holds a derived value;
    * a user annotation column ``ChildTable.set()`` evolved before the graph
      grew the binding — it holds whatever the user put there.

    Subtracting the declared columns separates the first. The second is
    indistinguishable by name, so callers additionally require the stored value
    to be NULL: a dead column is always NULL, a real annotation is not.
    """
    return graph_bound_names(spec.child_graph) - {column.name for column in spec.columns}


def return_type(node: Any) -> Any:
    func = node_func(node)
    if func is None:
        return str
    return typing.get_type_hints(func).get("return", str)


def item_schema_fields(schema: Any) -> tuple[str, ...]:
    """Field names of a mapped-item schema, or ``()`` when it has none.

    Used by the fan-out viz to tell an inner input that is fed by an item
    field (``page_text`` off a ``list[PageItem]``) apart from a genuine
    external input. Accepts either the item type directly (``PageItem``) or
    the producer's ``list[PageItem]`` annotation. Only mapping-like schemas
    (TypedDicts, dataclasses, Pydantic models) expose fields; a ``list[str]``
    item has none, so the caller falls back to the entrypoint.
    """
    if schema is None:
        return ()
    origin = typing.get_origin(schema)
    if origin in (list, tuple):
        args = typing.get_args(schema)
        if not args:
            return ()
        schema = args[0]
    # Pydantic models expose their fields under ``model_fields``; TypedDicts and
    # dataclasses expose them via annotations (get_type_hints resolves both).
    model_fields = getattr(schema, "model_fields", None)
    if isinstance(model_fields, dict) and model_fields:
        return tuple(model_fields.keys())
    try:
        hints = typing.get_type_hints(schema)
    except Exception:
        hints = getattr(schema, "__annotations__", {}) or {}
    return tuple(hints.keys())


def _input_types(graph: Any) -> dict[str, Any]:
    input_types: dict[str, Any] = {}
    nodes_dict = graph.nodes if isinstance(graph.nodes, dict) else {}
    for _name, node_obj in nodes_dict.items():
        func = node_func(node_obj)
        if func is None:
            continue
        hints = typing.get_type_hints(func)
        for name, address in node_obj.map_inputs_to_params({address: address for address in node_obj.inputs}).items():
            if name in hints:
                input_types.setdefault(address, hints[name])
    for name, hint in _consumer_types(graph):
        if declares_record(hint) and not declares_record(input_types.get(name)):
            input_types[name] = hint
    return input_types


def _consumer_types(graph: Any) -> Iterator[tuple[str, Any]]:
    """Each node input under the name the graph uses, renamed and nested ones included, with the type its node declares."""
    for node_obj in graph.nodes.values() if isinstance(graph.nodes, dict) else ():
        mapped, *_ = getattr(node_obj, "map_config", None) or ((),)
        for name in node_obj.inputs:
            hint = node_obj.get_input_type(name)
            yield name, list[hint] if name in mapped and hint is not None else hint  # type: ignore[valid-type]


def record_input_types(graph: Any) -> dict[str, Any]:
    """The graph inputs a node declares as a model, a dataclass or a list of them, with that type."""
    return {name: hint for name, hint in _input_types(graph).items() if declares_record(hint)}


def _output_type(node: Any, name: str) -> Any:
    declared = node.get_output_type(name)
    return declared if declares_record(declared) else return_type(node)


def bare_type(hint: Any) -> tuple[Any, bool]:
    """A type hint without ``Annotated`` and ``| None``, and whether it accepts ``None``."""
    nullable = False
    while True:
        origin, args = typing.get_origin(hint), typing.get_args(hint)
        members = [member for member in args if member is not types.NoneType]
        if origin is typing.Annotated:
            hint = args[0]
        elif origin in (typing.Union, types.UnionType) and len(members) == 1:
            hint, nullable = members[0], True
        else:
            return hint, nullable


def is_record(tp: Any) -> bool:
    """Whether a bare type is a Pydantic model or a dataclass."""
    return isinstance(tp, type) and typing.get_origin(tp) is None and (issubclass(tp, BaseModel) or dataclasses.is_dataclass(tp))


def declares_record(hint: Any) -> bool:
    """Whether a type hint is a model or a dataclass, on its own, optional or in a list."""
    tp, _ = bare_type(hint)
    if typing.get_origin(tp) is list:
        return any(declares_record(item) for item in typing.get_args(tp))
    return is_record(tp)


def record_fields(record: Any, *, init_only: bool = False) -> dict[str, Any]:
    """A model's or dataclass's fields and their type hints; ``init_only`` leaves out what its constructor does not take."""
    if issubclass(record, BaseModel):
        return {name: info.annotation for name, info in record.model_fields.items()}
    hints = typing.get_type_hints(record)
    return {item.name: hints[item.name] for item in dataclasses.fields(record) if item.init or not init_only}


def _unstorable(path: str, reason: str, fix: str = "declare the field as one of those, or have the node return it as a str") -> TypeError:
    return TypeError(
        f"HyperTable cannot store {path}.\n\n"
        f"{reason}\n\n"
        "A model or dataclass is stored field by field: str, int, float, bool, another model or dataclass, "
        "a list of those, and any of them `| None`.\n\n"
        f"How to fix: {fix}."
    )


def _record_to_arrow(record: Any, path: str, inside: tuple[Any, ...]) -> Any:
    import pyarrow as pa

    if record in inside:
        raise _unstorable(path, f"{record.__name__} contains itself, so its columns never end.")
    if issubclass(record, RootModel):
        raise _unstorable(path, f"{record.__name__} is a RootModel, which has no named fields.")
    if issubclass(record, BaseModel) and record.model_config.get("extra") == "allow":
        raise _unstorable(path, f'{record.__name__} allows extra fields (extra="allow"), which have no declared type.')
    if issubclass(record, BaseModel):
        for name, info in record.model_fields.items():
            if info.exclude:
                raise _unstorable(
                    f"{path}.{name}",
                    "It is declared exclude=True, which keeps it out of everything written from the model.",
                    "leave the field out of the model the node returns, or drop exclude=True to store it",
                )
    fields = record_fields(record)
    if not fields:
        raise _unstorable(path, f"{record.__name__} declares no fields.")
    return pa.struct([pa.field(name, _record_field_to_arrow(hint, f"{path}.{name}", (*inside, record))) for name, hint in fields.items()])


def _record_field_to_arrow(hint: Any, path: str, inside: tuple[Any, ...]) -> Any:
    import pyarrow as pa

    tp, _ = bare_type(hint)
    if is_record(tp):
        return _record_to_arrow(tp, path or tp.__name__, inside)
    args = typing.get_args(tp)
    if typing.get_origin(tp) is list and args:
        return pa.list_(_record_field_to_arrow(args[0], f"{path}[]" if path else "", inside))
    if tp in (str, int, float, bool):
        return python_type_to_arrow(tp)
    raise _unstorable(path, f"Its type is {inspect.formatannotation(tp)}.")


def python_type_to_arrow(tp: Any) -> Any:
    """The Arrow type a column of this Python type is stored as.

    A Pydantic model or a dataclass, or a list of them, is a struct of its fields; ``X | None`` is stored as ``X``.
    A field no column type holds raises ``TypeError`` naming its path.
    """
    import pyarrow as pa

    if declares_record(tp):
        return _record_field_to_arrow(tp, "", ())
    tp, _ = bare_type(tp)
    if tp is str:
        return pa.utf8()
    if tp is int:
        return pa.int64()
    if tp is float:
        return pa.float64()
    if tp is bool:
        return pa.bool_()
    if tp is bytes:
        return pa.large_binary()
    if tp is list:
        # The bare class, as Table._evolve passes for a list VALUE whose
        # element type nothing declared. Falling through to utf8 built a
        # string column that rejected the very value that created it.
        return pa.list_(pa.utf8())

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is list:
        if args and args[0] is float:
            return pa.list_(pa.float32())
        if args and args[0] is str:
            return pa.list_(pa.utf8())
        if args and args[0] is int:
            return pa.list_(pa.int64())
        return pa.list_(pa.utf8())
    return pa.utf8()


def refuse_computed_columns(verb: str, spec: TableSpec, fields: Collection[str]) -> None:
    """Refuse a hand-written value for a column a node computes: the next derivation would overwrite it."""
    computed = sorted(column.name for column in spec.columns if column.role == "derived" and column.name in fields)
    if not computed:
        return
    raise ValueError(
        f"{verb} cannot write a column that a node computes.\n\n"
        f"Columns: {', '.join(computed)}\n\n"
        f"Deriving the row again would overwrite the value without a word.\n\n"
        f"How to fix: keep the correction in a column of its own, e.g. {computed[0]}_override, "
        f"and read it before {computed[0]}. To compute another value, change the sources or the node."
    )


def _column(name: str, *, role: str, produced_by: Any = None, content_key: bool = False, python_type: Any = str) -> ColumnSpec:
    return ColumnSpec(name, role=role, produced_by=produced_by, content_key=content_key, arrow_type=python_type_to_arrow(python_type))


def _validate_column_name(name: str, context: str) -> None:
    if is_reserved_name(name):
        raise ValueError(
            f"{context} column name {name!r} is reserved for internal use. Reserved names: {', '.join(sorted(RESERVED_NAMES))} and {PROVENANCE_PREFIX}*"
        )


def _internal_columns() -> list[ColumnSpec]:
    return [
        _column("_row_fingerprint", role="internal"),
        _column("_write_gen", role="internal", python_type=int),
        _column("_status", role="internal"),
        _column("_error", role="internal"),
        _column(QUESTION_COLUMN, role="internal"),
    ]


def analyze_table(
    graph: Any,
    identity: str,
    components: dict[str, Any],
    map_over_nodes: list,
    *,
    name: str | None = None,
) -> TableSpec:
    """Build the root ``TableSpec``: identity + source columns + derived columns + child tables."""
    input_types = _input_types(graph)
    _validate_column_name(identity, "identity")
    root_columns = [_column(identity, role="identity")]

    for inp_name in sorted(input_names(graph.inputs.required)):
        if inp_name == identity:
            continue
        _validate_column_name(inp_name, "source")
        root_columns.append(_column(inp_name, role="source", content_key=True, python_type=input_types.get(inp_name, str)))

    # Imported here: the journal module builds its own spec from this one.
    from hypergraph.materialization._recipe_journal import JOURNAL_TABLE

    table_name = name or identity.replace("_id", "")
    if table_name == JOURNAL_TABLE:
        raise GraphConfigError(
            f"HyperTable table name {JOURNAL_TABLE!r} is reserved.\n\n"
            f"The store keeps its recipe journal in a table of that name, and this table resolves to it "
            f"(identity {identity!r}, name={name!r}), so journal rows would read back as rows of this table.\n\n"
            f'How to fix: pass a different name= or identity, e.g. name="{table_name}_rows".'
        )
    child_specs: list[TableSpec] = []
    # A child table is named after its child identity, so a fan-out that
    # resolves to the recipe journal's or the root table's name (#499), or two
    # that resolve to one name (#519), would write one physical table.
    fan_outs: dict[str, tuple[str, str]] = {}
    for map_node in map_over_nodes:
        spec = _analyze_map_over(map_node, components)
        if spec is None:
            continue
        fan_out = getattr(map_node, "name", None) or repr(map_node)
        if spec.name == JOURNAL_TABLE:
            raise GraphConfigError(
                f"Fan-out {fan_out!r} would write its child rows into the reserved table {JOURNAL_TABLE!r}.\n\n"
                f"Its child table is named after its child identity (identity {spec.identity!r}), and the store keeps "
                "its recipe journal in a table of that name.\n\n"
                "How to fix: give the child graph a different identity, e.g. "
                f'map_over(..., identity="{fan_out}_id").'
            )
        if spec.name == table_name:
            raise GraphConfigError(
                f"Fan-out {fan_out!r} would write its child rows into the root table {table_name!r}.\n\n"
                f"Its child table is named after its child identity (identity {spec.identity!r}), and the root table "
                f"is {table_name!r}, so child rows would land among the root rows.\n\n"
                "How to fix: give the child graph a different identity, e.g. "
                f'map_over(..., identity="{fan_out}_id").'
            )
        if spec.name in fan_outs:
            first, first_identity = fan_outs[spec.name]
            raise GraphConfigError(
                f"Two fan-outs would write one child table {spec.name!r}.\n\n"
                f"Fan-outs: {first!r} (identity {first_identity!r}) and {fan_out!r} (identity {spec.identity!r}). "
                "A child table is named after its child identity, so their rows would share one table.\n\n"
                "How to fix: give each child graph its own identity, e.g. "
                f'map_over(..., identity="{first}_id") and map_over(..., identity="{fan_out}_id").'
            )
        fan_outs[spec.name] = (fan_out, spec.identity)
        child_specs.append(spec)
    child_map_inputs = {cs.map_input for cs in child_specs if cs.map_input}

    root_columns.extend(_output_columns(graph, skip=child_map_inputs, holds_answers=True))

    derived_cols = [c for c in root_columns if c.role in ("derived", "answer")]
    prov_cols = [_column(f"{PROVENANCE_PREFIX}{c.name}", role="internal") for c in derived_cols]
    # One boundary provenance column per map_over input: the recipe hash (+ distinct child-identity count)
    # of the node producing the mapped items. Child specs over one input share it; the items list itself
    # is never stored.
    boundary_inputs = dict.fromkeys(cs.map_input for cs in child_specs if cs.map_input)
    boundary_prov_cols = [_column(f"{PROVENANCE_PREFIX}{map_input}", role="internal") for map_input in boundary_inputs]
    # The recipe stamp exists only where a recipe exists: a plain table (no
    # derived columns, no children) never grows the column.
    recipe_cols = [_column(RECIPE_COLUMN, role="internal")] if derived_cols or child_specs else []
    final_columns = [
        *root_columns,
        _column("_row_fingerprint", role="internal"),
        *prov_cols,
        *boundary_prov_cols,
        *recipe_cols,
        _column("_write_gen", role="internal", python_type=int),
        _column("_status", role="internal"),
        _column("_error", role="internal"),
        _column(QUESTION_COLUMN, role="internal"),
        _column(CHANGES_COLUMN, role="internal"),
    ]

    return TableSpec(name=table_name, identity=identity, columns=final_columns, children=child_specs)


def _output_columns(graph: Any, *, skip: Collection[str] = (), holds_answers: bool = False) -> list[ColumnSpec]:
    """One column per output name, with every exclusive branch that produces the name as its producer."""
    columns: dict[str, ColumnSpec] = {}
    for producer in graph.nodes.values() if isinstance(graph.nodes, dict) else ():
        for out_name in producer.data_outputs if hasattr(producer, "data_outputs") else ():
            if out_name in skip:
                continue
            _validate_column_name(out_name, "derived")
            existing = columns.get(out_name)
            if existing is not None:
                producers = existing.produced_by if isinstance(existing.produced_by, tuple) else (existing.produced_by,)
                columns[out_name] = replace(existing, produced_by=(*producers, producer))
                continue
            is_answer = holds_answers and getattr(producer, "is_interrupt", False)
            python_type = producer.get_output_type(out_name) if is_answer else _output_type(producer, out_name)
            columns[out_name] = _column(out_name, role="answer" if is_answer else "derived", produced_by=producer, python_type=python_type or str)
    return list(columns.values())


def _boundary_input_names(map_node: Any, components: Mapping[str, Any]) -> dict[str, str]:
    """The child inputs a mapped node gives another name, each with the name the table's graph knows it by."""
    names: dict[str, str] = {}
    for name in map_node.graph.inputs.all:
        address = map_node.map_input_name_from_original(name)
        renamed = map_node._projection.input_local_by_original.get(name, name) != name
        if address != name and (renamed or address in components):
            names[name] = address
    return names


def child_components(components: Mapping[str, Any], boundary_input_names: Mapping[str, str]) -> dict[str, Any]:
    """The table's bound values under the names a mapped child graph gives its own inputs."""
    visible = {name: value for name, value in components.items() if name not in boundary_input_names}
    visible.update({name: components[address] for name, address in boundary_input_names.items() if address in components})
    return visible


def child_item_values(item: Mapping[str, Any], spec: TableSpec) -> dict[str, Any]:
    """A mapped item's fields under the child graph's own input names.

    An item that already holds every renamed input by its own name, as one rebuilt from a stored row does, is unchanged.
    """
    sources = {column.name for column in spec.columns if column.role == "source"}
    renamed = {name: address for name, address in spec.boundary_input_names.items() if name in sources}
    if all(name in item for name in renamed):
        return dict(item)
    addresses = set(renamed.values()) - {spec.identity}
    values = {name: value for name, value in item.items() if name not in addresses}
    values.update({name: item[address] for name, address in renamed.items() if address in item})
    return values


def _analyze_map_over(map_node: Any, components: dict[str, Any]) -> TableSpec | None:
    config = map_node._map_config if hasattr(map_node, "_map_config") else {}
    identity = config.get("identity", "item_id")
    inner_graph = getattr(map_node, "graph", None) or getattr(map_node, "_graph", None)
    raw_map_over = getattr(map_node, "_map_over", None)
    map_input = raw_map_over[0] if isinstance(raw_map_over, list) and raw_map_over else config.get("map_over")

    child_columns = [_column(identity, role="identity"), _column(PARENT_LINK_COLUMN, role="parent_link")]
    boundary_input_names = _boundary_input_names(map_node, components) if inner_graph else {}

    if inner_graph:
        input_types = _input_types(inner_graph)
        component_names = set(child_components(components, boundary_input_names))
        inner_all = input_names(inner_graph.inputs.required) | input_names(inner_graph.inputs.optional)
        # A name the child graph binds (at any depth) is recipe, so nothing can
        # ever write a value into a column for it. ``optional`` stays in the set:
        # a child input with a DEFAULT is fed from the item dict and is a real
        # column. Only the bound names drop out.
        bound = graph_bound_names(inner_graph)
        for inp_name in sorted(inner_all):
            if inp_name != identity and inp_name not in component_names and inp_name not in bound:
                child_columns.append(_column(inp_name, role="source", content_key=True, python_type=input_types.get(inp_name, str)))
        derived_child_cols = _output_columns(inner_graph)
        child_columns.extend(derived_child_cols)
        child_columns.extend(_column(f"{PROVENANCE_PREFIX}{c.name}", role="internal") for c in derived_child_cols)
        # Child rows stamp their own child-graph recipe (scoped, like the
        # child fingerprint), so the column exists exactly when a recipe does.
        child_columns.append(_column(RECIPE_COLUMN, role="internal"))

    child_columns.extend(_internal_columns())

    sources = {column.name for column in child_columns if column.role == "source"}
    child_names = {address: name for name, address in boundary_input_names.items() if name in sources}
    lineage = tuple(name if name in sources else child_names.get(name, name) for name in config.get("lineage") or ())
    held = set(item_schema_fields(config.get("schema"))) | sources
    if unknown := [name for name in lineage if name not in held]:
        raise GraphConfigError(
            "map_over(lineage=...) names fields the child rows do not hold.\n\n"
            f"Unknown: {', '.join(unknown)}\n\n"
            "How to fix: name source fields of the mapped items (the child graph's inputs, or their schema's fields)."
        )
    return TableSpec(
        name=identity.replace("_id", ""),
        identity=identity,
        columns=child_columns,
        parent_link=PARENT_LINK_COLUMN,
        child_graph=inner_graph,
        map_input=map_input,
        lineage=lineage,
        boundary_input_names=boundary_input_names,
    )
