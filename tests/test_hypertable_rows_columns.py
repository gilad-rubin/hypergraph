"""``rows(columns=...)`` reads and returns only the columns it names.

The answer is always the full public rows, trimmed: on both shipped stores,
which read only what is asked for, and on a store whose ``read_rows`` predates
the ``columns=`` keyword and is handed full rows to trim.
"""

from __future__ import annotations

import pytest

from hypergraph import Graph, ifelse, node
from hypergraph.materialization import SqliteTableStore, Table
from hypergraph.materialization._lancedb_store import LanceDBStore


class LegacyStore(SqliteTableStore):
    """A store written before ``read_rows`` and ``read_one`` took ``columns=``."""

    def read_rows(self, table_name, where=None, *, limit=None):
        return super().read_rows(table_name, where, limit=limit)

    def read_one(self, table_name, identity_column, identity_value):
        return super().read_one(table_name, identity_column, identity_value)


@pytest.fixture(params=["lance", "sqlite", "legacy"])
def store(request, tmp_path):
    if request.param == "lance":
        yield LanceDBStore(tmp_path / "store")
        return
    s = SqliteTableStore() if request.param == "sqlite" else LegacyStore()
    yield s
    s.close()


@node(output_name="clean")
def clean_text(text: str) -> str:
    return text.strip().lower()


@node(output_name="vector")
def embed(clean: str) -> list[float]:
    return [float(len(clean)), 1.0]


@node(output_name="pages")
def split_pages(text: str) -> list[dict]:
    return [{"page_id": f"p{index}", "page_text": part, "kind": "body" if index else "cover"} for index, part in enumerate(text.split())]


@node(output_name="loud")
def shout(page_text: str) -> str:
    return page_text.upper()


@node(output_name="page_vector")
def embed_page(loud: str) -> list[float]:
    return [float(len(loud)), 2.0]


def _table(store):
    pages = Graph([shout, embed_page], name="page").as_node().map_over("pages", identity="page_id")
    return Graph([clean_text, embed, split_pages, pages]).as_table(identity="doc_id", store=store)


@pytest.fixture
def table(store):
    table = _table(store)
    table.insert(doc_id="d1", text="Alpha beta", owner="ann")
    table.insert(doc_id="d2", text="Gamma", owner="bob")
    return table


def _trim(rows, columns):
    return [{name: value for name, value in row.items() if name in columns} for row in rows]


def _newer_generation(store, table_name, identity, value, **changes):
    """What a write that stopped before its cleanup leaves behind: a second, newer row for one identity."""
    stored = store.read_one(table_name, identity, value)
    store.write_rows(table_name, [{**stored, **changes, "_write_gen": store.max_write_gen(table_name) + 1}])


@pytest.mark.parametrize("columns", [["clean"], ["doc_id"], ["vector", "clean", "vector"], ["owner", "text", "doc_id"]])
def test_root_rows_are_the_full_rows_trimmed(table, columns):
    assert table.rows(columns=columns) == _trim(table.rows(), columns)
    assert table.rows([("owner", "eq", "bob")], columns=columns) == _trim(table.rows({"owner": "bob"}), columns)
    assert table.rows(limit=1, columns=columns) == _trim(table.rows(), columns)[:1]


@pytest.mark.parametrize("columns", [["loud"], ["doc_id"], ["page_id", "doc_id"], ["page_vector", "loud", "loud"], ["kind"]])
def test_child_rows_are_the_full_rows_trimmed(table, columns):
    child = table.child("page")
    full = child.rows()
    assert len(full) == 3

    assert child.rows(columns=columns) == _trim(full, columns)
    assert child.rows(parent="d1", columns=columns) == _trim([row for row in full if row["doc_id"] == "d1"], columns)
    assert child.rows({"kind": "cover"}, columns=columns) == _trim([row for row in full if row["kind"] == "cover"], columns)
    assert child.rows({"owner": "ann"}, limit=1, columns=columns) == _trim([row for row in full if row["doc_id"] == "d1"], columns)[:1]


def test_no_list_is_every_column_and_an_empty_one_is_none_of_them(table):
    assert table.rows(columns=None) == table.rows()
    assert set(table.rows()[0]) == {"doc_id", "text", "clean", "vector", "owner"}
    assert table.rows(columns=[]) == [{}, {}]
    assert table.child("page").rows(columns=None) == table.child("page").rows()
    assert table.child("page").rows(columns=[]) == [{}, {}, {}]
    assert table.child("page").rows(parent="d1", limit=1, columns=[]) == [{}]


def test_a_plain_table_projects_and_keeps_its_limit(store):
    table = Table(identity="event_id", store=store)
    for index in range(3):
        table.append(event_id=f"e{index}", kind="scan", size=index)

    assert table.rows(columns=["size"]) == [{"size": 0}, {"size": 1}, {"size": 2}]
    assert table.rows({"kind": "scan"}, limit=2, columns=["event_id", "size", "size"]) == [
        {"event_id": "e0", "size": 0},
        {"event_id": "e1", "size": 1},
    ]
    assert table.rows(limit=2, columns=[]) == [{}, {}]
    assert table.rows(columns=None) == table.rows()


def test_an_unknown_name_is_a_key_error_on_a_store_that_projects(table, store):
    plain = Table(identity="event_id", store=store)
    plain.append(event_id="e1", kind="scan")
    reads = [
        lambda: table.rows(columns=["nope"]),
        lambda: table.rows(limit=1, columns=["nope"]),
        lambda: table.rows({"doc_id": "missing"}, limit=1, columns=["nope"]),
        lambda: table.child("page").rows(columns=["nope"]),
        lambda: plain.rows(columns=["nope"]),
    ]
    if isinstance(store, LegacyStore):
        assert [read() for read in reads] == [[{}, {}], [{}], [], [{}, {}, {}], [{}]]
        return
    for read in reads:
        with pytest.raises(KeyError, match="nope"):
            read()


@pytest.mark.parametrize("hidden", ["_write_gen", "_parent_id", "_status", "_provenance_clean"])
def test_a_bare_string_and_an_internal_name_are_refused(table, store, hidden):
    for rows in (table.rows, table.child("page").rows, Table(identity="event_id", store=store).rows):
        with pytest.raises(TypeError, match=r"columns=\['clean'\]"):
            rows(columns="clean")
        with pytest.raises(ValueError, match=hidden):
            rows(columns=["clean", hidden])


def test_a_column_the_full_rows_hide_stays_hidden(store):
    @node(output_name="size")
    def measure(text: str) -> int:
        return len(text)

    @ifelse(when_true="long_note", when_false="short_note")
    def is_long(size: int) -> bool:
        return size > 5

    @node(output_name="note")
    def long_note(size: int) -> str:
        return f"long {size}"

    @node(output_name="note")
    def short_note(size: int) -> str:
        return f"short {size}"

    table = Graph([measure, is_long, long_note, short_note]).as_table(identity="doc_id", store=store)
    table.insert(doc_id="d1", text="tiny")
    assert "_is_long" in store.column_names("doc")
    assert "_is_long" not in table.rows()[0]

    assert table.rows(columns=["_is_long", "note"]) == [{"note": "short 4"}]


def test_the_newest_generation_wins_and_never_takes_another_rows_place(table, store):
    _newer_generation(store, "doc", "doc_id", "d1", clean="rewritten")
    table.insert(doc_id="d3", text="Delta", owner="cat")
    _newer_generation(store, "doc", "doc_id", "d3", clean="again")
    _newer_generation(store, "doc", "doc_id", "d3", clean="and again")
    table.insert(doc_id="d4", text="Epsilon", owner="dan")

    assert [row["clean"] for row in table.rows(limit=1)] == ["rewritten"]
    assert table.rows(limit=3, columns=["clean"]) == [{"clean": "rewritten"}, {"clean": "gamma"}, {"clean": "and again"}]
    assert table.rows(limit=4, columns=["clean"])[-1] == {"clean": "epsilon"}
    assert table.rows(limit=99, columns=["doc_id"]) == [{"doc_id": "d1"}, {"doc_id": "d2"}, {"doc_id": "d3"}, {"doc_id": "d4"}]
    assert table.rows(limit=0, columns=["doc_id"]) == []

    _newer_generation(store, "page", "page_id", "p1", loud="NEW")
    assert table.child("page").rows(parent="d1", limit=2, columns=["loud"]) == [{"loud": "ALPHA"}, {"loud": "NEW"}]


def test_a_lance_scan_fetches_no_column_that_was_not_named(tmp_path):
    fetched: list[set[str]] = []

    class Watched(LanceDBStore):
        def _read_arrow(self, tbl, columns, *, extra):
            read = super()._read_arrow(tbl, columns, extra=extra)
            fetched.append(set(read.column_names))
            return read

    table = _table(Watched(tmp_path / "store"))
    table.insert(doc_id="d1", text="Alpha beta", owner="ann")
    fetched.clear()

    table.rows({"owner": "ann"}, limit=1, columns=["clean"])
    assert fetched and set().union(*fetched) == {"doc_id", "_write_gen", "clean", "owner"}
    fetched.clear()
    table.child("page").rows({"owner": "ann"}, columns=["loud"])
    assert fetched and set().union(*fetched) == {"doc_id", "owner", "page_id", "_parent_id", "_write_gen", "loud"}


def test_a_sqlite_scan_fetches_no_column_that_was_not_named():
    store = SqliteTableStore()
    table = _table(store)
    table.insert(doc_id="d1", text="Alpha beta", owner="ann")
    statements: list[str] = []
    store._connection(create=False).set_trace_callback(statements.append)

    table.rows({"owner": "ann"}, limit=1, columns=["clean"])
    table.child("page").rows({"owner": "ann"}, columns=["loud"])
    store._connection(create=False).set_trace_callback(None)

    selects = [statement for statement in statements if statement.startswith("SELECT") and "sqlite_master" not in statement]
    assert len(selects) == 4
    assert not [statement for statement in selects if "vector" in statement or '"text"' in statement or "page_text" in statement]
    store.close()


def test_a_limited_read_costs_the_same_however_many_rows_are_stored():
    returned: list[int] = []

    class Counted(SqliteTableStore):
        def read_rows(self, table_name, where=None, *, limit=None, columns=None):
            rows = super().read_rows(table_name, where, limit=limit, columns=columns)
            returned.append(len(rows))
            return rows

    costs = []
    for stored in (500, 5_000):
        store = Counted()
        table = Graph([clean_text]).as_table(identity="doc_id", store=store)
        assert table.count() == 0
        store.write_rows("doc", [{"doc_id": f"d{index}", "clean": "x", "_write_gen": 1, "_status": "complete"} for index in range(stored)])
        returned.clear()
        assert len(table.rows(limit=5, columns=["clean"])) == 5
        costs.append(list(returned))
        store.close()
    assert costs[0] == costs[1] == [5, 5]
