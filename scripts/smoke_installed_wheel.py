"""Install a built wheel the way a user does and use what each extra promises.

    python scripts/smoke_installed_wheel.py dist/*.whl

Each extra gets its own clean environment, holding only the wheel and what that
extra declares, so a dependency missing from an extra fails here even though the
development environment has it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PIPELINE = """
from hypergraph import AsyncRunner, Graph, SyncRunner, node

@node(output_name="doubled")
def double(x: int) -> int:
    return x * 2

graph = Graph([double], name="smoke")
"""

BASE = """
assert SyncRunner().run(graph, x=2)["doubled"] == 4
assert "double" in graph.to_mermaid()
"""

CHECKPOINT = """
import asyncio
from hypergraph import HostRuntime
from hypergraph.checkpointers import SqliteCheckpointer

runner = SyncRunner(checkpointer=SqliteCheckpointer("runs.db"))
assert runner.run(graph, x=2, workflow_id="w-1")["doubled"] == 4
assert SqliteCheckpointer("runs.db").steps("w-1")

async def durable():
    runtime = HostRuntime("home.db", deployment_version="smoke")
    host = await runtime.serving(graph)
    receipt = await host.submit(graph, {"x": 2})
    view = await runtime.client.follow(receipt.run_ref, deadline=60)
    assert view.status.value == "completed", view
    await runtime.close()

asyncio.run(durable())
"""

TABLE = """
def check_table(store):
    table = graph.as_table(identity="row_id", store=store)
    assert table.insert(row_id="r-1", x=2).completed
    assert table.update("r-1", x=3).completed
    assert table.get("r-1")["doubled"] == 6
"""

SQLITE_TABLE = (
    TABLE
    + """
from hypergraph.materialization import SqliteTableStore
check_table(SqliteTableStore("table.db"))
"""
)

LANCE_TABLE = (
    TABLE
    + """
from hypergraph.materialization import LanceDBStore
check_table(LanceDBStore("lance"))
"""
)

CACHE = """
import hypercache
from hypergraph import DiskCache

calls = []

@node(output_name="tripled", cache=True)
def triple(x: int) -> int:
    calls.append(x)
    return x * 3

cached = SyncRunner(cache=DiskCache("cache"))
assert [cached.run(Graph([triple]), x=2)["tripled"] for _ in range(2)] == [6, 6]
assert calls == [2]
"""

OTEL = """
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from hypergraph.events.otel import OpenTelemetryProcessor

spans = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(spans))
trace.set_tracer_provider(provider)
SyncRunner().run(graph, {"x": 2}, event_processors=[OpenTelemetryProcessor()])
assert spans.get_finished_spans()
"""

PROGRESS = """
from hypergraph import RichProgressProcessor
SyncRunner().run(graph, {"x": 2}, event_processors=[RichProgressProcessor()])
"""

DAFT = """
from hypergraph import DaftRunner
assert [r["doubled"] for r in DaftRunner().map(graph, {"x": [1, 2]}, map_over="x")] == [2, 4]
"""

VIZ = """
import IPython
graph.visualize()
graph.visualize(filepath="graph.html")
"""

CHECKS = {
    "": BASE,
    "batch": SQLITE_TABLE,
    "cache": CACHE,
    "checkpoint": CHECKPOINT,
    "daft": DAFT,
    "materialization": LANCE_TABLE,
    "notebook": VIZ + "import ipywidgets, nbformat, notebook\n",
    "otel": OTEL,
    "progress": PROGRESS,
    "telemetry": PROGRESS + "import logfire, tqdm\n",
    "viz": VIZ,
}
CHECKS["all"] = "".join(CHECKS.values())

NOT_CHECKED = {"examples"}


def smoke(wheel: Path, extra: str) -> str | None:
    """Return what went wrong, or None."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        python = Path(directory, "venv", "bin", "python")
        script = Path(directory, "smoke.py")
        script.write_text(f"{PIPELINE}{CHECKS[extra]}\nprint('checks passed', flush=True)\n")
        requirement = f"hypergraph-py{f'[{extra}]' if extra else ''} @ {wheel.as_uri()}"
        environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "VIRTUAL_ENV"}}
        for command in (
            ["uv", "venv", "-q", "--no-project", "--python", sys.executable, str(python.parents[1])],
            ["uv", "pip", "install", "-q", "--python", str(python), requirement],
            [str(python), "-I", "-X", "faulthandler", str(script)],
        ):
            result = subprocess.run(command, cwd=directory, env=environment, capture_output=True, text=True, timeout=900)
            if result.returncode:
                return f"{' '.join(command[:3])} exited with {result.returncode}\n{result.stdout}{result.stderr}"
        if extra == "daft":
            import collections

            runs = {}
            for label, flags in (("plain", ["-I"]), ("faulthandler", ["-I", "-X", "faulthandler"])):
                with ThreadPoolExecutor(4) as pool:
                    results = list(pool.map(lambda _: subprocess.run([str(python), *flags, str(script)], cwd=directory, env=environment, capture_output=True, text=True, timeout=120), range(60)))  # noqa: B023
                runs[label] = collections.Counter((r.returncode, "checks passed" in r.stdout) for r in results)
                bad = next((r for r in results if r.returncode), None)
                print(label, runs[label], (bad.stdout + bad.stderr)[:3000] if bad else "", flush=True)
    return None


def declared_extras(wheel: Path) -> set[str]:
    from email.parser import BytesParser
    from zipfile import ZipFile

    with ZipFile(wheel) as archive:
        metadata = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        return set(BytesParser().parsebytes(archive.read(metadata)).get_all("Provides-Extra", []))


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: smoke_installed_wheel.py WHEEL", file=sys.stderr)
        return 2
    wheel = Path(sys.argv[1]).resolve()

    extras = declared_extras(wheel) - NOT_CHECKED
    if extras != CHECKS.keys() - {""}:
        print(f"extras without a check, or checks without an extra: {sorted(extras ^ (CHECKS.keys() - {''}))}", file=sys.stderr)
        return 1

    with ThreadPoolExecutor(max_workers=os.cpu_count()) as pool:
        problems = dict(zip(CHECKS, pool.map(lambda extra: smoke(wheel, extra), CHECKS), strict=True))
    for extra, problem in problems.items():
        print(f"{'FAILED' if problem else 'ok':6} hypergraph-py{f'[{extra}]' if extra else ''}")
    for extra, problem in problems.items():
        if problem:
            print(f"\n--- [{extra}]\n{problem}")
    return 1 if any(problems.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
