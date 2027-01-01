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
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic import BaseModel, RootModel

from hypergraph.graph import GraphConfigError
from hypergraph.nodes import GraphNode

if TYPE_CHECKING:
    import pyarrow as pa

    from hypergraph import Graph

_Row = TypeVar("_Row", bound=Mapping[str, object])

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
# What a history table (keep_history=True) keeps beside a row: the version that
# gave the row its values, and, in the archive, the version that ended it and
# whether the entry records a removal.
HISTORY_VERSION_COLUMN = "_history_version"
HISTORY_END_COLUMN = "_history_end"
HISTORY_REMOVED_COLUMN = "_history_removed"
HISTORY_COLUMNS = (HISTORY_VERSION_COLUMN, HISTORY_END_COLUMN, HISTORY_REMOVED_COLUMN)

# Names a user may not give an identity/source/derived column. A reserved name is
# any framework-managed column plus the parent link.
RESERVED_NAMES = frozenset(
    {*FINGERPRINT_COLUMNS, *STATUS_COLUMNS, PARENT_LINK_COLUMN, RECIPE_COLUMN, QUESTION_COLUMN, CHANGES_COLUMN, *HISTORY_COLUMNS}
)

# Table names a store keeps for the history of its tables.
HISTORY_TABLE_PREFIX = "_history_"
ARCHIVE_SUFFIX = "__history"
RESERVED_TABLE_SUFFIXES = (ARCHIVE_SUFFIX, "__head")


def is_reserved_name(name: str) -> bool:
    return name in RESERVED_NAMES or name.startswith(PROVENANCE_PREFIX)


def is_internal_column(name: str) -> bool:
    """Internal columns are stripped from public rows (status is handled separately)."""
    return (
        name in FINGERPRINT_COLUMNS
        or name in STATUS_COLUMNS
        or name in (PARENT_LINK_COLUMN, RECIPE_COLUMN, QUESTION_COLUMN, CHANGES_COLUMN)
        or name in HISTORY_COLUMNS
        or name.startswith(PROVENANCE_PREFIX)
    )


def check_public_columns(columns: Iterable[str] | None) -> list[str] | None:
    """The ``rows(columns=...)`` names as a list. Refused: one bare string, and a column HyperTable keeps for itself."""
    if isinstance(columns, str):
        raise TypeError(f"rows() takes columns as a list of names.\n\nReceived: {columns!r}\n\nHow to fix: pass columns=[{columns!r}].")
    names = None if columns is None else list(columns)
    internal = [name for name in names or () if is_internal_column(name)]
    if internal:
        raise ValueError(
            "rows() returns public columns only.\n\n"
            f"Internal columns: {', '.join(internal)}\n\n"
            "How to fix: leave them out; status(), errors(), partial() and waiting() report what they hold."
        )
    return names


def require_public_changes(verb: str, identity: str, names: Iterable[str]) -> None:
    """Refuse changes that name the row's identity, which would rename it, or a column the table keeps for itself."""
    refused = sorted(name for name in names if name == identity or is_internal_column(name))
    if refused:
        raise ValueError(
            f"{verb} cannot replace the identity or internal columns.\n\n"
            f"Columns: {', '.join(refused)}\n\n"
            "How to fix: leave them out of the changes. To store a row under another identity, write it there and delete the old one."
        )


def require_row_identity(verb: str, identity: str, rows: Iterable[_Row]) -> list[_Row]:
    """The rows of one call as a list, so an iterator is read once. Refused when a row does not name the identity it is stored under."""
    listed = list(rows)
    for position, row in enumerate(listed):
        if row.get(identity) is None:
            raise ValueError(
                f"{verb} needs {identity!r} for each row.\n\n"
                f"Row {position} has no {identity!r}, the identity it would be stored under. It has: {', '.join(row) or 'nothing'}. "
                "Nothing from this call was written.\n\n"
                f"How to fix: give every row its {identity!r}."
            )
    return listed


# --- Column / table specs ---


@dataclass(frozen=True)
class ColumnSpec:
    """One column of a table. Without ``stored`` no row holds it: a step makes it, or the mapped item that a step made, and
    only its provenance stamp is kept."""

    name: str
    role: str  # identity, source, derived, parent_link, internal
    produced_by: Any = None
    content_key: bool = False
    arrow_type: Any = None
    stored: bool = True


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
    #: Child grains only: the type of the keys in the dict its rows come from, as the identity column stores them.
    key_type: type = str
    from_source: bool = False
    mapped_by: str | None = None

    @property
    def source_fan_outs(self) -> tuple[str, ...]:
        """The ``map_over`` inputs that no step returns, so each row brings them. No column holds such a dict: its child rows do."""
        return tuple(dict.fromkeys(child.map_input for child in self.children if child.from_source and child.map_input))

    @cached_property
    def excluded(self) -> frozenset[str]:
        """The columns no row holds: ``as_table(exclude=...)`` names them, or an ephemeral step makes them."""
        return frozenset(column.name for column in self.columns if not column.stored)


def record_columns(spec: TableSpec, *, stored: bool = True) -> dict[str, Any]:
    """The columns declared as a model, a dataclass or a list of them, by name, with their Arrow types: those the table stores,
    or those it does not."""
    return {column.name: column.arrow_type for column in spec.columns if column.stored is stored and _holds_struct(column.arrow_type)}


def gate_output_names(spec: TableSpec) -> frozenset[str]:
    """The columns a gate produces. They steer the run, so a public row leaves them out."""
    return frozenset(
        column.name
        for column in spec.columns
        if any(
            getattr(producer, "is_gate", False)
            for producer in (column.produced_by if isinstance(column.produced_by, tuple) else (column.produced_by,))
        )
    )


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


def mapped_dict_types(annotation: object) -> tuple[object, object] | None:
    """The key type and the item type of a ``dict[K, Item]`` annotation, or ``None`` for any other."""
    hint, _ = bare_type(annotation)
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if isinstance(origin, type) and issubclass(origin, Mapping) and len(args) == 2:
        return args[0], args[1]
    return None


def _child_key_type(graph: Graph, map_input: str) -> type:
    """The type of the identity column a fan-out's keys go into: ``int`` when a step returning it says so, else ``str``."""
    for node in graph.nodes.values():
        mapped = mapped_dict_types(node.get_output_type(map_input))
        if mapped is not None:
            return int if bare_type(mapped[0])[0] is int else str
    return str


def _source_key_type(graph: Graph, map_input: str, fan_outs: Collection[GraphNode]) -> type:
    """The key type of a dict that each row brings: the one its readers declare, for the dict or for the child identity, else ``str``."""
    declared: dict[type, str] = {}

    def add(hint: object, place: str) -> None:
        tp, _ = bare_type(hint)
        if tp in (int, str):
            declared.setdefault(tp, place)

    for node in graph.nodes.values():
        mapped = mapped_dict_types(node.get_input_type(map_input)) if map_input in node.inputs else None
        if mapped is not None:
            add(mapped[0], f"the keys of {map_input!r} on step {node.name!r}")
    for fan_out in fan_outs:
        config = fan_out.map_execution_config
        if config is None or config.identity is None or map_input not in config.params:
            continue
        for name, hint in _consumer_types(fan_out.graph):
            if name == config.identity:
                add(hint, f"{name!r} in the graph of step {fan_out.name!r}")
        if isinstance(config.schema, type):
            hint = typing.get_type_hints(config.schema).get(config.identity)
            add(hint, f"{config.identity!r} in schema={config.schema.__name__} on step {fan_out.name!r}")
    if len(declared) > 1:
        raise GraphConfigError(
            f"HyperTable cannot give the keys of {map_input!r} one type.\n\n"
            f"{'; '.join(f'{place} is {tp.__name__}' for tp, place in declared.items())}. "
            "Each key goes into one identity column, which holds one type.\n\n"
            "How to fix: declare the same type, int or str, in each of these places."
        )
    return next(iter(declared), str)


def mapped_record_type(graph: Graph, name: str) -> object | None:
    """The model or dataclass a step of ``graph`` declares for the items of the dict ``name``, or ``None``."""
    for node in graph.nodes.values():
        mapped = mapped_dict_types(node.get_input_type(name)) if name in node.inputs else None
        if mapped is not None and is_record(bare_type(mapped[1])[0]):
            return mapped[1]
    return None


def item_schema_fields(schema: Any) -> tuple[str, ...]:
    """Field names of a mapped-item schema, or ``()`` when it has none.

    Used by the fan-out viz to tell an inner input that is fed by an item
    field (``page_text`` off a ``dict[int, PageItem]``) apart from a genuine
    external input. Accepts either the item type directly (``PageItem``) or
    the producer's ``dict[int, PageItem]`` annotation. Only mapping-like schemas
    (TypedDicts, dataclasses, Pydantic models) expose fields; a ``dict[int, str]``
    item has none, so the caller falls back to the entrypoint.
    """
    if schema is None:
        return ()
    origin = typing.get_origin(schema)
    if (mapped := mapped_dict_types(schema)) is not None:
        schema = mapped[1]
    elif origin in (list, tuple):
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
    """A type hint without ``Annotated`` and ``| None``, and whether it accepts ``None``.

    A ``Literal`` whose values share one scalar type reads as that type, string enum members as ``str``,
    and a bare ``typing.List`` as ``list``.
    """
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin is typing.Annotated:
        return bare_type(args[0])
    if origin in (typing.Union, types.UnionType):
        members = [bare_type(member) for member in args if member is not types.NoneType]
        if len({tp for tp, _ in members}) == 1:
            return members[0][0], len(members) < len(args) or any(nullable for _, nullable in members)
    if origin is typing.Literal:
        value_types = {str if isinstance(value, str) else type(value) for value in args if value is not None}
        if len(value_types) == 1 and value_types <= {str, int, float, bool, bytes}:
            return value_types.pop(), None in args
    if origin is list and not args:
        return list, False
    return hint, False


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
        "A model or dataclass is stored field by field: str, int, float, bool, a Literal whose values are all one of those "
        "(string enum members count as str), another model or dataclass, a list of those, and any of them `| None`.\n\n"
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

    A Pydantic model or a dataclass, or a list of them, is a struct of its fields; ``X | None`` is stored as ``X``,
    and a ``Literal`` as the one type of its values. A ``Literal`` of several types raises ``TypeError``, and so does
    a field no column type holds, naming its path.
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
        item, _ = bare_type(args[0])
        if item is float:
            return pa.list_(pa.float32())
        if item in (int, bool, bytes) or typing.get_origin(item) is typing.Literal:
            return pa.list_(python_type_to_arrow(item))
        return pa.list_(pa.utf8())
    if origin is typing.Literal:
        raise TypeError(
            f"HyperTable cannot store a column of type {inspect.formatannotation(tp)}.\n\n"
            "A Literal column is stored as the one type its values share: str, int, float, bool or bytes, with or without None. "
            "Members of a string enum count as str; members of any other enum have no column type.\n\n"
            "How to fix: give every value of the Literal the same one of those types, or declare the column as str and return text."
        )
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


def _column(
    name: str, *, role: str, produced_by: object = None, content_key: bool = False, python_type: object = str, stored: bool = True
) -> ColumnSpec:
    arrow_type = python_type_to_arrow(python_type) if stored else _arrow_type_or_none(python_type)
    return ColumnSpec(name, role=role, produced_by=produced_by, content_key=content_key, arrow_type=arrow_type, stored=stored)


def _arrow_type_or_none(python_type: object) -> pa.DataType | None:
    """The type a column would be stored as, ``None`` when no store could hold it: an excluded output may be of any type."""
    try:
        return python_type_to_arrow(python_type)
    except TypeError:
        return None


def _validate_column_name(name: str, context: str) -> None:
    if is_reserved_name(name):
        raise ValueError(
            f"{context} column name {name!r} is reserved for internal use. Reserved names: {', '.join(sorted(RESERVED_NAMES))} and {PROVENANCE_PREFIX}*"
        )


def _refuse_reserved_table_name(name: str, identity: str) -> None:
    lowered = name.lower()
    if not lowered.startswith(HISTORY_TABLE_PREFIX) and not lowered.endswith(RESERVED_TABLE_SUFFIXES):
        return
    raise GraphConfigError(
        f"HyperTable table name {name!r} is reserved.\n\n"
        f"A store keeps the history of its tables under names that start with {HISTORY_TABLE_PREFIX!r} "
        f"or end with {' or '.join(map(repr, RESERVED_TABLE_SUFFIXES))}, and this table resolves to one (identity {identity!r}).\n\n"
        "How to fix: give the root table another name= or the table another identity."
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
    excluded: Mapping[str, Collection[str]] | None = None,
) -> TableSpec:
    """Build the root ``TableSpec``: identity + source columns + derived columns + child tables.

    ``excluded`` names, by table, the derived columns and the mapped-item fields no row holds."""
    input_types = _input_types(graph)
    _validate_column_name(identity, "identity")
    root_columns = [_column(identity, role="identity")]
    hidden = excluded or {}
    child_specs = [_analyze_map_over(map_node, components, graph, map_over_nodes, hidden) for map_node in map_over_nodes]
    source_fan_outs = {spec.map_input for spec in child_specs if spec.from_source}

    for inp_name in sorted(input_names(graph.inputs.required)):
        if inp_name == identity or inp_name in source_fan_outs:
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
    for named, named_by in ((table_name, identity), *((spec.name, spec.identity) for spec in child_specs)):
        _refuse_reserved_table_name(named, named_by)
    # A child table is named after its child identity, so a fan-out that
    # resolves to the recipe journal's or the root table's name (#499), or two
    # that resolve to one name (#519), would write one physical table.
    fan_outs: dict[str, tuple[str, str]] = {}
    for map_node, spec in zip(map_over_nodes, child_specs, strict=True):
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
    child_map_inputs = {cs.map_input for cs in child_specs if cs.map_input}

    nodes_dict = graph.nodes if isinstance(graph.nodes, dict) else {}
    output_columns: dict[str, ColumnSpec] = {}
    for _name, n in nodes_dict.items():
        for out_name in n.data_outputs if hasattr(n, "data_outputs") else ():
            if out_name not in child_map_inputs:
                _validate_column_name(out_name, "derived")
                role = "answer" if getattr(n, "is_interrupt", False) else "derived"
                python_type = n.get_output_type(out_name) if role == "answer" else _output_type(n, out_name)
                is_stored = out_name not in hidden.get(table_name, ())
                column = _column(out_name, role=role, produced_by=n, python_type=python_type or str, stored=is_stored)
                existing = output_columns.get(out_name)
                if existing is None:
                    output_columns[out_name] = column
                    root_columns.append(column)
                else:
                    producers = existing.produced_by if isinstance(existing.produced_by, tuple) else (existing.produced_by,)
                    merged = dataclasses.replace(existing, produced_by=(*producers, n))
                    output_columns[out_name] = merged
                    root_columns[root_columns.index(existing)] = merged

    derived_cols = [c for c in root_columns if c.role in ("derived", "answer")]
    prov_cols = [_column(f"{PROVENANCE_PREFIX}{c.name}", role="internal") for c in derived_cols]
    # One boundary provenance column per map_over input: the recipe hash (+ distinct child-identity count)
    # of the node producing the mapped items, or the fingerprint of the items when the row brings them.
    # Child specs over one input share it; the dict of items is never stored.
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


def table_fan_outs(graph: Graph, identity: str) -> list[GraphNode]:
    """The graph's own ``map_over`` steps, one per child table; one that cannot make a child table is refused.

    Each maps over a dict that another step returns, or over one that no step returns and each row brings.
    """
    fan_outs: list[GraphNode] = []
    map_inputs: list[str] = []
    for node in graph.nodes.values():
        if not isinstance(node, GraphNode) or (config := node.map_execution_config) is None:
            continue
        over = ", ".join(repr(name) for name in config.params)
        if len(config.params) > 1:
            raise GraphConfigError(
                f"HyperTable cannot make one child table from map_over({over}) on step {node.name!r}.\n\n"
                "A child table has one row for each key of one dict, so it maps over one name.\n\n"
                "How to fix: return one dict whose items hold the fields of both, and map over that name."
            )
        if not config.identity:
            raise GraphConfigError(
                f"HyperTable needs identity= in map_over({over}) on step {node.name!r}.\n\n"
                "Each mapped item becomes a child row, and nothing says which column names that row.\n\n"
                f'How to fix: pass it, e.g. map_over({over}, identity="item_id"), and return a dict of item_id to item for {over}. '
                "To store only what a later step makes of the mapped results, put the map and that step in one Graph and add it with as_node()."
            )
        fan_outs.append(node)
        map_inputs.extend(config.params)
    returned = {name for node in graph.nodes.values() if node not in fan_outs for name in node.data_outputs}
    for node, name in zip(fan_outs, map_inputs, strict=True):
        if name in returned:
            continue
        made_by = next((other.name for other in graph.nodes.values() if name in other.outputs), None)
        if made_by is not None:
            reason = (
                f"Only step {made_by!r} makes {name!r}, and not as a value of this table's row. "
                "A step inside another map_over runs once per child row, so its result belongs to that child table."
            )
        elif name == identity:
            reason = f"{name!r} is the identity of the table's own rows, which is one value and not a dict of items."
        elif name in graph.inputs.bound:
            reason = f"{name!r} is bound on the graph: one value for every row, and not a dict that each row brings."
        else:
            _validate_column_name(name, "map_over")
            continue
        raise GraphConfigError(
            f"HyperTable cannot fill the child table of map_over({name!r}) on step {node.name!r}.\n\n"
            f"{reason}\n\n"
            "How to fix: map over a name that a step returns as a dict of child identity to item, "
            "or over a name of its own, and pass that dict with each row."
        )
    return fan_outs


def _analyze_map_over(
    map_node: GraphNode,
    components: Mapping[str, object],
    graph: Graph,
    fan_outs: Collection[GraphNode],
    excluded: Mapping[str, Collection[str]],
) -> TableSpec:
    config = map_node.map_execution_config
    if config is None or config.identity is None:
        raise RuntimeError(f"step {map_node.name!r} reached table analysis without map_over(..., identity=...)")
    identity = config.identity
    table_name = identity.replace("_id", "")
    (map_input,) = config.params
    inner_graph = map_node.graph
    from_source = all(map_input not in node.data_outputs for node in graph.nodes.values())
    key_type = _source_key_type(graph, map_input, fan_outs) if from_source else _child_key_type(graph, map_input)

    child_columns = [_column(identity, role="identity", python_type=key_type), _column(PARENT_LINK_COLUMN, role="parent_link")]

    if inner_graph:
        hidden = excluded.get(table_name, ())
        input_types = _input_types(inner_graph)
        component_names = set(components.keys())
        inner_all = input_names(inner_graph.inputs.required) | input_names(inner_graph.inputs.optional)
        # A name the child graph binds (at any depth) is recipe, so nothing can
        # ever write a value into a column for it. ``optional`` stays in the set:
        # a child input with a DEFAULT is fed from the item dict and is a real
        # column. Only the bound names drop out.
        bound = graph_bound_names(inner_graph)
        for inp_name in sorted(inner_all):
            if inp_name != identity and inp_name not in component_names and inp_name not in bound:
                python_type = input_types.get(inp_name, str)
                child_columns.append(_column(inp_name, role="source", content_key=True, python_type=python_type, stored=inp_name not in hidden))
        nodes_dict = inner_graph.nodes if isinstance(inner_graph.nodes, dict) else {}
        for _name, n in nodes_dict.items():
            for out_name in n.data_outputs if hasattr(n, "data_outputs") else []:
                _validate_column_name(out_name, "derived")
                is_stored = out_name not in hidden
                child_columns.append(_column(out_name, role="derived", produced_by=n, python_type=_output_type(n, out_name), stored=is_stored))
        stamped_cols = [c for c in child_columns if c.role == "derived" or (c.content_key and not c.stored)]
        unread = sorted(set(hidden) - {c.name for c in child_columns})
        child_columns.extend(_column(field_name, role="source", stored=False) for field_name in unread)
        child_columns.extend(_column(f"{PROVENANCE_PREFIX}{c.name}", role="internal") for c in stamped_cols)
        # Child rows stamp their own child-graph recipe (scoped, like the
        # child fingerprint), so the column exists exactly when a recipe does.
        child_columns.append(_column(RECIPE_COLUMN, role="internal"))

    child_columns.extend(_internal_columns())

    lineage = tuple((getattr(map_node, "_map_config", None) or {}).get("lineage") or ())
    held = {identity, *item_schema_fields(config.schema), *(column.name for column in child_columns if column.role == "source")}
    if unknown := [name for name in lineage if name not in held]:
        raise GraphConfigError(
            "map_over(lineage=...) names fields the child rows do not hold.\n\n"
            f"Unknown: {', '.join(unknown)}\n\n"
            "How to fix: name the identity or source fields of the mapped items (the child graph's inputs, or their schema's fields)."
        )
    return TableSpec(
        name=table_name,
        identity=identity,
        columns=child_columns,
        parent_link=PARENT_LINK_COLUMN,
        child_graph=inner_graph,
        map_input=map_input,
        lineage=lineage,
        key_type=key_type,
        from_source=from_source,
        mapped_by=map_node.name,
    )
