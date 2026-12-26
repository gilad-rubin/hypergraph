"""DefinitionId — the complete pinned identity of one served Definition.

Every durable submission pins the full typed identity
``DefinitionId(name, deployment_version, structural_hash)`` at accept time
(ADR 0007). Workers claim only submissions whose pinned identity they serve
exactly or via an explicit ``accepts=(DefinitionId(...), ...)`` declaration;
``structural_hash`` anchors fork compatibility checks.

The pinned hash is ``definition_struct_hash(graph)``, not the Graph's own
``structural_hash``: a graph modifier that changes WHAT RUNS is part of
Definition identity, because the worker executes the served object and
nothing else.
"""

from __future__ import annotations

import hashlib
import json
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from hypergraph._utils import _type_name, component_settings_payload
from hypergraph.graph.validation import _is_array_or_table, _values_equal

if TYPE_CHECKING:
    from hypergraph.graph import Graph


@dataclass(frozen=True)
class DefinitionId:
    """Complete pinned identity of a served Definition.

    Attributes:
        name: Definition (graph) name.
        deployment_version: Human-set deployment version pinned by
            ``serve(deployment_version=...)``.
        structural_hash: Graph topology/interface hash (code excluded) that
            anchors compatibility checks.
    """

    name: str
    deployment_version: str
    structural_hash: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict for storage."""
        return {
            "name": self.name,
            "deployment_version": self.deployment_version,
            "structural_hash": self.structural_hash,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DefinitionId:
        """Rebuild a DefinitionId from ``to_dict()`` output."""
        if not isinstance(data, dict):
            raise TypeError(f"DefinitionId.from_dict() expects a dict, got {type(data).__name__}.")
        try:
            name = data["name"]
            deployment_version = data["deployment_version"]
            structural_hash = data["structural_hash"]
        except KeyError as missing:
            raise ValueError(
                f"DefinitionId.from_dict() missing key {missing}; expected keys 'name', 'deployment_version', and 'structural_hash'."
            ) from None
        if not all(isinstance(value, str) for value in (name, deployment_version, structural_hash)):
            raise TypeError("DefinitionId 'name', 'deployment_version', and 'structural_hash' must be strings.")
        return cls(name=name, deployment_version=deployment_version, structural_hash=structural_hash)


def narrowing_description(graph: Graph) -> str:
    """Name the narrowing in the caller's own spelling, or ``""``.

    A chainable spelling — ``"select('cheap')"``,
    ``"select('cheap').with_entrypoint('costly')"`` — so a refusal can paste
    it straight after ``graph.`` and name a call site that exists.
    """
    parts = []
    if graph.selected is not None:
        parts.append("select(" + ", ".join(repr(name) for name in graph.selected) + ")")
    if graph.entrypoints_config is not None:
        parts.append("with_entrypoint(" + ", ".join(repr(name) for name in graph.entrypoints_config) + ")")
    return ".".join(parts)


def definition_struct_hash(graph: Graph) -> str:
    """The structural hash one Graph object pins as a Definition.

    ``Graph.structural_hash`` is topology and node interfaces alone, which is
    what fork compatibility needs: it must not move when a graph is narrowed
    for reading. But a Host resolves a submission by that hash and then runs
    the SERVED graph object, so a narrowed graph that hashed the same would
    silently run the unnarrowed Definition — the selection discarded without
    a word (#408).

    So a Definition folds the narrowing in: ``select()`` and
    ``with_entrypoint()`` change what runs, and a graph carrying either is a
    different Definition than its unnarrowed twin. A graph carrying neither
    hashes to ``graph.structural_hash`` byte for byte, so every stored
    submission keeps resolving.

    Both modifiers are order-insensitive in meaning — ``select("a", "b")``
    returns what ``select("b", "a")`` returns — so each is sorted before it
    is folded in, and a rebuild that spelled one in another order still
    resolves to the same Definition.
    """
    base = graph.structural_hash
    selected = graph.selected
    entrypoints = graph.entrypoints_config
    if selected is None and entrypoints is None:
        return base
    scope = json.dumps(
        {
            "selected": None if selected is None else sorted(selected),
            "entrypoints": None if entrypoints is None else sorted(entrypoints),
        },
        sort_keys=True,
    )
    return hashlib.sha256(f"{base}|{scope}".encode()).hexdigest()


def _same_bound_value(served: Any, offered: Any) -> bool | None:
    """Whether two bound values are one setup, or None when neither can tell.

    A rebuilt graph holds fresh live parts (a client, a store): objects that
    define neither equality nor an identity hook differ without disagreeing.
    """
    if _values_equal(served, offered):
        return True
    if type(served) is not type(offered):
        return False
    settings = component_settings_payload(served)
    if settings is not None:
        return settings == component_settings_payload(offered)
    if hasattr(served, "__code__"):
        return None if served.__code__ == offered.__code__ else False
    if isinstance(served, type):
        return None if _type_name(served) == _type_name(offered) else False
    if _compares_by_identity(served):
        return None
    if isinstance(served, Enum) or _is_array_or_table(served):
        return False
    mine, theirs = _parts(served), _parts(offered)
    if mine.keys() != theirs.keys():
        return None if any(_compares_by_identity(key) for key in (*mine, *theirs)) else False
    if not mine:
        return None if type(served).__hash__ is None else False
    verdicts = {_same_bound_value(value, theirs[name]) for name, value in mine.items()}
    return next((verdict for verdict in (False, None) if verdict in verdicts), True)


def _compares_by_identity(value: Any) -> bool:
    """Whether ``==`` only says two values are separate objects. An Enum member is its own value."""
    return type(value).__eq__ is object.__eq__ and not isinstance(value, Enum)


def _parts(value: Any) -> dict[Any, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (list, tuple)):
        return dict(enumerate(value))
    if isinstance(value, (set, frozenset)):
        return dict.fromkeys(value)
    return getattr(value, "__dict__", {})


def refuse_other_binds(served: Graph, offered: Graph, *, names: Iterable[str]) -> None:
    """Refuse ``offered`` when it binds ``names`` to a setup other than the served graph's.

    ``bind()`` is not part of Definition identity, so both graphs resolve to
    the served one, whose values are the ones that would run.
    """
    missing = object()
    mine, theirs = served.inputs.bound, offered.inputs.bound
    verdicts = {name: _same_bound_value(mine.get(name, missing), theirs.get(name, missing)) for name in sorted(names)}
    different = [name for name, same in verdicts.items() if same is False]
    if different:
        raise ValueError(
            f"Graph {offered.name!r} is already served with other bound values for: {', '.join(different)}. "
            f"Its runs would use the served values, not these.\n\n"
            f"How to fix: give each setup its own graph name, e.g. Graph(..., name='{offered.name}-b'). "
            f"When setups come from data, register one serve_builder() constructor that puts the setup in the name of each graph it builds."
        )
    unknown = [name for name, same in verdicts.items() if same is None]
    if unknown:
        warnings.warn(
            f"Graph {offered.name!r} is already served, and its bound {', '.join(unknown)} cannot be compared with the served one; "
            f"runs use the served object.\n\n"
            f"How to fix: define cache_key() on the bound component, returning the settings that shape its output, "
            f"or give each setup its own graph name.",
            UserWarning,
            stacklevel=3,
        )
