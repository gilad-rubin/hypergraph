"""The single effect yielded by HyperTable write plans."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, get_args, get_origin

from pydantic import TypeAdapter, ValidationError

from hypergraph.materialization._schema import bare_type, is_record, record_fields, record_input_types

_Predicate = tuple[tuple[str, str, Any], ...]


@lru_cache(maxsize=256)
def _adapter(tp: Any) -> TypeAdapter[Any]:
    return TypeAdapter(tp)


def _holds_dict(value: Any) -> bool:
    return isinstance(value, dict) or (isinstance(value, list) and any(_holds_dict(item) for item in value))


def _constructor_data(value: Any, hint: Any) -> Any:
    """Stored plain data as its declared type's constructor takes it.

    A stored ``None`` in a field that cannot be ``None`` was absent when it was written, so it is left out again.
    """
    tp, _ = bare_type(hint)
    if isinstance(value, list) and get_origin(tp) is list:
        return [_constructor_data(item, get_args(tp)[0]) for item in value]
    if not isinstance(value, dict) or not is_record(tp):
        return value
    fields = record_fields(tp, init_only=True)
    return {
        name: _constructor_data(value[name], field)
        for name, field in fields.items()
        if name in value and (value[name] is not None or bare_type(field)[1])
    }


def _restore(name: str, value: Any, hint: Any) -> Any:
    """Stored plain data as the model or dataclass its node declares."""
    tp, _ = bare_type(hint)
    try:
        return _adapter(tp).validate_python(_constructor_data(value, hint), strict=False, by_alias=False, by_name=True)
    except ValidationError as refused:
        raise ValueError(
            f"HyperTable input {name!r} does not fit the type its node declares.\n\n"
            f"{refused}\n\n"
            f"How to fix: give {name!r} values that fit the type, or give a field the stored rows lack a default."
        ) from refused


@dataclass(frozen=True, slots=True)
class RunGraph:
    """Execute a graph with inputs through the table's configured runner.

    ``degrade`` asks the driver for ``error_handling="continue"``: a failing
    node then settles as a FAILED result carrying the values the other nodes
    produced, instead of raising, so the write plan can keep the columns that
    succeeded. Left off, the run raises exactly as before.
    """

    graph: Any
    inputs: Mapping[str, Any]
    degrade: bool = False

    def input_values(self) -> dict[str, Any]:
        """The run's inputs, a stored dict or list of them back as the model or dataclass its node declares."""
        values = dict(self.inputs)
        plain = [name for name, value in values.items() if _holds_dict(value)]
        if plain:
            declared = record_input_types(self.graph)
            values.update({name: _restore(name, values[name], declared[name]) for name in plain if name in declared})
        return values


@dataclass(frozen=True, slots=True)
class RunOperations:
    """Drive independent child-page write plans under one bounded window."""

    operations: tuple[WriteOperation, ...]
    max_concurrency: int


WriteAction = RunGraph | RunOperations
WriteOperation = Generator[WriteAction, Any, Any]
