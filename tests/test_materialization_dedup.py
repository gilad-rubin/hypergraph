"""``dedup_rows`` and ``dedup_child_rows``: one row per identity, its newest generation."""

from __future__ import annotations

from itertools import permutations

import pytest

from hypergraph.materialization import dedup_child_rows, dedup_rows


def _root(identity, gen, tag):
    row = {"doc_id": identity, "tag": tag}
    return row if gen == "missing" else {**row, "_write_gen": gen}


def _child(parent, identity, gen, tag):
    row = {"_parent_id": parent, "page_id": identity, "tag": tag}
    return row if gen == "missing" else {**row, "_write_gen": gen}


@pytest.mark.parametrize("unset", ["missing", None, "", float("nan")])
@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_a_missing_or_null_generation_is_older_than_a_written_one(unset, order):
    roots = [_root("a", unset, "old"), _root("a", 2, "new"), _root("a", 1, "middle")]
    assert [row["tag"] for row in dedup_rows([roots[index] for index in order], "doc_id")] == ["new"]

    children = [_child("p", "a", unset, "old"), _child("p", "a", 2, "new"), _child("p", "a", 1, "middle")]
    assert [row["tag"] for row in dedup_child_rows([children[index] for index in order], "page_id")] == ["new"]


@pytest.mark.parametrize(
    ("first", "second"), [(3, 3), (0, None), (None, 0), ("missing", None), (0, "missing"), ("missing", "missing"), ("", None), (0, ""), ("3", 3)]
)
def test_equal_generations_keep_the_first_row(first, second):
    assert [row["tag"] for row in dedup_rows([_root("a", first, "first"), _root("a", second, "second")], "doc_id")] == ["first"]
    children = [_child("p", "a", first, "first"), _child("p", "a", second, "second")]
    assert [row["tag"] for row in dedup_child_rows(children, "page_id")] == ["first"]


def test_generations_kept_as_text_compare_as_numbers():
    assert [row["tag"] for row in dedup_rows([_root("a", "10", "new"), _root("a", "9", "old"), _root("a", 2, "older")], "doc_id")] == ["new"]


def test_one_child_identity_under_two_parents_is_two_rows():
    rows = [_child("p", "a", 1, "p old"), _child("q", "a", 5, "q"), _child("p", "a", 2, "p new")]

    assert [(row["_parent_id"], row["tag"]) for row in dedup_child_rows(rows, "page_id")] == [("p", "p new"), ("q", "q")]
    assert [row["tag"] for row in dedup_rows(rows, "page_id")] == ["q"]


def test_rows_keep_the_order_their_identities_first_appear_in():
    rows = [_root("b", 1, "b"), _root("a", 1, "a old"), _root("c", 1, "c"), _root("a", 2, "a new")]

    assert [row["tag"] for row in dedup_rows(rows, "doc_id")] == ["b", "a new", "c"]
    assert dedup_rows([], "doc_id") == [] and dedup_child_rows([], "page_id") == []
