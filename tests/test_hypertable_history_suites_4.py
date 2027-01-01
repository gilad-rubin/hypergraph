"""The fourth shard of ``test_hypertable_history_suites.py``, in a file of its own so that another worker can run it."""

from __future__ import annotations

from tests.test_hypertable_history_suites import rerun_shard


def test_the_fourth_shard_passes_with_history_kept() -> None:
    rerun_shard(3)
