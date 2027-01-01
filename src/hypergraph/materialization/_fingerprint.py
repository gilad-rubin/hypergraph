"""Content fingerprinting and provenance for HyperTable rows.

A row's fingerprint is ``hash(source-input values + node definition hashes +
component config hashes + bound plain-value payloads)``. Bound non-component
plain values (a scalar such as a segmentation mode) are recipe: they
parameterize derivation exactly like a component config, so they participate
in fingerprints and per-column provenance. When any of those change, the row
re-derives on the next insert/sync; otherwise it is skipped.

Bound values count at EVERY depth. A value bound on a graph mounted as a
``GraphNode`` — a per-page profile prompt, a child table's recipe — reaches no
graph-level hash of its own (``Graph.definition_hash`` excludes bindings by
design) but the run path honors it, so identity has to see it or a profile edit
silently skips instead of re-deriving.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import math
import re
import secrets
import sys
import warnings
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, cast
from uuid import UUID

from pydantic import BaseModel

from hypergraph._utils import component_settings_payload, hash_definition, is_function
from hypergraph.materialization._schema import node_func
from hypergraph.materialization._table_store import _plain

if TYPE_CHECKING:
    import numpy as np
    import pyarrow as pa


def compute_definition_hash(fn: Any) -> str:
    """Hash the definition of a derive node: a node's own hash, or ``hash_definition``.

    A column producer may be a subgraph (a GraphNode — e.g. a validation cycle
    wrapped as one node): it has no single source function, but its
    ``definition_hash`` already covers the inner graph's node code plus the
    boundary projection, so that is the code-sensitive basis here. Everything
    else delegates to :func:`hypergraph._utils.hash_definition`, the repo's one
    definition-identity function: a bound method of a configured instance mixes
    the instance's state into the hash (two differently-configured components
    are different recipes), and a dynamically-created function with no
    retrievable source hashes its bytecode instead of a per-process repr.

    A non-callable that carries no ``definition_hash`` has no definition to
    hash — silently hashing its repr would differ in every process, so it is
    rejected loudly instead.
    """
    node_hash = getattr(fn, "definition_hash", None)
    if isinstance(node_hash, str) and node_hash:
        return node_hash
    if not callable(fn):
        raise TypeError(
            f"Cannot fingerprint {type(fn).__name__}: expected a node exposing "
            "definition_hash or a callable definition (recipe payload strings "
            "hash via compute_payload_hash)"
        )
    return hash_definition(fn)


def compute_node_definition_hash(node: Any) -> str:
    """Recipe identity of a producing node: its construction-time ``definition_hash``.

    Every function-carrying node captures ``hash_definition(func)`` when it is
    built (``FunctionNode``, gates, interrupts; a ``GraphNode``'s hash covers
    its inner graph), so the node's own hash is the stable identity. Hashing
    the LIVE callable instead would re-capture mutable instance state — a
    counter, a cache, a client — on every computation and drift the recipe run
    over run. A node exposing only a raw callable falls back to that callable;
    anything else must be a definition in its own right or is rejected by
    ``compute_definition_hash``.
    """
    node_hash = getattr(node, "definition_hash", None)
    if isinstance(node_hash, str) and node_hash:
        return node_hash
    func = node_func(node)
    if func is not None:
        return compute_definition_hash(func)
    return compute_definition_hash(node)


def compute_payload_hash(payload: str) -> str:
    """Content hash of a recipe payload string (a config repr or bound-value text).

    Journal keys for non-callable recipe text: a payload is data, not a
    function definition, so it hashes by content.
    """
    return hashlib.sha256(payload.encode()).hexdigest()


def combine_recipe_fingerprints(fingerprints: Iterable[str]) -> str:
    """One recipe identity for a column with several producers (a routed union).

    The hash of the SORTED per-producer recipe fingerprints — order-free, so
    graph insertion order does not matter, and a code or config change in ANY
    branch flips the combined recipe.
    """
    payload = json.dumps(sorted(fingerprints))
    return hashlib.sha256(payload.encode()).hexdigest()


def nested_bound_payloads(node: Any) -> list[str]:
    """Recipe payloads for values bound INSIDE a node's nested graph, recursively.

    ``Graph._compute_definition_hash`` deliberately excludes bindings ("runtime
    values, not structure"), so a ``GraphNode``'s ``definition_hash`` moves when
    you bind-vs-not-bind a name but never when the bound VALUE changes. For a
    HyperTable those values ARE recipe — they parameterize derivation exactly
    like a root binding, and the run path already honors them — so identity has
    to see them too.

    Payload rules are the root's rules, unchanged at every depth: the settings a
    component reports first, then a stable plain value, and an object with
    neither stays excluded (never a repr hash). Inner nodes are
    name-qualified so two sibling subgraphs cannot swap values unnoticed.
    Returns ``[]`` for every node that wraps no graph.

    One graph owns a binding, so two graphs that bind one name bind it at two
    addresses: both values run, and both are recipe.
    """
    return graph_bound_payloads(getattr(node, "graph", None))


def graph_bound_payloads(graph: Any) -> list[str]:
    """Every bound-value payload a graph carries, the graphs nested in it included.

    Same payload rules and name-qualification as :func:`nested_bound_payloads`,
    entered from a graph instead of from the node that wraps it — the shape a
    mounted child graph arrives in.
    """
    if graph is None or not hasattr(graph, "iter_nodes"):
        return []
    own = getattr(graph, "_bound", None) or {}
    payloads = [f"{name}={payload}" for name, payload in sorted(_component_config_hashes(own).items())]
    for inner in graph.iter_nodes():
        payloads.extend(f"{inner.name}/{part}" for part in nested_bound_payloads(inner))
    return payloads


def compute_node_recipe_hash(node: Any) -> str:
    """A node's recipe identity: its definition hash plus any nested bindings.

    Identical to :func:`compute_node_definition_hash` for every node that wraps
    no graph, and for a ``GraphNode`` whose inner graphs bind nothing hashable —
    so stored stamps only move for the recipes that actually had the hole.
    """
    definition_hash = compute_node_definition_hash(node)
    payloads = nested_bound_payloads(node)
    if not payloads:
        return definition_hash
    return hashlib.sha256("|".join([definition_hash, *sorted(payloads)]).encode()).hexdigest()


def _node_definition_hashes(graph: Any) -> list[str]:
    if graph is None:
        return []
    return [compute_node_recipe_hash(n) for n in graph.iter_nodes()]


def recipe_component_hashes(
    graph: Any,
    components: dict[str, Any],
    valid_inputs: set[str] | None = None,
) -> dict[str, str]:
    """The component slot for a graph's recipe.

    A graph mounted as a child carries the ``bind(...)`` values it was built
    with, and only the ROOT graph's bindings ever reach ``components``. A name
    both hold is bound at two addresses, so the graph's own value is the one it
    runs, as in ``Provenance.bind_child_components``. For a root table the
    components ARE the graph's bindings, so the merge is a no-op there.
    """
    merged = {**components, **(getattr(graph, "_bound", None) or {})}
    if valid_inputs is not None:
        merged = {name: value for name, value in merged.items() if name in valid_inputs}
    return _component_config_hashes(merged)


def _plain_value_payload(value: Any) -> str | None:
    """A stable hash payload for a bound plain-data value, or None when the value
    is an object whose repr is not stable across processes (those are excluded,
    exactly as a component without a config always was)."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return f"{type(value).__name__}:{value!r}"
    if isinstance(value, (list, tuple)):
        parts = [_plain_value_payload(item) for item in value]
        if any(part is None for part in parts):
            return None
        return f"{type(value).__name__}:[{','.join(parts)}]"  # type: ignore[arg-type]
    if isinstance(value, dict):
        parts = []
        for key in sorted(value, key=str):
            part = _plain_value_payload(value[key])
            if part is None:
                return None
            parts.append(f"{key!s}={part}")
        return f"dict:{{{','.join(parts)}}}"  # type: ignore[arg-type]
    return None


def _bound_values(graph: Any) -> Iterator[tuple[str, Any]]:
    """Every value bound in ``graph`` or a graph nested in it, outermost bind first."""
    if graph is None or not hasattr(graph, "iter_nodes"):
        return
    yield from (getattr(graph, "_bound", None) or {}).items()
    for inner in graph.iter_nodes():
        yield from _bound_values(getattr(inner, "graph", None))


def warn_on_unreported_settings(graph: Any, *, stacklevel: int) -> None:
    """Warn for each bound component this graph's recipe fingerprint cannot see."""
    for name, value in _bound_values(graph):
        if is_function(value) or component_settings_payload(value) is not None or _plain_value_payload(value) is not None:
            continue
        kind = type(value).__name__
        warnings.warn(
            f"Bound component {name!r} ({kind}) does not report its settings, so the table cannot tell when they change: "
            f"rows derived with the old settings will read as up to date.\n\n"
            f"How to fix: define cache_key() on {kind}, returning the settings that shape its output. "
            f"For a list or dict of components, bind one object that holds them and defines cache_key().",
            UserWarning,
            stacklevel=stacklevel + 1,
        )


def _component_config_hashes(components: dict[str, Any], valid_inputs: set[str] | None = None) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for name, comp in components.items():
        if valid_inputs is not None and name not in valid_inputs:
            continue
        settings = component_settings_payload(comp)
        if settings is not None:
            hashes[name] = settings
            continue
        # A bound non-component plain value (a scalar such as segment_semantics,
        # or a plain list/dict of scalars) parameterizes derivation the same way
        # a component config does — it is recipe by definition. Fold its value
        # in so changing it stales exactly the columns whose nodes consume it.
        # An object with no identity hook and no stable value payload stays
        # excluded; as_table() and attach() warn about it.
        plain = _plain_value_payload(comp)
        if plain is not None:
            hashes[name] = plain
    return hashes


def _fingerprint(inputs: dict[str, Any], node_hashes: list[str], component_hashes: dict[str, str]) -> str:
    payload = json.dumps(
        {
            "inputs": {k: f"{type(v).__name__}:{v}" for k, v in sorted(inputs.items())},
            "nodes": sorted(node_hashes),
            "components": component_hashes,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def compute_row_fingerprint(
    graph: Any,
    components: dict[str, Any],
    graph_inputs: dict[str, Any],
    mounted_payloads: Iterable[str] = (),
) -> str:
    """Fingerprint a root row from its source inputs, node code, and component configs.

    ``mounted_payloads`` carries the bound-value payloads of graphs mounted as
    CHILD tables. A ``map_over`` GraphNode is lifted out of the root graph at
    analysis time, so without them a value bound on the child graph is invisible
    here and ``sync()`` skips the very row whose children need re-deriving.
    """
    return _fingerprint(
        graph_inputs,
        [*_node_definition_hashes(graph), *mounted_payloads],
        recipe_component_hashes(graph, components),
    )


def compute_child_fingerprint(
    child_graph: Any,
    components: dict[str, Any],
    child_inputs: dict[str, Any],
    mounted_payloads: Iterable[str] = (),
) -> str:
    """Fingerprint a child row, scoped to the child graph (only its components count).

    ``mounted_payloads`` mirrors ``compute_row_fingerprint``'s: a middle grain
    carries its OWN grandchildren's bound-value payloads, so a grandchild recipe
    change is visible at the grain that gates it and not only at the root.
    """
    valid_inputs = set(child_graph.inputs.all) if child_graph is not None and hasattr(child_graph.inputs, "all") else set()
    return _fingerprint(
        child_inputs,
        [*_node_definition_hashes(child_graph), *mounted_payloads],
        recipe_component_hashes(child_graph, components, valid_inputs),
    )


def compute_recipe_fingerprint(node_fn: Any, component_hashes: dict[str, str]) -> str:
    """Recipe identity for a column's producing node: hash(node code + consumed component configs).

    Unlike ``compute_column_provenance`` this excludes input values — it names
    HOW a column is derived, not what it was derived from. A named index records
    it so a rebound component (e.g. a different embedder) flips the index stale.
    """
    payload = json.dumps(
        {
            "node": compute_node_recipe_hash(node_fn),
            "components": component_hashes,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def compute_table_recipe_fingerprint(
    graph: Any,
    components: dict[str, Any],
    valid_inputs: set[str] | None = None,
    mounted_payloads: Iterable[str] = (),
) -> str:
    """Recipe-only identity for a whole table's derivation: NO input values.

    The per-row stamp (``_recipe_fingerprint``) written at derive time: the
    same payload composition as ``compute_row_fingerprint`` — node definition
    hashes + component config / bound plain-value hashes — with the inputs
    slot deliberately empty, so every row derived under one recipe carries
    the SAME stamp and "does this row match today's recipe" is a stored-column
    comparison. Root tables pass no ``valid_inputs`` (mirroring
    ``compute_row_fingerprint``'s unscoped component set); child tables scope
    to the child graph's inputs (mirroring ``compute_child_fingerprint``).
    ``mounted_payloads`` mirrors ``compute_row_fingerprint``'s.
    """
    return _fingerprint(
        {},
        [*_node_definition_hashes(graph), *mounted_payloads],
        recipe_component_hashes(graph, components, valid_inputs),
    )


def _plain_data(value: Any) -> Any:
    """``value`` as the plain data a store keeps of it: a model's JSON fields, a dataclass's fields, through lists and dicts."""
    if hasattr(value, "model_dump"):
        return _plain_data(value.model_dump(mode="json"))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _plain_data(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {str(key): _plain_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_data(item) for item in value]
    return value


def _is_structured(value: Any) -> bool:
    if isinstance(value, dict) or hasattr(value, "model_dump"):
        return True
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return True
    return isinstance(value, (list, tuple)) and any(_is_structured(item) for item in value)


def record_data(value: Any, arrow_type: Any) -> Any:
    """``value`` as the plain data a declared record column keeps: its declared fields, whatever serializer it has."""
    import pyarrow as pa

    if value is None:
        return None
    if pa.types.is_list(arrow_type) and isinstance(value, (list, tuple)):
        return [record_data(item, arrow_type.value_type) for item in value]
    if pa.types.is_struct(arrow_type) and _is_structured(value) and not isinstance(value, (list, tuple)):
        held = {field.name: value.get(field.name) if isinstance(value, dict) else getattr(value, field.name) for field in arrow_type}
        return {field.name: record_data(held[field.name], field.type) for field in arrow_type}
    if pa.types.is_floating(arrow_type) and type(value) is int:
        return float(value)
    return value


def recorded_values(values: Mapping[str, Any], records: Mapping[str, Any]) -> dict[str, Any]:
    """``values`` with each declared record column's value as the plain data the column keeps."""
    return {name: record_data(value, records[name]) if name in records else value for name, value in values.items()}


def _provenance_input(value: Any) -> str:
    """One input value as a column provenance reads it.

    A structured value (a model, a dataclass, a dict, a list holding one)
    reads as its plain data with sorted keys: a node's fresh output is a model,
    the same value read back from a store that keeps its plain data is a dict,
    and both must read alike, or a node downstream of a reused structured
    column is never fresh. Every other value reads as it always did.
    """
    if _is_structured(value):
        return "data:" + json.dumps(_plain_data(value), sort_keys=True, default=str)
    return f"{type(value).__name__}:{value}"


def compute_column_provenance(
    node_fn: Any,
    inputs: dict[str, Any],
    component_hashes: dict[str, str],
) -> str:
    """Per-column provenance: hash(producing node's code + its direct input values + consumed component configs).

    Direct inputs are themselves stored columns, so transitivity is value-based:
    an upstream change that yields the same value stops the cascade here. A
    structured input is read as its plain data (``_provenance_input``).
    """
    payload = json.dumps(
        {
            "node": compute_node_recipe_hash(node_fn),
            "inputs": {k: _provenance_input(v) for k, v in sorted(inputs.items())},
            "components": component_hashes,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def child_key_order(key: object) -> tuple[int, str]:
    """The sort key of a child identity: whole numbers by size, text by character. The identities of one table have one type."""
    return (key, "") if isinstance(key, int) else (0, str(key))


def compute_fan_out_fingerprint(items: Mapping[object, Mapping[str, object]], stored: Collection[str]) -> str:
    """Content identity of a dict a row brings, then what its child rows cannot tell: each key's place in sorted order
    (empty when they are sorted), the item fields that are not ``stored``, and by key the fields given as null, if any."""
    contents = {str(key): compute_payload_hash(_provenance_input(dict(fields))) for key, fields in items.items()}
    places = {key: place for place, key in enumerate(sorted(items, key=child_key_order))}
    order = [places[key] for key in items]
    unstored = sorted({name for fields in items.values() for name in fields} - set(stored))
    null_fields = {
        str(key): names
        for key, fields in items.items()
        if (names := sorted(name for name, value in fields.items() if value is None or (isinstance(value, float) and math.isnan(value))))
    }
    content = compute_payload_hash(json.dumps(contents, sort_keys=True))
    beside = [[] if order == sorted(order) else order, unstored, *([null_fields] if null_fields else [])]
    return f"{content}:{json.dumps(beside, sort_keys=True)}"


def as_stored(value: object, arrow_type: pa.DataType | None) -> object:
    """``value`` at the column's declared type, as a LanceDB reader sees it: a vector reads back in fewer digits.
    A value the type cannot hold stays as it is."""
    import pyarrow as pa

    value = _plain(value)
    if value is None or arrow_type is None:
        return value
    value = record_data(value, arrow_type)
    try:
        return pa.array([value], type=arrow_type).to_pylist()[0]
    except (pa.ArrowException, TypeError, ValueError):
        return value


DigestKind = Literal["value", "none", "null", "opaque", "skipped", "omitted", "unknown"]


@dataclass(frozen=True, slots=True)
class ValueDigest:
    """What a row keeps of a value it does not store. ``none``: it was ``None``. ``null``: its steps read a NULL of the store,
    which can stand for ``None``, NaN or a field left out. ``skipped``: a gate turned its step off. ``omitted``: the mapped
    item left the field out. ``opaque``: no two can be compared. ``unknown``: never stored."""

    kind: DigestKind
    fingerprint: str

    def __str__(self) -> str:
        return f"u1.{self.kind}.{self.fingerprint}"


NONE_DIGEST = ValueDigest("none", compute_payload_hash("none"))
NULL_DIGEST = ValueDigest("null", compute_payload_hash("null"))
SKIPPED_DIGEST = ValueDigest("skipped", "0" * 64)
OMITTED_DIGEST = ValueDigest("omitted", compute_payload_hash("omitted"))
UNKNOWN_DIGEST = ValueDigest("unknown", "0" * 64)
_FIXED_DIGESTS = {digest.kind: digest for digest in (NONE_DIGEST, NULL_DIGEST, SKIPPED_DIGEST, OMITTED_DIGEST)}
_DIGEST_STAMP = re.compile(r"u1\.([0-9a-f]{64})\.(value|none|null|opaque|skipped|omitted)\.([0-9a-f]{64})")


@dataclass(frozen=True, slots=True)
class ColumnStamp:
    """A stored ``_provenance_<column>`` cell: the column's provenance and, when its readers hashed one, its value's digest."""

    provenance: str
    digest: ValueDigest | None = None

    @classmethod
    def parse(cls, stamp: object) -> ColumnStamp | None:
        """``None`` for a missing stamp. Any text but ``u1.<provenance>.<kind>.<fingerprint>`` is a provenance alone."""
        if not isinstance(stamp, str) or not stamp:
            return None
        found = _DIGEST_STAMP.fullmatch(stamp)
        if found is None:
            return cls(stamp)
        digest = ValueDigest(cast(DigestKind, found[2]), found[3])
        return cls(found[1], digest) if _FIXED_DIGESTS.get(digest.kind, digest) == digest else cls(stamp)

    def __str__(self) -> str:
        return self.provenance if self.digest is None else f"u1.{self.provenance}.{self.digest.kind}.{self.digest.fingerprint}"


def digest_value(value: object) -> ValueDigest:
    """The digest of what a step returned: of its type and content, never of its ``repr``."""
    if value is None:
        return NONE_DIGEST
    content = hashlib.sha256()
    try:
        _add_content(content.update, value, ())
    except Exception:
        return ValueDigest("opaque", secrets.token_hex(32))
    return ValueDigest("value", content.hexdigest())


def is_same_value(value: object, recorded: ValueDigest, arrow_type: pa.DataType | None) -> bool:
    """Whether a value made again is the one ``recorded`` was taken of. Nothing tells it of a type that cannot be compared."""
    return digest_again(value, recorded, arrow_type) == recorded


def digest_again(value: object, recorded: ValueDigest, arrow_type: pa.DataType | None) -> ValueDigest:
    """The digest of a value made again: ``recorded`` when it is the same value, or what a store gives back of it.
    A row that stored the column before keeps the digest of that form: a model as a dict, a vector in fewer digits."""
    digest = digest_value(value)
    if digest == NONE_DIGEST and recorded == NULL_DIGEST:
        return recorded
    if digest == recorded or digest.kind != "value" or recorded.kind != "value":
        return digest
    forms: list[object] = []
    with contextlib.suppress(Exception):
        forms.append(_plain_data(_plain(value)))
    with contextlib.suppress(Exception):
        forms.append(as_stored(value, arrow_type))
    return recorded if any(digest_value(form) == recorded for form in forms) else digest


_AddBytes = Callable[[bytes], None]
_SCALAR_TYPES = (
    *(bool, int, float, complex, str, bytes, bytearray, memoryview, Decimal, Fraction, UUID, PurePath, range),
    *(datetime.datetime, datetime.date, datetime.time, datetime.timedelta),
)
_CONTAINER_TYPES = (list, tuple, set, frozenset, dict)


def _add_part(add: _AddBytes, label: str, data: bytes) -> None:
    add(f"{label}:{len(data)}:".encode())
    add(data)


def _content_hash(value: object, inside: tuple[int, ...]) -> bytes:
    content = hashlib.sha256()
    _add_content(content.update, value, inside)
    return content.digest()


def _add_content(add: _AddBytes, value: object, inside: tuple[int, ...]) -> None:
    """Feed ``value`` to a hash, each part behind its type and length, so two values that differ never read alike.
    ``TypeError`` when it holds something whose content cannot be read. ``inside`` are the values it is part of."""
    if id(value) in inside:
        raise TypeError("the value contains itself")
    within = (*inside, id(value))
    if value is None:
        _add_part(add, "none", b"")
    elif _is_numpy(value):
        _add_numpy(add, value, within)
    elif isinstance(value, Enum):
        _add_part(add, "enum", type(value).__qualname__.encode())
        _add_content(add, value.value, within)
    elif isinstance(value, BaseModel):
        fields = {name: getattr(value, name) for name in type(value).model_fields}
        _add_record(add, type(value), {**fields, **(value.model_extra or {})}, within)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        _add_record(add, type(value), {item.name: getattr(value, item.name) for item in dataclasses.fields(value)}, within)
    elif isinstance(value, _SCALAR_TYPES):
        _add_subclass(add, value, _SCALAR_TYPES)
        _add_part(add, *_scalar_content(value))
    elif isinstance(value, _CONTAINER_TYPES):
        _add_subclass(add, value, _CONTAINER_TYPES)
        _add_items(add, value, within)
    else:
        raise TypeError(f"{type(value).__name__} has no content to compare")


def _add_items(add: _AddBytes, value: list | tuple | set | frozenset | dict, within: tuple[int, ...]) -> None:
    if isinstance(value, dict):
        entries = sorted(_content_hash(key, within) + _content_hash(item, within) for key, item in value.items())
        _add_part(add, "dict", b"".join(entries))
    elif isinstance(value, (set, frozenset)):
        _add_part(add, "set", b"".join(sorted(_content_hash(item, within) for item in value)))
    else:
        _add_part(add, "list" if isinstance(value, list) else "tuple", str(len(value)).encode())
        for item in value:
            _add_content(add, item, within)


def _add_subclass(add: _AddBytes, value: object, known: tuple[type, ...]) -> None:
    """A subclass counts as a type of its own, and cannot be compared when it holds attributes beside its content."""
    if type(value) in known or isinstance(value, PurePath):
        return
    if getattr(value, "__dict__", None):
        raise TypeError(f"{type(value).__name__} holds attributes beside its content")
    _add_part(add, "class", type(value).__qualname__.encode())


def _add_record(add: _AddBytes, kind: type, fields: Mapping[str, object], within: tuple[int, ...]) -> None:
    _add_part(add, "record", f"{kind.__qualname__} {len(fields)}".encode())
    for name, item in sorted(fields.items()):
        _add_part(add, "field", name.encode())
        _add_content(add, item, within)


def _scalar_content(value: object) -> tuple[str, bytes]:
    if isinstance(value, bool):
        return "bool", str(value).encode()
    if isinstance(value, int):
        return "int", hex(value).encode()
    if isinstance(value, float):
        return "float", float.hex(value).encode()
    if isinstance(value, str):
        return "str", str(value).encode("utf-8", "surrogatepass")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "bytes", bytes(value)
    if isinstance(value, (datetime.datetime, datetime.time)):
        return type(value).__name__, f"{value.isoformat()} {value.tzinfo} {value.fold}".encode()
    return type(value).__name__, str(value).encode()


def _is_numpy(value: object) -> TypeGuard[np.ndarray | np.generic]:
    if sys.modules.get("numpy") is None:
        return False
    import numpy as np

    return isinstance(value, (np.ndarray, np.generic))


def _add_numpy(add: _AddBytes, value: np.ndarray | np.generic, within: tuple[int, ...]) -> None:
    import numpy as np

    if value.dtype.fields is not None or (isinstance(value, np.ndarray) and type(value) is not np.ndarray):
        raise TypeError(f"{type(value).__name__} can hold bytes that are no content")
    _add_part(add, "array" if isinstance(value, np.ndarray) else "scalar", f"{value.dtype.str} {value.shape}".encode())
    if value.dtype.hasobject:
        _add_content(add, value.tolist(), within)
    else:
        _add_part(add, "data", value.tobytes())
