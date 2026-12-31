"""Tests for graph.py - InputSpec and Graph classes."""

from typing import TypedDict

import pytest

from hypergraph import InputSpec
from hypergraph.graph import Graph, GraphConfigError
from hypergraph.nodes.function import node


class DescribedItem(TypedDict):
    item_number: str
    body: str
    tone: str


@node(output_name="described")
def describe_item(item_number: str, body: str, tone: str = "calm") -> str:
    return f"{item_number}:{body}:{tone}"


class TestInputSpec:
    """Test InputSpec dataclass."""

    def test_input_spec_creation(self):
        """Test InputSpec can be created with all fields."""
        spec = InputSpec(
            required=("param1", "param2"),
            optional=("param3",),
            bound={"param5": 42},
        )

        assert spec.required == ("param1", "param2")
        assert spec.optional == ("param3",)
        assert spec.bound == {"param5": 42}

    def test_input_spec_has_no_entrypoints_field(self):
        """The always-empty entrypoints field was removed (D11a)."""
        spec = InputSpec(required=(), optional=(), bound={})
        assert not hasattr(spec, "entrypoints")

    def test_input_spec_all_property(self):
        """Test .all property returns combined tuple of all inputs."""
        spec = InputSpec(
            required=("a", "b"),
            optional=("c",),
            bound={},
        )

        assert spec.all == ("a", "b", "c")

    def test_input_spec_empty_fields(self):
        """Test InputSpec works with empty tuples/dicts."""
        spec = InputSpec(
            required=(),
            optional=(),
            bound={},
        )

        assert spec.required == ()
        assert spec.optional == ()
        assert spec.bound == {}
        assert spec.all == ()

    def test_input_spec_frozen(self):
        """Test InputSpec is immutable (frozen)."""
        spec = InputSpec(
            required=("param1",),
            optional=(),
            bound={},
        )

        with pytest.raises(AttributeError):
            spec.required = ("param2",)

    def test_input_spec_all_preserves_order(self):
        """Test .all property preserves order: required + optional."""
        spec = InputSpec(
            required=("r1", "r2"),
            optional=("o1", "o2"),
            bound={},
        )

        assert spec.all == ("r1", "r2", "o1", "o2")


class TestGraphDescribe:
    """Tests for Graph.describe()."""

    def test_describe_linear_graph_with_typed_inputs_and_bound_values(self):
        class FilterCriteria:
            pass

        store = object()
        metadata_filter = object()
        keyword_filter = object()

        @node(output_name="loaded")
        def load_items(criteria: FilterCriteria | None, terms: list[str], store) -> list:
            return []

        @node(output_name="metadata_filtered")
        def filter_by_metadata(loaded: list, metadata_filter) -> list:
            return loaded

        @node(output_name="keyword_filtered")
        def filter_by_keywords(metadata_filtered: list, keyword_filter) -> list:
            return metadata_filtered

        graph = Graph(
            [load_items, filter_by_metadata, filter_by_keywords],
            name="get_candidates",
        ).bind(
            store=store,
            metadata_filter=metadata_filter,
            keyword_filter=keyword_filter,
        )

        assert graph.describe() == (
            "# get_candidates\n"
            "  Inputs:\n"
            "    required: criteria (FilterCriteria | None), terms (list[str])\n"
            "    bound: store, metadata_filter, keyword_filter\n"
            "  Outputs: loaded (list) → metadata_filtered (list) → keyword_filtered (list)\n"
            "  Nodes: load_items → filter_by_metadata → filter_by_keywords"
        )

    def test_describe_branching_graph_uses_lists_instead_of_linear_arrows(self):
        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x

        @node(output_name="b_out")
        def node_b(a_out: int) -> int:
            return a_out * 2

        @node(output_name="c_out")
        def node_c(a_out: int) -> int:
            return a_out * 3

        graph = Graph([node_a, node_b, node_c], name="fan_out")
        lines = graph.describe().splitlines()

        assert lines[0] == "# fan_out"
        assert "    required: x (int)" in lines
        assert "  Outputs: a_out (int), b_out (int), c_out (int)" in lines
        assert "  Nodes: node_a, node_b, node_c" in lines

    def test_describe_entrypoint_scope_excludes_inactive_upstream_nodes_and_outputs(self):
        @node(output_name="a")
        def produce(x: int) -> int:
            return x + 1

        @node(output_name="b")
        def consume(a: int) -> int:
            return a * 2

        graph = Graph([produce, consume], name="scoped").with_entrypoint("consume")

        assert graph.describe() == ("# scoped\n  Inputs:\n    required: a (int)\n  Outputs: b (int)\n  Nodes: consume")

    def test_describe_entrypoint_scope_omits_out_of_scope_bound_values(self):
        @node(output_name="a")
        def produce(x: int) -> int:
            return x + 1

        @node(output_name="b")
        def consume(a: int, cfg: int = 5) -> int:
            return a + cfg

        graph = Graph([produce, consume], name="scoped").bind(x=1, cfg=9).with_entrypoint("consume")

        assert graph.describe() == ("# scoped\n  Inputs:\n    required: a (int)\n    bound: cfg\n  Outputs: b (int)\n  Nodes: consume")

    def test_describe_select_scope_excludes_inactive_nodes_and_outputs(self):
        @node(output_name="a")
        def produce(x: int) -> int:
            return x + 1

        @node(output_name="b")
        def consume(a: int) -> int:
            return a * 2

        @node(output_name="extra")
        def extra_branch(y: int) -> int:
            return y - 1

        graph = Graph([produce, consume, extra_branch], name="selected").select("b")

        assert graph.describe() == ("# selected\n  Inputs:\n    required: x (int)\n  Outputs: a (int) → b (int)\n  Nodes: produce → consume")

    def test_describe_does_not_use_arrows_for_ordering_only_edges(self):
        @node(output_name="x")
        def step_a(raw: int) -> int:
            return raw + 1

        @node(output_name="y")
        def step_b(other: int) -> int:
            return other * 2

        graph = Graph([step_a, step_b], name="ordering_only", edges=[(step_a, step_b)])
        lines = graph.describe().splitlines()

        assert "  Outputs: x (int), y (int)" in lines
        assert "  Nodes: step_a, step_b" in lines

    def test_describe_can_hide_types(self):
        @node(output_name="result")
        def single(x: int) -> int:
            return x * 2

        graph = Graph([single], name="simple")

        assert graph.describe(show_types=False) == ("# simple\n  Inputs:\n    required: x\n  Outputs: result\n  Nodes: single")

    @staticmethod
    def _inputs(graph, **options) -> dict[str, str]:
        lines = graph.describe(**options).split("  Outputs:")[0].splitlines()[2:]
        return {kind.strip(): names.strip() for kind, _, names in (line.partition(":") for line in lines)}

    @pytest.mark.parametrize(
        ("returns", "outputs", "schema"),
        [
            (dict[int, DescribedItem], "items", None),
            (dict[int, DescribedItem] | None, "items", None),
            (dict, "items", DescribedItem),
            (dict[int, dict], "items", None),
            (tuple[dict[int, DescribedItem], int], ("items", "count"), None),
        ],
    )
    def test_describe_leaves_out_what_each_mapped_item_supplies(self, returns, outputs, schema):
        def produce(text: str):
            return {}

        produce.__annotations__["return"] = returns
        mapped = Graph([describe_item], name="described").as_node().map_over("items", identity="item_number", schema=schema)

        assert self._inputs(Graph([node(output_name=outputs)(produce), mapped])) == {"required": "text (str)"}

    def test_describe_keeps_what_the_caller_passes_to_a_mapped_graph(self):
        @node(output_name="styled")
        def style_item(body: str, style: str, volume: int = 3) -> str:
            return body

        @node(output_name="items")
        def produce(text: str) -> dict[int, DescribedItem]:
            return {}

        child = Graph([describe_item, style_item], name="described")
        mapped = child.as_node().map_over("items", identity="item_number")

        assert self._inputs(Graph([produce, mapped])) == {"required": "text (str), style (str)", "optional": "volume (int)"}
        assert self._inputs(Graph([produce, mapped]).bind(style="plain")) == {
            "required": "text (str)",
            "optional": "volume (int)",
            "bound": "style",
        }
        wrapped = Graph([child.as_node()], name="wrapped").as_node().map_over("items", identity="item_number")
        assert self._inputs(Graph([produce, wrapped])) == {"required": "text (str), style (str)", "optional": "volume (int)"}
        nested = Graph([produce, mapped], name="nested")
        assert self._inputs(Graph([nested.as_node()])) == {"required": "text (str), style (str)", "optional": "volume (int)"}
        assert self._inputs(Graph([nested.as_node(namespaced=True)])) == {
            "required": "nested.text (str), nested.style (str)",
            "optional": "nested.volume (int)",
        }

    def test_describe_keeps_an_item_field_that_another_step_takes_from_the_caller(self):
        @node(output_name="items")
        def produce(body: bytes) -> dict[int, DescribedItem]:
            return {}

        mapped = Graph([describe_item], name="described").as_node().map_over("items", identity="item_number")

        assert self._inputs(Graph([produce, mapped])) == {"required": "body (bytes)"}

    @pytest.mark.parametrize("mapped_inputs", [("item_number",), ("item_number", "body")])
    def test_describe_keeps_the_lists_a_plain_map_over_takes(self, mapped_inputs):
        graph = Graph([Graph([describe_item], name="described").as_node().map_over(*mapped_inputs)])

        assert self._inputs(graph, show_types=False) == {"required": "item_number, body", "optional": "tone"}


class TestGraphConstruction:
    """Test Graph class construction and basic properties."""

    def test_empty_graph(self):
        """Test creating an empty graph with no nodes."""
        g = Graph([])

        assert g.nodes == {}
        assert g.outputs == ()
        assert g.leaf_outputs == ()
        assert g.nx_graph.number_of_nodes() == 0
        assert g.nx_graph.number_of_edges() == 0

    def test_single_node_graph(self):
        """Test graph with a single node."""

        @node(output_name="result")
        def single(x: int) -> int:
            return x * 2

        g = Graph([single])

        assert "single" in g.nodes
        assert g.nodes["single"] is single
        assert g.outputs == ("result",)
        assert g.leaf_outputs == ("result",)
        assert g.nx_graph.number_of_nodes() == 1
        assert g.nx_graph.number_of_edges() == 0

    def test_linear_chain(self):
        """Test graph with linear dependency: a -> b."""

        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x + 1

        @node(output_name="b_out")
        def node_b(a_out: int) -> int:
            return a_out * 2

        g = Graph([node_a, node_b])

        assert set(g.nodes.keys()) == {"node_a", "node_b"}
        assert g.outputs == ("a_out", "b_out")
        assert g.leaf_outputs == ("b_out",)
        assert g.nx_graph.number_of_nodes() == 2
        assert g.nx_graph.number_of_edges() == 1
        assert g.nx_graph.has_edge("node_a", "node_b")

    def test_fan_out(self):
        """Test graph with fan-out: a -> b, a -> c."""

        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x + 1

        @node(output_name="b_out")
        def node_b(a_out: int) -> int:
            return a_out * 2

        @node(output_name="c_out")
        def node_c(a_out: int) -> int:
            return a_out * 3

        g = Graph([node_a, node_b, node_c])

        assert set(g.nodes.keys()) == {"node_a", "node_b", "node_c"}
        assert g.outputs == ("a_out", "b_out", "c_out")
        assert set(g.leaf_outputs) == {"b_out", "c_out"}
        assert g.nx_graph.number_of_nodes() == 3
        assert g.nx_graph.number_of_edges() == 2
        assert g.nx_graph.has_edge("node_a", "node_b")
        assert g.nx_graph.has_edge("node_a", "node_c")

    def test_fan_in(self):
        """Test graph with fan-in: a -> c, b -> c."""

        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x + 1

        @node(output_name="b_out")
        def node_b(y: int) -> int:
            return y + 2

        @node(output_name="c_out")
        def node_c(a_out: int, b_out: int) -> int:
            return a_out + b_out

        g = Graph([node_a, node_b, node_c])

        assert set(g.nodes.keys()) == {"node_a", "node_b", "node_c"}
        assert g.outputs == ("a_out", "b_out", "c_out")
        assert g.leaf_outputs == ("c_out",)
        assert g.nx_graph.number_of_nodes() == 3
        assert g.nx_graph.number_of_edges() == 2
        assert g.nx_graph.has_edge("node_a", "node_c")
        assert g.nx_graph.has_edge("node_b", "node_c")

    def test_duplicate_node_names_raises(self):
        """Test that duplicate node names raise GraphConfigError."""

        @node(output_name="out1")
        def process(x: int) -> int:
            return x + 1

        @node(output_name="out2")
        def process(x: int) -> int:  # noqa: F811 - intentional redefinition for test
            return x + 2

        with pytest.raises(GraphConfigError, match="Duplicate node name: 'process'"):
            Graph([process, process])

    def test_duplicate_outputs_raises(self):
        """Test that duplicate output names raise GraphConfigError."""

        @node(output_name="result")
        def node_a(x: int) -> int:
            return x + 1

        @node(output_name="result")  # Duplicate output name
        def node_b(y: int) -> int:
            return y + 2

        with pytest.raises(GraphConfigError, match="Multiple nodes produce 'result'"):
            Graph([node_a, node_b])

    def test_single_node_duplicate_output_names_raise(self):
        """A node cannot declare the same data output twice."""
        with pytest.raises(GraphConfigError, match="Duplicate output name 'result'"):

            @node(output_name=("result", "result"))
            def bad_node(x: int) -> tuple[int, int]:
                return x, x + 1

            Graph([bad_node])

    def test_single_node_duplicate_emit_names_raise(self):
        """A node cannot declare the same emit signal twice."""
        with pytest.raises(GraphConfigError, match="Duplicate output name 'ready'"):

            @node(output_name="result", emit=("ready", "ready"))
            def bad_node(x: int) -> int:
                return x

            Graph([bad_node])

    def test_nodes_property_returns_dict_copy(self):
        """Test that nodes property returns a copy (prevents mutation)."""

        @node(output_name="result")
        def single(x: int) -> int:
            return x

        g = Graph([single])
        nodes_copy = g.nodes

        # Mutating the copy shouldn't affect the graph
        nodes_copy["fake"] = None

        assert "fake" not in g.nodes
        assert len(g.nodes) == 1

    def test_outputs_property(self):
        """Test outputs property returns all node outputs."""

        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x

        @node(output_name=("b_out1", "b_out2"))  # Multiple outputs
        def node_b(y: int) -> tuple:
            return y, y * 2

        g = Graph([node_a, node_b])

        assert g.outputs == ("a_out", "b_out1", "b_out2")

    def test_leaf_outputs_property(self):
        """Test leaf_outputs property returns only leaf node outputs."""

        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x

        @node(output_name="b_out")
        def node_b(a_out: int) -> int:
            return a_out * 2

        @node(output_name="c_out")
        def node_c(a_out: int) -> int:
            return a_out * 3

        g = Graph([node_a, node_b, node_c])

        # node_a is not a leaf (feeds b and c)
        # node_b and node_c are leaves
        assert set(g.leaf_outputs) == {"b_out", "c_out"}

    def test_nx_graph_has_correct_edges(self):
        """Test NetworkX graph contains correct edges with attributes."""

        @node(output_name="a_out")
        def node_a(x: int) -> int:
            return x

        @node(output_name="b_out")
        def node_b(a_out: int) -> int:
            return a_out * 2

        g = Graph([node_a, node_b])

        # Check edge exists
        assert g.nx_graph.has_edge("node_a", "node_b")

        # Check edge attributes
        edge_data = g.nx_graph.get_edge_data("node_a", "node_b")
        assert edge_data["edge_type"] == "data"
        assert edge_data["value_names"] == ["a_out"]

    def test_nx_graph_has_node_attributes(self):
        """Test NetworkX nodes contain flattened attributes."""

        @node(output_name="result")
        def single(x: int) -> int:
            return x

        g = Graph([single])

        node_data = g.nx_graph.nodes["single"]
        assert node_data["node_type"] == "FUNCTION"
        assert node_data["label"] == "single"
        assert node_data["inputs"] == ("x",)
        assert node_data["outputs"] == ("result",)
        assert node_data["parent"] is None

    def test_graph_with_optional_name(self):
        """Test Graph can be created with optional name."""

        @node(output_name="result")
        def single(x: int) -> int:
            return x

        g = Graph([single], name="test_graph")

        assert g.name == "test_graph"

    def test_graph_without_name(self):
        """Test Graph name defaults to None."""

        @node(output_name="result")
        def single(x: int) -> int:
            return x

        g = Graph([single])

        assert g.name is None


class TestGraphInputs:
    """Test Graph.inputs property and InputSpec computation."""

    def test_all_required(self):
        """Test graph with all required parameters (no defaults, no edges)."""

        @node(output_name="result")
        def foo(a, b, c):
            return a + b + c

        g = Graph([foo])

        assert g.inputs.required == ("a", "b", "c")
        assert g.inputs.optional == ()
        assert g.inputs.bound == {}

    def test_with_defaults_become_optional(self):
        """Test parameters with defaults become optional."""

        @node(output_name="result")
        def foo(a, b=1, c=2):
            return a + b + c

        g = Graph([foo])

        assert g.inputs.required == ("a",)
        assert g.inputs.optional == ("b", "c")
        assert g.inputs.bound == {}

    def test_edge_connected_not_in_inputs(self):
        """Test edge-connected parameters are excluded (internal values)."""

        @node(output_name="x")
        def source(a):
            return a * 2

        @node(output_name="result")
        def destination(x, b):
            return x + b

        g = Graph([source, destination])

        # 'x' is edge-connected, so only 'a' and 'b' are external inputs
        assert "x" not in g.inputs.all
        assert "a" in g.inputs.all
        assert "b" in g.inputs.all

    def test_cycle_requires_explicit_entrypoint(self):
        """Cycles must declare entrypoint and expose canonical required inputs."""

        @node(output_name="count")
        def counter(count):
            return count + 1

        with pytest.raises(GraphConfigError, match="explicit entrypoint"):
            Graph([counter])

        g = Graph([counter], entrypoint="counter")
        assert g.inputs.required == ("count",)
        assert g.inputs.optional == ()

    def test_complex_graph(self):
        """Test complex graph with mix of required, optional, and internal params."""

        @node(output_name="x")
        def step1(a, b=10):
            return a + b

        @node(output_name="y")
        def step2(x, c):
            return x * c

        @node(output_name="result")
        def step3(y, d=5):
            return y + d

        g = Graph([step1, step2, step3])

        # 'a' is required (no default)
        # 'b' is optional (has default)
        # 'c' is required (no default)
        # 'd' is optional (has default)
        # 'x' and 'y' are edge-connected (internal)
        assert set(g.inputs.required) == {"a", "c"}
        assert set(g.inputs.optional) == {"b", "d"}
        assert "x" not in g.inputs.all
        assert "y" not in g.inputs.all

    def test_multiple_destinations_same_param(self):
        """Test when multiple nodes receive the same external parameter."""

        @node(output_name="x")
        def node1(shared):
            return shared * 2

        @node(output_name="y")
        def node2(shared):
            return shared * 3

        g = Graph([node1, node2])

        # 'shared' appears only once in inputs even though 2 nodes use it
        assert g.inputs.required == ("shared",)

    def test_fan_out_internal_value(self):
        """Test internal value fanning out to multiple destinations."""

        @node(output_name="base")
        def source(a):
            return a * 2

        @node(output_name="x")
        def destination1(base):
            return base + 1

        @node(output_name="y")
        def destination2(base):
            return base + 2

        g = Graph([source, destination1, destination2])

        # 'base' is edge-connected, should not appear in inputs
        assert "base" not in g.inputs.all
        assert g.inputs.required == ("a",)


class TestGraphBind:
    """Test Graph.bind() and unbind() methods."""

    def test_basic_bind(self):
        """Test basic bind creates new graph with binding."""

        @node(output_name="result")
        def foo(x, y):
            return x + y

        g = Graph([foo])
        g2 = g.bind(x=10)

        # New graph has binding
        assert g2.inputs.bound == {"x": 10}

        # Original unchanged
        assert g.inputs.bound == {}

        # x should now be optional (has binding)
        assert "x" not in g2.inputs.required
        assert "x" in g2.inputs.optional

    def test_merge_bindings(self):
        """Test chaining bind calls merges bindings."""

        @node(output_name="result")
        def foo(x, y, z):
            return x + y + z

        g = Graph([foo])
        g2 = g.bind(x=1).bind(y=2)

        assert g2.inputs.bound == {"x": 1, "y": 2}
        assert set(g2.inputs.optional) == {"x", "y"}
        assert g2.inputs.required == ("z",)

    def test_override_binding(self):
        """Test binding same key twice overwrites."""

        @node(output_name="result")
        def foo(x):
            return x

        g = Graph([foo])
        g2 = g.bind(x=1).bind(x=2)

        assert g2.inputs.bound == {"x": 2}

    def test_bind_edge_produced_rejected(self):
        """Binding an active edge-produced value should be rejected."""

        @node(output_name="x")
        def source(a):
            return a * 2

        @node(output_name="result")
        def destination(x):
            return x + 1

        g = Graph([source, destination])

        with pytest.raises(ValueError, match="bind\\(\\) only accepts graph inputs in the current scope"):
            g.bind(x=10)

    def test_bind_former_intermediate_allowed_after_entrypoint_slice(self):
        """A former intermediate can be bound once slicing makes it an input."""

        @node(output_name="x")
        def source(a):
            return a * 2

        @node(output_name="result")
        def destination(x):
            return x + 1

        g = Graph([source, destination]).with_entrypoint("destination")
        configured = g.bind(x=10)
        assert configured.inputs.bound["x"] == 10

    def test_bind_unknown_key_raises(self):
        """Test binding a key not in graph.inputs.all raises ValueError."""

        @node(output_name="result")
        def foo(x):
            return x

        g = Graph([foo])

        # 'unknown' is not a graph input
        with pytest.raises(ValueError, match="not a graph input in the current scope"):
            g.bind(unknown=42)

    def test_original_unchanged_after_bind(self):
        """Test original graph is not mutated by bind."""

        @node(output_name="result")
        def foo(x, y):
            return x + y

        g = Graph([foo])
        original_bound = dict(g.inputs.bound)
        original_required = g.inputs.required

        g.bind(x=10)  # Create new graph, ignore result

        # Original graph unchanged
        assert g.inputs.bound == original_bound
        assert g.inputs.required == original_required

    def test_unbind_removes_binding(self):
        """Test unbind removes specific bindings."""

        @node(output_name="result")
        def foo(x, y, z):
            return x + y + z

        g = Graph([foo])
        g2 = g.bind(x=1, y=2, z=3)

        # Unbind specific keys
        g3 = g2.unbind("x", "z")

        assert g3.inputs.bound == {"y": 2}
        assert "x" in g3.inputs.required
        assert "y" in g3.inputs.optional
        assert "z" in g3.inputs.required

    def test_unbind_nonexistent_key_noop(self):
        """Test unbinding a non-bound key is a no-op."""

        @node(output_name="result")
        def foo(x):
            return x

        g = Graph([foo])
        g2 = g.bind(x=1)
        g3 = g2.unbind("y")  # 'y' not bound

        # No error, binding unchanged
        assert g3.inputs.bound == {"x": 1}

    def test_unbind_all_keys(self):
        """Test unbinding all keys."""

        @node(output_name="result")
        def foo(x, y):
            return x + y

        g = Graph([foo])
        g2 = g.bind(x=1, y=2)
        g3 = g2.unbind("x", "y")

        assert g3.inputs.bound == {}
        assert set(g3.inputs.required) == {"x", "y"}

    def test_bind_with_existing_binding(self):
        """Test binding when graph already has bindings."""

        @node(output_name="result")
        def foo(x, y, z):
            return x + y + z

        g = Graph([foo])
        g2 = g.bind(x=1)
        g3 = g2.bind(y=2)  # Add to existing binding

        assert g3.inputs.bound == {"x": 1, "y": 2}
        assert g2.inputs.bound == {"x": 1}  # g2 unchanged


class TestGraphFeatureProperties:
    """Test Graph has_* properties for feature detection."""

    def test_has_cycles_false(self):
        """Test has_cycles is False for DAG."""

        @node(output_name="x")
        def node_a(a):
            return a + 1

        @node(output_name="y")
        def node_b(x):
            return x * 2

        g = Graph([node_a, node_b])

        assert g.has_cycles is False

    def test_has_cycles_true(self):
        """Test has_cycles is True for cyclic graph."""

        @node(output_name="count")
        def counter(count):
            return count + 1

        g = Graph([counter], entrypoint="counter")

        assert g.has_cycles is True

    def test_has_async_nodes_false(self):
        """Test has_async_nodes is False when all nodes are sync."""

        @node(output_name="x")
        def sync_node_a(a):
            return a + 1

        @node(output_name="y")
        def sync_node_b(x):
            return x * 2

        g = Graph([sync_node_a, sync_node_b])

        assert g.has_async_nodes is False

    def test_has_async_nodes_true(self):
        """Test has_async_nodes is True when at least one node is async."""

        @node(output_name="x")
        def sync_node(a):
            return a + 1

        @node(output_name="y")
        async def async_node(x):
            return x * 2

        g = Graph([sync_node, async_node])

        assert g.has_async_nodes is True

    def test_has_async_nodes_all_async(self):
        """Test has_async_nodes is True when all nodes are async."""

        @node(output_name="x")
        async def async_node_a(a):
            return a + 1

        @node(output_name="y")
        async def async_node_b(x):
            return x * 2

        g = Graph([async_node_a, async_node_b])

        assert g.has_async_nodes is True


class TestGraphDefinitionHash:
    """Test Graph.definition_hash property for versioning."""

    def test_definition_hash_deterministic(self):
        """Test same graph produces same hash (deterministic)."""

        @node(output_name="x")
        def node_a(a):
            return a + 1

        @node(output_name="y")
        def node_b(x):
            return x * 2

        g1 = Graph([node_a, node_b])
        g2 = Graph([node_a, node_b])

        assert g1.definition_hash == g2.definition_hash

    def test_definition_hash_node_order_independent(self):
        """Test hash is same regardless of node list order."""

        @node(output_name="x")
        def node_a(a):
            return a + 1

        @node(output_name="y")
        def node_b(x):
            return x * 2

        g1 = Graph([node_a, node_b])
        g2 = Graph([node_b, node_a])  # Reversed order

        assert g1.definition_hash == g2.definition_hash

    def test_definition_hash_bindings_not_included(self):
        """Test bindings don't affect hash (not part of structure)."""

        @node(output_name="result")
        def foo(x, y):
            return x + y

        g1 = Graph([foo])
        g2 = g1.bind(x=10)
        g3 = g2.bind(y=20)

        # All should have same hash - bindings don't change structure
        assert g1.definition_hash == g2.definition_hash
        assert g2.definition_hash == g3.definition_hash

    def test_definition_hash_implementation_change(self):
        """Test hash changes when node implementation changes."""

        @node(output_name="result")
        def version1(x):
            return x + 1

        @node(output_name="result")
        def version2(x):
            return x + 2  # Different implementation

        g1 = Graph([version1])
        g2 = Graph([version2])

        # Different implementations -> different hashes
        assert g1.definition_hash != g2.definition_hash

    def test_definition_hash_is_sha256(self):
        """Test hash is SHA256 (64 hex characters)."""

        @node(output_name="result")
        def foo(x):
            return x

        g = Graph([foo])

        # SHA256 produces 64 hex characters
        assert len(g.definition_hash) == 64
        assert all(c in "0123456789abcdef" for c in g.definition_hash)

    def test_definition_hash_cached(self):
        """Test hash is cached (same object instance returns same hash)."""

        @node(output_name="result")
        def foo(x):
            return x

        g = Graph([foo])

        # Call twice, should be same object (cached)
        hash1 = g.definition_hash
        hash2 = g.definition_hash

        assert hash1 is hash2  # Same string object (cached)

    def test_definition_hash_structure_change(self):
        """Test hash changes when graph structure changes."""

        @node(output_name="x")
        def node_a(a):
            return a + 1

        @node(output_name="y")
        def node_b(x):
            return x * 2

        @node(output_name="z")
        def node_c(y):
            return y * 3

        g1 = Graph([node_a, node_b])
        g2 = Graph([node_a, node_b, node_c])  # Added node

        # Different structure -> different hash
        assert g1.definition_hash != g2.definition_hash


class TestGraphAsNode:
    """Test Graph.as_node() method for composition."""

    def test_as_node_uses_graph_name(self):
        """Test as_node() uses graph.name when present."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        gnode = g.as_node()

        assert gnode.name == "my_graph"

    def test_as_node_override_name(self):
        """Test as_node(name=...) overrides graph.name."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        gnode = g.as_node(name="override")

        assert gnode.name == "override"

    def test_as_node_no_name_raises(self):
        """Test as_node() raises when graph has no name and no override."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo])  # No name

        with pytest.raises(ValueError, match="GraphNode requires a name"):
            g.as_node()

    def test_graphnode_inputs_match_graph(self):
        """Test GraphNode.inputs matches graph.inputs.all."""

        @node(output_name="x")
        def step1(a: int, b: int = 10) -> int:
            return a + b

        @node(output_name="result")
        def step2(x: int, c: int) -> int:
            return x * c

        g = Graph([step1, step2], name="my_graph")
        gnode = g.as_node()

        # Graph inputs: required=(a, c), optional=(b,)
        assert set(gnode.inputs) == {"a", "b", "c"}
        assert set(gnode.inputs) == set(g.inputs.all)

    def test_graphnode_outputs_match_graph(self):
        """Test GraphNode.outputs matches graph.outputs."""

        @node(output_name="x")
        def step1(a: int) -> int:
            return a + 1

        @node(output_name="y")
        def step2(x: int) -> int:
            return x * 2

        g = Graph([step1, step2], name="my_graph")
        gnode = g.as_node()

        assert gnode.outputs == g.outputs
        assert gnode.outputs == ("x", "y")

    def test_graphnode_outputs_follow_active_entrypoint_scope(self):
        """GraphNode should not expose outputs from inactive upstream nodes."""

        @node(output_name="a")
        def produce(x: int) -> int:
            return x + 1

        @node(output_name="b")
        def consume(a: int) -> int:
            return a * 2

        scoped = Graph([produce, consume], name="inner").with_entrypoint("consume")
        gnode = scoped.as_node()

        assert gnode.inputs == ("a",)
        assert gnode.outputs == ("b",)
        outer = Graph([gnode])
        assert outer.has_cycles is False

    def test_graphnode_definition_hash_includes_boundary_surface(self):
        """GraphNode.definition_hash includes graph code and boundary projection."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        gnode = g.as_node()

        assert gnode.definition_hash != g.definition_hash
        assert gnode.definition_hash != g.as_node(namespaced=True).definition_hash

    def test_graphnode_graph_property(self):
        """Test GraphNode.graph property returns wrapped graph."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        gnode = g.as_node()

        assert gnode.graph is g


class TestGraphNodeOutputAnnotation:
    """Test GraphNode.output_annotation property for type extraction."""

    def test_single_typed_output(self):
        """Test GraphNode exposes output type from typed function."""

        @node(output_name="x")
        def inner_func(_a: int) -> str:
            return "hello"

        inner_graph = Graph([inner_func], name="inner")
        gn = inner_graph.as_node()

        assert gn.output_annotation == {"x": str}

    def test_multiple_outputs(self):
        """Test GraphNode exposes multiple output types."""

        @node(output_name="x")
        def func_a(_a: int) -> str:
            return ""

        @node(output_name="y")
        def func_b(_x: str) -> float:
            return 0.0

        g = Graph([func_a, func_b], name="multi")
        gn = g.as_node()

        assert gn.output_annotation == {"x": str, "y": float}

    def test_untyped_outputs(self):
        """Test GraphNode returns None for untyped outputs."""

        @node(output_name="x")
        def untyped(a):
            return a

        g = Graph([untyped], name="untyped")
        gn = g.as_node()

        assert gn.output_annotation == {"x": None}

    def test_mixed_typed_untyped(self):
        """Test GraphNode includes all outputs, None for untyped."""

        @node(output_name="x")
        def typed(_a: int) -> str:
            return ""

        @node(output_name="y")
        def untyped(x):
            return x

        g = Graph([typed, untyped], name="mixed")
        gn = g.as_node()

        # 'x' has type annotation, 'y' is None (untyped)
        assert gn.output_annotation == {"x": str, "y": None}

    def test_nested_graphnode(self):
        """Test output_annotation works with nested GraphNode."""

        @node(output_name="x")
        def inner(_a: int) -> str:
            return ""

        inner_graph = Graph([inner], name="inner")
        inner_gn = inner_graph.as_node()

        @node(output_name="y")
        def outer(_x: str) -> float:
            return 0.0

        outer_graph = Graph([inner_gn, outer], name="outer")
        outer_gn = outer_graph.as_node()

        # Both inner and outer produce typed outputs
        assert outer_gn.output_annotation == {"x": str, "y": float}

    def test_output_annotation_is_cached(self):
        """output_annotation is a cached_property — same object returned twice."""

        @node(output_name="x")
        def inner_func(_a: int) -> str:
            return "hello"

        gn = Graph([inner_func], name="inner").as_node()

        first = gn.output_annotation
        second = gn.output_annotation
        assert first is second

    def test_map_over_copy_recomputes_annotation(self):
        """Accessing output_annotation on original must not poison the map_over copy."""

        @node(output_name="x")
        def inner_func(_a: int) -> str:
            return "hello"

        gn = Graph([inner_func], name="inner").as_node()

        # Populate cache on original
        assert gn.output_annotation == {"x": str}

        # Copy via map_over — must recompute with list-wrapped type
        mapped = gn.map_over("_a")
        assert mapped.output_annotation == {"x": list[str]}

        # Original is unaffected
        assert gn.output_annotation == {"x": str}

    def test_rename_inputs_copy_does_not_inherit_stale_cache(self):
        """Renamed copy recomputes output_annotation independently of original."""

        @node(output_name="result")
        def inner_func(_a: int) -> float:
            return 0.0

        gn = Graph([inner_func], name="inner").as_node()

        # Populate cache on original
        assert gn.output_annotation == {"result": float}

        # Copy via rename_inputs rename — cache must be cleared
        renamed = gn.rename_inputs(_a="value")
        # output_annotation should still be correct (rename doesn't change output types)
        assert renamed.output_annotation == {"result": float}
        # But it must be a freshly computed object, not shared with original
        assert renamed.output_annotation is not gn.output_annotation


class TestGraphStrictTypes:
    """Test Graph strict_types parameter for type validation."""

    def test_strict_types_defaults_false(self):
        """Test strict_types defaults to False."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g = Graph([foo])

        assert g.strict_types is False

    def test_strict_types_true(self):
        """Test strict_types can be set to True."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g = Graph([foo], strict_types=True)

        assert g.strict_types is True

    def test_strict_types_preserved_through_bind(self):
        """Test strict_types is preserved through bind operation."""

        @node(output_name="result")
        def foo(x: int, y: int) -> int:
            return x + y

        g = Graph([foo], strict_types=True)
        g2 = g.bind(x=10)

        assert g2.strict_types is True

    def test_strict_types_preserved_through_unbind(self):
        """Test strict_types is preserved through unbind operation."""

        @node(output_name="result")
        def foo(x: int, y: int) -> int:
            return x + y

        g = Graph([foo], strict_types=True)
        g2 = g.bind(x=10)
        g3 = g2.unbind("x")

        assert g3.strict_types is True

    def test_strict_types_with_name(self):
        """Test strict_types works with name parameter."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g = Graph([foo], name="my_graph", strict_types=True)

        assert g.name == "my_graph"
        assert g.strict_types is True

    def test_strict_types_independent_per_graph(self):
        """Test each graph has its own strict_types setting."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g1 = Graph([foo], strict_types=True)
        g2 = Graph([foo], strict_types=False)

        assert g1.strict_types is True
        assert g2.strict_types is False


class TestStrictTypesValidation:
    """Test type validation when strict_types=True."""

    def test_strict_types_missing_input_annotation(self):
        """Test missing input annotation raises GraphConfigError."""

        @node(output_name="result")
        def producer() -> int:
            return 42

        @node(output_name="final")
        def consumer(result):  # Missing type annotation
            return result

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([producer, consumer], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Missing type annotation" in error_msg
        assert "consumer" in error_msg
        assert "result" in error_msg
        assert "How to fix" in error_msg

    def test_strict_types_missing_output_annotation(self):
        """Test missing output annotation raises GraphConfigError."""

        @node(output_name="result")
        def producer():  # Missing return type annotation
            return 42

        @node(output_name="final")
        def consumer(result: int) -> int:
            return result

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([producer, consumer], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Missing type annotation" in error_msg
        assert "producer" in error_msg
        assert "result" in error_msg
        assert "How to fix" in error_msg

    def test_strict_types_type_mismatch(self):
        """Test type mismatch raises GraphConfigError."""

        @node(output_name="result")
        def producer() -> int:
            return 42

        @node(output_name="final")
        def consumer(result: str) -> str:
            return result

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([producer, consumer], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg
        assert "producer" in error_msg
        assert "consumer" in error_msg
        assert "result" in error_msg
        assert "How to fix" in error_msg

    def test_strict_types_compatible_types_pass(self):
        """Test compatible types pass validation."""

        @node(output_name="result")
        def producer() -> int:
            return 42

        @node(output_name="final")
        def consumer(result: int) -> int:
            return result

        # Should not raise
        g = Graph([producer, consumer], strict_types=True)

        assert g.strict_types is True
        assert g.nx_graph.has_edge("producer", "consumer")

    def test_strict_types_union_compatible(self):
        """Test int is compatible with int | str."""

        @node(output_name="result")
        def producer() -> int:
            return 42

        @node(output_name="final")
        def consumer(result: int | str) -> str:
            return str(result)

        # Should not raise - int is compatible with int | str
        g = Graph([producer, consumer], strict_types=True)

        assert g.strict_types is True

    def test_strict_types_disabled_skips_validation(self):
        """Test type mismatch is ignored when strict_types=False."""

        @node(output_name="result")
        def producer() -> int:
            return 42

        @node(output_name="final")
        def consumer(result: str) -> str:
            return result

        # Should not raise - validation disabled
        g = Graph([producer, consumer], strict_types=False)

        assert g.strict_types is False
        assert g.nx_graph.has_edge("producer", "consumer")

    def test_strict_types_graphnode_output_compatible(self):
        """Test GraphNode output type validates correctly."""

        @node(output_name="x")
        def inner_func(_a: int) -> str:
            return "hello"

        inner_graph = Graph([inner_func], name="inner")
        inner_gn = inner_graph.as_node()

        @node(output_name="final")
        def outer_consumer(x: str) -> str:
            return x.upper()

        # Should not raise - GraphNode output str is compatible with str input
        g = Graph([inner_gn, outer_consumer], strict_types=True)

        assert g.strict_types is True
        assert g.nx_graph.has_edge("inner", "outer_consumer")

    def test_strict_types_graphnode_output_incompatible(self):
        """Test GraphNode output type mismatch raises error."""

        @node(output_name="x")
        def inner_func(_a: int) -> str:
            return "hello"

        inner_graph = Graph([inner_func], name="inner")
        inner_gn = inner_graph.as_node()

        @node(output_name="final")
        def outer_consumer(x: int) -> int:
            return x + 1

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([inner_gn, outer_consumer], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg
        assert "inner" in error_msg
        assert "outer_consumer" in error_msg
        assert "x" in error_msg

    def test_strict_types_chain_validation(self):
        """Test type validation works through a chain of nodes."""

        @node(output_name="a")
        def step1(x: int) -> int:
            return x + 1

        @node(output_name="b")
        def step2(a: int) -> str:
            return str(a)

        @node(output_name="c")
        def step3(b: str) -> float:
            return float(b)

        # Should not raise - all types are compatible
        g = Graph([step1, step2, step3], strict_types=True)

        assert g.strict_types is True
        assert g.nx_graph.number_of_edges() == 2

    def test_strict_types_chain_mismatch_detected(self):
        """Test type mismatch in middle of chain is detected."""

        @node(output_name="a")
        def step1(x: int) -> int:
            return x + 1

        @node(output_name="b")
        def step2(a: str) -> str:  # Expects str but a is int
            return a.upper()

        @node(output_name="c")
        def step3(b: str) -> float:
            return float(b)

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([step1, step2, step3], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg
        assert "step1" in error_msg
        assert "step2" in error_msg


class TestGraphNodeRename:
    """Test GraphNode rename operations (with_name, rename_inputs, rename_outputs)."""

    def test_with_name_returns_new_instance(self):
        """with_name returns new GraphNode with different name."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        original = g.as_node()
        renamed = original.with_name("new_name")

        assert original.name == "my_graph"
        assert renamed.name == "new_name"
        assert original is not renamed

    def test_with_name_preserves_graph_reference(self):
        """Renamed GraphNode shares same underlying Graph (immutable)."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        original = g.as_node()
        renamed = original.with_name("new_name")

        assert renamed.graph is original.graph
        assert renamed.definition_hash != original.definition_hash

    def test_rename_inputs_renames_inputs(self):
        """rename_inputs renames inputs in returned GraphNode."""

        @node(output_name="result")
        def foo(a: int, b: int) -> int:
            return a + b

        g = Graph([foo], name="my_graph")
        original = g.as_node()
        renamed = original.rename_inputs(a="x")

        assert original.inputs == ("a", "b")
        assert renamed.inputs == ("x", "b")

    def test_rename_outputs_renames_outputs(self):
        """rename_outputs renames outputs in returned GraphNode."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        original = g.as_node()
        renamed = original.rename_outputs(result="output")

        assert original.outputs == ("result",)
        assert renamed.outputs == ("output",)

    def test_with_rename_compat_aliases(self):
        """with_inputs and with_outputs remain compatibility aliases."""

        @node(output_name="result")
        def foo(a: int) -> int:
            return a * 2

        g = Graph([foo], name="my_graph")
        original = g.as_node()
        renamed = original.with_inputs(a="x").with_outputs(result="output")

        assert original.inputs == ("a",)
        assert original.outputs == ("result",)
        assert renamed.inputs == ("x",)
        assert renamed.outputs == ("output",)

    @pytest.mark.parametrize("alias", ["bad-name", "class", "_reserved"])
    def test_with_outputs_rejects_invalid_public_aliases(self, alias: str):
        """Flat GraphNode output aliases must follow public output-name rules."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")

        with pytest.raises(ValueError, match="Output alias"):
            g.as_node().with_outputs(result=alias)

    @pytest.mark.parametrize("alias", ["bad-name", "class", "_reserved"])
    def test_expose_rejects_invalid_public_output_aliases(self, alias: str):
        """Exposed GraphNode output aliases must follow public output-name rules."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="inner")

        with pytest.raises(ValueError, match="Expose alias"):
            g.as_node(namespaced=True).expose(result=alias)

    def test_namespaced_output_addresses_remain_valid(self):
        """Namespaced GraphNode addresses are internal projections, not aliases."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="inner")
        gn = g.as_node(namespaced=True)

        assert gn.outputs == ("inner.result",)

    def test_rename_preserves_inputs_outputs_types(self):
        """Renamed GraphNode has same tuple types for inputs/outputs."""

        @node(output_name="result")
        def foo(a: int, b: int = 10) -> int:
            return a + b

        g = Graph([foo], name="my_graph")
        gn = g.as_node().rename_inputs(a="x")

        assert isinstance(gn.inputs, tuple)
        assert isinstance(gn.outputs, tuple)

    def test_rename_inputs_nonexistent_raises(self):
        """Renaming non-existent input raises RenameError."""
        from hypergraph.nodes._rename import RenameError

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        gn = g.as_node()

        with pytest.raises(RenameError, match="'nonexistent' not found"):
            gn.rename_inputs(nonexistent="y")

    def test_rename_outputs_nonexistent_raises(self):
        """Renaming non-existent output raises RenameError."""
        from hypergraph.nodes._rename import RenameError

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        g = Graph([foo], name="my_graph")
        gn = g.as_node()

        with pytest.raises(RenameError, match="'nonexistent' not found"):
            gn.rename_outputs(nonexistent="y")

    def test_rename_history_tracked(self):
        """Rename history is tracked for error messages."""
        from hypergraph.nodes._rename import RenameError

        @node(output_name="result")
        def foo(a: int) -> int:
            return a * 2

        g = Graph([foo], name="my_graph")
        gn = g.as_node()
        renamed = gn.rename_inputs(a="x")

        # Try to rename 'a' again - should show history
        with pytest.raises(RenameError, match="'a' was renamed: a→x"):
            renamed.rename_inputs(a="y")

    def test_original_unchanged_after_rename(self):
        """Original GraphNode is not mutated by rename operations."""

        @node(output_name="result")
        def foo(a: int, b: int) -> int:
            return a + b

        g = Graph([foo], name="my_graph")
        original = g.as_node()
        original_inputs = original.inputs
        original_outputs = original.outputs
        original_name = original.name

        # Do multiple renames
        original.with_name("new_name")
        original.rename_inputs(a="x", b="y")
        original.rename_outputs(result="out")

        # Original unchanged
        assert original.name == original_name
        assert original.inputs == original_inputs
        assert original.outputs == original_outputs


class TestGraphNodeCapabilities:
    """Test GraphNode forwarding methods for universal capabilities.

    These tests verify that GraphNode correctly delegates has_default_for,
    get_default_for, get_input_type, and get_output_type to the inner graph.

    Note: Some tests may fail until GraphNode implements forwarding for
    has_default_for and get_default_for (documents expected behavior).
    """

    def test_has_default_for_with_default(self):
        """Inner graph has node with default, GraphNode.has_default_for returns True."""

        @node(output_name="result")
        def foo(x: int, y: int = 10) -> int:
            return x + y

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.has_default_for("y") is True

    def test_has_default_for_without_default(self):
        """Inner graph node has no default, returns False."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.has_default_for("x") is False

    def test_has_default_for_nonexistent_param(self):
        """Param not in inputs, returns False."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.has_default_for("nonexistent") is False

    def test_get_default_for_retrieves_value(self):
        """Get actual default value from inner graph."""

        @node(output_name="result")
        def foo(x: int, y: int = 42) -> int:
            return x + y

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.get_default_for("y") == 42

    def test_get_default_for_raises_on_no_default(self):
        """KeyError when param has no default."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x * 2

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        with pytest.raises(KeyError, match="x"):
            gn.get_default_for("x")

    def test_get_input_type_returns_type(self):
        """Returns type annotation from inner graph node."""

        @node(output_name="result")
        def foo(x: int, y: str) -> str:
            return f"{x}: {y}"

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.get_input_type("x") is int
        assert gn.get_input_type("y") is str

    def test_get_input_type_untyped_returns_none(self):
        """Returns None for untyped params."""

        @node(output_name="result")
        def foo(x):
            return x

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.get_input_type("x") is None

    def test_get_input_type_nonexistent_returns_none(self):
        """Returns None for nonexistent param."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.get_input_type("nonexistent") is None

    def test_get_output_type_returns_type(self):
        """Returns output type from inner graph node."""

        @node(output_name="result")
        def foo(x: int) -> str:
            return str(x)

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.get_output_type("result") is str

    def test_get_output_type_untyped_returns_none(self):
        """Returns None for untyped output."""

        @node(output_name="result")
        def foo(x):
            return x

        inner_graph = Graph([foo], name="inner")
        gn = inner_graph.as_node()

        assert gn.get_output_type("result") is None

    # --- Tests for bound inner graph values (GNODE-05) ---

    def test_bound_inner_graph_includes_bound_in_inputs(self):
        """Bound values remain in GraphNode.inputs (as optional)."""

        @node(output_name="result")
        def foo(x: int, y: int) -> int:
            return x + y

        inner_graph = Graph([foo], name="inner")
        bound_inner = inner_graph.bind(y=10)
        gn = bound_inner.as_node()

        # y is bound but still appears in inputs (can be overridden)
        assert "y" in gn.inputs

    def test_bound_inner_graph_preserves_unbound_inputs(self):
        """Unbound inputs still in GraphNode.inputs."""

        @node(output_name="result")
        def foo(x: int, y: int) -> int:
            return x + y

        inner_graph = Graph([foo], name="inner")
        bound_inner = inner_graph.bind(y=10)
        gn = bound_inner.as_node()

        # x is not bound, should still appear in inputs
        assert "x" in gn.inputs

    def test_bound_value_accessible_via_has_default(self):
        """Bound values act as defaults - has_default_for returns True."""

        @node(output_name="result")
        def foo(x: int, y: int) -> int:
            return x + y

        inner_graph = Graph([foo], name="inner")
        bound_inner = inner_graph.bind(y=10)
        gn = bound_inner.as_node()

        # y is bound, so has_default_for returns True (bound acts as default)
        assert gn.has_default_for("y") is True
        # get_default_for returns the bound value
        assert gn.get_default_for("y") == 10

    def test_nested_graphnode_with_bound_inner(self):
        """GraphNode of GraphNode with bound values - types flow correctly."""

        @node(output_name="intermediate")
        def inner_func(a: int, b: int = 5) -> str:
            return str(a + b)

        inner_graph = Graph([inner_func], name="inner")
        bound_inner = inner_graph.bind(b=10)
        inner_gn = bound_inner.as_node()

        @node(output_name="final")
        def outer_func(intermediate: str) -> int:
            return len(intermediate)

        outer_graph = Graph([inner_gn, outer_func], name="outer", strict_types=True)
        outer_gn = outer_graph.as_node()

        # Types should flow correctly: inner produces str, outer consumes str
        # The bare name resolves to int via inner_gn (which still exposes flat names)
        assert outer_gn.get_input_type("a") is int
        assert outer_gn.get_output_type("intermediate") is str
        assert outer_gn.get_output_type("final") is int

        assert "a" in outer_gn.inputs
        assert "b" in outer_gn.inputs
        assert outer_gn.has_default_for("b") is True
        assert outer_gn.get_default_for("b") == 10


class TestStrictTypesWithNestedGraphNode:
    """Tests for strict_types with nested GraphNode (GAP-04)."""

    def test_strict_types_propagates_to_inner_graph(self):
        """Inner graph respects strict_types from outer graph construction."""

        @node(output_name="x")
        def inner_typed(a: int) -> str:
            return str(a)

        inner_graph = Graph([inner_typed], name="inner")
        inner_gn = inner_graph.as_node()

        @node(output_name="y")
        def outer_typed(x: str) -> int:
            return len(x)

        # Outer graph with strict_types should validate inner's output type
        outer = Graph([inner_gn, outer_typed], strict_types=True)

        # Should pass validation - inner outputs str, outer expects str
        assert outer.strict_types is True

    def test_strict_types_detects_inner_outer_mismatch(self):
        """Type mismatch between inner output and outer input is detected."""

        @node(output_name="x")
        def inner_typed(a: int) -> int:
            return a * 2

        inner_graph = Graph([inner_typed], name="inner")
        inner_gn = inner_graph.as_node()

        @node(output_name="y")
        def outer_typed(x: str) -> str:  # Expects str, inner produces int
            return x.upper()

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([inner_gn, outer_typed], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg
        assert "inner" in error_msg
        assert "outer_typed" in error_msg

    def test_type_mismatch_at_graphnode_boundary(self):
        """Type error is detected at GraphNode input boundary."""

        @node(output_name="x")
        def producer() -> int:
            return 42

        @node(output_name="inner_result")
        def inner_consumer(a: str) -> str:  # Expects str
            return a

        inner_graph = Graph([inner_consumer], name="inner")
        inner_gn = inner_graph.as_node().rename_inputs(a="x")

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([producer, inner_gn], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg

    def test_nested_graphnode_chain_type_checking(self):
        """Multiple nested levels are type checked."""

        @node(output_name="a")
        def step1(x: int) -> str:
            return str(x)

        @node(output_name="b")
        def step2(a: str) -> float:
            return float(a)

        @node(output_name="c")
        def step3(b: float) -> int:
            return int(b)

        # Inner graph: int -> str -> float
        inner = Graph([step1, step2], name="inner")
        inner_gn = inner.as_node()

        # Outer: add step3 which expects float
        outer = Graph([inner_gn, step3], strict_types=True)

        # All types should match
        assert outer.strict_types is True
        # Should have edges from inner to step3
        assert outer.nx_graph.has_edge("inner", "step3")

    def test_nested_graphnode_chain_type_mismatch(self):
        """Type mismatch in nested chain is detected."""

        @node(output_name="a")
        def step1(x: int) -> str:
            return str(x)

        inner = Graph([step1], name="inner")
        inner_gn = inner.as_node()

        @node(output_name="b")
        def step2(a: int) -> int:  # Expects int, inner produces str
            return a * 2

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([inner_gn, step2], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg

    def test_deeply_nested_graphnode_type_checking(self):
        """Three levels of GraphNode nesting with type checking."""

        @node(output_name="x")
        def level3_node(a: int) -> str:
            return str(a)

        level3 = Graph([level3_node], name="level3")

        @node(output_name="y")
        def level2_node(x: str) -> float:
            return float(x)

        level2 = Graph([level3.as_node(), level2_node], name="level2")

        @node(output_name="z")
        def level1_node(y: float) -> int:
            return int(y)

        # All types should match through the chain
        level1 = Graph([level2.as_node(), level1_node], strict_types=True)

        assert level1.strict_types is True
        # Verify the chain exists
        assert "level2" in level1.nodes
        assert "level1_node" in level1.nodes

    def test_graphnode_with_multiple_outputs_type_checked(self):
        """GraphNode with multiple outputs has all outputs type checked."""

        @node(output_name=("a", "b"))
        def multi_output(x: int) -> tuple[str, float]:
            return str(x), float(x)

        inner = Graph([multi_output], name="inner")
        inner_gn = inner.as_node()

        @node(output_name="c")
        def consumer_a(a: str) -> int:
            return len(a)

        @node(output_name="d")
        def consumer_b(b: float) -> int:
            return int(b)

        # Both outputs should match their consumers
        outer = Graph([inner_gn, consumer_a, consumer_b], strict_types=True)

        assert outer.strict_types is True
        assert outer.nx_graph.has_edge("inner", "consumer_a")
        assert outer.nx_graph.has_edge("inner", "consumer_b")

    def test_graphnode_with_multiple_outputs_mismatch(self):
        """Type mismatch detected when one of multiple outputs doesn't match."""

        @node(output_name=("a", "b"))
        def multi_output(x: int) -> tuple[str, float]:
            return str(x), float(x)

        inner = Graph([multi_output], name="inner")
        inner_gn = inner.as_node()

        @node(output_name="c")
        def consumer_a(a: str) -> int:  # Correct type
            return len(a)

        @node(output_name="d")
        def consumer_b(b: str) -> int:  # Wrong type - expects str, gets float
            return len(b)

        with pytest.raises(GraphConfigError) as exc_info:
            Graph([inner_gn, consumer_a, consumer_b], strict_types=True)

        error_msg = str(exc_info.value)
        assert "Type mismatch" in error_msg
        assert "b" in error_msg


class TestCycleSameOutput:
    """Test that duplicate outputs require ordering (emit/wait_for) or mutex (exclusive gate)."""

    def test_unordered_producers_in_cycle_rejected(self):
        """Two unordered producers in a cycle should raise GraphConfigError."""
        from hypergraph.nodes.gate import END, route

        @node(output_name="messages")
        def accumulate_query(messages: list, query: str) -> list:
            return messages + [{"role": "user", "content": query}]

        @node(output_name="messages")
        def accumulate_response(messages: list, response: str) -> list:
            return messages + [{"role": "assistant", "content": response}]

        @route(targets=["accumulate_query", END])
        def should_continue(messages: list) -> str:
            return END if len(messages) >= 4 else "accumulate_query"

        with pytest.raises(GraphConfigError):
            Graph([accumulate_query, accumulate_response, should_continue])

    def test_ordered_via_emit_wait_for_allowed(self):
        """Two producers with emit/wait_for ordering should be allowed."""
        from hypergraph.nodes.gate import END, route

        @node(output_name="messages", emit="query_done")
        def accumulate_query(messages: list, query: str) -> list:
            return messages + [{"role": "user", "content": query}]

        @node(output_name="messages", wait_for="query_done")
        def accumulate_response(messages: list, response: str) -> list:
            return messages + [{"role": "assistant", "content": response}]

        @route(targets=["accumulate_query", END])
        def should_continue(messages: list) -> str:
            return END if len(messages) >= 4 else "accumulate_query"

        graph = Graph([accumulate_query, accumulate_response, should_continue], entrypoint="accumulate_query")
        assert graph is not None

    def test_ordered_via_emit_wait_for_runs(self):
        """Ordered producers should execute end-to-end."""
        from hypergraph.nodes.gate import END, route
        from hypergraph.runners.sync import SyncRunner

        @node(output_name="messages", emit="query_done")
        def accumulate_query(messages: list, query: str) -> list:
            return messages + [{"role": "user", "content": query}]

        @node(output_name="messages", wait_for="query_done")
        def accumulate_response(messages: list, response: str) -> list:
            return messages + [{"role": "assistant", "content": response}]

        @route(targets=["accumulate_query", END])
        def should_continue(messages: list) -> str:
            return END if len(messages) >= 4 else "accumulate_query"

        graph = Graph([accumulate_query, accumulate_response, should_continue], entrypoint="accumulate_query")
        runner = SyncRunner()
        result = runner.run(graph, {"messages": [], "query": "hi", "response": "hello"})
        assert "messages" in result
        assert len(result["messages"]) >= 2

    def test_non_cycle_same_output_still_raises(self):
        """Two nodes producing 'result' in a plain DAG should still raise."""

        @node(output_name="result")
        def producer_a(x: int) -> int:
            return x + 1

        @node(output_name="result")
        def producer_b(y: int) -> int:
            return y + 2

        with pytest.raises(GraphConfigError):
            Graph([producer_a, producer_b])

    def test_self_producers_property(self):
        """graph should expose self_producers mapping output to producer sets."""
        from hypergraph.nodes.gate import END, route

        @node(output_name="messages", emit="query_done")
        def accumulate_query(messages: list, query: str) -> list:
            return messages + [{"role": "user", "content": query}]

        @node(output_name="messages", wait_for="query_done")
        def accumulate_response(messages: list, response: str) -> list:
            return messages + [{"role": "assistant", "content": response}]

        @route(targets=["accumulate_query", END])
        def should_continue(messages: list) -> str:
            return END if len(messages) >= 4 else "accumulate_query"

        graph = Graph([accumulate_query, accumulate_response, should_continue], entrypoint="accumulate_query")

        assert hasattr(graph, "self_producers")
        producers = graph.self_producers
        assert producers["messages"] == {"accumulate_query", "accumulate_response"}

    def test_mixed_mutex_and_ordered_allowed(self):
        """3 producers: pair (A,B) mutex via exclusive gate, pairs (A,C) and (B,C) ordered."""
        from hypergraph.nodes.gate import route

        @node(output_name="result", emit="c_done")
        def producer_c(x: int) -> int:
            return x * 10

        @node(output_name="result", wait_for="c_done")
        def branch_a(x: int) -> int:
            return x + 1

        @node(output_name="result", wait_for="c_done")
        def branch_b(x: int) -> int:
            return x + 2

        @route(targets=["branch_a", "branch_b"])
        def decide(x: int) -> str:
            return "branch_a" if x > 0 else "branch_b"

        @node(output_name="final")
        def consumer(result: int) -> int:
            return result

        # branch_a and branch_b are mutex (exclusive gate).
        # producer_c is ordered before both via emit/wait_for.
        graph = Graph([decide, branch_a, branch_b, producer_c, consumer])
        assert graph is not None

    def test_multiple_shared_outputs_checked(self):
        """Two nodes sharing two output names: edges for both removed before checking."""
        from hypergraph.nodes.gate import END, route

        @node(output_name=("x", "y"), emit="a_done")
        def producer_a(seed: int) -> tuple[int, int]:
            return seed, seed + 1

        @node(output_name=("x", "y"), wait_for="a_done")
        def producer_b(seed: int) -> tuple[int, int]:
            return seed * 2, seed * 3

        @route(targets=["producer_a", END])
        def loop(x: int, y: int) -> str:
            return END if x > 10 else "producer_a"

        graph = Graph([producer_a, producer_b, loop], entrypoint="producer_a")
        assert graph is not None

    def test_error_message_suggests_fix(self):
        """Error message should mention emit/wait_for and exclusive gate as fixes."""

        @node(output_name="result")
        def producer_a(x: int) -> int:
            return x + 1

        @node(output_name="result")
        def producer_b(y: int) -> int:
            return y + 2

        with pytest.raises(GraphConfigError, match=r"emit.*wait_for|wait_for.*emit"):
            Graph([producer_a, producer_b])


class TestImplicitShadowElimination:
    """Implicit producer-edge shadow elimination semantics."""

    def test_removes_shadowed_producer_edge_when_all_paths_cross_other_producer(self):
        """For input p on consumer v, keep only realizable producer edge(s)."""

        @node(output_name="p", emit="a_done")
        def producer_a(seed: int) -> int:
            return seed + 1

        @node(output_name="p", wait_for="a_done")
        def producer_b(p: int) -> int:
            return p * 2

        @node(output_name="out")
        def consumer(p: int) -> int:
            return p

        graph = Graph([producer_a, producer_b, consumer], entrypoint="producer_a")

        # a -> consumer(p) is shadowed by a -> b -> consumer where b is another
        # producer of p, so only b should remain wired to consumer.p.
        producers = graph.input_data_producers["consumer"]["p"]
        assert producers == frozenset({"producer_b"})
        assert not graph.nx_graph.has_edge("producer_a", "consumer")
        assert graph.nx_graph.has_edge("producer_b", "consumer")

    def test_raises_when_shadow_elimination_leaves_no_realizable_producer(self):
        """If all candidate producer edges are shadowed, construction fails."""
        from hypergraph.nodes.gate import END, route

        @node(output_name="x")
        def producer_a(x: int) -> int:
            return x + 1

        @node(output_name="x")
        def producer_b(x: int) -> int:
            return x + 2

        @node(output_name="y")
        def consumer(x: int) -> int:
            return x

        @route(targets=["producer_a", END])
        def loop(y: int) -> str:
            return "producer_a"

        with pytest.raises(GraphConfigError, match="competing producers"):
            Graph([producer_a, producer_b, consumer, loop], entrypoint="producer_a")


class TestAddNodes:
    """Test Graph.add_nodes() for incremental graph construction."""

    def test_basic_add_creates_edges(self):
        """Adding a node that produces a needed input creates auto-edges."""

        @node(output_name="x")
        def source(a: int) -> int:
            return a * 2

        @node(output_name="result")
        def consumer(x: int) -> int:
            return x + 1

        g = Graph([consumer])
        assert "x" in g.inputs.required

        g2 = g.add_nodes(source)
        assert "x" not in g2.inputs.all
        assert "a" in g2.inputs.required
        assert g2.nx_graph.has_edge("source", "consumer")

    def test_multiple_nodes(self):
        """Adding several nodes at once."""

        @node(output_name="x")
        def step1(a: int) -> int:
            return a + 1

        @node(output_name="y")
        def step2(x: int) -> int:
            return x * 2

        @node(output_name="result")
        def step3(y: int) -> int:
            return y + 3

        g = Graph([step3])
        g2 = g.add_nodes(step1, step2)

        assert g2.nx_graph.has_edge("step1", "step2")
        assert g2.nx_graph.has_edge("step2", "step3")
        assert g2.inputs.required == ("a",)

    def test_duplicate_name_raises(self):
        """Adding a node with same name as existing raises GraphConfigError."""

        @node(output_name="x")
        def foo(a: int) -> int:
            return a

        g = Graph([foo])

        @node(output_name="y")
        def foo(a: int) -> int:  # noqa: F811
            return a * 2

        with pytest.raises(GraphConfigError, match="Duplicate node name"):
            g.add_nodes(foo)

    def test_output_conflict_raises(self):
        """Adding a node with conflicting output raises GraphConfigError."""

        @node(output_name="result")
        def existing(x: int) -> int:
            return x

        @node(output_name="result")
        def conflicting(y: int) -> int:
            return y

        g = Graph([existing])

        with pytest.raises(GraphConfigError, match="Multiple nodes produce"):
            g.add_nodes(conflicting)

    def test_bind_preserved(self):
        """Bindings that remain valid are preserved."""

        @node(output_name="result")
        def foo(x: int, y: int) -> int:
            return x + y

        g = Graph([foo]).bind(x=10)

        @node(output_name="extra")
        def bar(result: int) -> int:
            return result * 2

        g2 = g.add_nodes(bar)
        assert g2.inputs.bound == {"x": 10}

    def test_bind_becomes_edge_produced_after_add_nodes_raises(self):
        """Bound key that becomes edge-produced after add_nodes must be unbound first."""

        @node(output_name="result")
        def consumer(x: int) -> int:
            return x + 1

        g = Graph([consumer]).bind(x=10)

        @node(output_name="x")
        def producer(a: int) -> int:
            return a * 2

        with pytest.raises(ValueError, match=r"no longer valid.*unbind"):
            g.add_nodes(producer)

    def test_bind_becomes_emit_only_raises(self):
        """Bound key that becomes emit-only after add_nodes raises ValueError."""

        @node(output_name="result")
        def consumer(done: int) -> int:
            return done

        g = Graph([consumer]).bind(done=42)

        @node(output_name="x", emit="done")
        def producer(a: int) -> int:
            return a

        with pytest.raises(ValueError, match=r"no longer valid.*unbind"):
            g.add_nodes(producer)

    def test_unbind_then_add_works(self):
        """unbind() before add_nodes() resolves bind conflicts."""

        @node(output_name="result")
        def consumer(x: int) -> int:
            return x + 1

        g = Graph([consumer]).bind(x=10)

        @node(output_name="x")
        def producer(a: int) -> int:
            return a * 2

        g2 = g.unbind("x").add_nodes(producer)
        assert "x" not in g2.inputs.all
        assert g2.nx_graph.has_edge("producer", "consumer")

    def test_select_preserved(self):
        """Selected outputs are preserved."""

        @node(output_name="x")
        def step1(a: int) -> int:
            return a

        @node(output_name="y")
        def step2(x: int) -> int:
            return x * 2

        g = Graph([step1, step2]).select("y")

        @node(output_name="z")
        def step3(y: int) -> int:
            return y + 1

        g2 = g.add_nodes(step3)
        assert g2.selected == ("y",)

    def test_name_and_strict_types_preserved(self):
        """Graph name and strict_types carry over."""

        @node(output_name="x")
        def step1(a: int) -> int:
            return a

        g = Graph([step1], name="my_graph", strict_types=True)

        @node(output_name="y")
        def step2(x: int) -> int:
            return x * 2

        g2 = g.add_nodes(step2)
        assert g2.name == "my_graph"
        assert g2.strict_types is True

    def test_gate_target_filled(self):
        """Adding a node that a gate targets resolves the route."""
        from hypergraph.nodes.gate import END, route

        @route(targets=["process", END])
        def decide(x: int) -> str:
            return "process" if x > 0 else END

        @node(output_name="result")
        def process(x: int) -> int:
            return x * 2

        # Build incrementally via add_nodes
        g_base = Graph([process])
        g_added = g_base.add_nodes(decide)

        # Build with both nodes at once
        g_direct = Graph([decide, process])

        # Both should have the control edge
        assert g_added.nx_graph.has_edge("decide", "process")
        assert g_direct.nx_graph.has_edge("decide", "process")

    def test_empty_call(self):
        """add_nodes() with no arguments returns equivalent graph."""

        @node(output_name="result")
        def foo(x: int) -> int:
            return x

        g = Graph([foo])
        g2 = g.add_nodes()

        assert set(g2.nodes.keys()) == set(g.nodes.keys())
        assert g2.outputs == g.outputs
        assert g2.inputs.required == g.inputs.required

    def test_original_unchanged(self):
        """Original graph is not mutated."""

        @node(output_name="x")
        def step1(a: int) -> int:
            return a

        g = Graph([step1])
        original_nodes = set(g.nodes.keys())

        @node(output_name="y")
        def step2(x: int) -> int:
            return x * 2

        g.add_nodes(step2)

        assert set(g.nodes.keys()) == original_nodes


class TestSharedParams:
    """Tests for Graph(shared=...) parameter."""

    def test_shared_excludes_from_auto_wiring(self):
        """Shared params don't create data edges."""

        @node(output_name="messages")
        def add_msg(messages: list, text: str) -> list:
            return [*messages, text]

        @node(output_name="response")
        def respond(messages: list) -> str:
            return "ok"

        g = Graph(
            [add_msg, respond],
            shared=["messages"],
            edges=[(add_msg, respond)],
            entrypoint="add_msg",
        )
        # messages is shared — no data edge for it, only ordering
        edge_data = g.nx_graph.edges["add_msg", "respond"]
        assert "messages" not in edge_data.get("value_names", [])

    def test_shared_plus_explicit_does_not_drop_inferred(self):
        """Explicit edges in shared mode union with auto-inferred data edges."""

        @node(output_name=("a", "b", "s"))
        def producer(seed: int) -> tuple[int, int, int]:
            return seed, seed + 1, seed + 2

        @node(output_name="out")
        def consumer(a: int, b: int) -> int:
            return a + b

        # shared=["s"] excludes s. Explicit edge for "a" should NOT drop "b".
        g = Graph([producer, consumer], shared=["s"], edges=[(producer, consumer, "a")])
        assert g.inputs.required == ("seed",)
        edge_vals = g.nx_graph.edges["producer", "consumer"]["value_names"]
        assert "a" in edge_vals
        assert "b" in edge_vals

    def test_shared_unknown_param_rejected(self):
        """Shared params must be produced by at least one node."""

        @node(output_name="x")
        def step(seed: int) -> int:
            return seed

        with pytest.raises(GraphConfigError, match="shared params"):
            Graph([step], shared=["nonexistent"])

    def test_shared_emit_only_param_rejected(self):
        """Shared params must refer to data outputs, not emit-only signals."""

        @node(output_name="x", emit="ready")
        def step(seed: int) -> int:
            return seed

        with pytest.raises(GraphConfigError, match="shared params.*data output"):
            Graph([step], shared="ready")

    def test_shared_rejects_mixed_data_and_emit_producers(self):
        """Shared params cannot be emit-only on any producer."""

        @node(output_name="ready")
        def data_ready(x: int) -> int:
            return x

        @node(emit="ready")
        def signal_ready(y: int) -> None:
            return None

        with pytest.raises(GraphConfigError, match="shared params.*emit-only signal"):
            Graph([data_ready, signal_ready], shared="ready")

    def test_shared_required_at_run_time(self):
        """Shared params appear in required inputs."""

        @node(output_name="messages")
        def add_msg(messages: list, text: str) -> list:
            return [*messages, text]

        @node(output_name="response")
        def respond(messages: list) -> str:
            return "ok"

        g = Graph(
            [add_msg, respond],
            shared=["messages"],
            edges=[(add_msg, respond)],
            entrypoint="add_msg",
        )
        assert "messages" in g.inputs.required

    def test_shared_accepts_single_string(self):
        """shared='x' is normalized to one shared param (not split chars)."""

        @node(output_name="messages")
        def add_msg(messages: list, text: str) -> list:
            return [*messages, text]

        @node(output_name="response")
        def respond(messages: list) -> str:
            return "ok"

        g = Graph(
            [add_msg, respond],
            shared="messages",
            edges=[(add_msg, respond)],
            entrypoint=add_msg,
        )
        edge_data = g.nx_graph.edges["add_msg", "respond"]
        assert "messages" not in edge_data.get("value_names", [])
        assert "messages" in g.inputs.required
