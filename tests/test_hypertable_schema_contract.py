"""Schema contract passed from HyperTable to TableStore implementations."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypedDict

import pyarrow as pa
import pytest
from pydantic import BaseModel

from hypergraph import Graph, SyncRunner, node
from hypergraph.materialization import LanceDBStore, RowStatus, SqliteTableStore, TableStore


class RecordingStore(TableStore):
    def __init__(self) -> None:
        self.opened_spec = None

    def open(self, spec, children):
        self.opened_spec = spec
        return {spec.name: [column.name for column in spec.columns]}

    def count(self, table_name):
        return 0

    def read_rows(self, table_name, where=None, *, limit=None):
        return []

    def read_one(self, table_name, identity_column, identity_value):
        return None

    def write_rows(self, table_name, rows):
        return None

    def delete_rows(self, table_name, where):
        return 0

    def max_write_gen(self, table_name):
        return 0

    def evolve_schema(self, table_name, new_columns):
        return []


@node(output_name="clean_text")
def clean(text: str) -> str:
    return text.strip().lower()


@node(output_name="word_count")
def count_words(clean_text: str) -> int:
    return len(clean_text.split())


@node(output_name="embedding")
def embed(clean_text: str) -> list[float]:
    return [1.0, 0.0]


def test_column_specs_include_arrow_types_for_store_open() -> None:
    """Stores receive backend-agnostic Arrow types on every column spec."""

    store = RecordingStore()
    table = Graph([clean, count_words, embed]).as_table(identity="doc_id", store=store)

    assert table.count() == 0

    columns: dict[str, Any] = {column.name: column for column in store.opened_spec.columns}
    assert columns["doc_id"].arrow_type == pa.utf8()
    assert columns["text"].arrow_type == pa.utf8()
    assert columns["clean_text"].arrow_type == pa.utf8()
    assert columns["word_count"].arrow_type == pa.int64()
    assert columns["embedding"].arrow_type == pa.list_(pa.float32())
    assert columns["_write_gen"].arrow_type == pa.int64()


# ---------------------------------------------------------------------------
# A column the graph gained after its table was created
# ---------------------------------------------------------------------------


@pytest.fixture(params=["sqlite", "lancedb"])
def reopen(request, tmp_path) -> Callable[[], SqliteTableStore | LanceDBStore]:
    """A new store object over the same storage, as a new process opens it."""
    if request.param == "sqlite":
        return lambda: SqliteTableStore(tmp_path / "t.db")
    return lambda: LanceDBStore(str(tmp_path / "t"))


judged: list[str] = []


@node(output_name="answer")
def write_answer(question: str) -> str:
    return f"Answer to {question}"


@node(output_name="verdict")
def judge(answer: str) -> str:
    judged.append(answer)
    return f"pass: {answer}"


def _cases(store, *steps):
    return Graph(list(steps), name="case").as_table(name="cases", identity="example_id", store=store)


def _judged_later(reopen):
    """A table that has one row from before ``judge`` joined its graph."""
    judged.clear()
    _cases(reopen(), write_answer).insert(example_id="old", question="one")
    return _cases(reopen(), write_answer, judge)


def test_a_step_added_to_a_stored_table_saves_its_result_on_the_next_new_row(reopen) -> None:
    table = _judged_later(reopen)

    assert table.get("old") == {"example_id": "old", "question": "one", "answer": "Answer to one", "verdict": None}
    receipt = table.insert(example_id="new", question="two")

    assert receipt.status is RowStatus.COMPLETE
    assert table.get("new")["verdict"] == "pass: Answer to two"
    assert _cases(reopen(), write_answer, judge).get("new")["verdict"] == "pass: Answer to two"
    assert table.get("old")["verdict"] is None

    table.rederive("verdict", missing_only=True)

    assert table.get("old")["verdict"] == "pass: Answer to one"
    assert judged == ["Answer to two", "Answer to one"], "the row that already had it is not derived again"


@pytest.mark.parametrize(
    "write",
    [
        lambda table: table.insert(example_id="old", question="one"),
        lambda table: table.sync([{"example_id": "old", "question": "one"}]),
        lambda table: table.update("old", question="one"),
        lambda table: table.rederive("verdict"),
        lambda table: table.rederive_row("old"),
        lambda table: SyncRunner().run(Graph([table.as_node(name="save")]), {"example_id": "old", "question": "one"}),
    ],
    ids=["insert", "sync", "update", "rederive", "rederive_row", "as_node"],
)
def test_every_write_that_derives_a_stored_row_saves_the_added_step(reopen, write) -> None:
    table = _judged_later(reopen)

    write(table)

    assert table.get("old")["verdict"] == "pass: Answer to one"
    assert table.status().is_fresh


class Score(BaseModel):
    label: str
    points: float


@node(output_name="embedding")
def embed_answer(answer: str) -> list[float]:
    return [1.0, float(len(answer))]


@node(output_name="sizes")
def sizes_of(answer: str) -> list[int]:
    return [len(word) for word in answer.split()]


@node(output_name="note")
def note_of(answer: str) -> int | None:
    return None if "two" in answer else 7


@node(output_name=("head", "tail"))
def ends_of(answer: str) -> tuple[str, str]:
    return answer[0], answer[-1]


@node(output_name="score")
def score_of(answer: str) -> Score:
    return Score(label="good", points=0.5)


def test_added_columns_of_every_type_read_back_as_a_new_table_would_hold_them(reopen, tmp_path) -> None:
    steps = (write_answer, embed_answer, sizes_of, note_of, ends_of, score_of)
    _cases(reopen(), write_answer).insert(example_id="old", question="one")

    store = reopen()
    table = _cases(store, *steps)
    table.insert(example_id="two", question="two")
    table.insert(example_id="six", question="six")

    assert table.get("six") == {
        "example_id": "six",
        "question": "six",
        "answer": "Answer to six",
        "embedding": [1.0, 13.0],
        "sizes": [6, 2, 3],
        "note": 7,
        "head": "A",
        "tail": "x",
        "score": {"label": "good", "points": 0.5},
    }
    assert table.get("two")["note"] is None
    assert table.get("two")["score"] == {"label": "good", "points": 0.5}
    if isinstance(store, LanceDBStore):
        table.create_index("near", vector="embedding")
        assert [hit["example_id"] for hit in table.search([1.0, 13.0], index="near", limit=5)] == ["two", "six"]


def test_an_added_vector_column_is_searchable_when_an_older_row_is_written_first(tmp_path) -> None:
    path = str(tmp_path / "t")
    _cases(LanceDBStore(path), write_answer).insert(example_id="old", question="one")
    table = _cases(LanceDBStore(path), write_answer, embed_answer)

    table.set({"example_id": "old"}, reviewer="Maya")
    table.insert(example_id="new", question="two")
    table.create_index("near", vector="embedding")

    assert [hit["example_id"] for hit in table.search([1.0, 13.0], index="near", limit=5)] == ["new"]


def test_an_added_source_column_takes_its_declared_type_not_its_first_value(reopen) -> None:
    @node(output_name="grade")
    def grade(answer: str, weight: float) -> float:
        return weight * 2

    _cases(reopen(), write_answer).insert(example_id="old", question="one")
    table = _cases(reopen(), write_answer, grade)

    table.insert(example_id="whole", question="two", weight=1)
    table.insert(example_id="half", question="three", weight=1.5)

    assert (table.get("whole")["grade"], table.get("half")["grade"]) == (2.0, 3.0)
    assert table.get("half")["weight"] == 1.5


class Page(TypedDict):
    page_id: str
    page_text: str


@node(output_name="pages")
def split_pages(text: str) -> list[Page]:
    return [Page(page_id=f"p{index}", page_text=word) for index, word in enumerate(text.split())]


@node(output_name="loud")
def shout(page_text: str) -> str:
    return page_text.upper()


@node(output_name="mark")
def mark(loud: str) -> str:
    return f"{loud}!"


@node(output_name="title")
def name_document(text: str) -> str:
    return text.split()[0]


def _documents(store, *page_steps):
    steps = [name_document]
    if page_steps:
        steps += [split_pages, Graph(list(page_steps), name="page_steps").as_node(name="page_steps").map_over("pages", identity="page_id")]
    return Graph(steps, name="document").as_table(identity="doc_id", store=store)


def test_a_step_added_to_a_child_graph_saves_its_result(reopen) -> None:
    _documents(reopen(), shout).insert(doc_id="old", text="one two")
    table = _documents(reopen(), shout, mark)

    table.insert(doc_id="new", text="three")

    pages = table.child("page")
    assert [row["mark"] for row in pages.rows(parent="new")] == ["THREE!"]
    assert [row["mark"] for row in pages.rows(parent="old")] == [None, None]

    table.insert(doc_id="old", text="one two")

    assert sorted(row["mark"] for row in pages.rows(parent="old")) == ["ONE!", "TWO!"]


def test_a_fan_out_added_to_a_stored_table_is_not_run_again_once_it_is_saved(reopen) -> None:
    _documents(reopen()).insert(doc_id="old", text="one two")
    table = _documents(reopen(), shout)

    table.insert(doc_id="new", text="three")
    again = table.insert(doc_id="new", text="three")

    assert [row["loud"] for row in table.child("page").rows(parent="new")] == ["THREE"]
    assert again.outcome.value == "skipped"


def test_reopening_an_unchanged_table_changes_no_schema(reopen, monkeypatch) -> None:
    _documents(reopen(), shout, mark).insert(doc_id="old", text="one two")
    store = reopen()
    evolved: list[str] = []
    monkeypatch.setattr(store, "evolve_schema", lambda table_name, new_columns: evolved.append(table_name))

    table = _documents(store, shout, mark)

    assert table.get("old")["title"] == "one"
    assert table.insert(doc_id="new", text="three").completed
    assert evolved == []


def test_a_store_that_cannot_list_its_columns_still_gains_the_added_step(tmp_path) -> None:
    class OpaqueStore(SqliteTableStore):
        def column_names(self, table_name):
            return []

    table = _judged_later(lambda: OpaqueStore(tmp_path / "t.db"))

    assert table.insert(example_id="new", question="two").completed
    assert table.get("new")["verdict"] == "pass: Answer to two"
