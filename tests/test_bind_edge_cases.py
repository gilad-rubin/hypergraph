"""Tests for bind/unbind edge cases."""

import re

import pandas as pd
import pytest

from hypergraph.graph import Graph
from hypergraph.graph.validation import GraphConfigError
from hypergraph.nodes.function import node


class TestBindNone:
    """Test bind(x=None) correctly binds None as a value (BIND-01).

    The key distinction: bind(x=None) should store None as a bound value,
    making x optional with value None. This is different from unbind("x")
    which would remove the binding entirely.
    """

    def test_bind_none_makes_param_optional(self):
        """bind(x=None) moves param from required to optional."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x if x is not None else 0

        g = Graph([foo])

        # Before bind: x is required
        assert "x" in g.inputs.required

        # After bind(x=None): x is optional (bound)
        g2 = g.bind(x=None)
        assert "x" not in g2.inputs.required
        assert "x" in g2.inputs.optional

    def test_bind_none_preserved_in_bound_dict(self):
        """None is preserved as the actual bound value."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x if x is not None else 0

        g = Graph([foo])
        g2 = g.bind(x=None)

        # None is the actual value, not removed
        assert "x" in g2.inputs.bound
        assert g2.inputs.bound["x"] is None

    def test_bind_none_vs_unbind(self):
        """bind(x=None) is NOT the same as unbind."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x if x is not None else 0

        g = Graph([foo])

        # Bind with value, then bind with None
        g2 = g.bind(x=10)
        g3 = g2.bind(x=None)

        # x is still bound (to None), not unbound
        assert "x" in g3.inputs.bound
        assert g3.inputs.bound["x"] is None
        assert "x" in g3.inputs.optional

        # Compare with actual unbind
        g4 = g2.unbind("x")
        assert "x" not in g4.inputs.bound
        assert "x" in g4.inputs.required  # Returns to required

    def test_bind_none_multiple_params(self):
        """Bind multiple params where some are None."""

        @node(output_name="result")
        def foo(x: int, y: int, z: int) -> int:
            return (x or 0) + (y or 0) + (z or 0)

        g = Graph([foo])
        g2 = g.bind(x=None, y=10, z=None)

        # All three are now optional
        assert "x" in g2.inputs.optional
        assert "y" in g2.inputs.optional
        assert "z" in g2.inputs.optional

        # Bound dict has correct values
        assert g2.inputs.bound["x"] is None
        assert g2.inputs.bound["y"] == 10
        assert g2.inputs.bound["z"] is None


class TestBindMultiple:
    """Test bind() with multiple values at once (BIND-02)."""

    def test_bind_multiple_all_become_optional(self):
        """All bound params move to optional in single call."""

        @node(output_name="result")
        def foo(a: int, b: int, c: int, d: int) -> int:
            return a + b + c + d

        g = Graph([foo])

        # Bind three at once
        g2 = g.bind(a=1, b=2, c=3)

        # a, b, c are optional (bound)
        assert "a" in g2.inputs.optional
        assert "b" in g2.inputs.optional
        assert "c" in g2.inputs.optional

        # d remains required
        assert "d" in g2.inputs.required

        # Bound dict has all three
        assert g2.inputs.bound == {"a": 1, "b": 2, "c": 3}

    def test_bind_multiple_preserves_existing_bindings(self):
        """Chained bind calls preserve prior bindings."""

        @node(output_name="result")
        def foo(a: int, b: int, c: int) -> int:
            return a + b + c

        g = Graph([foo])
        g2 = g.bind(a=1)
        g3 = g2.bind(b=2, c=3)

        # All three are bound
        assert g3.inputs.bound == {"a": 1, "b": 2, "c": 3}

    def test_bind_multiple_override_partial(self):
        """Override some keys while adding others."""

        @node(output_name="result")
        def foo(a: int, b: int, c: int) -> int:
            return a + b + c

        g = Graph([foo])
        g2 = g.bind(a=1, b=2)
        g3 = g2.bind(b=20, c=3)

        # a stays at 1, b overridden to 20, c added
        assert g3.inputs.bound == {"a": 1, "b": 20, "c": 3}

    def test_bind_multiple_empty_call(self):
        """bind() with no args is valid no-op."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g = Graph([foo])
        g2 = g.bind()

        # No changes
        assert g2.inputs.bound == {}
        assert "x" in g2.inputs.required


class TestBindCycleEntryPoints:
    """Test bind() interaction with cycle entrypoints (BIND-03).

    Cycle params (entrypoints) CAN be bound — they act as initial values
    for the first iteration, then the cycle produces subsequent values.
    """

    def test_bind_entrypoint_param_accepted(self):
        """Binding an entrypoint param is accepted (bootstraps the cycle)."""

        @node(output_name="count")
        def counter(count: int) -> int:
            return count + 1

        g = Graph([counter], entrypoint="counter")
        assert "count" in g.inputs.required

        # Binding is allowed — acts as first-iteration bootstrap
        configured = g.bind(count=0)
        assert configured.inputs.bound["count"] == 0

    def test_bind_multi_node_cycle_param(self):
        """Only the configured cycle bootstrap param is bindable."""

        @node(output_name="a")
        def node_a(b: int) -> int:
            return b + 1

        @node(output_name="b")
        def node_b(a: int) -> int:
            return a * 2

        g = Graph([node_a, node_b], entrypoint="node_a")

        assert g.has_cycles

        # Only the active bootstrap input is bindable under the current scope.
        with pytest.raises(ValueError, match="bind\\(\\) only accepts graph inputs in the current scope"):
            g.bind(a=0)

        configured = g.bind(b=0)
        assert configured.inputs.bound["b"] == 0

    def test_bind_node_output_rejected_until_graph_is_sliced(self):
        """Node outputs cannot be bound until slicing makes them graph inputs."""

        @node(output_name="x")
        def producer(input_val: int) -> int:
            return input_val * 2

        @node(output_name="y")
        def consumer(x: int) -> int:
            return x + 1

        g = Graph([producer, consumer])

        assert "input_val" in g.inputs.required

        with pytest.raises(ValueError, match="bind\\(\\) only accepts graph inputs in the current scope"):
            g.bind(x=10)

        scoped = g.with_entrypoint("consumer")
        configured = scoped.bind(x=10)
        assert configured.inputs.bound["x"] == 10


class TestUnbindRestoresStatus:
    """Test unbind() restores correct required vs optional status (BIND-04).

    After unbind, a parameter's status depends on whether it had a default
    in the original function.
    """

    def test_unbind_restores_required(self):
        """Param without default returns to required after unbind."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g = Graph([foo])
        assert "x" in g.inputs.required

        # Bind makes it optional
        g2 = g.bind(x=10)
        assert "x" in g2.inputs.optional

        # Unbind restores to required (no function default)
        g3 = g2.unbind("x")
        assert "x" in g3.inputs.required
        assert "x" not in g3.inputs.bound

    def test_unbind_restores_optional_with_default(self):
        """Param with default stays optional after unbind."""

        @node(output_name="result")
        def foo(y: int = 10) -> int:
            return y

        g = Graph([foo])
        # y has default, so it's optional
        assert "y" in g.inputs.optional

        # Bind overrides default
        g2 = g.bind(y=20)
        assert g2.inputs.bound["y"] == 20

        # Unbind removes binding, but y stays optional (has function default)
        g3 = g2.unbind("y")
        assert "y" not in g3.inputs.bound
        assert "y" in g3.inputs.optional  # Still optional due to function default

    def test_unbind_multiple_mixed(self):
        """Unbind multiple params with different statuses."""

        @node(output_name="result")
        def foo(a: int, b: int = 1, c: int = None, d: int = 2) -> int:
            return (a or 0) + (b or 0) + (c or 0) + (d or 0)

        g = Graph([foo])

        # Bind all four
        g2 = g.bind(a=10, b=20, c=30, d=40)
        assert all(k in g2.inputs.bound for k in ["a", "b", "c", "d"])

        # Unbind a and b only
        g3 = g2.unbind("a", "b")

        # a returns to required (no default)
        assert "a" in g3.inputs.required

        # b returns to optional (has default 1)
        assert "b" in g3.inputs.optional
        assert "b" not in g3.inputs.bound

        # c and d remain bound
        assert "c" in g3.inputs.bound
        assert "d" in g3.inputs.bound

    def test_unbind_preserves_other_bindings(self):
        """Unbind is selective - other bindings preserved."""

        @node(output_name="result")
        def foo(a: int, b: int, c: int) -> int:
            return a + b + c

        g = Graph([foo])
        g2 = g.bind(a=1, b=2, c=3)

        # Unbind only b
        g3 = g2.unbind("b")

        # a and c remain bound
        assert g3.inputs.bound == {"a": 1, "c": 3}
        # b is now required again
        assert "b" in g3.inputs.required

    def test_unbind_chained(self):
        """Multiple unbind calls work correctly when chained."""

        @node(output_name="result")
        def foo(a: int, b: int, c: int) -> int:
            return a + b + c

        g = Graph([foo])
        g2 = g.bind(a=1, b=2, c=3)

        # Chain unbind calls
        g3 = g2.unbind("a").unbind("b")

        # Only c remains bound
        assert g3.inputs.bound == {"c": 3}
        assert "a" in g3.inputs.required
        assert "b" in g3.inputs.required


class TestComplexTypeBindings:
    """Test bind() with complex types (GAP-08)."""

    def test_bind_list_of_dicts(self):
        """Bind list[dict[str, int]] value."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="total")
        def sum_dict_values(items: list) -> int:
            return sum(d.get("value", 0) for d in items)

        g = Graph([sum_dict_values])
        bound_g = g.bind(items=[{"value": 1}, {"value": 2}, {"value": 3}])

        assert "items" in bound_g.inputs.bound
        assert bound_g.inputs.bound["items"] == [
            {"value": 1},
            {"value": 2},
            {"value": 3},
        ]

        # Verify execution works
        runner = SyncRunner()
        result = runner.run(bound_g, {})
        assert result["total"] == 6

    def test_bind_union_type_value(self):
        """Bind value to union type parameter."""

        from hypergraph.runners.sync import SyncRunner

        @node(output_name="result")
        def process_union(value: str | int) -> str:
            return str(value)

        g = Graph([process_union])

        # Bind string
        g_str = g.bind(value="hello")
        runner = SyncRunner()
        result = runner.run(g_str, {})
        assert result["result"] == "hello"

        # Bind int
        g_int = g.bind(value=42)
        result = runner.run(g_int, {})
        assert result["result"] == "42"

    def test_bind_optional_type(self):
        """Bind Optional[T] parameter."""

        from hypergraph.runners.sync import SyncRunner

        @node(output_name="result")
        def with_optional(value: int | None = None) -> int:
            return value if value is not None else 0

        g = Graph([with_optional])

        # Bind with actual value
        g_bound = g.bind(value=42)
        runner = SyncRunner()
        result = runner.run(g_bound, {})
        assert result["result"] == 42

        # Bind with None explicitly
        g_none = g.bind(value=None)
        result = runner.run(g_none, {})
        assert result["result"] == 0

    def test_bind_nested_dict(self):
        """Bind nested dictionary value."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="value")
        def extract_nested(config: dict) -> int:
            return config["outer"]["inner"]["value"]

        g = Graph([extract_nested])
        g_bound = g.bind(config={"outer": {"inner": {"value": 42}}})

        runner = SyncRunner()
        result = runner.run(g_bound, {})
        assert result["value"] == 42

    def test_bind_callable(self):
        """Bind callable value."""
        from collections.abc import Callable

        from hypergraph.runners.sync import SyncRunner

        @node(output_name="result")
        def apply_func(x: int, func: Callable[[int], int]) -> int:
            return func(x)

        g = Graph([apply_func])
        g_bound = g.bind(func=lambda n: n * 2)

        runner = SyncRunner()
        result = runner.run(g_bound, {"x": 5})
        assert result["result"] == 10

    def test_bind_tuple_value(self):
        """Bind tuple value."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="sum")
        def sum_tuple(values: tuple) -> int:
            return sum(values)

        g = Graph([sum_tuple])
        g_bound = g.bind(values=(1, 2, 3, 4))

        runner = SyncRunner()
        result = runner.run(g_bound, {})
        assert result["sum"] == 10


class TestUnbindPreservesType:
    """Test unbind doesn't lose type info (GAP-08)."""

    def test_unbind_preserves_type_annotation(self):
        """Unbind doesn't lose type annotation."""

        @node(output_name="result")
        def typed_func(x: int, y: str) -> str:
            return f"{x}: {y}"

        g = Graph([typed_func])
        g_bound = g.bind(y="hello")
        g_unbound = g_bound.unbind("y")

        # Type info should still be available in the underlying node
        typed_node = g_unbound.nodes["typed_func"]
        assert typed_node.parameter_annotations.get("y") is str

    def test_unbind_restores_original_required_status(self):
        """Unbind correctly restores required/optional status."""

        @node(output_name="result")
        def mixed_defaults(a: int, b: int = 10, c: int = 20) -> int:
            return a + b + c

        g = Graph([mixed_defaults])

        # Bind all
        g_bound = g.bind(a=1, b=2, c=3)

        # Unbind each
        g_unbind_a = g_bound.unbind("a")
        g_unbind_b = g_bound.unbind("b")
        g_unbind_c = g_bound.unbind("c")

        # a was required, should be required after unbind
        assert "a" in g_unbind_a.inputs.required

        # b had default, should be optional after unbind
        assert "b" in g_unbind_b.inputs.optional

        # c had default, should be optional after unbind
        assert "c" in g_unbind_c.inputs.optional

    def test_rebind_after_unbind(self):
        """Can rebind after unbind."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="result")
        def add(a: int, b: int) -> int:
            return a + b

        g = Graph([add])
        g_bound = g.bind(a=1, b=2)
        g_unbound = g_bound.unbind("a")
        g_rebound = g_unbound.bind(a=100)

        runner = SyncRunner()
        result = runner.run(g_rebound, {})

        # a was rebound to 100, b still 2
        assert result["result"] == 102


class TestBindWithGraphNode:
    """Test bind with GraphNode."""

    def test_bind_graphnode_input(self):
        """Bind input that flows to GraphNode."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="doubled")
        def double(x: int) -> int:
            return x * 2

        inner = Graph([double], name="inner")
        outer = Graph([inner.as_node()])

        # x is a parent-facing input address on the inner GraphNode.
        outer_bound = outer.bind(**{"x": 5})

        runner = SyncRunner()
        result = runner.run(outer_bound, {})
        assert result["doubled"] == 10

    def test_bind_nested_graph_parameter(self):
        """Bind parameter that becomes inner graph input."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="result")
        def add_offset(x: int, offset: int = 0) -> int:
            return x + offset

        inner = Graph([add_offset], name="inner")
        inner_bound = inner.bind(offset=10)
        outer = Graph([inner_bound.as_node()])

        runner = SyncRunner()
        # x is owned by inner GraphNode → addressed by its parent-facing key
        result = runner.run(outer, {"x": 5})
        assert result["result"] == 15

    def test_a_run_value_overrides_an_inner_bind_and_a_parent_bind_is_refused(self):
        """A run may override a nested bind out loud; a second bind of its address is an error."""
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="result")
        def multiply(x: int, factor: int = 2) -> int:
            return x * factor

        inner = Graph([multiply], name="inner")
        inner_bound = inner.bind(factor=2)  # Inner binds factor=2
        outer = Graph([inner_bound.as_node()])

        runner = SyncRunner()

        # Flat as_node() keeps x and factor in the parent flow.
        # Run with inner's binding
        result = runner.run(outer, {"x": 5})
        assert result["result"] == 10

        # Override with runtime value (warning expected for the bind override)
        with pytest.warns(UserWarning, match="(?i)override.*factor"):
            result = runner.run(outer, {"x": 5, "factor": 3})
        assert result["result"] == 15

        with pytest.raises(GraphConfigError, match="Cannot bind 'factor' on the parent"):
            outer.bind(factor=4)

    def test_conflicting_flat_sibling_inner_binds_error(self):
        @node(output_name="a")
        def use_a(cfg: str) -> str:
            return cfg

        @node(output_name="b")
        def use_b(cfg: str) -> str:
            return cfg

        inner_a = Graph([use_a], name="a").bind(cfg="A")
        inner_b = Graph([use_b], name="b").bind(cfg="B")

        with pytest.raises(GraphConfigError, match="Conflicting nested binds"):
            Graph([inner_a.as_node(), inner_b.as_node()])

    def test_sibling_inner_binds_of_tables_are_compared_by_their_cells(self):
        @node(output_name="a")
        def use_a(table: pd.DataFrame) -> int:
            return len(table)

        @node(output_name="b")
        def use_b(table: pd.DataFrame) -> int:
            return len(table)

        inner_a = Graph([use_a], name="a").bind(table=pd.DataFrame({"k": [1, 2]}))
        same = Graph([use_b], name="b").bind(table=pd.DataFrame({"k": [1, 2]}))
        other = Graph([use_b], name="b").bind(table=pd.DataFrame({"k": [3, 4]}))

        assert "table" in Graph([inner_a.as_node(), same.as_node()]).inputs.bound
        with pytest.raises(GraphConfigError, match="Conflicting nested binds"):
            Graph([inner_a.as_node(), other.as_node()])


@node(output_name="answer")
def ask(question: str, model: str) -> str:
    return f"{model}:{question}"


@node(output_name="answer")
def ask_with_default(question: str, model: str = "default") -> str:
    return f"{model}:{question}"


@node(output_name="critique")
def criticize(question: str, model: str) -> str:
    return f"{model} criticizes {question}"


@node(output_name="summary")
def summarize(answer: str, model: str) -> str:
    return f"{model}({answer})"


def _researcher(**boundary):
    return Graph([ask], name="researcher").bind(model="inner").as_node(**boundary)


class TestOneGraphOwnsABinding:
    """A nested graph that binds an input owns it: no enclosing graph may bind that address too.

    The enclosing value used to win with a ``UserWarning``, so one of the two
    declared values was silently out of use.
    """

    @pytest.mark.parametrize("value", ["inner", "outer"])
    @pytest.mark.parametrize(
        ("child", "address", "binding"),
        [
            pytest.param(lambda: _researcher(), "model", lambda v: {"model": v}, id="flat"),
            pytest.param(lambda: _researcher(namespaced=True), "researcher.model", lambda v: {"researcher.model": v}, id="dotted"),
            pytest.param(lambda: _researcher(namespaced=True), "researcher.model", lambda v: {"researcher": {"model": v}}, id="nested-dict"),
            pytest.param(lambda: _researcher().rename_inputs(model="llm"), "llm", lambda v: {"llm": v}, id="renamed"),
            pytest.param(lambda: _researcher(namespaced=True).expose(model="llm"), "llm", lambda v: {"llm": v}, id="exposed"),
        ],
    )
    def test_a_parent_bind_over_a_nested_one_is_refused(self, child, address, binding, value):
        from hypergraph.runners.sync import SyncRunner

        parent = Graph([child()], name="parent")
        refusal = f"Cannot bind {address!r} on the parent. GraphNode 'researcher' already binds 'model'."

        with pytest.raises(GraphConfigError, match=re.escape(refusal)):
            parent.bind(binding(value))

        assert parent.inputs.bound == {address: "inner"}
        (question,) = parent.inputs.required
        assert list(SyncRunner().run(parent, {question: "q"}).values.values()) == ["inner:q"]

    def test_a_refused_bind_leaves_the_graphs_other_bindings_as_they_were(self):
        parent = Graph([_researcher(), criticize.rename_inputs(model="critic")]).bind(critic="strict")

        with pytest.raises(GraphConfigError, match="already binds 'model'"):
            parent.bind(critic="kind", model="outer")

        assert parent.inputs.bound == {"critic": "strict", "model": "inner"}

    def test_the_binding_lifts_to_the_parent_once_its_owner_drops_it(self):
        from hypergraph.runners.sync import SyncRunner

        inner = Graph([ask], name="researcher").bind(model="inner")
        lifted = Graph([inner.unbind("model").as_node()]).bind(model="outer")

        assert SyncRunner().run(lifted, {"question": "q"})["answer"] == "outer:q"
        assert inner.inputs.bound == {"model": "inner"}

    def test_a_binding_two_levels_down_is_refused_and_lifts_from_its_owner(self):
        from hypergraph.runners.sync import SyncRunner

        def outer(case: Graph) -> Graph:
            return Graph([Graph([case.as_node(name="case")], name="middle").as_node(name="step")], name="outer")

        case = Graph([ask], name="case").bind(model="inner")

        with pytest.raises(GraphConfigError, match="GraphNode 'step' already binds 'model'"):
            outer(case).bind(model="outer")
        lifted = outer(case.unbind("model")).bind(model="outer")
        assert SyncRunner().run(lifted, {"question": "q"})["answer"] == "outer:q"

    def test_unbinding_the_parent_does_not_reach_into_the_nested_graph(self):
        parent = Graph([_researcher()])

        assert parent.unbind("model").inputs.bound == {"model": "inner"}

    def test_one_name_at_two_addresses_is_two_bindings(self):
        from hypergraph.runners.sync import SyncRunner

        graph = Graph([_researcher(namespaced=True).expose("question", "answer"), summarize]).bind(model="outer")

        assert graph.inputs.bound == {"model": "outer", "researcher.model": "inner"}
        assert SyncRunner().run(graph, {"question": "q"})["summary"] == "outer(inner:q)"

    def test_a_namespaced_sibling_takes_the_parents_value(self):
        from hypergraph.runners.sync import SyncRunner

        careful = Graph([ask], name="careful").as_node(namespaced=True)
        graph = Graph([_researcher(namespaced=True), careful]).bind({"careful.model": "outer"})

        assert graph.inputs.bound == {"careful.model": "outer", "researcher.model": "inner"}
        result = SyncRunner().run(graph, {"researcher.question": "q", "careful.question": "q"})
        assert sorted(result.values.values()) == ["inner:q", "outer:q"]

    def test_only_a_nested_bind_in_scope_owns_the_address(self):
        from hypergraph.runners.sync import SyncRunner

        parent = Graph([_researcher(), criticize])

        with pytest.raises(GraphConfigError, match="already binds 'model'"):
            parent.bind(model="outer")
        narrowed = parent.select("critique").bind(model="outer")
        assert SyncRunner().run(narrowed, {"question": "q"})["critique"] == "outer criticizes q"
        with pytest.raises(GraphConfigError, match="already binds 'model'"):
            _ = narrowed.select("answer", "critique").inputs

    def test_rebinding_on_the_owner_replaces_its_value(self):
        from hypergraph.runners.sync import SyncRunner

        parent = Graph([Graph([ask], name="researcher").bind(model="first").bind(model="second").as_node()])

        assert SyncRunner().run(parent, {"question": "q"})["answer"] == "second:q"

    def test_a_nested_signature_default_is_not_a_binding(self):
        from hypergraph.runners.sync import SyncRunner

        parent = Graph([Graph([ask_with_default], name="researcher").as_node()]).bind(model="outer")

        assert SyncRunner().run(parent, {"question": "q"})["answer"] == "outer:q"

    def test_equal_sibling_bindings_still_run_as_one(self):
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="first")
        def first(question: str, settings: list) -> str:
            return f"{settings}:{question}"

        @node(output_name="second")
        def second(question: str, settings: list) -> str:
            return f"{settings}:{question}"

        deep = Graph([Graph([first], name="deepest").bind(settings=["a"]).as_node()], name="deep").as_node()
        beside = Graph([second], name="beside").bind(settings=["a"]).as_node()
        parent = Graph([deep, beside])

        result = SyncRunner().run(parent, {"question": "q"})
        assert (result["first"], result["second"]) == ("['a']:q", "['a']:q")
        with pytest.raises(GraphConfigError, match="Cannot bind 'settings' on the parent"):
            parent.bind(settings=["a"])


class TestBindWithGates:
    """Test bind() with graphs containing gates (PR #6 bug fix).

    The bug: _get_edge_produced_values() iterated ALL edges and accessed
    data["value_name"], but control edges (from gates) don't have this key.
    This caused KeyError when calling bind() on any graph with routing.
    """

    def test_bind_with_route_gate(self):
        """bind() should work on graphs with route gates."""
        from hypergraph.nodes.gate import route

        @route(targets=["a", "b"])
        def router(x: int) -> str:
            return "a" if x > 0 else "b"

        @node(output_name="result")
        def a(val: int) -> int:
            return val * 2

        @node(output_name="result")
        def b(val: int) -> int:
            return val * 3

        g = Graph([router, a, b])

        # This should not raise KeyError
        g_bound = g.bind(val=5)

        assert "val" in g_bound.inputs.bound
        assert g_bound.inputs.bound["val"] == 5

    def test_bind_with_route_and_end(self):
        """bind() should work on graphs with route gates that include END."""
        from hypergraph.nodes.gate import END, route
        from hypergraph.runners.sync import SyncRunner

        @route(targets=["process", END])
        def should_process(x: int) -> str:
            return "process" if x > 0 else END

        @node(output_name="result")
        def process(x: int) -> int:
            return x * 2

        g = Graph([should_process, process])

        # This should not raise KeyError
        g_bound = g.bind(x=10)

        runner = SyncRunner()
        result = runner.run(g_bound, {})
        assert result["result"] == 20

    def test_bind_with_ifelse_gate(self):
        """bind() should work on graphs with ifelse gates."""
        from hypergraph.nodes.gate import ifelse

        @ifelse(when_true="yes_branch", when_false="no_branch")
        def check(x: int) -> bool:
            return x > 0

        @node(output_name="result")
        def yes_branch(val: int) -> str:
            return "yes"

        @node(output_name="result")
        def no_branch(val: int) -> str:
            return "no"

        g = Graph([check, yes_branch, no_branch])

        # This should not raise KeyError
        g_bound = g.bind(val=5)

        assert "val" in g_bound.inputs.bound
