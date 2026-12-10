"""Architecture fitness checks for bitbox_e2e: file size, import layers, repo-wide invariants.

Each check is a plain function over source text, so the self-tests at the bottom can feed it
known-bad input and prove it still catches what it guards.
"""

import ast
import importlib
import io
import re
import tokenize
from collections.abc import Iterator, Mapping
from enum import Enum
from pathlib import Path

import pytest

from bitbox_e2e.domain import ApiSuite, FlowId

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "bitbox_e2e"
MAX_LOC = 300

# Which layers each layer may import. A layer is a top-level module under bitbox_e2e, except
# domain.settings, which sits below the rest of domain as the only reader of the environment.
_BASE = frozenset({"domain.settings", "domain"})
_RANK_2 = _BASE | {"report", "diff", "twin", "runner", "workspace"}
ALLOWED: Mapping[str, frozenset[str]] = {
    "": frozenset(),  # bitbox_e2e/__init__.py
    "domain.settings": frozenset(),
    "domain": _BASE,
    "twin": _BASE | {"twin"},
    "diff": _BASE | {"diff"},
    "report": _BASE | {"report", "diff"},
    "workspace": _BASE | {"workspace"},
    "runner": _BASE | {"runner", "twin", "workspace"},
    "flows": _RANK_2 | {"flows", "catalog"},
    "catalog": _RANK_2 | {"catalog"},
    "ci_publish": _RANK_2 | {"ci_publish"},
    "cli": _RANK_2 | {"flows", "catalog", "ci_publish", "cli"},
}
REGISTRIES: Mapping[str, type[Enum]] = {"FLOW_REGISTRY": FlowId, "API_ADAPTERS": ApiSuite}

_BARE_NOQA = re.compile(r"#\s*noqa(?!:\s*[A-Z]+[0-9]+)", re.IGNORECASE)
# The brackets must name at least one rule; `ignore[]` suppresses as much as a bare `ignore`.
_BARE_IGNORE = re.compile(r"#\s*(type|pyright):\s*ignore(?!\[\s*[\w-]+(\s*,\s*[\w-]+)*\s*\])")


def python_files() -> list[Path]:
    return sorted(PACKAGE.rglob("*.py"))


def module_name(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


KNOWN_MODULES = frozenset(module_name(p) for p in python_files())


def layer(module: str) -> str | None:
    parts = module.split(".")[1:]
    if not parts:
        return ""
    if parts[:2] == ["domain", "settings"]:
        return "domain.settings"
    return parts[0] if parts[0] in ALLOWED else None


def flow_of(module: str) -> str | None:
    parts = module.split(".")
    return parts[2] if len(parts) > 2 and parts[1] == "flows" else None


def _from_base(node: ast.ImportFrom, module: str, *, is_package: bool) -> str:
    if not node.level:
        return node.module or ""
    package = module.split(".") if is_package else module.split(".")[:-1]
    package = package[: len(package) - node.level + 1]
    return ".".join([*package, *([node.module] if node.module else [])])


def imported_modules(source: str, module: str, *, is_package: bool) -> Iterator[str]:
    """bitbox_e2e modules `source` imports, relative imports resolved."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = _from_base(node, module, is_package=is_package)
            subs = [f"{base}.{alias.name}" for alias in node.names]
            names = [sub if sub in KNOWN_MODULES else base for sub in subs]
        else:
            continue
        yield from (n for n in names if n == "bitbox_e2e" or n.startswith("bitbox_e2e."))


def import_violations(source: str, module: str, *, is_package: bool = False) -> list[str]:
    own = layer(module)
    if own is None:
        return [f"{module}: no layer; add it to ALLOWED in tests/test_architecture.py"]
    problems: list[str] = []
    for target in imported_modules(source, module, is_package=is_package):
        if layer(target) not in ALLOWED[own]:
            problems.append(f"{module} ({own!r}) may not import {target}")
        own_flow, target_flow = flow_of(module), flow_of(target)
        if own_flow and (target == "bitbox_e2e.flows" or target_flow not in (None, own_flow)):
            problems.append(f"{module}: flows must not import each other ({target})")
    return problems


def bare_suppressions(source: str) -> list[str]:
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    return [
        f"line {tok.start[0]}: {tok.string}"
        for tok in tokens
        if tok.type == tokenize.COMMENT
        and (_BARE_NOQA.search(tok.string) or _BARE_IGNORE.search(tok.string))
    ]


def assigned_names(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            yield from (t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id


def uses_spec_from_file_location(tree: ast.AST) -> bool:
    return any(
        (isinstance(node, ast.Attribute) and node.attr == "spec_from_file_location")
        or (
            isinstance(node, ast.ImportFrom)
            and any(a.name == "spec_from_file_location" for a in node.names)
        )
        for node in ast.walk(tree)
    )


def assert_registry_exhaustive(enum_cls: type[Enum], registry: Mapping[object, object]) -> None:
    missing = sorted(str(m.value) for m in enum_cls if m not in registry)
    unexpected = sorted(repr(k) for k in registry if not isinstance(k, enum_cls))
    assert not missing, f"registry misses {enum_cls.__name__} members: {missing}"
    assert not unexpected, f"registry has keys that are not {enum_cls.__name__}: {unexpected}"


def _trees() -> Iterator[tuple[Path, ast.Module]]:
    for path in python_files():
        yield path, ast.parse(path.read_text())


def test_files_stay_small() -> None:
    sizes = {
        p: sum(1 for line in p.read_text().splitlines() if line.strip()) for p in python_files()
    }
    too_big = [f"{p.relative_to(ROOT)}: {n}" for p, n in sizes.items() if n > MAX_LOC]
    assert not too_big, f"split these below {MAX_LOC} non-blank lines: {too_big}"


def test_imports_follow_layers() -> None:
    problems = [
        problem
        for path in python_files()
        for problem in import_violations(
            path.read_text(), module_name(path), is_package=path.name == "__init__.py"
        )
    ]
    assert not problems, "\n".join(problems)


def test_setup_steps_defined_once_in_chains() -> None:
    sites = [p for p, tree in _trees() for name in assigned_names(tree) if name == "SETUP_STEPS"]
    assert sites == [PACKAGE / "domain" / "chains.py"], sites


def test_no_loading_modules_from_file_paths() -> None:
    offenders = [p for p, tree in _trees() if uses_spec_from_file_location(tree)]
    assert not offenders, f"import modules normally instead: {offenders}"


def test_suppressions_name_their_codes() -> None:
    problems = [
        f"{p.relative_to(ROOT)} {problem}"
        for p in python_files()
        for problem in bare_suppressions(p.read_text())
    ]
    assert not problems, "write `# noqa: CODE` / `# type: ignore[code]`:\n" + "\n".join(problems)


def test_registries_are_exhaustive() -> None:
    for path, tree in _trees():
        for name in set(assigned_names(tree)) & REGISTRIES.keys():
            registry = getattr(importlib.import_module(module_name(path)), name)
            assert_registry_exhaustive(REGISTRIES[name], registry)


def test_checkers_catch_violations() -> None:
    with pytest.raises(AssertionError, match="misses FlowId members"):
        assert_registry_exhaustive(FlowId, {FlowId.DEVICE: object()})
    with pytest.raises(AssertionError, match="not ApiSuite"):
        assert_registry_exhaustive(ApiSuite, {**dict.fromkeys(ApiSuite, 1), "api-py": 1})
    assert import_violations("import os\n", "bitbox_e2e.mystery") == [
        "bitbox_e2e.mystery: no layer; add it to ALLOWED in tests/test_architecture.py"
    ]
    assert import_violations("from bitbox_e2e.domain import models\n", "bitbox_e2e.domain.settings")
    assert import_violations("from bitbox_e2e import cli\n", "bitbox_e2e.runner")
    assert import_violations("from ..twin import x\n", "bitbox_e2e.diff.core")
    assert import_violations("from bitbox_e2e.flows.wc import x\n", "bitbox_e2e.flows.rabby")
    assert not import_violations("from bitbox_e2e.catalog import x\n", "bitbox_e2e.flows.rabby")
    assert (
        len(bare_suppressions("x = 1  # noqa\ny = 2  # type: ignore\nz = 3  # noqa: E501\n")) == 2
    )
    empty = "a = 1  # type: ignore[]\nb = 2  # pyright: ignore[ ]\nc = 3  # type: ignore[,]\n"
    assert len(bare_suppressions(empty)) == 3
    named = "a = 1  # type: ignore[attr-defined]\nb = 2  # pyright: ignore[reportFoo, reportBar]\n"
    assert not bare_suppressions(named)
    assert uses_spec_from_file_location(
        ast.parse("import importlib.util as u\nu.spec_from_file_location")
    )
