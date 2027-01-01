"""The HyperTable suites, run again with every table keeping history (``hypertable_history_plugin.py``).

Any write path that went around a history's commits would be refused by the store, so a pass says there is none.
Left out are ``indexes`` (named indexes need manifests), and ``newest_generation`` and ``unrecorded_child_provenance``,
which write damaged rows behind the table in nearly every test.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITES = (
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
    "dict_fan_out",
    "e2e",
    "fan_out_list_inputs",
    "graphnode_column",
    "identity_inputs",
    "interrupts",
    "lineage",
    "mutations",
    "nested_bound_recipe",
    "partial_rows",
    "readpath",
    "recipe_drift",
    "recipe_journal",
    "rederive_row",
    "renamed_inputs",
    "routed_reconcile",
    "rows_columns",
    "schema_contract",
    "source_fan_out",
    "status",
    "structured_provenance",
    "unchanged_child_rows",
)


def test_the_hypertable_suites_pass_with_history_kept() -> None:
    suites = [f"tests/test_hypertable_{name}.py" for name in SUITES]
    command = [sys.executable, "-m", "pytest", "-p", "tests.hypertable_history_plugin", "-p", "no:cacheprovider", "-n", "0", "--tb=short", *suites]

    run = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=900)

    assert run.returncode == 0, run.stdout[-20_000:] + run.stderr[-2_000:]
    found = re.search(r"passed with history kept: (\d+)\n", run.stdout)
    assert found is not None and int(found.group(1)) > 2_000, run.stdout[-2_000:]
    assert "listed and passing: []" in run.stdout, run.stdout[-2_000:]
