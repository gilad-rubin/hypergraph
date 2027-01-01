"""The HyperTable suites, run again with every table keeping history (``hypertable_history_plugin.py``).

Any write path that went around a history's commits would be refused by the store, so a pass says there is none.
Left out are ``indexes`` (named indexes need manifests), ``newest_generation`` and ``unrecorded_child_provenance``,
which write damaged rows behind the table in nearly every test, and ``on_error``, ``receipt_truth``,
``recovery_writes`` and ``store_contract``, which bring in-memory stores of their own that keep no history.

The suites run in four shards of about equal time, except ``fan_out_list_inputs``, which takes as long as the rest
together. Each shard has a test file of its own, since pytest-xdist gives all tests of one file to one worker
(``--dist loadfile``).
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from tests.hypertable_history_plugin import DIFFERS

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Shard:
    """Suites that run in one process, and how many of their tests must pass with a table that keeps history."""

    at_least: int
    suites: tuple[str, ...]


SHARDS = (
    Shard(
        at_least=300,
        suites=(
            "as_node",
            "async",
            "child_column_provenance",
            "child_error_retry",
            "child_fingerprints",
            "child_healing",
            "child_identity_refusal",
            "child_ops",
            "child_ordering",
            "column_provenance",
            "construction",
            "declared_models",
            "e2e",
            "graphnode_column",
            "identity_inputs",
            "interrupts",
            "lineage",
            "mutations",
            "nested_bound_recipe",
            "readpath",
            "recipe_drift",
            "recipe_journal",
            "rederive_row",
            "renamed_inputs",
            "routed_reconcile",
            "rows_columns",
            "status",
            "structured_provenance",
            "unchanged_child_rows",
        ),
    ),
    Shard(at_least=1_500, suites=("fan_out_list_inputs",)),
    Shard(at_least=200, suites=("dict_fan_out", "source_fan_out")),
    Shard(at_least=50, suites=("partial_rows", "schema_contract")),
)


def rerun_shard(number: int) -> None:
    shard = SHARDS[number]
    suites = [f"tests/test_hypertable_{name}.py" for name in shard.suites]
    command = [sys.executable, "-m", "pytest", "-p", "tests.hypertable_history_plugin", "-p", "no:cacheprovider", "-n", "0", "--tb=short", *suites]

    run = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=900)

    assert run.returncode == 0, run.stdout[-20_000:] + run.stderr[-2_000:]
    found = re.search(r"passed with history kept: (\d+)\n", run.stdout)
    assert found is not None and int(found.group(1)) > shard.at_least, run.stdout[-2_000:]
    assert "listed and passing: []" in run.stdout, run.stdout[-2_000:]


def test_the_first_shard_passes_with_history_kept() -> None:
    rerun_shard(0)


def test_every_listed_difference_belongs_to_a_shard() -> None:
    assert {name.split(".py::")[0] for name in DIFFERS} <= {name for shard in SHARDS for name in shard.suites}
