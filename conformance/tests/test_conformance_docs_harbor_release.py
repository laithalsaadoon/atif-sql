# SPDX-License-Identifier: Apache-2.0

"""A document that says which harbor release is vendored or pinned names the recorded one.

``UPSTREAM_VERSION`` moves with a harbor bump, and the tests hold the lock, the vendored
headers and the pin to it. Prose has no such tie: a sentence that names the release the
vendored models are, or the one the tests pin, keeps the old number and every gate stays
green. Each such sentence is listed here with a pattern that finds the release it names,
and so are the two comments in the converter package that say the same.
A sentence that names the release a behavior arrived in ("since 0.28.0") is not one of
them and is left alone.
"""

from __future__ import annotations

import re

import pytest
from conformance_helpers import REPO_ROOT

from atif_converter.domain.atif import UPSTREAM_VERSION

_RELEASE = r"(\d+\.\d+\.\d+)"

#: The file, and a pattern whose one group is the release the sentence names.
_CLAIMS: tuple[tuple[str, str], ...] = (
    ("AGENTS.md", rf"validator are harbor\s+{_RELEASE}'s,\s+vendored"),
    ("AGENTS.md", rf"held to parity with\s+{_RELEASE}\)"),
    ("CONTRIBUTING.md", rf"copied from harbor {_RELEASE} under Apache-2.0"),
    ("CONTRIBUTING.md", rf"held to parity\s+with harbor {_RELEASE}"),
    ("docs/CONTRACT.md", rf"are vendored from harbor {_RELEASE}"),
    ("docs/CONTRACT.md", rf"held to PARITY with harbor {_RELEASE}"),
    ("packages/atif-converter/README.md", rf"held to parity with harbor {_RELEASE}"),
    ("packages/atif-converter/README.md", rf"the tests pin\s+harbor {_RELEASE}"),
    ("packages/atif-converter/pyproject.toml", rf"vendored from harbor {_RELEASE}"),
    (
        "packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py",
        rf"held to parity with harbor {_RELEASE}",
    ),
    ("docs/architecture/system-overview.md", rf"Vendored from harbor {_RELEASE}"),
    ("docs/architecture/system-overview.md", rf"held to parity with Harbor {_RELEASE}"),
    ("docs/architecture/module-map.md", rf"vendored from harbor {_RELEASE}"),
    ("docs/insights/contract-map.md", rf"trajectory_validator` at harbor {_RELEASE}, vendored as"),
    ("docs/insights/debugging-guide.md", rf"held to parity with {_RELEASE}"),
    ("docs/insights/impact-analysis.md", rf"builds on harbor {_RELEASE}'s ATIF data classes"),
    ("docs/insights/impact-analysis.md", rf"held to parity with harbor {_RELEASE}"),
    ("docs/diagrams/structural/dependency-graph.md", rf"builds on harbor {_RELEASE}'s ATIF"),
)


def _named(file: str, pattern: str) -> list[str]:
    text = (REPO_ROOT / file).read_text(encoding="utf-8")
    return [match.group(1) for match in re.finditer(pattern, text)]


@pytest.mark.parametrize(("file", "pattern"), _CLAIMS)
def test_the_sentence_names_the_release_the_vendored_files_record(file: str, pattern: str) -> None:
    named = _named(file, pattern)
    assert named, f"{file} no longer holds the sentence `{pattern}` finds: update the pattern"
    wrong = sorted(set(named) - {UPSTREAM_VERSION})
    assert not wrong, (
        f"{file} names harbor {wrong} where the vendored files record {UPSTREAM_VERSION}"
    )


def test_a_sentence_left_on_an_older_release_is_found() -> None:
    """GUARD: the patterns read the release, so a stale one cannot pass."""
    older = "0.0.1"
    assert older != UPSTREAM_VERSION
    for file, pattern in _CLAIMS:
        text = (REPO_ROOT / file).read_text(encoding="utf-8")
        match = re.search(pattern, text)
        assert match is not None, (file, pattern)
        stale = text[: match.start(1)] + older + text[match.end(1) :]
        assert older in re.findall(pattern, stale), (file, pattern)
