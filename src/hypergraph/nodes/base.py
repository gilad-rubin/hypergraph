"""Base classes for all node types."""

from __future__ import annotations

import copy
import functools
import hashlib
from abc import ABC
from typing import Any, TypeVar

from hypergraph.nodes._rename import RenameEntry, RenameError, get_next_batch_id

# Sentinel value auto-produced for emit outputs when a node runs.
_EMIT_SENTINEL = object()

# TypeVar for self-referential return types (Python 3.10 compatible)
_T = TypeVar("_T", bound="HyperNode")


def _validate_emit_wait_for(
    node_name: str,
    emit: tuple[str, ...],
    wait_for: tuple[str, ...],
    data_outputs: tuple[str, ...],
    inputs: tuple[str, ...],
) -> None:
    """Validate emit and wait_for don't overlap with outputs or inputs.

    Raises:
        ValueError: If emit names overlap with data output names
        ValueError: If wait_for names overlap with function parameter names
        ValueError: If emit and wait_for share names
    """
    emit_set = set(emit)
    data_set = set(data_outputs)
    input_set = set(inputs)

    overlap = emit_set & data_set
    if overlap:
        raise ValueError(
            f"Node '{node_name}': emit names overlap with output names: {sorted(overlap)}\n\n"
            f"  -> emit and output_name must be disjoint\n\n"
            f"How to fix: Use different names for emit and output_name"
        )

    overlap = set(wait_for) & input_set
    if overlap:
        raise ValueError(
            f"Node '{node_name}': wait_for names overlap with input parameters: {sorted(overlap)}\n\n"
            f"  -> wait_for names must not be function parameters\n"
            f"  -> wait_for is an ordering dependency, not a data input\n\n"
            f"How to fix: Use different names, or if ordering is implicit via\n"
            f"  data edges, remove the parameter from wait_for"
        )

    overlap = emit_set & set(wait_for)
    if overlap:
        raise ValueError(
            f"Node '{node_name}': emit and wait_for share names: {sorted(overlap)}\n\n"
            f"  -> A node cannot both emit and wait for the same signal\n\n"
            f"How to fix: Use different names for emit and wait_for"
        )


class HyperNode(ABC):
    """Abstract base class for all node types with shared rename functionality.

    Defines the minimal interface that all nodes share:
    - name: Public node name
    - inputs: Parent-facing input names or addresses
    - outputs: Parent-facing output names or addresses
    - _rename_history: Tracks renames for error messages

    Rename/configuration methods return new instances (immutable pattern).

    Universal capabilities (with sensible defaults):
    - definition_hash: Structural hash for caching/change detection
    - is_async: Whether async execution is required (default: False)
    - is_generator: Whether node yields multiple values (default: False)
    - cache: Whether results should be cached (default: False)
    - has_default_for(param): Check if input has a fallback value
    - get_default_for(param): Get fallback value for input
    - get_input_type(param): Get expected type for input
    - get_output_type(output): Get type of output

    Subclasses must set these attributes in __init__:
    - name: str
    - inputs: tuple[str, ...]
    - outputs: tuple[str, ...]
    - _rename_history: list[RenameEntry]  (typically starts as [])
    """

    # Type annotations for IDE support (set by subclass __init__)
    name: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    _rename_history: list[RenameEntry]

    def __new__(cls, *args, **kwargs):
        """Prevent direct instantiation of HyperNode."""
        if cls is HyperNode:
            raise TypeError("HyperNode cannot be instantiated directly")
        return super().__new__(cls)

    # === Universal Capabilities ===

    @property
    def definition_hash(self) -> str:
        """Structural hash for caching/change detection.

        Default implementation hashes class name + name + inputs + outputs.
        Subclasses may override for specialized hashing (e.g., function source).
        """
        content = f"{self.__class__.__name__}:{self.name}:{self.inputs}:{self.outputs}"
        return hashlib.sha256(content.encode()).hexdigest()

    @property
    def structural_signature(self) -> str:
        """Code-insensitive identity string used by ``Graph.structural_hash``.

        Joined from :meth:`_structural_signature_parts`. These bytes feed
        checkpoint resume-compatibility checks, so the layout is frozen:
        subclasses append parts via ``super()``, never reorder or reformat
        existing entries.
        """
        return "|".join(self._structural_signature_parts())

    def _structural_signature_parts(self) -> list[str]:
        """Ordered structural-signature fields every node contributes.

        Subclasses with extra declared interface (gate targets, nested-graph
        boundaries) extend the list returned by ``super()``.
        """
        return [
            type(self).__name__,
            self.name,
            ",".join(self.inputs),
            ",".join(self.outputs),
            ",".join(self.wait_for),
        ]

    @property
    def is_async(self) -> bool:
        """Does this node require async execution?

        Default: False. Override in subclasses that support async.
        """
        return False

    @property
    def is_generator(self) -> bool:
        """Does this node yield multiple values?

        Default: False. Override in subclasses that support generators.
        """
        return False

    @property
    def is_gate(self) -> bool:
        """Does this node route execution flow (gate)?

        Default: False. Override in GateNode.
        """
        return False

    @property
    def is_interrupt(self) -> bool:
        """Is this a pause point for human-in-the-loop?

        Default: False. Override in InterruptNode.
        """
        return False

    @property
    def cache(self) -> bool:
        """Should results be cached?

        Default: False. Override in subclasses that support caching.
        """
        return False

    @property
    def hide(self) -> bool:
        """Should this node be hidden from visualization?

        Default: False. Override in subclasses that support hiding.
        """
        return False

    @property
    def trace_io(self) -> bool | None:
        """Should this node's inputs/output be attached to its trace span?

        Tri-state: ``None`` means "not declared here", so the graph-level
        ``trace_io`` default decides. Default: ``None``. Override in
        subclasses that support payload capture.
        """
        return None

    @property
    def wait_for(self) -> tuple[str, ...]:
        """Ordering-only graph-scope addresses this node waits for.

        Default: empty tuple. Override in subclasses that support wait_for.
        """
        return ()

    @property
    def data_outputs(self) -> tuple[str, ...]:
        """Outputs that carry data (excludes emit-only outputs).

        Default: same as outputs. Override in subclasses that support emit.
        """
        return self.outputs

    @property
    def ephemeral_outputs(self) -> tuple[str, ...]:
        """The data outputs a HyperTable does not store. Empty here; nothing else in a run reads it."""
        return ()

    def has_default_for(self, param: str) -> bool:
        """Does this node have a fallback value for this input?

        Args:
            param: Input parameter name

        Returns:
            True if a default exists, False otherwise.
            Default implementation returns False.
        """
        return False

    def get_default_for(self, param: str) -> Any:
        """Get fallback value for an input parameter.

        Args:
            param: Input parameter name

        Returns:
            The default value.

        Raises:
            KeyError: If no default exists for this parameter.
            Default implementation always raises KeyError.
        """
        raise KeyError(f"No default for '{param}'")

    def has_signature_default_for(self, param: str) -> bool:
        """Check if a parameter has a default in the function signature.

        This only checks actual function signature defaults, NOT bound values
        from graph.bind(). Used for validation to check default consistency.

        Args:
            param: Input parameter name

        Returns:
            True if parameter has a signature default, False otherwise.
            Default implementation delegates to has_default_for().
        """
        return self.has_default_for(param)

    def get_signature_default_for(self, param: str) -> Any:
        """Get the signature default value for a parameter.

        Returns ONLY signature defaults, NOT bound values. Used for validation
        to compare actual default values across nodes.

        Args:
            param: Input parameter name

        Returns:
            The signature default value.

        Raises:
            KeyError: If no signature default exists for this parameter.
            Default implementation delegates to get_default_for().
        """
        return self.get_default_for(param)

    def get_input_type(self, param: str) -> type | None:
        """Get expected type for an input parameter.

        Args:
            param: Input parameter name

        Returns:
            The type annotation, or None if untyped.
            Default implementation returns None.
        """
        return None

    def get_output_type(self, output: str) -> type | None:
        """Get type of an output value.

        Args:
            output: Output value name

        Returns:
            The type annotation, or None if untyped.
            Default implementation returns None.
        """
        return None

    def map_inputs_to_params(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """Map renamed input names to original function parameter names.

        When a node's inputs are renamed (via rename_inputs or with_inputs),
        this method maps the current/renamed names back to the original
        parameter names expected by the underlying function.

        Args:
            inputs: Dict with current (potentially renamed) input names as keys

        Returns:
            Dict with original function parameter names as keys.
            Default implementation returns inputs unchanged.

        Override in subclasses that wrap functions with rename support.
        """
        return inputs

    # === NetworkX Representation ===

    @property
    def node_type(self) -> str:
        """Node type: "FUNCTION", "GRAPH", or "BRANCH".

        Default: "FUNCTION". Override in subclasses.
        """
        return "FUNCTION"

    @property
    def nested_graph(self) -> Any:
        """Returns the nested Graph if this node contains one, else None.

        Default: None. Override in GraphNode.
        """
        return None

    @property
    def nx_attrs(self) -> dict[str, Any]:
        """Flattened attributes for NetworkX graph representation.

        Returns dict with node_type, label, inputs, outputs, types, defaults.
        Subclasses may extend to add additional attributes.
        """
        return {
            "node_type": self.node_type,
            "label": self.name,
            "inputs": self.inputs,
            "outputs": self.outputs,
            "data_outputs": self.data_outputs,
            "wait_for": self.wait_for,
            "input_types": {p: self.get_input_type(p) for p in self.inputs},
            "output_types": {o: self.get_output_type(o) for o in self.outputs},
            "has_defaults": {p: self.has_default_for(p) for p in self.inputs},
            "hide": self.hide,
        }

    # === Public API ===

    def with_name(self: _T, name: str) -> _T:
        """Return new node with different name.

        Args:
            name: New node name

        Returns:
            New node instance with updated name
        """
        return self._with_renamed("name", {self.name: name})

    def rename_inputs(
        self: _T,
        mapping: dict[str, str] | None = None,
        /,
        **kwargs: str,
    ) -> _T:
        """Return new node with renamed inputs.

        Args:
            mapping: Optional dict {old_name: new_name}
            **kwargs: Additional renames as keyword args

        Returns:
            New node instance with updated inputs

        Raises:
            RenameError: If any old name not found in current inputs

        Note:
            The `/` makes mapping positional-only, allowing kwargs
            like `mapping="foo"` if your node has an input named "mapping".
        """
        combined = {**(mapping or {}), **kwargs}
        if not combined:
            return self._copy()
        return self._with_renamed("inputs", combined)

    def with_inputs(
        self: _T,
        mapping: dict[str, str] | None = None,
        /,
        **kwargs: str,
    ) -> _T:
        """Compatibility alias for rename_inputs()."""
        return self.rename_inputs(mapping, **kwargs)

    def rename_outputs(
        self: _T,
        mapping: dict[str, str] | None = None,
        /,
        **kwargs: str,
    ) -> _T:
        """Return new node with renamed outputs.

        Args:
            mapping: Optional dict {old_name: new_name}
            **kwargs: Additional renames as keyword args

        Returns:
            New node instance with updated outputs

        Raises:
            RenameError: If any old name not found in current outputs
        """
        combined = {**(mapping or {}), **kwargs}
        if not combined:
            return self._copy()
        return self._with_renamed("outputs", combined)

    def with_outputs(
        self: _T,
        mapping: dict[str, str] | None = None,
        /,
        **kwargs: str,
    ) -> _T:
        """Compatibility alias for rename_outputs()."""
        return self.rename_outputs(mapping, **kwargs)

    # === Internal Helpers ===

    def _copy(self: _T) -> _T:
        """Create shallow copy with independent history list.

        Only _rename_history needs deep copy (mutable list).
        All other attributes are immutable (str, tuple, bool).
        Cached properties are cleared so they recompute with updated state.
        """
        clone = copy.copy(self)
        clone._rename_history = list(self._rename_history)
        _invalidate_cached_properties(clone)
        return clone

    def _with_renamed(self: _T, attr: str, mapping: dict[str, str]) -> _T:
        """Rename entries in an attribute (name, inputs, or outputs).

        Args:
            attr: Attribute name to modify
            mapping: {old: new} rename mapping

        Returns:
            New node with renamed attribute

        Raises:
            RenameError: If old name not found in current attribute value
        """
        clone = self._copy()
        current = getattr(clone, attr)

        # All renames in this call share the same batch_id
        # This allows parallel renames (e.g., x->y, y->z in same call)
        # to be processed correctly without false chaining
        batch_id = get_next_batch_id()

        if isinstance(current, str):
            # Single value (name)
            old, new = current, mapping.get(current, current)
            if old != new:
                clone._rename_history.append(RenameEntry(attr, old, new, batch_id))  # type: ignore[arg-type]
                setattr(clone, attr, new)
        else:
            # Tuple (inputs/outputs)
            for old, new in mapping.items():
                if old not in current:
                    raise clone._make_rename_error(old, attr)
                clone._rename_history.append(RenameEntry(attr, old, new, batch_id))  # type: ignore[arg-type]
            new_values = tuple(mapping.get(v, v) for v in current)
            _check_rename_duplicates(new_values, attr)
            setattr(clone, attr, new_values)

        return clone

    def _make_rename_error(self, name: str, attr: str) -> RenameError:
        """Build helpful error message using history.

        Checks if `name` was previously renamed and includes that
        context in the error message. Shows the full rename chain
        if multiple renames occurred (e.g., a→x→z).
        """
        current = getattr(self, attr)

        # Build the full rename chain for this name
        chain = self._get_rename_chain(name, attr)
        if chain:
            chain_str = "→".join(chain)
            return RenameError(f"'{name}' was renamed: {chain_str}. Current {attr}: {current}")
        return RenameError(f"'{name}' not found. Current {attr}: {current}")

    def _get_rename_chain(self, name: str, attr: str) -> list[str]:
        """Get the full rename chain starting from a name.

        For a->x->z, _get_rename_chain("a", "inputs") returns ["a", "x", "z"].
        Returns empty list if name was never renamed.
        """
        chain: list[str] = []
        current_name = name

        # Follow the rename chain forward
        for entry in self._rename_history:
            if entry.kind == attr and entry.old == current_name:
                if not chain:
                    chain.append(current_name)
                chain.append(entry.new)
                current_name = entry.new

        return chain


def _invalidate_cached_properties(obj: object) -> None:
    """Clear any cached_property values from obj.__dict__.

    functools.cached_property stores results in the instance __dict__.
    After a shallow copy, these stale values must be cleared so the
    property recomputes with the clone's updated state.
    """
    cls = type(obj)
    stale = [key for key in list(obj.__dict__) if isinstance(getattr(cls, key, None), functools.cached_property)]
    for key in stale:
        del obj.__dict__[key]


def _check_rename_duplicates(values: tuple[str, ...], attr: str) -> None:
    """Raise RenameError if a rename produces duplicate names."""
    if len(values) == len(set(values)):
        return
    dupes = sorted({v for v in values if values.count(v) > 1})
    raise RenameError(f"Rename produces duplicate {attr}: {dupes}. Each name must be unique.")
