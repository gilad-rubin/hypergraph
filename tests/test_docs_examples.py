"""The Python examples in the published docs run (scripts/verify_docs.py says how)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "verify_docs.py"
ENVIRONMENT = dict(os.environ)

_spec = importlib.util.spec_from_file_location("verify_docs", RUNNER)
verify_docs = importlib.util.module_from_spec(_spec)
sys.modules["verify_docs"] = verify_docs
_spec.loader.exec_module(verify_docs)


def _run(page: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(RUNNER), page]
    return subprocess.run(command, cwd=ROOT, env=ENVIRONMENT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)


@pytest.fixture(scope="module")
def page_runs() -> Iterator[dict[str, Future]]:
    """Every page at once: one worker runs this file, and a page mostly waits on its own process."""
    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        yield {page: pool.submit(_run, page) for page in verify_docs.published_pages()}


@pytest.mark.parametrize("page", verify_docs.published_pages())
def test_page_examples_run(page: str, page_runs: dict[str, Future]) -> None:
    result = page_runs[page].result()
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


LOOP = """
@node(output_name="answer")
def draft(notes: list) -> str:
    return llm.write(notes)

@node(output_name="notes")
def remember(notes: list, answer: str) -> list:
    return [*notes, answer]

@route(targets=["draft", END])
def again(notes: list) -> str:
    return END if len(notes) > 2 else "draft"
"""


@pytest.mark.parametrize(
    ("example", "error"),
    [
        (LOOP + "Graph([draft, remember, again])", "GraphConfigError"),
        (LOOP + "Graph([draft, remember, again, reader_node])", "GraphConfigError"),
        ("from hypergraph import NoSuchName", "ImportError"),
        ("SyncRunner().run(graph, values)\nSyncRunner().no_such_verb(graph)", "AttributeError"),
        ("Graph([reader_node], no_such_option=True)", "TypeError"),
        ("total = 1 + 'one'", "TypeError"),
        ("def broken(:\n    pass", "SyntaxError"),
    ],
)
def test_a_broken_example_fails(tmp_path: Path, example: str, error: str) -> None:
    page = tmp_path / "page.md"
    page.write_text(f"```python\n{example}\n```\n")
    result = _run(str(page))
    assert result.returncode == 1, result.stderr
    assert error in result.stdout


@pytest.mark.parametrize(
    "example",
    [
        LOOP + 'Graph([draft, remember, again], entrypoint="draft")',
        "# GraphConfigError: the loop has no entrypoint\n" + LOOP + "Graph([draft, remember, again])",
        "from some_framework import Pipeline\nPipeline(llm).run(await client.fetch())",
        "Graph([...])\nassert len(llm.embed(text)) == 768",
    ],
)
def test_a_working_example_passes(tmp_path: Path, example: str) -> None:
    page = tmp_path / "page.md"
    page.write_text(f"```python\n{example}\n```\n")
    result = _run(str(page))
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
