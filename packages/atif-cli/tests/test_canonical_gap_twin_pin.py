# SPDX-License-Identifier: Apache-2.0

"""The converter and the lake hold the same canonical rule table.

``atif_converter.domain.v2.canonical_gap`` and
``atif_duck.domain.canonical_gap`` may not import each other (the independence
contract), so the table that types the calls the ATIF SDK's own table leaves
untyped lives once in each package. The converter applies it when it writes a
document and the lake applies it to a document that arrives from elsewhere; if
the two drifted, the same call would be one kind in a session atif-sql
converted and another in a session it ingested. This pins the two modules'
code to each other: everything but the docstrings and the one import each
takes its namespace from.
"""

from __future__ import annotations

import ast
from pathlib import Path

from atif_converter.domain.v2 import (
    EXTENSION_NAMESPACE as CONVERTER_NAMESPACE,
    canonical_gap as converter_gap,
)
from atif_duck.domain import canonical_gap as lake_gap
from atif_duck.domain.spine import EXTENSION_NAMESPACE as LAKE_NAMESPACE

_NAMESPACE_IMPORTS = {
    "from atif_converter.domain.v2 import EXTENSION_NAMESPACE",
    "from atif_duck.domain.spine import EXTENSION_NAMESPACE",
}


def _code(module_file: str | None) -> str:
    assert module_file is not None
    tree = ast.parse(Path(module_file).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    lines = ast.unparse(tree).splitlines()
    return "\n".join(line for line in lines if line not in _NAMESPACE_IMPORTS)


def test_the_two_packages_write_under_one_namespace() -> None:
    assert CONVERTER_NAMESPACE == LAKE_NAMESPACE


def test_the_two_rule_tables_are_the_same_code() -> None:
    assert _code(converter_gap.__file__) == _code(lake_gap.__file__)


def test_the_comparison_sees_a_changed_rule(tmp_path: Path) -> None:
    """GUARD: a rule edited in one package only is a difference, so equality means something."""
    assert converter_gap.__file__ is not None
    edited = tmp_path / "canonical_gap.py"
    source = Path(converter_gap.__file__).read_text(encoding="utf-8")
    assert 'NORMALIZER_VERSION: Final = "' in source
    edited.write_text(
        source.replace('NORMALIZER_VERSION: Final = "', 'NORMALIZER_VERSION: Final = "9'),
        encoding="utf-8",
    )
    assert _code(str(edited)) != _code(lake_gap.__file__)
