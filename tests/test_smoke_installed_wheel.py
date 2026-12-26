"""How a smoke check of the installed wheel ends (scripts/smoke_installed_wheel.py)."""

from __future__ import annotations

import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SMOKE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "smoke_installed_wheel.py"))

DIES_AT_SHUTDOWN = "import atexit, os\natexit.register(os._exit, 9)\n"


@pytest.mark.parametrize(
    ("check", "exit_code"),
    [
        pytest.param(f"import daft\n{DIES_AT_SHUTDOWN}", 0, id="daft-shutdown-is-not-the-check"),
        pytest.param("import daft\nassert False\n", 1, id="a-failed-daft-check-still-fails"),
        pytest.param(DIES_AT_SHUTDOWN, 9, id="any-other-shutdown-crash-still-fails"),
    ],
)
def test_only_daft_may_skip_the_shutdown(tmp_path: Path, check: str, exit_code: int) -> None:
    (tmp_path / "daft.py").touch()
    script = tmp_path / "smoke.py"
    script.write_text(check + SMOKE["CLOSING"])
    assert subprocess.run([sys.executable, str(script)], capture_output=True, timeout=60).returncode == exit_code
