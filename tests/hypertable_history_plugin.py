"""A pytest plugin that runs the HyperTable suites with every table keeping history.

``test_hypertable_history_suites.py`` starts pytest with it. A SQLite store stands in for ``LanceDBStore``, which keeps
no history, and ``as_table`` passes ``keep_history=True`` unless the test asks for ``on_error="store"``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hypergraph import Graph
from hypergraph.materialization import HyperTable, SqliteTableStore, _lancedb_store

BYPASSES = "changes the stored rows behind the table, which the store refuses"
WATCHES = "watches or breaks a store method that a commit does not call"
EARLIER = "a column of another type is refused when the table opens, before the message this test expects"
BRANCH = "attaches a Materialization Branch, which a table with history refuses"
LANCE = "checks LanceDB itself, or a named index, which SqliteTableStore has not"
CALLER = "checks that a warning names the caller's line, and here this plugin is the caller"

DIFFERS = {
    "async.py::test_default_store_write_io_stays_on_the_calling_thread": WATCHES,
    "child_error_retry.py::test_counting_boundary_recipe_only_restamp_over_nan_stays_skipped": LANCE,
    "child_error_retry.py::test_counting_boundary_restamp_over_values_read_back_from_lancedb_stays_skipped": LANCE,
    "child_fingerprints.py::test_parent_skip_still_reconciles_children": BYPASSES,
    "child_healing.py::test_sync_heals_missing_child_row_lancedb_fresh_handles": BYPASSES,
    "child_ordering.py::test_child_repair_after_crash_fresh_lancedb_handles": WATCHES,
    "declared_models.py::test_a_branch_stores_and_reuses_declared_models": BRANCH,
    "declared_models.py::test_repairing_a_child_leaves_an_equal_model_beside_it_alone": BYPASSES,
    "dict_fan_out.py::test_a_branch_reads_the_same_keys": BRANCH,
    "dict_fan_out.py::test_a_branch_refuses_a_wrong_value_too": BRANCH,
    "dict_fan_out.py::test_a_child_table_of_text_identities_refuses_int_keys_instead_of_mixing_them": EARLIER,
    "dict_fan_out.py::test_a_filter_of_another_type_names_the_column": LANCE,
    "dict_fan_out.py::test_a_step_whose_output_changes_type_names_the_column": EARLIER,
    "dict_fan_out.py::test_a_stored_empty_identity_stays_readable": BYPASSES,
    "dict_fan_out.py::test_a_text_child_table_without_rows_refuses_int_keys_before_a_child_runs": EARLIER,
    "dict_fan_out.py::test_lancedb_refuses_a_value_that_does_not_fit_a_list_column": LANCE,
    "e2e.py::TestGrainBoundaryE2E::test_child_vector_search": LANCE,
    "e2e.py::TestIncrementality::test_different_inputs_different_fingerprint": LANCE,
    "e2e.py::TestIncrementality::test_per_column_provenance_stored": LANCE,
    "e2e.py::TestIncrementality::test_row_fingerprint_stable": LANCE,
    "e2e.py::TestIncrementality::test_write_gen_increments": LANCE,
    "e2e.py::TestVectorSearchE2E::test_insert_and_vector_search": LANCE,
    "fan_out_list_inputs.py::test_a_branch_reuses_a_step_that_reads_the_list_and_refuses_to_run_one": BRANCH,
    "fan_out_list_inputs.py::test_a_branch_with_a_changed_draft_is_up_to_date_after_one_sync": BRANCH,
    "mutations.py::TestCrashRecovery::test_read_one_returns_highest_write_gen": BYPASSES,
    "mutations.py::TestCrashRecovery::test_sync_deduplicates_crash_leftovers": BYPASSES,
    "nested_bound_recipe.py::test_a_bound_value_the_recipe_cannot_see_is_named_when_the_table_is_built": CALLER,
    "nested_bound_recipe.py::test_a_legacy_dead_column_is_hidden_on_read_and_left_alone_on_disk": BYPASSES,
    "partial_rows.py::test_under_raise_a_stopped_child_repair_leaves_the_damage_to_the_next_write": BYPASSES,
    "recipe_drift.py::test_drift_names_the_rows_that_drifted": BYPASSES,
    "recipe_drift.py::test_rows_without_a_stamp_read_as_unknown_not_current": BYPASSES,
    "recipe_drift.py::test_sync_stamps_unstamped_child_rows_via_the_bump_path": BYPASSES,
    "recipe_drift.py::test_sync_stamps_unstamped_rows_it_proves_current_without_rederiving": BYPASSES,
    "rederive_row.py::test_the_root_row_is_written_once": WATCHES,
    "rows_columns.py::test_a_lance_scan_fetches_no_column_that_was_not_named": LANCE,
    "rows_columns.py::test_a_limited_read_costs_the_same_however_many_rows_are_stored": BYPASSES,
    "rows_columns.py::test_the_newest_generation_wins_and_never_takes_another_rows_place": BYPASSES,
    "schema_contract.py::test_a_reader_that_cannot_write_reads_a_lancedb_table_its_graph_has_outgrown": LANCE,
    "schema_contract.py::test_a_schema_change_refused_for_another_reason_is_raised_at_once": LANCE,
    "schema_contract.py::test_a_schema_change_that_loses_to_another_commit_is_made_again": LANCE,
    "schema_contract.py::test_a_table_another_process_is_still_creating_is_waited_for": LANCE,
    "schema_contract.py::test_a_vector_column_another_writer_added_is_searchable_after_a_row_without_one": LANCE,
    "schema_contract.py::test_a_write_adds_the_step_again_when_the_table_was_built_anew_by_an_older_graph": BYPASSES,
    "schema_contract.py::test_added_columns_of_every_type_read_back_as_a_new_table_would_hold_them": LANCE,
    "schema_contract.py::test_an_added_vector_column_is_searchable_when_an_older_row_is_written_first": LANCE,
    "schema_contract.py::test_processes_reading_a_lancedb_table_at_once_neither_fail_nor_commit": LANCE,
    "schema_contract.py::test_processes_writing_through_a_graph_that_gained_a_fan_out_all_save_their_pages": LANCE,
    "schema_contract.py::test_processes_writing_through_a_newer_graph_at_once_all_save_the_added_steps": LANCE,
    "schema_contract.py::test_writes_to_a_grown_table_change_its_schema_once": WATCHES,
    "source_fan_out.py::test_a_branch_derives_from_the_child_rows_of_a_dict_no_step_returns": BRANCH,
    "source_fan_out.py::test_a_branch_tells_a_field_left_out_from_one_given_as_none": BRANCH,
    "source_fan_out.py::test_a_branch_whose_items_the_child_rows_do_not_hold_is_refused": BRANCH,
    "source_fan_out.py::test_a_write_reads_its_own_child_rows_however_many_the_table_holds": BYPASSES,
}
"""The tests that a table with history does not pass, and why. Each is run, and the summary names one that passes after all."""

kept: set[str] = set()
_suites: set[str] = set()
_running: list[str] = []


class SqliteInsteadOfLance(SqliteTableStore):
    def __init__(self, path: str, **_options: object) -> None:
        super().__init__(f"{path}.sqlite")


_as_table = Graph.as_table


def _as_table_with_history(self: Graph, **options: object) -> HyperTable:
    if options.get("on_error") != "store" and isinstance(options.get("store"), SqliteTableStore):
        options["keep_history"] = True
        kept.update(_running)
    return _as_table(self, **options)  # type: ignore[arg-type]


def pytest_configure() -> None:
    _lancedb_store.LanceDBStore = SqliteInsteadOfLance  # type: ignore[misc]
    Graph.as_table = _as_table_with_history  # type: ignore[method-assign]


def _listed(nodeid: str) -> str:
    return nodeid.split("[")[0].removeprefix("tests/test_hypertable_")


def _suite(listed: str) -> str:
    return listed.split(".py::")[0]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        _suites.add(_suite(_listed(item.nodeid)))
        if _listed(item.nodeid) in DIFFERS:
            item.add_marker(pytest.mark.xfail(reason=DIFFERS[_listed(item.nodeid)]))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    _running[:] = [item.nodeid]
    yield


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    passed = {report.nodeid for report in terminalreporter.getreports("passed") if report.when == "call"}
    differed = {_listed(report.nodeid) for report in terminalreporter.getreports("xfailed")}
    terminalreporter.write_line(f"passed with history kept: {len(passed & kept)}")
    terminalreporter.write_line(f"listed and passing: {sorted(name for name in DIFFERS if _suite(name) in _suites and name not in differed)}")
