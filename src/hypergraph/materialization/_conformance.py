"""Behavioral conformance harness for TableStore implementations.

``validate_store()`` is a cheap shape check (isinstance + ``open``). This harness
goes further: it drives a store through the *observable* contract HyperTable
relies on — newest-generation reads, the full predicate operator set,
delete-by-predicate counts, schema evolution, matched updates, and parent/child
filtering — and raises with a precise message naming every invariant the store
violates.

Use it against a fresh, empty store in your own test suite::

    from hypergraph.materialization import check_store_conformance
    from hypergraph.materialization._lancedb_store import LanceDBStore

    def test_my_store_conforms(tmp_path):
        check_store_conformance(LanceDBStore(str(tmp_path / "store")))

The checks assert only *observable* behavior, so they pass for both Arrow-native
stores (which use the Arrow types) and schemaless stores (which ignore them).
The required abstract methods and ``update_matched``, which every store has, are
exercised; optional methods (``search``, ``save_manifest`` / ``load_manifest``)
are out of scope. A store whose ``history()`` returns a ``TableHistory`` is also
checked for what ``as_table(..., keep_history=True)`` relies on.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pyarrow as pa

from hypergraph.exceptions import StaleRowError
from hypergraph.materialization._commit import dedup_rows
from hypergraph.materialization._history import Head, RowChange, StagedChange, TableHistory
from hypergraph.materialization._schema import ColumnSpec, TableSpec
from hypergraph.materialization._table_store import TableStore


def _spec(name: str, *, identity: str = "cid", parent_link: bool = False) -> TableSpec:
    """A minimal valid table: identity + one int source column + reserved columns."""
    cols = [
        ColumnSpec(identity, role="identity", arrow_type=pa.utf8()),
        ColumnSpec("n", role="source", content_key=True, arrow_type=pa.int64()),
    ]
    if parent_link:
        cols.append(ColumnSpec("_parent_id", role="parent_link", arrow_type=pa.utf8()))
    cols += [
        ColumnSpec("_row_fingerprint", role="internal", arrow_type=pa.utf8()),
        ColumnSpec("_write_gen", role="internal", arrow_type=pa.int64()),
        ColumnSpec("_status", role="internal", arrow_type=pa.utf8()),
        ColumnSpec("_error", role="internal", arrow_type=pa.utf8()),
    ]
    return TableSpec(name=name, identity=identity, columns=cols, parent_link="_parent_id" if parent_link else None)


def _row(idval: str, n: int, write_gen: int, *, idcol: str = "cid", **extra: Any) -> dict[str, Any]:
    return {
        idcol: idval,
        "n": n,
        "_row_fingerprint": f"fp{write_gen}",
        "_write_gen": write_gen,
        "_status": "complete",
        "_error": None,
        **extra,
    }


def _binary_spec(name: str) -> TableSpec:
    """A table whose source and derived columns are ``large_binary`` (blob columns).

    Mirrors the one-HyperTable KB shape: a ``content`` source column carrying raw
    bytes and a derived ``thumb`` column also in bytes. Exercises that a store
    round-trips binary through write / read / update / evolve without decoding.
    """
    cols = [
        ColumnSpec("cid", role="identity", arrow_type=pa.utf8()),
        ColumnSpec("content", role="source", content_key=True, arrow_type=pa.large_binary()),
        ColumnSpec("label", role="source", content_key=True, arrow_type=pa.utf8()),
        ColumnSpec("thumb", role="derived", arrow_type=pa.large_binary()),
        ColumnSpec("_row_fingerprint", role="internal", arrow_type=pa.utf8()),
        ColumnSpec("_write_gen", role="internal", arrow_type=pa.int64()),
        ColumnSpec("_status", role="internal", arrow_type=pa.utf8()),
        ColumnSpec("_error", role="internal", arrow_type=pa.utf8()),
    ]
    return TableSpec(name=name, identity="cid", columns=cols)


# A payload with bytes that are NOT valid UTF-8 (0x80, 0xff) and an embedded NUL,
# so a store that secretly decodes-then-reencodes bytes is caught.
_BLOB = bytes([0x00, 0x01, 0x02, 0x80, 0xFF, 0xFE]) + b"\x00PDF\x00" + bytes(range(256))


def _binary_row(idval: str, content: bytes, write_gen: int, *, thumb: bytes | None = None, label: str = "x") -> dict[str, Any]:
    return {
        "cid": idval,
        "content": content,
        "label": label,
        "thumb": thumb,
        "_row_fingerprint": f"fp{write_gen}",
        "_write_gen": write_gen,
        "_status": "complete",
        "_error": None,
    }


def _ids(rows: list[dict[str, Any]], key: str = "cid") -> set[str]:
    return {r[key] for r in rows}


# --- individual invariant checks; each raises AssertionError with a precise message ---


def _check_open_and_roundtrip(store: TableStore) -> None:
    cols = store.open(_spec("c_roundtrip"), [])
    assert "c_roundtrip" in cols, "open() must return a {table_name: [columns]} mapping that includes the root table"
    store.write_rows("c_roundtrip", [_row("a", 1, 1)])
    got = store.read_one("c_roundtrip", "cid", "a")
    assert got is not None, "read_one must find a row that was just written"
    assert got["n"] == 1, f"read_one returned the wrong data for the written row: {got!r}"
    assert store.count("c_roundtrip") >= 1, "count() must reflect a written row"
    assert store.read_one("c_roundtrip", "cid", "missing") is None, "read_one must return None for an unknown identity"


def _check_read_one_returns_newest_generation(store: TableStore) -> None:
    store.open(_spec("c_newest"), [])
    store.write_rows("c_newest", [_row("x", 10, 1)])
    store.write_rows("c_newest", [_row("x", 20, 2)])
    got = store.read_one("c_newest", "cid", "x")
    assert got is not None and got["n"] == 20, (
        "read_one must return the highest _write_gen when one identity has multiple generations "
        f"(crash-leftover dedup). Got {got!r}, expected the n=20 / _write_gen=2 row."
    )


def _check_predicate_operators(store: TableStore) -> None:
    store.open(_spec("c_ops"), [])
    store.write_rows("c_ops", [_row("a", 1, 1), _row("b", 2, 1), _row("c", 3, 1)])

    def rr(where: list) -> set[str]:
        return _ids(store.read_rows("c_ops", where))

    expected = [
        ("eq", [("n", "eq", 2)], {"b"}),
        ("ne", [("n", "ne", 2)], {"a", "c"}),
        ("lt", [("n", "lt", 2)], {"a"}),
        ("lte", [("n", "lte", 2)], {"a", "b"}),
        ("gt", [("n", "gt", 2)], {"c"}),
        ("gte", [("n", "gte", 2)], {"b", "c"}),
        ("in", [("n", "in", [1, 3])], {"a", "c"}),
    ]
    for op, where, want in expected:
        got = rr(where)
        assert got == want, f"read_rows operator {op!r} is wrong: got {got}, expected {want}"

    assert _ids(store.read_rows("c_ops", limit=1)) <= {"a", "b", "c"}, "read_rows must honor `limit`"
    assert len(store.read_rows("c_ops", limit=1)) == 1, "read_rows `limit=1` must return at most one row"


def _check_delete_returns_count(store: TableStore) -> None:
    store.open(_spec("c_del"), [])
    store.write_rows("c_del", [_row("a", 1, 1), _row("b", 2, 1), _row("c", 3, 1)])
    deleted = store.delete_rows("c_del", [("n", "gte", 2)])
    assert deleted == 2, f"delete_rows must return the number of rows deleted; got {deleted}, expected 2"
    assert _ids(store.read_rows("c_del")) == {"a"}, "delete_rows must actually remove the matched rows"


def _check_string_quotes(store: TableStore) -> None:
    store.open(_spec("c_quotes"), [])
    store.write_rows("c_quotes", [_row("O'Brien", 1, 1)])
    got = store.read_one("c_quotes", "cid", "O'Brien")
    assert got is not None and got["n"] == 1, "read_one must handle identity values containing a single quote"
    deleted = store.delete_rows("c_quotes", [("cid", "eq", "O'Brien")])
    assert deleted == 1, f"delete_rows must handle a single quote in a string value; got {deleted}, expected 1"
    assert store.read_one("c_quotes", "cid", "O'Brien") is None, "the row must be gone after delete"


def _check_max_write_gen(store: TableStore) -> None:
    store.open(_spec("c_gen"), [])
    assert store.max_write_gen("c_gen") == 0, "max_write_gen must be 0 for an empty table"
    store.write_rows("c_gen", [_row("a", 1, 1), _row("b", 2, 2), _row("c", 3, 5)])
    assert store.max_write_gen("c_gen") == 5, "max_write_gen must return the highest persisted _write_gen"


def _check_evolve_schema(store: TableStore) -> None:
    store.open(_spec("c_evolve"), [])
    store.write_rows("c_evolve", [_row("a", 1, 1)])
    cols = store.evolve_schema("c_evolve", {"extra": pa.utf8()})
    assert "extra" in cols, "evolve_schema must return the table's column names, including the newly added column"
    store.write_rows("c_evolve", [_row("a", 1, 2, extra="hello")])
    got = store.read_one("c_evolve", "cid", "a")
    assert got is not None and got.get("extra") == "hello", f"a row written after evolve_schema must round-trip the new column; got {got!r}"


def _check_evolve_schema_is_idempotent(store: TableStore) -> None:
    """Re-evolving a column the schema already holds is a no-op, never an error.

    HyperTable can ask to add a metadata column that already exists — it re-infers
    the "new" set from an emptied table and cannot always know the physical schema.
    A store must skip the existing column rather than append a duplicate field
    (which breaks the next write). Exercised on the emptied-table shape that first
    surfaced the bug: add a column, delete every row, then re-evolve + re-insert.
    """
    store.open(_spec("c_evolve_idem"), [])
    store.write_rows("c_evolve_idem", [_row("a", 1, 1)])
    store.evolve_schema("c_evolve_idem", {"extra": pa.utf8()})
    # Empty the table — the state in which HyperTable re-infers columns wrongly.
    store.delete_rows("c_evolve_idem", [("cid", "eq", "a")])

    cols = store.evolve_schema("c_evolve_idem", {"extra": pa.utf8()})
    assert "extra" in cols, f"re-evolving an existing column must still report it in the column names; got {cols!r}"
    # Duplicate field only surfaces on the next write; this must not raise.
    store.write_rows("c_evolve_idem", [_row("b", 2, 1, extra="world")])
    got = store.read_one("c_evolve_idem", "cid", "b")
    assert got is not None and got.get("extra") == "world", f"after an idempotent re-evolve, a row must still round-trip the column; got {got!r}"


def _check_column_names(store: TableStore) -> None:
    """``column_names`` reports the physical schema, growing as it evolves.

    The default is ``[]`` (a store that cannot introspect its schema), so this
    only asserts the shape when a store returns anything: an opened table lists at
    least its identity column, and an evolved column shows up afterwards.
    """
    store.open(_spec("c_cols"), [])
    names = store.column_names("c_cols")
    if not names:
        return  # store opts out of schema introspection; evolve idempotence guards it
    assert "cid" in names, f"column_names must include the identity column of an opened table; got {names!r}"
    store.evolve_schema("c_cols", {"tag": pa.utf8()})
    assert "tag" in store.column_names("c_cols"), "column_names must reflect a column added by evolve_schema"


def _check_parent_child_filter(store: TableStore) -> None:
    store.open(_spec("c_parent"), [_spec("c_child", identity="kid", parent_link=True)])
    store.write_rows(
        "c_child",
        [
            _row("k1", 1, 1, idcol="kid", _parent_id="p1"),
            _row("k2", 2, 1, idcol="kid", _parent_id="p1"),
            _row("k3", 3, 1, idcol="kid", _parent_id="p2"),
        ],
    )
    kids = _ids(store.read_rows("c_child", [("_parent_id", "eq", "p1")]), key="kid")
    assert kids == {"k1", "k2"}, f"read_rows with a _parent_id predicate must scope to one parent; got {kids}, expected {{'k1', 'k2'}}"


def _check_binary_source_roundtrip(store: TableStore) -> None:
    store.open(_binary_spec("c_bin"), [])
    store.write_rows("c_bin", [_binary_row("a", _BLOB, 1, thumb=b"\xde\xad\xbe\xef")])
    got = store.read_one("c_bin", "cid", "a")
    assert got is not None, "read_one must find a row with a large_binary source column"
    assert got["content"] == _BLOB, (
        f"a large_binary source column must round-trip its exact bytes (no decode/re-encode). Got {got['content']!r}, expected {_BLOB!r}"
    )
    assert got["thumb"] == b"\xde\xad\xbe\xef", f"a large_binary derived column must round-trip its bytes; got {got.get('thumb')!r}"


def _check_binary_in_updates(store: TableStore) -> None:
    store.open(_binary_spec("c_bin_upd"), [])
    store.write_rows("c_bin_upd", [_binary_row("a", _BLOB, 1)])
    new_blob = _BLOB[::-1]  # different bytes, same length
    store.write_rows("c_bin_upd", [_binary_row("a", new_blob, 2, thumb=b"\x01\x02")])
    got = store.read_one("c_bin_upd", "cid", "a")
    assert got is not None and got["content"] == new_blob, (
        f"updating a large_binary column (write a newer generation) must return the new bytes; got {got['content']!r} expected {new_blob!r}"
    )
    assert got["thumb"] == b"\x01\x02", "a large_binary column set on a later generation must round-trip"


def _check_binary_null(store: TableStore) -> None:
    store.open(_binary_spec("c_bin_null"), [])
    store.write_rows("c_bin_null", [_binary_row("a", _BLOB, 1, thumb=None)])
    got = store.read_one("c_bin_null", "cid", "a")
    assert got is not None and got.get("thumb") is None, (
        f"a null large_binary derived column must read back as None, not empty bytes; got {got.get('thumb')!r}"
    )


def _check_read_rows_column_projection(store: TableStore) -> None:
    store.open(_binary_spec("c_proj"), [])
    store.write_rows("c_proj", [_binary_row("a", _BLOB, 1, label="alpha"), _binary_row("b", _BLOB, 1, label="beta")])

    projected = store.read_rows("c_proj", columns=["cid", "label"])
    assert {r["cid"] for r in projected} == {"a", "b"}, "projected read_rows must still return every matching row"
    for r in projected:
        assert set(r.keys()) == {"cid", "label"}, f"read_rows(columns=[...]) must return ONLY the requested columns; got keys {sorted(r.keys())}"

    # A predicate on a non-projected column must still filter correctly.
    filtered = store.read_rows("c_proj", [("label", "eq", "alpha")], columns=["cid"])
    assert {r["cid"] for r in filtered} == {"a"}, "a predicate must apply even when its column is not in the projection"
    assert all(set(r.keys()) == {"cid"} for r in filtered), "the projection must hold after a predicate on a non-projected column"

    # columns=None (default) returns the full row.
    full = store.read_rows("c_proj", [("cid", "eq", "a")])
    assert full and full[0]["content"] == _BLOB, "read_rows with columns=None must return every column, including the blob"


def _check_read_one_column_projection(store: TableStore) -> None:
    store.open(_binary_spec("c_proj_one"), [])
    store.write_rows("c_proj_one", [_binary_row("a", _BLOB, 1, label="alpha")])

    got = store.read_one("c_proj_one", "cid", "a", columns=["label"])
    assert got is not None and got == {"label": "alpha"}, (
        f"read_one(columns=[...]) must return only the requested columns (blob excluded); got {got!r}"
    )

    # The identity column is always retrievable even though it is the match key.
    by_id = store.read_one("c_proj_one", "cid", "a", columns=["cid"])
    assert by_id == {"cid": "a"}, f"read_one must retrieve the identity column when it is the sole projection; got {by_id!r}"

    # Newest-generation dedup must still hold under projection (needs _write_gen internally).
    store.write_rows("c_proj_one", [_binary_row("a", _BLOB, 2, label="beta")])
    newest = store.read_one("c_proj_one", "cid", "a", columns=["label"])
    assert newest == {"label": "beta"}, f"read_one under projection must still return the newest generation; got {newest!r}"


def _newest_rows(store: TableStore, table: str) -> dict[str, dict[str, Any]]:
    return {row["cid"]: row for row in dedup_rows(store.read_rows(table), "cid")}


def _check_update_matched_changes_named_columns_only(store: TableStore) -> None:
    store.open(_binary_spec("c_upd"), [])
    store.write_rows("c_upd", [_binary_row(idval, _BLOB, 1, thumb=b"old", label=idval) for idval in ("a", "b", "c", "d")])
    changes = {"c": {"label": "C", "thumb": b"new"}, "a": {"label": "A"}, "b": {"thumb": None}}

    missing = store.update_matched("c_upd", "cid", changes, {})

    assert missing == [], f"update_matched must return [] when every identity has a stored row; got {missing!r}"
    rows = _newest_rows(store, "c_upd")
    assert set(rows) == {"a", "b", "c", "d"}, f"update_matched must never insert or remove a row; got {sorted(rows)}"
    got = {idval: (row["label"], row["thumb"]) for idval, row in rows.items()}
    assert got["a"] == ("A", b"old") and got["c"] == ("C", b"new"), (
        f"update_matched must change the columns each row names, and keep one that only another row named; got {got!r}"
    )
    assert got["b"] == ("b", None), f"update_matched must clear a column given as None and keep an omitted one; got {got['b']!r}"
    assert got["d"] == ("d", b"old"), f"update_matched must leave a row it was not given as it was; got {got['d']!r}"
    assert {row["content"] for row in rows.values()} == {_BLOB}, "update_matched must keep the exact bytes of a column no row names"
    assert {row["_row_fingerprint"] for row in rows.values()} == {"fp1"}, "update_matched must keep _row_fingerprint"
    one = store.read_one("c_upd", "cid", "a")
    assert one is not None and one["label"] == "A", f"read_one must return the updated row; got {one!r}"


def _check_update_matched_adds_columns(store: TableStore) -> None:
    store.open(_spec("c_upd_new"), [])
    store.write_rows("c_upd_new", [_row("a", 1, 1), _row("b", 2, 1)])

    missing = store.update_matched("c_upd_new", "cid", {"a": {"extra": "hello"}, "b": {"n": 5}}, {"extra": pa.utf8()})

    got = {idval: (row["n"], row.get("extra")) for idval, row in _newest_rows(store, "c_upd_new").items()}
    assert missing == [] and got == {"a": (1, "hello"), "b": (5, None)}, f"update_matched must add new_columns and store their values; got {got!r}"


def _check_update_matched_with_a_missing_identity_writes_nothing(store: TableStore) -> None:
    store.open(_spec("c_upd_missing"), [])
    store.write_rows("c_upd_missing", [_row("a", 1, 1), _row("b", 2, 1)])
    rows, columns = _newest_rows(store, "c_upd_missing"), store.column_names("c_upd_missing")
    alone: dict[str, dict[str, Any]] = {"z": {"n": 9}}
    mixed: dict[str, dict[str, Any]] = {"z": {"n": 9, "extra": "x"}, "a": {"n": 9}, "y": {"n": 9}, "b": {"extra": "x"}}

    for changes, expected in ((alone, ["z"]), (mixed, ["z", "y"]), ({}, [])):
        missing = store.update_matched("c_upd_missing", "cid", changes, {"extra": pa.utf8()})
        assert missing == expected, f"update_matched must return the identities with no stored row, in input order; got {missing!r}, not {expected!r}"
        assert _newest_rows(store, "c_upd_missing") == rows, f"update_matched must change no row for {list(changes)}, when 'z' and 'y' are not stored"
        assert store.column_names("c_upd_missing") == columns, f"update_matched must add no column for {list(changes)}, when it changes no row"


def _check_update_matched_starts_from_the_newest_generation(store: TableStore) -> None:
    store.open(_binary_spec("c_upd_gen"), [])
    older = _binary_row("a", _BLOB, 1, thumb=b"old", label="old")
    newer = _binary_row("a", _BLOB[::-1], 2, thumb=b"new", label="new")
    for row in (older, newer, {**newer, "cid": "b"}, {**older, "cid": "b"}):
        store.write_rows("c_upd_gen", [row])

    store.update_matched("c_upd_gen", "cid", {"a": {"label": "changed"}, "b": {"thumb": None}}, {})

    for idval, want in {"a": ("changed", b"new"), "b": ("new", None)}.items():
        for got in (store.read_one("c_upd_gen", "cid", idval), _newest_rows(store, "c_upd_gen")[idval]):
            assert got is not None and (got["label"], got["thumb"], got["content"]) == (*want, _BLOB[::-1]), (
                f"update_matched must change the newest generation and keep its other columns, not an older one's; got {got!r}"
            )


def _history_spec(name: str) -> TableSpec:
    """A root table and one child table, ``<name>_kid``."""
    return replace(_spec(name), children=[_spec(f"{name}_kid", identity="kid", parent_link=True)])


def _open_history(store: TableStore, root: TableSpec) -> TableHistory:
    history = store.history(root)
    assert history is not None, "history() must return a TableHistory for every root table once it does for one"
    history.open()
    return history


def _root_change(root: TableSpec, idval: str, n: int | None, **extra: object) -> RowChange:
    return RowChange(root, (idval,), None if n is None else {**_row(idval, n, 0), "_row_fingerprint": "fp", **extra})


def _child_change(root: TableSpec, parent: str, idval: str, n: int | None) -> RowChange:
    child = root.children[0]
    return RowChange(child, (parent, idval), None if n is None else _row(idval, n, 0, idcol="kid", _parent_id=parent))


def _commit(history: TableHistory, *rows: RowChange, seen: int | None = None) -> Head:
    return history.commit(StagedChange(history.head().revision if seen is None else seen, rows, {}))


def _events(rows: list[dict[str, object]], key: str) -> list[tuple[object, ...]]:
    return [(row["_history_version"], row[key], None if row["_history_removed"] else row["n"]) for row in rows]


def _check_history_answers_every_version(store: TableStore) -> None:
    root = _history_spec("h_versions")
    child, history = root.children[0], _open_history(store, root)
    assert history.head() == Head(0, 0), f"a new history starts at revision 0 and version 0; got {history.head()}"
    _commit(history, _root_change(root, "b", 1), _child_change(root, "b", "k2", 2), _child_change(root, "b", "k1", 1))
    _commit(history, _root_change(root, "a", 1))
    _commit(history, _root_change(root, "b", 5), _child_change(root, "b", "k2", None))
    head = _commit(history, _root_change(root, "b", None))
    _commit(history, _root_change(root, "b", 1))

    assert head == Head(4, 4), f"each commit that changes a public value moves both counters by one; got {head} after four"
    found = {version: [(row["cid"], row["n"]) for row in history.rows(root, version, [])] for version in range(6)}
    assert found == {0: [], 1: [("b", 1)], 2: [("a", 1), ("b", 1)], 3: [("a", 1), ("b", 5)], 4: [("a", 1)], 5: [("a", 1), ("b", 1)]}, (
        f"rows(as_of) must return each version's rows in key order, and a row that came back; got {found}"
    )
    below = {version: [(row["kid"], row["n"]) for row in history.rows(child, version, [("_parent_id", "eq", "b")])] for version in range(6)}
    assert below == {0: [], 1: [("k1", 1), ("k2", 2)], 2: [("k1", 1), ("k2", 2)], 3: [("k1", 1)], 4: [], 5: []}, (
        f"rows(as_of) of a child table must follow its parent, and removing a root row must remove the child rows below it; got {below}"
    )
    narrowed = history.rows(root, 3, [("n", "gte", 1)], limit=1, columns=["n"])
    assert narrowed == [{"n": 1}], f"rows() must filter, limit in key order and return only the named columns; got {narrowed}"
    newest = {row["cid"]: row["n"] for row in store.read_rows(root.name)}
    assert newest == {"a": 1, "b": 1} and store.count(root.name) == 2, f"the table itself must hold only the newest rows; got {newest}"


def _check_history_feed_keeps_versions_whole(store: TableStore) -> None:
    root = _history_spec("h_feed")
    child, history = root.children[0], _open_history(store, root)
    _commit(history, _root_change(root, "b", 1), _root_change(root, "a", 1), _child_change(root, "a", "k2", 1), _child_change(root, "a", "k1", 1))
    _commit(history, _root_change(root, "a", 2))
    _commit(history, _root_change(root, "b", None), _root_change(root, "a", None))

    everything = [(1, "a", 1), (1, "b", 1), (2, "a", 2), (3, "a", None), (3, "b", None)]
    got = _events(history.versions(root, []), "cid")
    assert got == everything, f"versions() must return each event once, by version and then key, removals included; got {got}"
    for limit, since, want in ((1, 0, everything[:2]), (2, 0, everything[:3]), (1, 2, everything[3:]), (9, 1, everything[2:]), (1, 3, [])):
        got = _events(history.versions(root, [], since=since, limit=limit), "cid")
        assert got == want, f"versions(since={since}, limit={limit}) must count whole versions after since; got {got}, expected {want}"
    got = _events(history.versions(root, [("cid", "eq", "b")], limit=2), "cid")
    assert got == [(1, "b", 1), (3, "b", None)], f"limit must count the versions that match the filter; got {got}"
    got = _events(history.versions(child, [], columns=["n"]), "kid")
    assert got == [(1, "k1", 1), (1, "k2", 1), (3, "k1", None), (3, "k2", None)], f"a removed root row must remove its child rows; got {got}"


def _check_history_makes_versions_only_of_public_changes(store: TableStore) -> None:
    root = _history_spec("h_public")
    history = _open_history(store, root)
    row = _root_change(root, "a", 1)
    _commit(history, row)
    for change, want, why in (
        (row, Head(1, 1), "a row that changes nothing must not be written"),
        (_root_change(root, "z", None), Head(1, 1), "removing a row that is not stored must not be written"),
        (_root_change(root, "a", 1, _row_fingerprint="other"), Head(2, 1), "a change of an internal column must move only the revision"),
        (_root_change(root, "a", 1, _row_fingerprint="other", _status="waiting"), Head(3, 2), "a change of _status must make a version"),
    ):
        got = _commit(history, change)
        assert got == want == history.head(), f"{why}; got {got}, expected {want}"
    events = _events(history.versions(root, []), "cid")
    assert events == [(1, "a", 1), (2, "a", 1)], f"versions() must not show a change of internal columns; got {events}"


def _check_history_refuses_a_stale_commit(store: TableStore) -> None:
    root = _history_spec("h_stale")
    history = _open_history(store, root)

    def everything() -> tuple[object, ...]:
        return history.head(), history.versions(root, []), history.versions(root.children[0], [])

    _commit(history, _root_change(root, "a", 1), _root_change(root, "b", 1), _child_change(root, "a", "k1", 1))
    others = {
        "its row": _root_change(root, "a", 2),
        "an internal column of its row": _root_change(root, "a", 2, _row_fingerprint="other"),
        "a new child row": _child_change(root, "a", "k2", 1),
        "a removed child row": _child_change(root, "a", "k2", None),
        "its removal": _root_change(root, "a", None),
    }
    for what, other in others.items():
        seen = history.head().revision
        _commit(history, other)
        before = everything()
        for change in (_root_change(root, "a", 9), _child_change(root, "a", "k9", 9)):
            try:
                _commit(history, _root_change(root, "b", 9), change, seen=seen)
            except StaleRowError as error:
                assert error.id == "a", f"StaleRowError must name the root row that changed; got {error.id!r}"
            else:
                raise AssertionError(f"commit() must raise StaleRowError when a commit after `seen` changed {what}")
            assert everything() == before, f"a refused commit must write nothing, after {what} changed"
    seen = history.head().revision
    _commit(history, _root_change(root, "a", 1))
    _commit(history, _root_change(root, "b", 2), seen=seen)


def _check_history_keeps_older_rows_when_a_column_is_added(store: TableStore) -> None:
    root = _history_spec("h_columns")
    history = _open_history(store, root)
    _commit(history, _root_change(root, "a", 1))
    history.commit(StagedChange(history.head().revision, (_root_change(root, "a", 2, extra="x"),), {root.name: {"extra": pa.utf8()}}))
    got = [[row["extra"] for row in history.rows(root, version, [])] for version in (1, 2)]
    assert got == [[None], ["x"]], f"a column added later must read as None in an older version; got {got}"
    again = _open_history(store, root)
    assert again.head() == Head(2, 2), f"opening a history again must leave it as it is; got {again.head()}"


def _check_history_refuses_other_writes(store: TableStore) -> None:
    root = _history_spec("h_guard")
    _commit(_open_history(store, root), _root_change(root, "a", 1))
    writes: dict[str, Callable[[], object]] = {
        "open": lambda: store.open(root, root.children),
        "write_rows": lambda: store.write_rows(root.name, [_row("b", 1, 9)]),
        "delete_rows": lambda: store.delete_rows(root.name, [("cid", "eq", "a")]),
        "evolve_schema": lambda: store.evolve_schema(root.name, {"extra": pa.utf8()}),
        "update_matched": lambda: store.update_matched(root.name, "cid", {"a": {"n": 2}}, {}),
    }
    for method, write in writes.items():
        try:
            write()
        except ValueError:
            continue
        raise AssertionError(f"{method}() must raise ValueError on a table with history, which only TableHistory.commit() may write")
    plain = _spec("h_plain")
    store.open(plain, [])
    store.write_rows(plain.name, [_row("a", 1, 1)])
    history = store.history(plain)
    assert history is not None
    try:
        history.open()
    except ValueError:
        return
    raise AssertionError("TableHistory.open() must refuse a table that holds rows without history")


_CHECKS: list[Callable[[TableStore], None]] = [
    _check_open_and_roundtrip,
    _check_read_one_returns_newest_generation,
    _check_predicate_operators,
    _check_delete_returns_count,
    _check_string_quotes,
    _check_max_write_gen,
    _check_evolve_schema,
    _check_evolve_schema_is_idempotent,
    _check_column_names,
    _check_parent_child_filter,
    _check_binary_source_roundtrip,
    _check_binary_in_updates,
    _check_binary_null,
    _check_update_matched_changes_named_columns_only,
    _check_update_matched_adds_columns,
    _check_update_matched_with_a_missing_identity_writes_nothing,
    _check_update_matched_starts_from_the_newest_generation,
]

# Column projection is a capability, not a universal requirement: a store that
# predates the ``columns=`` kwarg (its ``read_rows`` signature lacks it) still
# conforms — it is simply never handed a projection. These checks run only when
# the store advertises ``supports_column_projection()``. Any store that DOES
# accept the kwarg must satisfy them, whether it projects natively (LanceDB) or
# leans on the base-class ``_project_rows`` default.
_PROJECTION_CHECKS: list[Callable[[TableStore], None]] = [
    _check_read_rows_column_projection,
    _check_read_one_column_projection,
]

# Keeping history is a capability too: these run only when ``history()`` returns one.
_HISTORY_CHECKS: list[Callable[[TableStore], None]] = [
    _check_history_answers_every_version,
    _check_history_feed_keeps_versions_whole,
    _check_history_makes_versions_only_of_public_changes,
    _check_history_refuses_a_stale_commit,
    _check_history_keeps_older_rows_when_a_column_is_added,
    _check_history_refuses_other_writes,
]


def check_store_conformance(store: TableStore) -> None:
    """Drive a fresh, empty ``store`` through the TableStore behavioral contract.

    Raises ``AssertionError`` listing every invariant the store violates (or
    ``TypeError`` if it isn't a ``TableStore``). Each check uses its own table, so
    a single store instance is fine — just make sure it starts empty.

    The column-projection checks are conditional: they run only when the store
    advertises ``supports_column_projection()`` (its read methods accept the
    ``columns=`` kwarg). A store that predates projection stays fully green.
    The history checks run only when ``history()`` returns a ``TableHistory``.
    """
    if not isinstance(store, TableStore):
        raise TypeError(f"store must subclass TableStore, got {type(store).__name__}")

    checks = list(_CHECKS)
    if store.supports_column_projection():
        checks += _PROJECTION_CHECKS
    if store.history(_history_spec("h_supported")) is not None:
        checks += _HISTORY_CHECKS

    failures: list[str] = []
    for check in checks:
        label = check.__name__.removeprefix("_check_")
        try:
            check(store)
        except AssertionError as exc:
            failures.append(f"  - {label}: {exc}")
        except Exception as exc:  # a crash is itself a conformance failure
            failures.append(f"  - {label}: raised {type(exc).__name__}: {exc}")

    if failures:
        raise AssertionError("TableStore conformance failed:\n" + "\n".join(failures))
