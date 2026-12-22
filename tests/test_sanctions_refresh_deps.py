"""Guards for the daily sanctions refresh job, which installs only aml_sanctions/requirements-refresh.txt.

Installing that file in a fresh venv in CI is heavy; instead check statically that every module the
aml_sanctions package imports is stdlib, the package itself, or listed (pinned) in that file. Imports in an
``except ImportError`` fallback (duckdb when pyarrow is missing) are optional and allowed.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "aml_sanctions"
REQS = PKG / "requirements-refresh.txt"
# Distribution name -> import name, where they differ.
_IMPORT_NAME = {"pyyaml": "yaml"}


def _pinned() -> dict[str, str]:
    out = {}
    for line in REQS.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z0-9_.\-]+)==([0-9][0-9A-Za-z.\-+]*)", line)
        assert m, f"requirements-refresh.txt pins exact versions; got {line!r}"
        out[m.group(1).lower()] = m.group(2)
    return out


def _required_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    optional: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Name) and node.type.id == "ImportError":
            for stmt in node.body:
                for sub in ast.walk(stmt):
                    optional.add(id(sub))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if id(node) in optional:
            continue
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods.add(node.module.split(".")[0])
    return mods


def test_numpy_is_pinned_in_the_refresh_requirements():
    assert "numpy" in _pinned()


@pytest.mark.parametrize("module", sorted(p.name for p in PKG.glob("*.py")))
def test_the_package_imports_only_stdlib_and_refresh_requirements(module):
    allowed = set(sys.stdlib_module_names) | {"aml_sanctions", "__future__"}
    allowed |= {_IMPORT_NAME.get(name, name.replace("-", "_")) for name in _pinned()}
    missing = _required_imports(PKG / module) - allowed
    assert not missing, f"{module} imports {sorted(missing)}, not in requirements-refresh.txt"


def test_the_matcher_needs_numpy_and_rapidfuzz():
    assert {"numpy", "rapidfuzz"} <= _required_imports(PKG / "match.py")
