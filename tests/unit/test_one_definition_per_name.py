"""A module defines each of its functions and classes once.

Two branches that each add a helper of the same name to one module merge without a
conflict, and the second definition silently takes the place of the first: every caller
of the first then calls a function with other arguments. That happened with a helper
that writes a file in `cli.py`, and no check of the code style reports it.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "rentalkit"
MODULES = sorted(PACKAGE.rglob("*.py"))


def defined_twice(source: str) -> list[str]:
    names = Counter(node.name for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef))
    return sorted(name for name, count in names.items() if count > 1)


@pytest.mark.parametrize("module", MODULES, ids=lambda path: str(path.relative_to(PACKAGE)))
def test_no_function_or_class_of_a_module_is_defined_twice(module: Path) -> None:
    assert defined_twice(module.read_text(encoding="utf-8")) == []


def test_the_check_sees_a_second_definition() -> None:
    assert defined_twice("def a(x): ...\n\n\ndef b(): ...\n\n\ndef a(x, *, y): ...\n") == ["a"]
    assert MODULES, "the package was found"
