"""Pin ``Table`` — the promoted durable typed table (superposition PRD 0027 F1).

A ``Table`` is identity + store + schema handling, zero derivation: the layer
``HyperTable`` builds on. Downstream projects use it as an append-only log
(unique identities, bytes payloads). ``Graph([]).as_table()`` now fails loudly
naming ``Table``, so the
class name always tells the truth about whether a table derives.

Behavioral pins (identical to the old plain-HyperTable mode, byte-compatible
on disk — same physical columns, same write semantics):

- append is append-if-absent BY IDENTITY: re-appending an existing identity
  is a no-op even when field values differ. Changing a stored row requires
  the explicit update() verb.
- bytes round-trip untouched; rows survive a fresh handle over the same
  store path; delete removes by identity.
- no runner ceremony: a Table needs no ``with_runner`` — it derives nothing.

The store-independent pins run against both shipped stores, ``LanceDBStore``
and ``SqliteTableStore``.
"""

import functools
import hashlib
import json
import multiprocessing

import lance
import numpy as np
import pyarrow as pa
import pytest

from hypergraph import Graph, GraphConfigError
from hypergraph.materialization import LanceDBStore, SqliteTableStore, Table
from hypergraph.materialization._schema import ColumnSpec, TableSpec
from hypergraph.materialization._types import RowReceipt, RowStatus, TableReceipt, WriteOutcome
from tests.test_hypertable_rows_columns import LegacyStore


def _wrapping(base, method, seen):
    """A subclass of ``base`` whose author put a step of their own, such as a lock, around ``method``."""

    def wrapped(self, *args, **kwargs):
        seen.append(method)
        return getattr(base, method)(self, *args, **kwargs)

    return type(f"Wrapping{base.__name__}", (base,), {method: wrapped})


def _store_at(kind, location):
    """The store ``kind`` names, at ``location`` (a folder for LanceDB, a file for SQLite).

    A wrapped store overrides a write method, so it updates rows through the ``TableStore`` default.
    """
    if kind == "lancedb":
        return LanceDBStore(location)
    if kind == "wrapped-lancedb":
        return _wrapping(LanceDBStore, "write_rows", [])(location)
    file_stores = {"sqlite": SqliteTableStore, "legacy": LegacyStore, "wrapped-sqlite": _wrapping(SqliteTableStore, "write_rows", [])}
    return file_stores[kind](f"{location}.db")


every_update_path = pytest.mark.parametrize("store_kind", ["lancedb", "sqlite", "wrapped-lancedb", "wrapped-sqlite"])


def _contend_cas_in_process(kind, store_path, barrier, index, queue):
    table = Table(identity="upload_id", store=_store_at(kind, store_path))
    barrier.wait()
    owner = f"worker-{index}"
    queue.put(
        (
            owner,
            table.compare_and_set(
                "u1",
                expected={"state": "pending"},
                state="claimed",
                owner=owner,
            ),
        )
    )


@pytest.fixture(params=["lancedb", "sqlite"])
def store_kind(request):
    return request.param


@pytest.fixture()
def make_store(store_kind, tmp_path):
    """Open a ``store_kind`` store at a named location under ``tmp_path``; SQLite stores close at teardown."""
    opened = []

    def make(name="store"):
        store = _store_at(store_kind, str(tmp_path / name))
        opened.append(store)
        return store

    yield make
    for store in opened:
        if isinstance(store, SqliteTableStore):
            store.close()


@pytest.fixture()
def table(make_store):
    return Table(identity="upload_id", store=make_store())


def test_empty_graph_as_table_raises_naming_table(tmp_path):
    with pytest.raises(GraphConfigError, match="Table"):
        Graph([]).as_table(identity="upload_id", store=LanceDBStore(str(tmp_path)))


def test_insert_and_roundtrip_including_bytes(table):
    table.append(upload_id="u1", name="a.pdf", content=b"bytes-1", sha256="aaa")
    assert table.count() == 1
    row = table.get("u1")
    assert row["name"] == "a.pdf"
    assert row["content"] == b"bytes-1"
    assert row["sha256"] == "aaa"


def test_reinsert_same_identity_is_a_noop_even_with_changed_fields(table):
    table.append(upload_id="u1", name="a.pdf", content=b"bytes-1", sha256="aaa")
    table.append(upload_id="u1", name="a-renamed.pdf", content=b"bytes-1", sha256="aaa")
    assert table.count() == 1
    assert table.get("u1")["name"] == "a.pdf"  # unchanged: insert never updates


def test_update_is_the_explicit_change_verb(table):
    table.append(upload_id="u1", name="a.pdf", content=b"bytes-1", sha256="aaa")
    table.update("u1", name="a-renamed.pdf")
    assert table.get("u1")["name"] == "a-renamed.pdf"
    assert table.count() == 1


def test_compare_and_set_has_one_cross_instance_winner(store_kind, make_store, tmp_path):
    store_path = str(tmp_path / "cas")
    seed = Table(identity="upload_id", store=make_store("cas"))
    seed.append(upload_id="u1", state="pending")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    queue = context.Queue()
    processes = [
        context.Process(
            target=_contend_cas_in_process,
            args=(store_kind, store_path, barrier, index, queue),
        )
        for index in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=20)
        assert process.exitcode == 0
        process.close()
    results = [queue.get(timeout=5) for _ in processes]
    queue.close()
    queue.join_thread()

    winners = [owner for owner, won in results if won]
    assert len(winners) == 1
    authoritative = Table(identity="upload_id", store=make_store("cas"))
    assert authoritative.get("u1") == {"upload_id": "u1", "state": "claimed", "owner": winners[0]}
    physical = make_store("cas").read_rows("upload")
    assert len(physical) == 1
    assert len({row["_write_gen"] for row in physical}) == len(physical)


def test_compare_and_set_false_on_missing_or_mismatched_row(table):
    table.append(upload_id="u1", state="pending")
    assert table.compare_and_set("missing", expected={"state": "pending"}, state="claimed") is False
    assert table.compare_and_set("u1", expected={"state": "other"}, state="claimed") is False
    assert table.compare_and_set("u1", expected={"staet": None}, state="claimed") is False
    assert table.get("u1")["state"] == "pending"


def test_compare_and_set_fingerprint_matches_normalized_persisted_values(make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append(upload_id="u1", state="pending")
    assert table.compare_and_set("u1", expected={"state": "pending"}, count=np.int64(2))
    row = store.read_one("upload", "upload_id", "u1")
    public = {"upload_id": "u1", "state": "pending", "count": 2}
    expected = hashlib.sha256(json.dumps(public, sort_keys=True, default=repr).encode()).hexdigest()
    assert row["_row_fingerprint"] == expected


def test_multiple_identities_filter_and_delete(table):
    table.append(upload_id="u1", name="a.pdf", content=b"1", sha256="aaa")
    table.append(upload_id="u2", name="b.pdf", content=b"2", sha256="bbb")
    assert table.count() == 2
    assert {r["upload_id"] for r in table.rows()} == {"u1", "u2"}
    table.delete("u1")
    assert table.count() == 1
    assert table.get("u1") is None


def test_rows_survive_a_fresh_handle_over_the_same_store(make_store):
    first = Table(identity="upload_id", store=make_store("shared"))
    first.append(upload_id="u2", name="b.pdf", content=b"bytes-2", sha256="bbb")
    fresh = Table(identity="upload_id", store=make_store("shared"))
    assert fresh.count() == 1
    assert fresh.get("u2")["content"] == b"bytes-2"


def test_table_opens_a_store_written_by_the_old_plain_hypertable_shape(tmp_path):
    """On-disk compatibility: Table writes the exact physical columns the old
    the former plain-table mode wrote, so pre-promotion stores open and read
    identically (the live walkthrough KB's ``upload``/``meta`` tables)."""
    store_path = str(tmp_path)
    table = Table(identity="upload_id", store=LanceDBStore(store_path))
    table.append(upload_id="u1", name="a.pdf", content=b"bytes-1", sha256="aaa")
    # The physical row carries the same internal columns the old mode wrote.
    raw = LanceDBStore(store_path).read_rows("upload")
    assert len(raw) == 1
    assert {"upload_id", "name", "content", "sha256", "_row_fingerprint", "_write_gen", "_status", "_error"} <= set(raw[0].keys())


def _record_calls(store, patch):
    """Every read and write the store answers from here on; a second ``write_rows`` fails at once."""
    calls = []

    def record(name):
        original = getattr(store, name)

        @functools.wraps(original)
        def recorded(*args, **kwargs):
            assert name != "write_rows" or not _named(calls, "write_rows"), "one append made a second data commit"
            calls.append((name, args, kwargs))
            return original(*args, **kwargs)

        patch.setattr(store, name, recorded)

    for name in ("read_rows", "read_one", "write_rows", "evolve_schema"):
        record(name)
    return calls


def _named(calls, name):
    return [(args, kwargs) for called, args, kwargs in calls if called == name]


def _outcomes(receipt):
    return [(row.id, row.outcome) for row in receipt.receipts]


@pytest.mark.parametrize(
    "batch",
    [
        [{"emb": [0.1, 0.2]}, {}],
        [{}, {"emb": [0.1, 0.2]}],
        [{"emb": None}, {"emb": [0.1, 0.2]}],
        [{}, {"emb": None}, {"emb": [1, 0]}, {"emb": [0.3, 0.4]}],
    ],
    ids=["first-row", "later-row", "after-none", "whole-numbers-first"],
)
def test_a_vector_in_any_row_of_a_batch_makes_a_vector_column(store_kind, make_store, batch):
    store = make_store()
    table = Table(identity="upload_id", store=store)

    receipt = table.append([{"upload_id": f"u{index}", **row} for index, row in enumerate(batch)])
    table.append(upload_id="later", emb=[0.9, 0.8])

    assert {outcome for _id, outcome in _outcomes(receipt)} == {WriteOutcome.INSERTED}
    vectors = [*(row.get("emb") for row in batch), [0.9, 0.8]]
    assert [row["emb"] for row in table.rows()] == [None if vector is None else pytest.approx(vector) for vector in vectors]
    if store_kind == "lancedb":
        assert store._tables["upload"].schema.field("emb").type == pa.list_(pa.float32(), 2)
        hits = store.search("upload", query_vector=[0.9, 0.8], vector_column="emb", limit=1)
        assert [hit["upload_id"] for hit in hits] == ["later"]


@pytest.mark.parametrize("other", [[], [0.1, 0.2, 0.3]], ids=["empty", "longer"])
@pytest.mark.parametrize("vector_first", [True, False])
def test_lists_of_two_lengths_are_kept_by_sqlite_and_refused_whole_by_lancedb(store_kind, make_store, other, vector_first):
    table = Table(identity="upload_id", store=make_store())
    batch = [{"upload_id": "vector", "emb": [0.1, 0.2]}, {"upload_id": "other", "emb": other}]
    batch = batch if vector_first else batch[::-1]

    if store_kind == "sqlite":
        table.append(batch)
        assert table.rows() == batch
        return
    with pytest.raises(TypeError, match=r"in column 'emb' of table 'upload'"):
        table.append(batch)
    assert table.count() == 0
    valid = next(row for row in batch if row["emb"])
    table.append([{"upload_id": "none", "emb": None}, valid])
    assert table.get(valid["upload_id"])["emb"] == pytest.approx(valid["emb"])


def test_update_and_compare_and_set_can_add_a_vector_column(table):
    table.append([{"upload_id": "u1"}, {"upload_id": "u2"}])
    table.update("u1", emb=[0.1, 0.2])
    assert table.compare_and_set("u2", summary_emb=[0.5, 1.0, 2.0]) is True
    assert table.get("u1")["emb"] == pytest.approx([0.1, 0.2])
    assert table.get("u2")["summary_emb"] == [0.5, 1.0, 2.0]


@pytest.mark.parametrize("one_batch", [True, False])
def test_lists_of_whole_numbers_keep_their_values_and_lengths(table, one_batch):
    lists = [[1, 2], [3, 4, 5], [], [100000001, 16777217]]
    rows = [{"upload_id": f"u{index}", "pages": pages} for index, pages in enumerate(lists)]
    for batch in [rows] if one_batch else [[row] for row in rows]:
        table.append(batch)
    assert table.rows() == rows
    assert {type(page) for row in table.rows() for page in row["pages"]} == {int}


def test_update_can_change_the_length_of_a_list_of_whole_numbers(table):
    table.append(upload_id="u1")
    for pages in ([1, 2], [1, 2, 3], []):
        table.update("u1", pages=pages)
        assert table.get("u1")["pages"] == pages


@pytest.mark.parametrize(("whole", "fraction"), [(5, 0.5), ([1, 2], [3, 0.5])], ids=["number", "list"])
def test_a_fraction_never_becomes_a_whole_number(store_kind, table, whole, fraction):
    table.append(upload_id="u1", size=whole)
    batch = [{"upload_id": "u2", "size": whole}, {"upload_id": "u3", "size": fraction}]
    if store_kind == "sqlite" and isinstance(whole, list):
        table.append(batch)
        assert table.get("u3")["size"] == fraction
        return
    for write in (lambda: table.append(batch), lambda: table.update("u1", size=fraction)):
        with pytest.raises(TypeError, match=r"float 0\.5 in column 'size(\[\])?'"):
            write()
    assert table.rows() == [{"upload_id": "u1", "size": whole}]


_COUNT = pa.struct([pa.field("n", pa.int64())])


@pytest.mark.parametrize(
    ("arrow_type", "fraction", "whole", "path"),
    [
        (pa.int64(), np.float32(0.5), 2.0, "cell"),
        (pa.list_(pa.int64()), np.array([1.0, 0.5]), np.array([1, 2]), "cell[]"),
        (pa.list_(pa.list_(pa.int64())), [[1], [2, 0.5]], [[1], [2, 3]], "cell[][]"),
        (_COUNT, {"n": 0.5}, {"n": 2}, "cell.n"),
        (pa.list_(_COUNT), [{"n": 1}, {"n": 0.5}], [{"n": 1}, {"n": None}], "cell[].n"),
    ],
    ids=["numpy-number", "numpy-array", "nested-list", "record", "list-of-records"],
)
def test_lancedb_refuses_a_fraction_wherever_a_column_holds_whole_numbers(tmp_path, arrow_type, fraction, whole, path):
    store = LanceDBStore(tmp_path)
    columns = [ColumnSpec("id", role="identity"), ColumnSpec("cell", role="source", arrow_type=arrow_type)]
    store.open(TableSpec(name="t", identity="id", columns=columns), [])
    with pytest.raises(TypeError) as refused:
        store.write_rows("t", [{"id": "a", "cell": whole}, {"id": "b", "cell": fraction}])
    assert f"float 0.5 in column {path!r}" in str(refused.value)
    assert store.count("t") == 0
    store.write_rows("t", [{"id": "a", "cell": whole}])
    assert store.read_rows("t") == [{"id": "a", "cell": whole.tolist() if isinstance(whole, np.ndarray) else whole}]


def test_lists_of_flags_and_of_text_are_not_vectors(table):
    table.append([{"upload_id": "u1", "tags": []}, {"upload_id": "u2", "flags": [True, False], "tags": ["a", "b"]}])
    table.append(upload_id="u3", flags=[False], tags=["c"])
    assert [row["flags"] for row in table.rows()] == [None, [True, False], [False]]
    assert {type(flag) for row in table.rows() for flag in row["flags"] or []} == {bool}
    assert [row["tags"] for row in table.rows()] == [[], ["a", "b"], ["c"]]


def test_a_new_column_takes_the_type_of_its_first_value(table):
    table.append([{"upload_id": "u1", "size": None, "note": None}, {"upload_id": "u2", "size": 5, "note": None}])
    table.append(upload_id="u3", size=7, note="text")
    assert table.rows(columns=["size", "note"]) == [{"size": None, "note": None}, {"size": 5, "note": None}, {"size": 7, "note": "text"}]


def test_a_batch_skips_stored_and_repeated_identities_and_their_columns(make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append(upload_id="u1", name="stored")

    receipt = table.append(
        [
            {"upload_id": "u2", "name": "first"},
            {"upload_id": "u1", "name": "again", "size": "skipped", "only_stored": 1},
            {"upload_id": "u2", "name": "second", "size": "skipped", "only_repeated": 1},
            {"upload_id": "u3", "name": "third", "size": 3},
        ]
    )

    assert _outcomes(receipt) == [
        ("u2", WriteOutcome.INSERTED),
        ("u1", WriteOutcome.SKIPPED),
        ("u2", WriteOutcome.SKIPPED),
        ("u3", WriteOutcome.INSERTED),
    ]
    assert table.rows() == [
        {"upload_id": "u1", "name": "stored", "size": None},
        {"upload_id": "u2", "name": "first", "size": None},
        {"upload_id": "u3", "name": "third", "size": 3},
    ]
    assert not {"only_stored", "only_repeated"} & set(store.column_names("upload"))
    before = store.column_names("upload")
    assert _outcomes(table.append([{"upload_id": "u1", "brand_new": 1}])) == [("u1", WriteOutcome.SKIPPED)]
    assert store.column_names("upload") == before


@pytest.mark.parametrize("store_kind", ["lancedb", "sqlite", "legacy"])
def test_a_large_batch_looks_identities_up_in_bounded_lists_and_commits_once(store_kind, make_store, monkeypatch):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    stored = ["u0007", "u1100"]
    table.append([{"upload_id": identity} for identity in stored])
    calls = _record_calls(store, monkeypatch)

    receipt = table.append([{"upload_id": f"u{index:04d}", "size": index} for index in range(1_200)])

    reads = _named(calls, "read_rows")
    assert [[(column, op, len(values)) for column, op, values in args[1]] for args, _kwargs in reads] == [
        [("upload_id", "in", 1_000)],
        [("upload_id", "in", 200)],
    ]
    assert [kwargs.get("columns") for _args, kwargs in reads] == [None if store_kind == "legacy" else ["upload_id"]] * 2
    assert [len(_named(calls, name)) for name in ("read_one", "evolve_schema", "write_rows")] == [0, 1, 1]
    assert [identity for identity, outcome in _outcomes(receipt) if outcome is WriteOutcome.SKIPPED] == stored
    monkeypatch.undo()
    assert table.count() == 1_200
    assert len(store.read_rows("upload", [("_write_gen", "eq", 2)])) == 1_198


def test_an_empty_batch_writes_nothing(make_store, monkeypatch):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    calls = _record_calls(store, monkeypatch)
    assert table.append([]) == TableReceipt(())
    assert not _named(calls, "write_rows") and not _named(calls, "evolve_schema")


def test_one_keyword_row_returns_its_own_receipt(table):
    assert table.append(upload_id="u1", name="a.pdf") == RowReceipt("u1", WriteOutcome.INSERTED, RowStatus.COMPLETE)
    assert table.append(upload_id="u1", name="b.pdf") == RowReceipt("u1", WriteOutcome.SKIPPED, RowStatus.COMPLETE)
    assert table.rows() == [{"upload_id": "u1", "name": "a.pdf"}]


@pytest.mark.parametrize("bad", [{"upload_id": "u2", "size": "not a number"}, {"size": 2}], ids=["wrong-type", "no-identity"])
def test_a_batch_with_one_bad_row_writes_none_of_it(table, bad):
    good = [{"upload_id": "u1", "size": 1}, {"upload_id": "u3", "size": 3}]
    with pytest.raises((TypeError, ValueError, KeyError)):
        table.append([good[0], bad, good[1]])
    assert table.count() == 0
    table.append(good)
    assert table.rows() == good


# --- update and update_many ---------------------------------------------------


def _by_id(rows):
    return {row["upload_id"]: {name: value for name, value in row.items() if name != "upload_id"} for row in rows}


def _stored(store):
    """Every physical row and column of the table, whatever order the store returns them in."""
    return sorted(store.column_names("upload")), sorted(store.read_rows("upload"), key=repr)


def _vector_files(store, column):
    """The data files that hold ``column``."""
    dataset = store._readable("upload").to_lance()
    field = next(field.id() for field in dataset.lance_schema.fields() if field.name() == column)
    return {file.path for fragment in dataset.get_fragments() for file in fragment.data_files() if field in file.fields}


@pytest.mark.parametrize("column", ["upload_id", "_row_fingerprint", "_write_gen", "_status", "_parent_id", "_provenance_name"])
@pytest.mark.parametrize("verb", ["update", "update_many", "compare_and_set"])
def test_no_change_replaces_the_identity_or_an_internal_column(make_store, verb, column):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "name": "one"}, {"upload_id": "u2", "name": "two"}])
    before = _stored(store)
    changes = {"name": "changed", "brand_new": 1, column: 7 if column == "_write_gen" else "u2"}

    with pytest.raises(ValueError, match="cannot replace the identity or internal columns") as refused:
        if verb == "update":
            table.update("u1", **changes)
        elif verb == "update_many":
            table.update_many({"u2": {"name": "valid"}, "u1": changes})
        else:
            table.compare_and_set("u1", **changes)

    assert column in str(refused.value)
    assert _stored(store) == before


@every_update_path
def test_update_many_changes_only_the_columns_each_row_names(make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": f"u{index}", "name": f"n{index}", "size": index, "content": b"\x00\xff"} for index in range(1, 6)])
    fingerprints = {row["upload_id"]: row["_row_fingerprint"] for row in store.read_rows("upload")}

    receipt = table.update_many(
        {
            "u4": {"name": "both", "size": 40},
            "u1": {"name": "name only"},
            "u2": {"size": np.int64(20)},
            "u3": {"size": None, "tag": "new column"},
            "u5": {},
        }
    )

    assert receipt == TableReceipt(tuple(RowReceipt(row, WriteOutcome.UPDATED, RowStatus.COMPLETE) for row in ("u4", "u1", "u2", "u3", "u5")))
    blob = {"content": b"\x00\xff"}
    assert _by_id(table.rows()) == {
        "u1": {"name": "name only", "size": 1, "tag": None, **blob},
        "u2": {"name": "n2", "size": 20, "tag": None, **blob},
        "u3": {"name": "n3", "size": None, "tag": "new column", **blob},
        "u4": {"name": "both", "size": 40, "tag": None, **blob},
        "u5": {"name": "n5", "size": 5, "tag": None, **blob},
    }
    physical = store.read_rows("upload")
    assert len(physical) == 5
    assert {row["upload_id"]: row["_row_fingerprint"] for row in physical} == fingerprints


@every_update_path
def test_update_changes_one_row_and_can_add_a_column(make_store):
    table = Table(identity="upload_id", store=make_store())
    table.append([{"upload_id": "u1", "name": "one"}, {"upload_id": "u2", "name": "two"}])

    assert table.update("u1", name=None, size=3) == RowReceipt("u1", WriteOutcome.UPDATED, RowStatus.COMPLETE)
    assert table.update("u2") == RowReceipt("u2", WriteOutcome.UPDATED, RowStatus.COMPLETE)

    assert _by_id(table.rows()) == {"u1": {"name": None, "size": 3}, "u2": {"name": "two", "size": None}}


@every_update_path
def test_an_update_of_no_rows_writes_nothing(make_store, monkeypatch):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append(upload_id="u1", name="one")
    before = _stored(store)
    calls = _record_calls(store, monkeypatch)

    assert table.update_many({}) == TableReceipt(())

    assert not _named(calls, "write_rows") and not _named(calls, "evolve_schema")
    monkeypatch.undo()
    assert _stored(store) == before


@every_update_path
def test_a_missing_identity_is_named_and_nothing_is_written(make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "name": "one"}, {"upload_id": "u2", "name": "two"}])
    before = _stored(store)

    with pytest.raises(KeyError) as many:
        table.update_many({"gone": {"name": "x"}, "u1": {"name": "valid", "brand_new": 1}, "never": {"brand_new": 2}, "u2": {"name": "valid"}})
    with pytest.raises(KeyError, match="'gone'"):
        table.update("gone", name="x", brand_new=1)

    assert "'gone', 'never'" in str(many.value.args[0])
    assert "'u1'" not in str(many.value.args[0]) and "'u2'" not in str(many.value.args[0])
    assert _stored(store) == before


@every_update_path
def test_a_refused_value_in_a_later_row_changes_no_row_and_no_column(make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "size": 1}, {"upload_id": "u2", "size": 2}])
    before = store.read_rows("upload")

    for bad in ({"size": 0.5}, {"size": "text"}):
        with pytest.raises((TypeError, ValueError)):
            table.update_many({"u1": {"size": 10}, "u2": bad})
        assert store.read_rows("upload") == before


@pytest.mark.parametrize("bad", [{"size": 0.5}, {"size": "text"}, {"brand_new": 0.5}], ids=["fraction", "text", "fraction-in-new-column"])
def test_a_shipped_store_refuses_a_bad_value_before_it_adds_a_column(make_store, bad):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "size": 1}, {"upload_id": "u2", "size": 2}])
    before = _stored(store)

    with pytest.raises((TypeError, pa.ArrowInvalid)):
        table.update_many({"u1": {"size": 10, "brand_new": 1}, "u2": bad})

    assert _stored(store) == before


@every_update_path
def test_update_many_types_a_new_column_by_all_of_its_values(make_store):
    table = Table(identity="upload_id", store=make_store())
    table.append([{"upload_id": "u1"}, {"upload_id": "u2"}, {"upload_id": "u3"}])

    table.update_many({"u1": {"size": None, "pages": [1, 2]}, "u2": {"size": 5, "pages": [100000001, 3, 4]}, "u3": {"flags": [True, False]}})

    assert _by_id(table.rows()) == {
        "u1": {"size": None, "pages": [1, 2], "flags": None},
        "u2": {"size": 5, "pages": [100000001, 3, 4], "flags": None},
        "u3": {"size": None, "pages": None, "flags": [True, False]},
    }


@pytest.mark.parametrize("method", ["write_rows", "delete_rows"])
@pytest.mark.parametrize("verb", ["update", "update_many"])
def test_an_update_never_goes_around_a_write_method_a_subclass_overrides(store_kind, tmp_path, method, verb):
    seen = []
    base = {"lancedb": LanceDBStore, "sqlite": SqliteTableStore}[store_kind]
    store = _wrapping(base, method, seen)(tmp_path / "store")
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "name": "one"}, {"upload_id": "u2", "name": "two"}])
    seen.clear()

    if verb == "update":
        table.update("u1", name="changed")
    else:
        table.update_many({"u1": {"name": "changed"}})

    assert seen == [method]
    assert _by_id(table.rows()) == {"u1": {"name": "changed"}, "u2": {"name": "two"}}
    if isinstance(store, SqliteTableStore):
        store.close()


@pytest.mark.parametrize("store_kind", ["wrapped-lancedb", "wrapped-sqlite"])
def test_the_default_update_looks_identities_up_in_bounded_lists_and_commits_once(make_store, monkeypatch):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": f"u{index:04d}", "size": index} for index in range(1_500)])
    calls = _record_calls(store, monkeypatch)
    deletes = []
    delete_rows = store.delete_rows
    monkeypatch.setattr(store, "delete_rows", lambda name, where: deletes.append(where) or delete_rows(name, where))

    table.update_many({f"u{index:04d}": {"size": -index} for index in range(1_200)})

    assert [[len(value) for _column, op, value in args[1] if op == "in"] for args, _kwargs in _named(calls, "read_rows")] == [[1_000], [200]]
    assert [[len(value) for _column, op, value in where if op == "in"] for where in deletes] == [[1_000], [200]]
    assert len(_named(calls, "write_rows")) == 1
    monkeypatch.undo()
    assert {row["upload_id"]: row["size"] for row in table.rows()} == {f"u{index:04d}": -index if index < 1_200 else index for index in range(1_500)}


def test_a_lancedb_update_is_one_commit_and_reads_only_the_rows_and_columns_it_needs(tmp_path, monkeypatch):
    costs = []
    for stored in (500, 5_000):
        store = LanceDBStore(tmp_path / str(stored))
        table = Table(identity="upload_id", store=store)
        table.append([{"upload_id": f"u{index}", "name": "old", "size": index, "emb": [float(index), 1.0]} for index in range(stored)])
        version = store._readable("upload").version
        files = _vector_files(store, "emb")
        scans = []
        to_table = lance.LanceDataset.to_table

        def record(dataset, *args, _scan=to_table, _scans=scans, **kwargs):
            result = _scan(dataset, *args, **kwargs)
            _scans.append((sorted(result.column_names), result.num_rows))
            return result

        with monkeypatch.context() as patch:
            patch.setattr(lance.LanceDataset, "to_table", record)
            patch.setattr(type(store._tables["upload"]), "to_arrow", lambda *_args, **_kwargs: pytest.fail("read the whole table"))
            table.update_many({"u3": {"name": "new"}, "u499": {"size": None}})
            table.update("u7", name="new")

        assert store._readable("upload").version == version + 2
        assert files <= _vector_files(store, "emb"), "the vectors already stored stay in their files"
        assert {row["upload_id"]: row["emb"] for row in table.rows()} == {f"u{index}": [float(index), 1.0] for index in range(stored)}
        hits = store.search("upload", query_vector=[499.0, 1.0], vector_column="emb", limit=1)
        assert [(hit["upload_id"], hit["name"], hit["size"]) for hit in hits] == [("u499", "old", None)]
        costs.append(scans)

    assert costs[0] == costs[1] == [(["_rowid", "_write_gen", "name", "size", "upload_id"], 2), (["_rowid", "_write_gen", "upload_id"], 1)]


def test_a_sqlite_update_runs_the_same_statements_at_any_table_size():
    costs = []
    for stored in (500, 5_000):
        store = SqliteTableStore()
        table = Table(identity="upload_id", store=store)
        table.append([{"upload_id": f"u{index}", "size": index} for index in range(stored)])
        statements = []
        store._connection(create=False).set_trace_callback(statements.append)
        table.update_many({"u3": {"size": 30}, "u499": {"size": None}})
        store.close()
        costs.append(statements)
    assert costs[0] == costs[1]


@every_update_path
def test_an_update_changes_vectors_and_adds_a_vector_column(store_kind, make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "emb": [0.1, 0.2]}, {"upload_id": "u2", "emb": None}, {"upload_id": "u3", "emb": [0.5, 0.6]}])

    table.update_many({"u1": {"name": "x"}, "u2": {"emb": [0.9, 0.8]}, "u3": {"emb": None, "summary": [1.0, 2.0, 3.0]}})

    vectors = {row["upload_id"]: (row["emb"], row["summary"]) for row in table.rows()}
    assert vectors == {"u1": (pytest.approx([0.1, 0.2]), None), "u2": (pytest.approx([0.9, 0.8]), None), "u3": (None, [1.0, 2.0, 3.0])}
    if "lancedb" in store_kind:
        for column, query, found in (("emb", [0.9, 0.8], "u2"), ("summary", [1.0, 2.0, 3.0], "u3")):
            hits = store.search("upload", query_vector=query, vector_column=column, limit=1)
            assert [hit["upload_id"] for hit in hits] == [found]


def test_a_lancedb_vector_of_another_length_changes_nothing(tmp_path):
    store = LanceDBStore(tmp_path)
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "emb": [0.1, 0.2]}, {"upload_id": "u2"}])
    before = _stored(store)

    with pytest.raises(TypeError, match=r"in column 'emb' of table 'upload'"):
        table.update_many({"u1": {"emb": [0.3, 0.4]}, "u2": {"emb": [0.1, 0.2, 0.3]}})
    with pytest.raises(TypeError, match=r"in column 'summary' of table 'upload'"):
        table.update_many({"u1": {"summary": [0.3, 0.4]}, "u2": {"summary": [0.1, 0.2, 0.3]}})

    assert _stored(store) == before


@pytest.mark.parametrize("store_kind", ["lancedb", "wrapped-lancedb"])
def test_a_vector_with_a_nan_is_refused_by_every_write(make_store):
    store = make_store()
    table = Table(identity="upload_id", store=store)
    table.append([{"upload_id": "u1", "emb": [0.1, 0.2]}, {"upload_id": "u2", "emb": [0.3, 0.4]}])
    before = _stored(store)

    for write in (
        lambda: table.append(upload_id="u3", emb=[0.5, float("nan")]),
        lambda: table.update("u1", emb=[0.5, float("nan")]),
        lambda: table.update_many({"u1": {"emb": [0.5, 0.6]}, "u2": {"emb": np.array([float("nan"), 0.5])}}),
    ):
        with pytest.raises(ValueError, match="a vector with a NaN in column 'emb'"):
            write()

    assert _stored(store) == before


@pytest.mark.parametrize("stored", [[], [0.1, 0.2, 0.3], None], ids=["empty", "longer", "none"])
def test_an_update_specializes_a_declared_vector_column_as_a_write_does(tmp_path, stored):
    """A handle that has written nothing yet meets a ``list[float]`` column no write has fixed the length of."""
    columns = [
        ColumnSpec("upload_id", role="identity"),
        ColumnSpec("emb", role="source", arrow_type=pa.list_(pa.float32())),
        ColumnSpec("other", role="source", arrow_type=pa.list_(pa.float32())),
        ColumnSpec("_write_gen", role="internal", arrow_type=pa.int64()),
    ]
    spec = TableSpec(name="upload", identity="upload_id", columns=columns)
    seed = LanceDBStore(tmp_path)
    seed.open(spec, [])
    seed._vector_dims["upload"] = {}
    seed.write_rows("upload", [{"upload_id": "u1", "emb": stored, "_write_gen": 1}, {"upload_id": "u2", "_write_gen": 1}])
    store = LanceDBStore(tmp_path)

    assert store.update_matched("upload", "upload_id", {"u2": {"emb": [0.5, 0.6]}}, {}) == []

    assert store.read_one("upload", "upload_id", "u2")["emb"] == pytest.approx([0.5, 0.6])
    fixed = pa.list_(pa.float32(), 2)
    assert store._tables["upload"].schema.field("emb").type == (fixed if stored is None else pa.list_(pa.float32()))
    store.write_rows("upload", [{"upload_id": "u3", "other": [0.7, 0.8], "_write_gen": 2}])
    assert store._tables["upload"].schema.field("other").type == fixed, "an update leaves the first write's look at the columns to that write"


def test_a_lancedb_update_refuses_a_record_field_the_column_has_no_place_for(tmp_path):
    store = LanceDBStore(tmp_path)
    record = pa.struct([pa.field("n", pa.int64()), pa.field("label", pa.utf8())])
    columns = [
        ColumnSpec("upload_id", role="identity"),
        ColumnSpec("meta", role="source", arrow_type=record),
        ColumnSpec("size", role="source", arrow_type=pa.int64()),
        ColumnSpec("_write_gen", role="internal", arrow_type=pa.int64()),
    ]
    store.open(TableSpec(name="upload", identity="upload_id", columns=columns), [])
    store.write_rows("upload", [{"upload_id": name, "meta": {"n": 1, "label": name}, "size": 1, "_write_gen": 1} for name in ("u1", "u2")])
    before = _stored(store)

    with pytest.raises(ValueError, match="meta.extra"):
        store.update_matched("upload", "upload_id", {"u1": {"size": 5}, "u2": {"meta": {"n": 2, "extra": "lost"}}}, {"tag": pa.utf8()})
    with pytest.raises(TypeError, match="float 0.5 in column 'meta.n'"):
        store.update_matched("upload", "upload_id", {"u1": {"size": 5}, "u2": {"meta": {"n": 0.5}}}, {"tag": pa.utf8()})
    assert _stored(store) == before

    assert store.update_matched("upload", "upload_id", {"u1": {"size": 5}, "u2": {"meta": {"n": 2, "label": None}}}, {}) == []
    assert {row["upload_id"]: (row["meta"], row["size"]) for row in store.read_rows("upload")} == {
        "u1": ({"n": 1, "label": "u1"}, 5),
        "u2": ({"n": 2, "label": None}, 1),
    }
