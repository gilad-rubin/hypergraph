"""The GitHub workflows run on a pinned machine image."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


@pytest.mark.parametrize("workflow", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda path: path.name)
def test_no_job_floats_onto_a_new_runner_image(workflow: Path) -> None:
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    floating = {name: job["runs-on"] for name, job in jobs.items() if "-latest" in str(job.get("runs-on", ""))}
    assert not floating, f"pin the image, as in ci.yml: {floating}"
