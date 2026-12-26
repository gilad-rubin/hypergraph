#!/usr/bin/env python3
"""Run the Python examples in the published docs.

    uv run python scripts/verify_docs.py            # every page
    uv run python scripts/verify_docs.py README.md  # some pages

The pages are README.md, docs/README.md and everything docs/SUMMARY.md links to,
except the changelog, whose examples describe past releases. A page's blocks run
in order in one namespace, one statement at a time.

- A statement whose names all come from its own block must run without an error.
- A statement that also uses something the reader supplies (`llm`, `db`, another
  framework) or an earlier block gets a stand-in for what is missing. It fails
  only when Hypergraph refuses the example: an invalid graph, or a Hypergraph
  name, attribute or argument that does not exist.
- An example may show an error on purpose if its block names the error's class.
"""

from __future__ import annotations
import __future__

import ast
import asyncio
import builtins
import contextlib
import dis
import importlib
import importlib.metadata
import inspect
import io
import os
import re
import signal
import sys
import tempfile
import types
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from markdown_it import MarkdownIt
from packaging.requirements import Requirement

import hypergraph
import hypergraph.checkpointers
import hypergraph.events
import hypergraph.materialization
from hypergraph.graph.validation import GraphConfigError
from hypergraph.nodes._rename import RenameError

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
HISTORY = "docs/changelog.md"
STATEMENT_SECONDS = 10
MODULE_NAME = "docs_example"
TOP_LEVEL_AWAIT = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT


class StandIn:
    """Something the reader supplies: accepts any use and answers with another stand-in."""

    def __getattr__(self, name: str) -> StandIn:
        if name.startswith("__"):
            raise AttributeError(name)
        return StandIn()

    def __call__(self, *args, **kwargs) -> StandIn:
        return StandIn()

    def __getitem__(self, key) -> StandIn:
        return StandIn()

    def __setitem__(self, key, value) -> None: ...

    def __iter__(self) -> Iterator[StandIn]:
        return iter([StandIn()])

    def __await__(self):
        yield from ()
        return StandIn()

    async def __aiter__(self):
        yield StandIn()

    def __enter__(self) -> StandIn:
        return StandIn()

    def __exit__(self, *exc_info) -> None: ...

    async def __aenter__(self) -> StandIn:
        return StandIn()

    async def __aexit__(self, *exc_info) -> None: ...

    def keys(self) -> list[str]:
        return []

    def __str__(self) -> str:
        return "stand-in"

    def __len__(self) -> int:
        return 1

    def __int__(self) -> int:
        return 1

    def __float__(self) -> float:
        return 1.0

    def __contains__(self, item) -> bool:
        return False

    def __eq__(self, other) -> bool:
        return True

    def __hash__(self) -> int:
        return 0

    def _always(self, other) -> bool:
        return True

    __lt__ = __le__ = __gt__ = __ge__ = _always

    def _combine(self, other):
        return other if isinstance(other, (str, list)) else StandIn()

    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = __truediv__ = __rtruediv__ = __or__ = __ror__ = _combine


@dataclass(frozen=True)
class Block:
    line: int
    source: str


def published_pages() -> list[str]:
    summary = (ROOT / "docs/SUMMARY.md").read_text()
    linked = [f"docs/{target}" for target in re.findall(r"\]\(([^)]+\.md)\)", summary)]
    return list(dict.fromkeys(page for page in ["README.md", "docs/README.md", *linked] if page != HISTORY))


def python_blocks(markdown: str) -> list[Block]:
    return [
        Block(line=token.map[0] + 1, source=token.content)
        for token in MarkdownIt().parse(markdown)
        if token.type == "fence" and token.info.strip() == "python"
    ]


def _importable_roots() -> set[str]:
    """Modules an example may really import: ours, the standard library and our declared dependencies."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = [*project["dependencies"], *(spec for extra in project["optional-dependencies"].values() for spec in extra)]
    names = {_normalized(Requirement(spec).name) for spec in declared}
    installed = importlib.metadata.packages_distributions()
    ours = {module for module, distributions in installed.items() if names & {_normalized(name) for name in distributions}}
    return {"hypergraph"} | set(sys.stdlib_module_names) | ours


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _public_names() -> dict[str, object]:
    modules = (hypergraph.materialization, hypergraph.checkpointers, hypergraph.events, hypergraph)
    return {name: getattr(module, name) for module in modules for name in module.__all__}


def _codes(code: types.CodeType) -> Iterator[types.CodeType]:
    yield code
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from _codes(constant)


def _names(code: types.CodeType) -> tuple[set[str], set[str]]:
    """Global names a compiled statement reads, and the ones it binds."""
    reads = {
        instruction.argval
        for nested in _codes(code)
        for instruction in dis.get_instructions(nested)
        if instruction.opname in {"LOAD_NAME", "LOAD_GLOBAL", "LOAD_FROM_DICT_OR_GLOBALS"}
    }
    binds = {instruction.argval for instruction in dis.get_instructions(code) if instruction.opname in {"STORE_NAME", "STORE_GLOBAL"}}
    return reads, binds


def _node_or_stand_in(value: object, label: str) -> object:
    if not isinstance(value, StandIn):
        return value

    def supplied_by_the_reader():
        return StandIn()

    return hypergraph.FunctionNode(supplied_by_the_reader, name=label, output_name=f"{label}_output")


class _GraphMembers(ast.NodeTransformer):
    """Let `Graph([...])` hold nodes the page never defines."""

    def visit_Call(self, call: ast.Call) -> ast.Call:
        self.generic_visit(call)
        if isinstance(call.func, ast.Name) and call.func.id == "Graph":
            options = {keyword.arg: keyword.value for keyword in call.keywords}
            nodes = [*call.args[:1], options.get("nodes"), *getattr(options.get("edges"), "elts", [])]
            for members in nodes:
                if isinstance(members, (ast.List, ast.Tuple)):
                    members.elts = [self._member(member) for member in members.elts if not _is_ellipsis(member)]
        return call

    @staticmethod
    def _member(member: ast.expr) -> ast.expr:
        if isinstance(member, (ast.Starred, ast.Constant, ast.List)):
            return member
        label = re.sub(r"\W+", "_", ast.unparse(member)).strip("_")
        wrapped = ast.Call(ast.Name("_node_or_stand_in", ast.Load()), [member, ast.Constant(label)], [])
        return ast.fix_missing_locations(ast.copy_location(wrapped, member))


def _is_ellipsis(expression: ast.expr) -> bool:
    return isinstance(expression, ast.Constant) and expression.value is Ellipsis


def _has_placeholder(statement: ast.stmt) -> bool:
    """`Graph([...])` or `f(...)`: the author left a part out."""
    return any(
        _is_ellipsis(value)
        for expression in ast.walk(statement)
        if isinstance(expression, (ast.List, ast.Tuple, ast.Dict, ast.Call, ast.keyword))
        for value in ast.iter_child_nodes(expression)
    )


def _refused_by_hypergraph(error: BaseException) -> bool:
    if isinstance(error, (GraphConfigError, RenameError)):
        return True
    if isinstance(error, ImportError):
        return (error.name or "").split(".")[0] == "hypergraph"
    if isinstance(error, AttributeError):
        owner = error.obj if inspect.isclass(error.obj) or inspect.ismodule(error.obj) else type(error.obj)
        return (getattr(owner, "__module__", None) or owner.__name__).split(".")[0] == "hypergraph"
    return isinstance(error, TypeError) and "unexpected keyword argument" in str(error)


def _named_in(block: Block, error: BaseException) -> bool:
    ancestors = [cls for cls in type(error).__mro__ if cls not in (Exception, BaseException, object)]
    return any(re.search(rf"\b{cls.__name__}\b", block.source) for cls in ancestors)


class Page:
    def __init__(self, name: str, workdir: Path) -> None:
        self.name = name
        self.workdir = workdir
        self.real_modules = _importable_roots()
        self.public = _public_names()
        module = types.ModuleType(MODULE_NAME)
        sys.modules[MODULE_NAME] = module
        self.namespace = module.__dict__
        self.namespace["_node_or_stand_in"] = _node_or_stand_in
        self.loop = asyncio.new_event_loop()
        self.failures: list[str] = []
        self.redefined: set[str] = set()
        self.strict = 0
        self.assisted = 0

    def run(self, block: Block) -> None:
        path = self.workdir / f"block_{block.line}.py"
        path.write_text(block.source)
        try:
            tree = ast.parse(block.source, str(path))
            flags = TOP_LEVEL_AWAIT
            if any(isinstance(s, ast.ImportFrom) and s.module == "__future__" for s in tree.body):
                flags |= __future__.annotations.compiler_flag
            statements = [(s, _has_placeholder(s)) for s in tree.body]
            compiled = [
                (s, placeholder, compile(ast.Module([_GraphMembers().visit(s)], []), str(path), "exec", flags, dont_inherit=True))
                for s, placeholder in statements
            ]
        except SyntaxError as error:
            self._fail(block, error.lineno or 1, error)
            return

        for name in self.redefined & self.public.keys():
            self.namespace[name] = self.public[name]
        self.redefined -= self.public.keys()

        inside_loop = any(code.co_flags & inspect.CO_COROUTINE for _, _, code in compiled)
        own: set[str] = set()
        for statement, placeholder, code in compiled:
            reads, binds = _names(code)
            outside = {name for name in reads if name not in own and not self._is_given(name)}
            for name in outside - self.namespace.keys():
                self.namespace[name] = StandIn()
            third_party = self._stand_in_for_import(statement)
            assisted = placeholder or third_party or bool(outside)
            own = own - binds if assisted else own | binds
            if third_party or not isinstance(statement, (ast.Import, ast.ImportFrom)):
                self.redefined |= binds
            self.assisted += assisted
            self.strict += not assisted
            if third_party:
                continue
            try:
                self._execute(code, inside_loop)
            except (Exception, SystemExit, StatementTimeout) as error:
                if _named_in(block, error) or (assisted and not _refused_by_hypergraph(error)):
                    continue
                self._fail(block, statement.lineno, error)

    def _is_given(self, name: str) -> bool:
        """Names every example may use without defining them: builtins, our exports, standard modules."""
        if hasattr(builtins, name) or name == "_node_or_stand_in":
            return True
        if name in self.redefined:
            return False
        if name in self.public:
            self.namespace.setdefault(name, self.public[name])
            return True
        if name in sys.stdlib_module_names:
            self.namespace.setdefault(name, importlib.import_module(name))
            return True
        return False

    def _stand_in_for_import(self, statement: ast.stmt) -> bool:
        if not isinstance(statement, (ast.Import, ast.ImportFrom)):
            return False
        modules = [statement.module or ""] if isinstance(statement, ast.ImportFrom) else [alias.name for alias in statement.names]
        if all(module.split(".")[0] in self.real_modules for module in modules):
            return False
        for alias in statement.names:
            self.namespace[alias.asname or alias.name.split(".")[0]] = StandIn()
        return True

    def _execute(self, code: types.CodeType, inside_loop: bool) -> None:
        async def in_the_loop() -> None:
            result = eval(code, self.namespace)
            if inspect.iscoroutine(result):
                await result

        signal.setitimer(signal.ITIMER_REAL, STATEMENT_SECONDS, 1)
        try:
            if inside_loop:
                self.loop.run_until_complete(in_the_loop())
            else:
                exec(code, self.namespace)
        except StatementTimeout:
            self.loop = asyncio.new_event_loop()
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    def _fail(self, block: Block, statement_line: int, error: BaseException) -> None:
        message = (str(error).strip().splitlines() or [""])[0]
        self.failures.append(f"{self.name}:{block.line + statement_line}: {type(error).__name__}: {message}")


class StatementTimeout(BaseException):
    """One statement ran longer than STATEMENT_SECONDS; no `except Exception` in an example hides it."""


def _on_alarm(signum, frame) -> None:
    raise StatementTimeout(f"still running after {STATEMENT_SECONDS} seconds")


def verify(markdown: str, name: str) -> Page:
    signal.signal(signal.SIGALRM, _on_alarm)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as workdir:
        os.chdir(workdir)
        page = Page(name, Path(workdir))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for block in python_blocks(markdown):
                page.run(block)
        os.chdir(ROOT)
    return page


def main(arguments: list[str]) -> int:
    failures: list[str] = []
    for name in arguments or published_pages():
        page = verify((ROOT / name).read_text(), name)
        print(f"{name}: {page.strict} statements ran unaided, {page.assisted} with stand-ins, {len(page.failures)} failed")
        failures += page.failures
    print("\n".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    exit_code = main(sys.argv[1:])
    sys.stdout.flush()
    os._exit(exit_code)
