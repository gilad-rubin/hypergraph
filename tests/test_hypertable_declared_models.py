"""A column declared as a Pydantic model or a dataclass is stored field by field.

Reads return plain dicts and lists, and a node that declares the model gets the
model back when it runs on stored values. Both shipped stores keep the same data.
"""

from __future__ import annotations

import dataclasses
import enum
import sys
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, IntEnum
from typing import Annotated, Any, ClassVar, List, Literal, Optional  # noqa: UP035

import pyarrow as pa
import pytest
from pydantic import BaseModel, ConfigDict, Field, RootModel, computed_field, create_model, field_serializer

from hypergraph import Graph, interrupt, node
from hypergraph.materialization import RowStatus, SqliteTableStore, python_type_to_arrow
from hypergraph.materialization._lancedb_store import LanceDBStore
from hypergraph.runners import AsyncRunner, SyncRunner

CALLS: list[str] = []


class Section(BaseModel):
    heading: str
    page: int | None = None
    score: float = 0.5


class Meta(BaseModel):
    title: str
    lang: str = "en"
    reviewed: bool | None = None
    tags: list[str] = []
    sections: list[Section] = []
    cover: Section | None = None


@dataclass
class Box:
    left: float
    label: str | None = None


@dataclass
class Layout:
    boxes: list[Box]
    sizes: list[int]
    area: float = dataclasses.field(init=False, default=0.0)

    def __post_init__(self):
        self.area = sum(box.left for box in self.boxes)


@pytest.fixture(params=["lance", "sqlite"])
def open_store(request, tmp_path):
    """Opens the same store again on every call."""
    opened = []

    def open_again():
        opened.append(LanceDBStore(tmp_path / "store") if request.param == "lance" else SqliteTableStore(tmp_path / "store.db"))
        return opened[-1]

    yield open_again
    for store in opened:
        if isinstance(store, SqliteTableStore):
            store.close()


@pytest.fixture(autouse=True)
def _reset():
    CALLS.clear()


@node(output_name="meta")
def read_meta(text: str) -> Meta | None:
    CALLS.append("read_meta")
    if text == "blank":
        return None
    sections = [Section(heading=part, page=index or None) for index, part in enumerate(text.split())]
    return Meta(title=text.upper(), tags=["b", "a"], sections=sections, cover=sections[0] if len(sections) > 1 else None)


@node(output_name="headline")
def headline(meta: Meta | None, suffix: str) -> str:
    CALLS.append("headline")
    if meta is None:
        return suffix
    assert isinstance(meta, Meta) and all(isinstance(section, Section) for section in meta.sections)
    return f"{meta.title}{suffix}"


@node(output_name="layout")
def read_layout(text: str) -> Layout:
    CALLS.append("read_layout")
    return Layout(boxes=[Box(left=float(len(part)), label=None if len(part) > 4 else part) for part in text.split()], sizes=[len(text)])


@node(output_name="widest")
def widest(layout: Layout, suffix: str) -> str:
    CALLS.append("widest")
    assert isinstance(layout, Layout) and all(isinstance(box, Box) for box in layout.boxes)
    return f"{max(box.left for box in layout.boxes)}/{layout.area}{suffix}"


@node(output_name="sections")
def read_sections(text: str) -> list[Section]:
    CALLS.append("read_sections")
    return [Section(heading=part) for part in text.split()]


@node(output_name="outline")
def outline(sections: list[Section], suffix: str) -> str:
    CALLS.append("outline")
    assert all(isinstance(section, Section) for section in sections)
    return "/".join(section.heading for section in sections) + suffix


def _documents(store, runner=None):
    nodes = [read_meta, headline, read_layout, widest, read_sections, outline]
    return Graph(nodes).as_table(identity="doc_id", store=store, runner=runner or SyncRunner())


def test_models_and_dataclasses_reopen_as_the_plain_data_they_were(open_store):
    table = _documents(open_store())
    table.insert(doc_id="d1", text="alpha beta", suffix="!")
    table.insert(doc_id="d2", text="gamma", suffix="!")
    table.insert(doc_id="d3", text="blank", suffix="!")

    rows = {row["doc_id"]: row for row in _documents(open_store()).rows()}

    alpha, beta = ({"heading": "alpha", "page": None, "score": 0.5}, {"heading": "beta", "page": 1, "score": 0.5})
    assert rows["d1"]["meta"] == {
        "title": "ALPHA BETA",
        "lang": "en",
        "reviewed": None,
        "tags": ["b", "a"],
        "sections": [alpha, beta],
        "cover": alpha,
    }
    assert rows["d2"]["meta"]["cover"] is None
    assert rows["d3"]["meta"] is None
    assert rows["d1"]["layout"] == {"boxes": [{"left": 5.0, "label": None}, {"left": 4.0, "label": "beta"}], "sizes": [10], "area": 9.0}
    assert rows["d1"]["sections"] == [alpha, {**beta, "page": None}]
    assert _documents(open_store()).rows(limit=1, columns=["meta"]) == [{"meta": rows["d1"]["meta"]}]


@pytest.mark.parametrize("runner", [SyncRunner, AsyncRunner])
async def test_a_node_run_on_stored_values_gets_the_type_it_declares(open_store, runner):
    async def call(result):
        return await result if hasattr(result, "__await__") else result

    await call(_documents(open_store(), runner()).insert(doc_id="d1", text="alpha beta", suffix="!"))
    CALLS.clear()

    table = _documents(open_store(), runner())
    await call(table.update("d1", suffix="?"))

    assert sorted(CALLS) == ["headline", "outline", "widest"]
    row = table.get("d1")
    assert (row["headline"], row["widest"], row["outline"]) == ("ALPHA BETA?", "5.0/9.0?", "alpha/beta?")


def test_a_derived_model_is_unchanged_on_the_next_sync(open_store):
    item = {"doc_id": "d1", "text": "alpha beta", "suffix": "!"}
    _documents(open_store()).insert(**item)
    CALLS.clear()

    table = _documents(open_store())
    assert table.status().is_fresh
    assert table.sync([item]).skipped == 1
    assert CALLS == []


@node(output_name="title")
def take_title(meta: Meta) -> str:
    CALLS.append(meta.lang)
    return meta.title


@node(output_name="length")
def take_length(text: str) -> int:
    CALLS.append("length")
    return len(text)


def _sources(store):
    return Graph([take_title, take_length]).as_table(identity="doc_id", store=store)


def test_a_source_model_is_one_value_however_it_is_given(open_store):
    meta = Meta(title="Intro", sections=[Section(heading="a")])
    _sources(open_store()).insert(doc_id="d1", meta=meta, text="x")
    CALLS.clear()

    for same in (meta, meta.model_copy(deep=True), meta.model_dump()):
        assert _sources(open_store()).sync([{"doc_id": "d1", "meta": same, "text": "x"}]).skipped == 1
    assert CALLS == []


def test_a_changed_field_reruns_what_reads_the_model_and_nothing_else(open_store):
    meta = Meta(title="Intro", sections=[Section(heading="a")])
    table = _sources(open_store())
    table.insert(doc_id="d1", meta=meta, text="x")
    CALLS.clear()

    changed = meta.model_copy(update={"sections": [Section(heading="b")]})
    assert table.sync([{"doc_id": "d1", "meta": changed, "text": "x"}]).updated == 1

    assert CALLS == ["en"]
    assert table.get("d1")["meta"]["sections"][0]["heading"] == "b"


def test_a_field_left_out_of_a_dict_takes_its_default_on_every_run(open_store):
    table = _sources(open_store())
    table.insert(doc_id="d1", meta={"title": "Intro"}, text="x")
    table.rederive_row("d1")
    _sources(open_store()).rederive_row("d1", text="y")

    assert sorted(CALLS) == ["en"] * 3 + ["length"] * 3
    assert table.sync([{"doc_id": "d1", "meta": {"title": "Intro"}, "text": "y"}]).skipped == 1


def test_a_value_that_does_not_fit_its_model_fails_the_row(open_store):
    raising = _sources(open_store())
    with pytest.raises(ValueError, match="'meta' does not fit"):
        raising.insert(doc_id="d1", meta={"lang": "en"}, text="x")
    assert raising.get("d1") is None

    storing = Graph([take_title]).as_table(identity="doc_id", store=open_store(), on_error="store", name="kept")
    receipt = storing.insert(doc_id="d1", meta={"lang": "en"})
    assert receipt.status is RowStatus.ERROR and "does not fit" in receipt.error


class Page(BaseModel):
    page_id: str
    section: Section
    note: str | None = None


class Verdict(BaseModel):
    good: bool
    reasons: list[str] = []


@node(output_name="pages")
def split_pages(text: str) -> list[Page]:
    CALLS.append("split")
    return [Page(page_id=f"p{index}", section=Section(heading=part)) for index, part in enumerate(text.split())]


@node(output_name="verdict")
def judge(section: Section) -> Verdict:
    assert isinstance(section, Section)
    CALLS.append(section.heading)
    return Verdict(good=section.heading != "bad", reasons=[section.heading])


@node(output_name="mark")
def mark(verdict: Verdict, symbol: str) -> str:
    assert isinstance(verdict, Verdict)
    return f"{symbol}{verdict.good}"


def _pages(store, symbol="#"):
    pages = Graph([judge, mark], name="page").as_node().map_over("pages", identity="page_id")
    return Graph([split_pages, pages]).bind(symbol=symbol).as_table(identity="doc_id", store=store)


def test_mapped_items_carry_models_in_and_out(open_store):
    item = {"doc_id": "d1", "text": "fine bad"}
    table = _pages(open_store())
    table.insert(**item)

    pages = {row["page_id"]: row for row in _pages(open_store()).child("page").rows(parent="d1")}
    assert pages["p0"]["section"] == {"heading": "fine", "page": None, "score": 0.5}
    assert pages["p1"]["verdict"] == {"good": False, "reasons": ["bad"]}
    assert pages["p0"]["mark"] == "#True"

    CALLS.clear()
    table = _pages(open_store())
    assert table.status().is_fresh
    assert table.sync([item]).skipped == 1
    assert CALLS == []

    rebound = _pages(open_store(), symbol="*")
    rebound.sync([item])
    assert "fine" not in CALLS and "bad" not in CALLS
    assert {row["mark"] for row in rebound.child("page").rows()} == {"*True", "*False"}

    CALLS.clear()
    rebound.update("d1", text="fine worse")
    assert [name for name in CALLS if name != "split"] == ["worse"]


@node(output_name=("meta", "pages"))
def read_both(text: str) -> tuple[Meta, list[dict]]:
    return Meta(title=text), [{"page_id": f"p{index}", "page_text": part} for index, part in enumerate(text.split())]


@node(output_name="loud")
def shout(page_text: str) -> str:
    return page_text.upper()


def test_repairing_a_child_leaves_an_equal_model_beside_it_alone(open_store):
    store = open_store()
    pages = Graph([shout], name="page").as_node().map_over("pages", identity="page_id")
    table = Graph([read_both, pages]).as_table(identity="doc_id", store=store)
    table.insert(doc_id="d1", text="alpha beta")
    assert table.get("d1")["meta"]["title"] == "alpha beta"
    before = store.read_rows("doc")
    store.delete_rows("page", [("page_id", "eq", "p1")])

    assert table.sync([{"doc_id": "d1", "text": "alpha beta"}]).healed == 1

    assert store.read_rows("doc") == before
    assert len(table.child("page").rows()) == 2


def test_a_renamed_input_and_a_nested_graph_keep_the_declared_type(open_store):
    renamed = take_title.rename_inputs(meta="front").rename_outputs(title="front_title")
    nested = Graph([take_title.rename_inputs(meta="back")], name="inner").as_node()
    table = Graph([renamed, nested, take_length]).as_table(identity="doc_id", store=open_store())
    table.insert(doc_id="d1", front=Meta(title="F"), back=Meta(title="B"), text="x")
    CALLS.clear()

    table.rederive_row("d1")

    row = table.get("d1")
    assert (row["front"]["title"], row["back"]["title"]) == ("F", "B")
    assert (row["front_title"], row["title"]) == ("F", "B")
    assert sorted(CALLS) == ["en", "en", "length"]


class Quirky(BaseModel):
    """Everything between a model and its fields: an alias, a serializer, a computed field, strict types."""

    model_config = ConfigDict(strict=True, extra="forbid")

    name: Annotated[str, Field(alias="fullName")]
    size: int

    @field_serializer("size")
    def _as_text(self, size: int) -> str:
        return f"{size} bytes"

    @computed_field
    @property
    def double(self) -> int:
        return self.size * 2


@node(output_name="quirky")
def make_quirky(text: str) -> Quirky:
    CALLS.append("make")
    return Quirky(fullName=text, size=len(text))


@node(output_name="summary")
def use_quirky(quirky: Quirky, suffix: str) -> str:
    return f"{quirky.name} {quirky.double}{suffix}"


def test_a_model_is_stored_as_its_declared_fields_whatever_it_serializes_to(open_store):
    table = Graph([make_quirky, use_quirky]).as_table(identity="doc_id", store=open_store())
    table.insert(doc_id="d1", text="abc", suffix="!")
    CALLS.clear()

    table.update("d1", suffix="?")

    assert CALLS == []
    row = table.get("d1")
    assert row["quirky"] == {"name": "abc", "size": 3}
    assert row["summary"] == "abc 6?"
    assert table.status().is_fresh


class Review(BaseModel):
    verdict: str
    comment: str | None = None


@dataclass(frozen=True)
class AskReview:
    answer_type: ClassVar[object] = Review
    prompt: str
    options: tuple[str, ...] | None = None
    evidence: tuple[object, ...] = ()


@interrupt(answer_name="review")
def ask_review(draft: str) -> AskReview:
    return AskReview(prompt=f"Publish {draft}?")


@node(output_name="draft")
def write_draft(text: str) -> str:
    return text.title()


@node(output_name="final")
def publish(draft: str, review: Review) -> str:
    assert isinstance(review, Review)
    return f"{draft}:{review.verdict}"


async def test_an_answer_can_be_a_declared_model(open_store):
    table = Graph([write_draft, ask_review, publish]).as_table(identity="doc_id", store=open_store(), runner=AsyncRunner())
    assert (await table.insert(doc_id="d1", text="hello")).status is RowStatus.WAITING
    assert (await table.update("d1", review=Review(verdict="ok"))).status is RowStatus.COMPLETE

    await table.rederive_row("d1")

    row = table.get("d1")
    assert (row["review"], row["final"]) == ({"verdict": "ok", "comment": None}, "Hello:ok")


class Short(BaseModel):
    title: str


class Longer(BaseModel):
    title: str
    lang: str = "en"


@node(output_name="info")
def read_info(text: str) -> Short:
    return Short(title=text)


@node(output_name="info")
def read_longer_info(text: str) -> Longer:
    return Longer(title=text)


def test_a_field_the_stored_column_has_no_place_for_is_never_dropped(open_store):
    Graph([read_info]).as_table(identity="doc_id", store=open_store()).insert(doc_id="d1", text="a")
    store = open_store()
    grown = Graph([read_longer_info]).as_table(identity="doc_id", store=store)

    if isinstance(store, SqliteTableStore):
        grown.insert(doc_id="d2", text="b")
        assert grown.get("d2")["info"] == {"title": "b", "lang": "en"}
    else:
        with pytest.raises(ValueError, match=r"info\.lang"):
            grown.insert(doc_id="d2", text="b")
        assert grown.get("d2") is None
    assert grown.get("d1")["info"] == {"title": "a"}


def test_a_branch_stores_and_reuses_declared_models(tmp_path):
    def pages(symbol):
        child = Graph([judge, mark], name="page").as_node().map_over("pages", identity="page_id")
        return Graph([split_pages, child]).bind(symbol=symbol)

    table = pages("#").as_table(identity="doc_id", store=LanceDBStore(tmp_path / "store"))
    table.insert(doc_id="d1", text="fine bad")
    CALLS.clear()

    reusing = table.attach("reusing", graph=pages("*"), outputs={"mark": "mark"})
    reusing.sync()
    assert "fine" not in CALLS
    assert reusing.status().is_fresh

    @node(output_name="verdict")
    def judge_kindly(section: Section) -> Verdict:
        assert isinstance(section, Section)
        return Verdict(good=True)

    child = Graph([judge_kindly, mark], name="page").as_node().map_over("pages", identity="page_id")
    kind = table.attach("kind", graph=Graph([split_pages, child]).bind(symbol="#"), outputs={"mark": "mark", "verdict": "verdict"})
    kind.sync()
    assert kind.status().is_fresh
    assert kind.sync().skipped == 1
    stored = table.store.read_rows(kind.output("verdict").table)
    assert [row[kind.output("verdict").column] for row in stored] == [{"good": True, "reasons": []}] * 2


class Dated(BaseModel):
    when: datetime


class Library(BaseModel):
    shelves: list[Dated | None]


class Tree(BaseModel):
    name: str
    children: list[Tree] = []


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str


class Names(RootModel[list[str]]):
    pass


class Empty(BaseModel):
    pass


class Loose(BaseModel):
    extras: dict[str, int]


class Color(Enum):
    RED = "red"


class Level(IntEnum):
    ONE = 1


class Mode(str, Enum):
    FAST = "fast"
    SLOW = "slow"


STRING_ENUMS: list[Any] = [Mode]
if sys.version_info >= (3, 11):

    class Pace(enum.StrEnum):
        FAST = "fast"
        SLOW = "slow"

    STRING_ENUMS.append(Pace)


class MixedChoice(BaseModel):
    kind: Literal["a", 1]


class FlagOrCount(BaseModel):
    kind: Literal[1, True] | None


class BytesChoice(BaseModel):
    kinds: list[Literal[b"x"]]


@dataclass
class EnumChoice:
    kind: Literal[Color.RED]


class IntEnumChoice(BaseModel):
    kinds: list[Literal[Level.ONE]]


class Either(BaseModel):
    value: int | str


class Hidden(BaseModel):
    shown: str
    draft: str = Field(default="", exclude=True)


@dataclass
class BareList:
    items: list


@dataclass
class BareTypingList:
    items: List  # noqa: UP006


@dataclass
class Holder:
    trees: list[Tree]


@pytest.mark.parametrize(
    ("declared", "path"),
    [
        (Dated, "Dated.when"),
        (list[Library], "Library.shelves[].when"),
        (Tree, "Tree.children[]"),
        (Holder, "Holder.trees[].children[]"),
        (Open | None, "Open"),
        (Names, "Names"),
        (Empty, "Empty"),
        (Loose, "Loose.extras"),
        (MixedChoice, "MixedChoice.kind"),
        (FlagOrCount, "FlagOrCount.kind"),
        (BytesChoice, "BytesChoice.kinds[]"),
        (EnumChoice, "EnumChoice.kind"),
        (IntEnumChoice, "IntEnumChoice.kinds[]"),
        (Either, "Either.value"),
        (BareList, "BareList.items"),
        (BareTypingList, "BareTypingList.items"),
        (Hidden, "Hidden.draft"),
        (list[Hidden] | None, "Hidden.draft"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_a_shape_no_column_holds_is_refused_by_path_before_any_io(tmp_path, declared, path):
    def produce(text):
        raise AssertionError("never runs")

    produce.__annotations__ = {"text": str, "return": declared}
    table = Graph([node(output_name="made")(produce)]).as_table(identity="doc_id", store=LanceDBStore(tmp_path / "never"))

    with pytest.raises(TypeError) as refused:
        table.count()

    assert str(refused.value).startswith(f"HyperTable cannot store {path}.\n")
    assert not (tmp_path / "never").exists()


@pytest.mark.parametrize(
    ("declared", "stored"),
    [
        (int | None, pa.int64()),
        (Optional[bool], pa.bool_()),  # noqa: UP045
        (Annotated[float | None, "weight"], pa.float64()),
        (list[float], pa.list_(pa.float32())),
        (list, pa.list_(pa.utf8())),
        (List, pa.list_(pa.utf8())),  # noqa: UP006
        (Optional[List], pa.list_(pa.utf8())),  # noqa: UP006, UP045
        (Annotated[List | None, "tags"], pa.list_(pa.utf8())),  # noqa: UP006
        (list[List], pa.list_(pa.utf8())),  # noqa: UP006
        (List[int], pa.list_(pa.int64())),  # noqa: UP006
        (dict, pa.utf8()),
        (int | str, pa.utf8()),
        (Any, pa.utf8()),
        (list[Box], pa.list_(pa.struct([("left", pa.float64()), ("label", pa.utf8())]))),
        (Verdict, pa.struct([("good", pa.bool_()), ("reasons", pa.list_(pa.utf8()))])),
        (Literal["a", "b"], pa.utf8()),
        (Literal["a"] | None, pa.utf8()),
        (Literal["a", None], pa.utf8()),
        (Literal["a"] | Literal["b"] | None, pa.utf8()),
        (Literal[1, 2], pa.int64()),
        (Literal[1, None], pa.int64()),
        (Literal[1] | int, pa.int64()),
        (Literal[True, False], pa.bool_()),
        (Literal[0.5, 1.5], pa.float64()),
        (Literal[b"x"], pa.large_binary()),
        (Annotated[Literal[1, 2] | None, "level"], pa.int64()),
        (list[Literal["a", "b"]], pa.list_(pa.utf8())),
        (list[Literal["a"] | None] | None, pa.list_(pa.utf8())),
        (list[Literal[1, 2]], pa.list_(pa.int64())),
        (list[Annotated[Literal[True, False], "flag"]], pa.list_(pa.bool_())),
        (list[Literal[0.5]], pa.list_(pa.float32())),
        (Mode, pa.utf8()),
        *[(Literal[text.FAST, text.SLOW], pa.utf8()) for text in STRING_ENUMS],
        *[(list[Literal[text.FAST] | None], pa.list_(pa.utf8())) for text in STRING_ENUMS],
        (Literal["idle", Mode.FAST, None], pa.utf8()),
    ],
    ids=str,
)
def test_the_arrow_type_of_a_declared_type(declared, stored):
    assert python_type_to_arrow(declared) == stored


@pytest.mark.parametrize(
    "declared",
    [
        Literal["a", 1],
        Literal[1, True],
        Literal[1, 2.5] | None,
        Literal[Color.RED],
        Literal[Level.ONE],
        Literal[Mode.FAST, 1],
        Literal[Mode.FAST, Color.RED],
        list[Literal["a", 1]],
        list[Literal[1, True, None]],
        list[Literal[Level.ONE]],
    ],
    ids=str,
)
def test_a_literal_with_no_one_column_type_is_refused_before_any_io(tmp_path, declared):
    def produce(text):
        raise AssertionError("never runs")

    produce.__annotations__ = {"text": str, "return": declared}
    table = Graph([node(output_name="made")(produce)]).as_table(identity="doc_id", store=LanceDBStore(tmp_path / "never"))

    with pytest.raises(TypeError, match="cannot store a column of type .*Literal"):
        table.count()
    assert not (tmp_path / "never").exists()


@dataclass
class Signature:
    by: Literal["ann", "bob"]
    copies: Literal[1, 2] = 1


class Order(BaseModel):
    kind: Literal["note", "order"]
    level: Literal[1, 2]
    urgent: Literal[True, False]
    ratio: Literal[0.5, 1.5]
    lang: Literal["he", "en"] | None = None
    desk: Literal["left", None]
    sent: Annotated[Literal["air", "sea"], "how"] = "air"
    marks: list[Literal["a", "b"]] = []
    signatures: list[Signature] = []


@node(output_name="order")
def read_order(text: str, mode: Literal["fast", "slow"]) -> Order:
    CALLS.append("read_order")
    signatures = [Signature(by="ann"), Signature(by="bob", copies=2)]
    return Order(kind="order", level=2, urgent=True, ratio=1.5, desk=None, marks=["b", "a"], signatures=signatures)


@node(output_name="summary")
def summarize_order(order: Order, suffix: str) -> Literal["order!", "order?"]:
    CALLS.append("summarize_order")
    assert isinstance(order, Order) and all(isinstance(signature, Signature) for signature in order.signatures)
    return f"{order.kind}{suffix}"


@node(output_name="level")
def read_level(text: str) -> Literal[1, 2] | None:
    return {"one": 1, "two": 2}.get(text)


@node(output_name="flagged")
def read_flag(text: str) -> Literal[True, False]:
    return text == "two"


@node(output_name="letters")
def read_letters(text: str) -> list[Literal["a", "b"]]:
    return ["b", "a"][: len(text) - 2]


@node(output_name="counts")
def read_counts(text: str) -> list[Literal[1, 2]]:
    return [2, 1][: len(text) - 2]


@node(output_name="switches")
def read_switches(text: str) -> list[Literal[True, False]]:
    return [True, False][: len(text) - 2]


def test_literal_fields_and_columns_keep_their_values_and_types_across_a_reopen(open_store):
    nodes = [read_order, summarize_order, read_level, read_flag, read_letters, read_counts, read_switches]
    Graph(nodes).as_table(identity="doc_id", store=open_store()).insert(
        [{"doc_id": "d1", "text": "one", "mode": "fast", "suffix": "!"}, {"doc_id": "d2", "text": "none", "mode": "slow", "suffix": "!"}]
    )
    CALLS.clear()

    table = Graph(nodes).as_table(identity="doc_id", store=open_store())
    first, second = table.rows()
    assert first["order"] == {
        "kind": "order",
        "level": 2,
        "urgent": True,
        "ratio": 1.5,
        "lang": None,
        "desk": None,
        "sent": "air",
        "marks": ["b", "a"],
        "signatures": [{"by": "ann", "copies": 1}, {"by": "bob", "copies": 2}],
    }
    assert first["order"]["urgent"] is True and type(first["order"]["level"]) is int
    assert (first["level"], first["flagged"], first["letters"], first["switches"]) == (1, False, ["b"], [True])
    assert (second["level"], second["flagged"], second["letters"], second["switches"]) == (None, False, ["b", "a"], [True, False])
    assert type(first["level"]) is int and first["flagged"] is False and first["switches"][0] is True
    assert (first["counts"], second["counts"]) == ([2], [2, 1]) and type(first["counts"][0]) is int
    assert [row["doc_id"] for row in table.rows([("level", "lt", 2)])] == ["d1"]

    table.update("d1", suffix="?")
    assert CALLS == ["summarize_order"], "the stored order came back as its model"
    assert table.get("d1")["summary"] == "order?"


def _step(name, declared, compute):
    def step(text):
        return compute(text)

    step.__name__ = f"read_{name}"
    step.__annotations__ = {"text": str, "return": declared}
    return node(output_name=name)(step)


@pytest.mark.parametrize("speeds", STRING_ENUMS)
def test_a_literal_of_string_enum_members_is_stored_as_their_text(open_store, speeds):
    choice = Literal[speeds.FAST, speeds.SLOW]
    trip_type = create_model("Trip", speed=(choice, ...), stops=(list[choice], []))

    def describe(trip, suffix):
        assert isinstance(trip, trip_type) and trip.speed is speeds.SLOW and trip.stops == [speeds.FAST]
        return f"{trip.speed.value}{suffix}"

    describe.__annotations__ = {"trip": trip_type, "suffix": str, "return": str}

    def trips():
        nodes = [
            _step("speed", choice | None, lambda text: speeds(text) if text != "none" else None),
            _step("speeds", list[choice], lambda text: [speeds.SLOW, speeds.FAST]),
            _step("trip", trip_type, lambda text: trip_type(speed=speeds.SLOW, stops=[speeds.FAST])),
            node(output_name="described")(describe),
        ]
        return Graph(nodes).as_table(identity="doc_id", store=open_store())

    trips().insert([{"doc_id": "d1", "text": "slow", "suffix": "!"}, {"doc_id": "d2", "text": "none", "suffix": "!"}])

    first, second = trips().rows()
    assert (first["speed"], second["speed"]) == ("slow", None) and type(first["speed"]) is str
    assert first["speeds"] == ["slow", "fast"] and first["trip"] == {"speed": "slow", "stops": ["fast"]}
    assert [row["doc_id"] for row in trips().rows({"speed": speeds.SLOW})] == ["d1"]

    trips().update("d1", text="fast", suffix="?")
    assert (trips().get("d1")["speed"], trips().get("d1")["described"]) == ("fast", "slow?")


@pytest.mark.parametrize("speeds", STRING_ENUMS)
def test_a_text_column_of_an_existing_table_opens_as_a_literal_of_string_enum_members(open_store, speeds):
    def table(declared):
        return Graph([_step("speed", declared, speeds)]).as_table(identity="doc_id", store=open_store())

    table(speeds).insert(doc_id="d1", text="slow")

    reopened = table(Literal[speeds.FAST, speeds.SLOW])
    assert reopened.get("d1")["speed"] == "slow"
    reopened.update("d1", text="fast")
    assert table(Literal[speeds.FAST, speeds.SLOW]).get("d1")["speed"] == "fast"


@pytest.mark.parametrize("declared", [List, Optional[List]], ids=str)  # noqa: UP006, UP045
def test_a_bare_typing_list_is_stored_as_a_list_of_text(open_store, declared):
    def table():
        return Graph([_step("tags", declared, str.split)]).as_table(identity="doc_id", store=open_store())

    table().insert(doc_id="d1", text="alpha beta")
    assert table().get("d1")["tags"] == ["alpha", "beta"]
    table().update("d1", text="gamma")
    assert table().get("d1")["tags"] == ["gamma"]


def test_an_existing_table_gains_literal_columns(open_store):
    Graph([read_level]).as_table(identity="doc_id", store=open_store()).insert(
        [{"doc_id": "d1", "text": "one", "tone": "calm"}, {"doc_id": "d2", "text": "two", "tone": "calm"}]
    )

    @node(output_name="double")
    def double(level: int) -> Literal[2, 4]:
        return level * 2

    grown = Graph([read_level, double, read_flag]).as_table(identity="doc_id", store=open_store())
    grown.rederive("double", missing_only=True)
    grown.rederive("flagged", missing_only=True)

    assert [(row["double"], row["flagged"], row["tone"]) for row in grown.rows()] == [(2, False, "calm"), (4, True, "calm")]
    assert type(grown.get("d1")["double"]) is int
