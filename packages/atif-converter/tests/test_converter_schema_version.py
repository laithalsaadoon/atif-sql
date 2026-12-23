# SPDX-License-Identifier: Apache-2.0

"""A converter code change must be a conscious decision about ``CONVERTER_SCHEMA_VERSION``.

Materialization re-converts every session whose recorded ``converter_schema``
differs from :data:`atif_converter.domain.schema_version.CONVERTER_SCHEMA_VERSION`,
so forgetting the bump leaves the corpus on the old output forever, and bumping
on a no-op refactor re-converts the whole corpus for nothing. This test pins a
digest of the converter's code next to the version it was reviewed at. Any code
change turns it red; the fix is to bump the version if the change can alter any
artifact byte for any input, and then re-pin the digest either way.

The digest covers every module under ``src/atif_converter`` except
``domain/schema_version.py`` itself, as ``ast.unparse`` of the tree with
docstrings removed, so comments, docstrings and formatting don't count and code
(annotations included) does. Two branches that each bump from the same value
still conflict here when they merge, on the pinned digest, which forces a fresh
decision instead of letting two behavior changes share one version. The decision
is held as well: the history in ``schema_version.py`` has one entry per version,
so keeping both branches' entries under the number they both took fails here,
and the branch that merges second takes the next one.
"""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path

from atif_converter.domain import schema_version
from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION

#: The reviewed pair. Update BOTH in the commit that changes converter code:
#: the version only when output can change, the digest always.
PINNED_VERSION = 21
PINNED_SOURCE_DIGEST = "f417864535a099e06326a8afdc1df7c5a3d51f404d33cd327d8f3ce512ee62de"

_SRC = Path(__file__).resolve().parents[1] / "src" / "atif_converter"


def _strip_docstrings(tree: ast.AST) -> ast.AST:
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
    return tree


def converter_source_digest(src: Path = _SRC) -> str:
    """sha256 over every converter module's docstring-free, comment-free code."""
    digest = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        relative = path.relative_to(src).as_posix()
        if relative == "domain/schema_version.py":
            continue
        code = ast.unparse(_strip_docstrings(ast.parse(path.read_text(encoding="utf-8"))))
        digest.update(relative.encode())
        digest.update(b"\0")
        digest.update(code.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def test_converter_code_matches_the_reviewed_digest() -> None:
    actual = converter_source_digest()
    assert actual == PINNED_SOURCE_DIGEST, (
        "atif-converter code changed since CONVERTER_SCHEMA_VERSION was last reviewed.\n"
        "If this change can alter any artifact byte for any input, bump "
        "CONVERTER_SCHEMA_VERSION in src/atif_converter/domain/schema_version.py "
        "(every corpus session re-converts on the next materialize). Then set, in "
        "this file:\n"
        f"    PINNED_VERSION = {CONVERTER_SCHEMA_VERSION}\n"
        f'    PINNED_SOURCE_DIGEST = "{actual}"'
    )


def history_versions(module_docstring: str) -> list[int]:
    """The version each entry under "History:" opens with, in the order written."""
    return [
        int(number) for number in re.findall(r"^\* (\d+)(?: —|:)", module_docstring, re.MULTILINE)
    ]


def test_the_history_has_one_entry_per_version_up_to_the_running_one() -> None:
    assert history_versions(schema_version.__doc__ or "") == list(
        range(1, CONVERTER_SCHEMA_VERSION + 1)
    ), (
        "The history in schema_version.py must hold exactly one entry for each version from 1 "
        "to CONVERTER_SCHEMA_VERSION, in order. Two changes that took the same number do not "
        "share an entry or a version: the one that merges second takes the next number."
    )


def test_two_entries_under_one_version_are_seen() -> None:
    merged = "History:\n\n* 1 — the first.\n* 2: one branch's change.\n* 2: another branch's.\n"
    assert history_versions(merged) == [1, 2, 2]


def test_the_pinned_version_is_the_running_version() -> None:
    """Re-pinning the digest without looking at the version is caught here."""
    assert CONVERTER_SCHEMA_VERSION == PINNED_VERSION


def test_docstrings_and_comments_do_not_move_the_digest(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text('"""Doc."""\n\ndef f():\n    """Doc."""\n    return 1\n')
    before = converter_source_digest(tmp_path)
    (tmp_path / "a.py").write_text(
        '"""Other doc."""\n\n# a comment\ndef f():\n    """Changed."""\n    return 1  # why\n'
    )
    assert converter_source_digest(tmp_path) == before


def test_a_code_change_moves_the_digest(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    before = converter_source_digest(tmp_path)
    (tmp_path / "a.py").write_text("def f():\n    return 2\n")
    assert converter_source_digest(tmp_path) != before
