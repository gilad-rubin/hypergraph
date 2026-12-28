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

import numpy as np
import pyarrow as pa
import pytest

from hypergraph import Graph, GraphConfigError
from hypergraph.materialization import LanceDBStore, SqliteTableStore, Table
from hypergraph.materialization._schema import ColumnSpec, TableSpec
from hypergraph.materialization._types import RowReceipt, RowStatus, TableReceipt, WriteOutcome
from tests.test_hypertable_rows_columns import LegacyStore


def _store_at(kind, location):
    """The store ``kind`` names, at ``location`` (a folder for LanceDB, a file for SQLite)."""
    if kind == "lancedb":
        return LanceDBStore(location)
    return {"sqlite": SqliteTableStore, "legacy": LegacyStore}[kind](f"{location}.db")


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
    with pytest.raises(pa.ArrowInvalid, match="Length of item not correct"):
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
