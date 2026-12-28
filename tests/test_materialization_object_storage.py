"""``LanceDBStore`` on an object store.

What runs against what:

- ``s3://`` runs LanceDB's own client, end to end, against ``materialization_fake_s3.py``: a real HTTP server in its
  own process that keeps objects in memory, so the storage is a stand-in and everything above it is real.
- ``gs://`` and ``az://`` only open a real LanceDB connection and check what it was given; no server stands in for them.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

import lancedb
import pytest

from hypergraph import Graph, node
from hypergraph.materialization import Table
from hypergraph.materialization._lancedb_store import LanceDBStore

ACCESS_KEY = "fake-access-key"
LANCEDB_CATALOG = "tables/__manifest/"


class Bucket:
    def __init__(self, port: int) -> None:
        self.endpoint = f"http://127.0.0.1:{port}"
        self.options = {
            "aws_access_key_id": ACCESS_KEY,
            "aws_secret_access_key": "fake-secret",
            "aws_region": "us-east-1",
            "aws_endpoint": self.endpoint,
            "allow_http": "true",
        }

    def store(self) -> LanceDBStore:
        return LanceDBStore("s3://bucket/tables", storage_options=self.options)

    def put(self, key: str, body: bytes) -> None:
        urllib.request.urlopen(urllib.request.Request(f"{self.endpoint}/bucket/{key}", data=body, method="PUT"), timeout=10).close()

    def deny(self, kind: str) -> None:
        urllib.request.urlopen(f"{self.endpoint}/_deny/{kind}", timeout=10).close()

    def requests(self) -> list[dict[str, str]]:
        with urllib.request.urlopen(f"{self.endpoint}/_log", timeout=10) as response:
            return json.load(response)

    def writes(self) -> int:
        """Requests that change a table: LanceDB adds a catalog of its own to a bucket on the first connection."""
        return sum(request["kind"] in ("put", "post", "delete") and not request["key"].startswith(LANCEDB_CATALOG) for request in self.requests())


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("materialization_fake_s3.py"))], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    )
    try:
        yield Bucket(int(server.stdout.readline()))
    finally:
        server.kill()
        server.communicate()


@node(output_name="clean")
def clean_text(text: str) -> str:
    return text.strip().lower()


@node(output_name="vector")
def embed(clean: str) -> list[float]:
    return [float(len(clean)), 1.0]


@node(output_name="pages")
def split_pages(text: str) -> list[dict]:
    return [{"page_id": f"p{index}", "page_text": part} for index, part in enumerate(text.split())]


@node(output_name="loud")
def shout(page_text: str) -> str:
    return page_text.upper()


def _table(store):
    pages = Graph([shout], name="page").as_node().map_over("pages", identity="page_id")
    return Graph([clean_text, embed, split_pages, pages]).as_table(identity="doc_id", store=store)


def test_a_table_on_s3_is_written_changed_and_reopened(bucket, tmp_path):
    table = _table(bucket.store())
    table.insert(doc_id="d1", text="Alpha beta", owner="ann")
    table.insert(doc_id="d2", text="Gamma")
    table.update("d2", text="Delta epsilon")

    reopened = _table(bucket.store())
    assert reopened.rows(columns=["doc_id", "clean"]) == [{"doc_id": "d1", "clean": "alpha beta"}, {"doc_id": "d2", "clean": "delta epsilon"}]
    assert reopened.get("d1")["vector"] == [10.0, 1.0]
    assert [row["loud"] for row in reopened.child("page").rows(parent="d2", columns=["loud"])] == ["DELTA", "EPSILON"]
    items = [{"doc_id": "d1", "text": "Alpha beta", "owner": "ann"}]
    synced = reopened.sync(items)
    assert (synced.skipped, synced.deleted) == (1, 1)
    assert _table(bucket.store()).count() == 1

    assert list(tmp_path.iterdir()) == []
    assert {request["signed_by"] for request in bucket.requests()} == {ACCESS_KEY}


def test_a_table_on_a_later_page_of_the_listing_is_opened_not_created(bucket):
    _table(bucket.store()).insert(doc_id="d1", text="Alpha")
    for name in ("aa", "bb", "cc"):
        bucket.put(f"tables/{name}.lance/marker", b"x")
    before = bucket.writes()

    assert _table(bucket.store()).get("d1")["clean"] == "alpha"
    assert bucket.store().read_rows("page", columns=["loud"]) == [{"loud": "ALPHA"}]
    assert bucket.store().search("doc", query_vector=[5.0, 1.0])[0]["doc_id"] == "d1"
    assert bucket.writes() == before
    assert "tables/cc.lance/" in {request["after"] for request in bucket.requests() if request["kind"] == "list"}


def test_a_reader_needs_no_permission_to_write(bucket):
    bucket.deny("put")
    assert bucket.store().read_rows("doc") == []

    bucket.deny("none")
    _table(bucket.store()).insert(doc_id="d1", text="Alpha")
    bucket.deny("put")
    assert _table(bucket.store()).rows(columns=["clean"]) == [{"clean": "alpha"}]


def test_an_absent_table_reads_as_empty_and_is_not_created(bucket):
    store = bucket.store()

    assert store.read_rows("doc") == [] and store.read_one("doc", "doc_id", "d1") is None
    assert (store.count("doc"), store.max_write_gen("doc"), store.column_names("doc")) == (0, 0, [])
    assert store.search("doc", query_vector=[1.0, 0.0]) == []
    assert bucket.writes() == 0


@pytest.mark.parametrize("denied", ["list", "get"])
def test_a_store_that_denies_a_request_is_never_written_to(bucket, denied):
    _table(bucket.store()).insert(doc_id="d1", text="Alpha")
    before = bucket.writes()
    bucket.deny(denied)

    for use in (
        lambda: _table(bucket.store()).insert(doc_id="d2", text="Beta"),
        lambda: bucket.store().read_rows("doc"),
        lambda: bucket.store().search("doc", query_vector=[1.0, 0.0]),
    ):
        with pytest.raises((OSError, RuntimeError, ValueError)):
            use()
    assert bucket.writes() == before

    bucket.deny("none")
    assert [row["clean"] for row in _table(bucket.store()).rows()] == ["alpha"]


def test_a_corrupt_table_raises_and_is_never_replaced(bucket):
    bucket.put("tables/doc.lance/_versions/1.manifest", b"not a manifest")
    before = bucket.writes()

    for use in (lambda: _table(bucket.store()).count(), lambda: bucket.store().read_rows("doc")):
        with pytest.raises((OSError, RuntimeError, ValueError)):
            use()
    assert bucket.writes() == before


def test_an_object_store_refuses_compare_and_set_indexes_and_branches(bucket, tmp_path):
    uploads = Table(identity="upload_id", store=bucket.store())
    uploads.append(upload_id="u1", state="pending")
    with pytest.raises(NotImplementedError, match="one writer"):
        uploads.compare_and_set("u1", expected={"state": "pending"}, state="claimed")
    assert uploads.get("u1")["state"] == "pending"

    table = _table(bucket.store())
    table.insert(doc_id="d1", text="Alpha")
    with pytest.raises(NotImplementedError, match="local path"):
        table.create_index("main", vector="vector")
    with pytest.raises(NotImplementedError, match="local path"):
        table.attach("candidate", graph=table.graph, outputs={"text": "clean"})
    assert table.list_indexes() == []

    store = table.store
    assert store.supports_manifests() is False
    assert store.load_manifest("doc") is None
    with pytest.raises(NotImplementedError, match="local path"):
        store.save_manifest("doc", {})
    assert list(tmp_path.iterdir()) == []


def test_rows_of_a_plain_table_on_s3_are_updated_in_one_call(bucket, tmp_path):
    uploads = Table(identity="upload_id", store=bucket.store())
    uploads.append([{"upload_id": f"u{index}", "state": "pending", "emb": [float(index), 1.0]} for index in range(3)])

    uploads.update_many({"u0": {"state": "done"}, "u2": {"owner": "ann"}})
    uploads.update("u1", state=None)
    before = bucket.writes()
    with pytest.raises(KeyError, match="'gone'"):
        uploads.update_many({"u0": {"state": "lost", "size": 1}, "gone": {"state": "lost"}})

    assert bucket.writes() == before
    reopened = Table(identity="upload_id", store=bucket.store())
    assert sorted(reopened.rows(), key=lambda row: row["upload_id"]) == [
        {"upload_id": "u0", "state": "done", "emb": [0.0, 1.0], "owner": None},
        {"upload_id": "u1", "state": None, "emb": [1.0, 1.0], "owner": None},
        {"upload_id": "u2", "state": "pending", "emb": [2.0, 1.0], "owner": "ann"},
    ]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("uri", "options"),
    [
        ("s3://bucket/a/tables", {"aws_region": "us-east-1", "aws_access_key_id": "k", "aws_secret_access_key": "s"}),
        ("gs://bucket/a/tables", {"google_skip_signature": "true"}),
        ("az://container/a/tables", {"azure_storage_account_name": "account", "azure_storage_account_key": "a2V5"}),
    ],
    ids=["s3", "gs", "az"],
)
def test_the_uri_and_its_options_reach_lancedb_unchanged(uri, options, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []
    connect = lancedb.connect
    monkeypatch.setattr(lancedb, "connect", lambda *args, **kwargs: calls.append((args, kwargs)) or connect(*args, **kwargs))

    store = LanceDBStore(uri, storage_options=options)
    assert calls == []

    assert (store._db.uri, store._db.storage_options) == (uri, options)
    assert calls == [((uri,), {"storage_options": options})]
    assert list(tmp_path.iterdir()) == []


def test_a_local_path_still_answers_an_absent_table_without_connecting(tmp_path, monkeypatch):
    monkeypatch.setattr(lancedb, "connect", lambda *args, **kwargs: pytest.fail("connected"))
    store = LanceDBStore(tmp_path / "store")

    assert store.read_rows("doc") == [] and store.count("doc") == 0
    assert store.supports_manifests() is True
    assert not (tmp_path / "store").exists()
