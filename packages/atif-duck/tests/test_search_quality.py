# SPDX-License-Identifier: Apache-2.0

"""A small evaluation of ranked search: does ``search_text`` put the right step in the first few?

A regression test, not a benchmark. The corpus is synthetic and written for
this file: thirteen short sessions about made-up work, each with a step a
question should lead to and steps that share its vocabulary. The queries are
of three kinds, the three a person or an agent asks a session log:

* an exact identifier (an error code, a setting, a file name, a commit hash,
  a digest), where the scan and the ranking should both find the step;
* an inflected form of the words the step uses (``migrating`` for
  ``migrated``), which a scan for the words as typed cannot match;
* a paraphrase that shares words with the step and adds others the step
  does not hold, which a scan for every word cannot match either.

Each query names the one step that answers it. The ranking passes when that
step is among the first :data:`TOP`. The scan is ``find_text`` as ``atif-sql
find`` calls it (every term, any surface), run over the same corpus: the
second half of the test shows that it finds the exact identifiers and misses
most of the other two kinds, so a ``search`` that fell back to the scan's
behavior would fail here.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta

import duckdb
import pytest
from text_fixtures import DEFAULT_START, Call, Turn, search, write_session

from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    rebuild_lake,
)
from atif_duck.infrastructure.registry import register
from atif_duck.infrastructure.text_index import TextIndexConfig, TextIndexLayout

#: The relevant step must be among this many results.
TOP = 3


def _sid(number: int) -> str:
    return f"{number:08d}-0000-4000-8000-000000000000"


#: A full commit hash (40 characters) and a SHA-256 (64): words longer than
#: the 39 characters the index keeps unless it is told otherwise.
_COMMIT = "9fceb02d0ae598e95dc970b74767f19372d61af8"
_DIGEST = "2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e886266e7ae"

#: The corpus: session number -> its steps. Step ids count from 1.
SESSIONS: dict[int, list[Turn]] = {
    1: [
        Turn("The billing export keeps dying overnight, can you look?", source="user"),
        Turn(
            "Checking the job's last run.",
            calls=(
                Call(
                    "Bash",
                    {"command": "journalctl -u billing-export --since yesterday"},
                    "billing-export[812]: fatal: ERR_QUOTA_4471 object store quota exceeded\n"
                    "billing-export[812]: wrote 0 of 1820 invoices",
                ),
            ),
        ),
        Turn("The nightly billing export failed because the object store was over its quota."),
        Turn("I raised the quota and reran the export; all 1820 invoices were written."),
    ],
    2: [
        Turn("Move the orders schema to the new layout.", source="user"),
        Turn(
            "Applying the change.",
            calls=(
                Call(
                    "Bash",
                    {"command": "dbtool apply orders_v2.sql"},
                    "applied orders_v2.sql in 4.2s",
                ),
            ),
        ),
        Turn("I migrated the orders schema and backfilled the two new columns."),
    ],
    3: [
        Turn("Requests to the profile page are slow.", source="user"),
        Turn(
            "Looking at the cache settings.",
            calls=(
                Call(
                    "Read",
                    {"file_path": "config/cache.toml"},
                    "[profile]\nttl_seconds = 30\nmax_entries = 500\neviction = 'lru'",
                ),
            ),
        ),
        Turn("The profile cache evicts entries after thirty seconds, so most requests miss it."),
        Turn("Raised ttl_seconds to 600 and the page loads from cache again."),
    ],
    4: [
        Turn("Why does the login test flake?", source="user"),
        Turn(
            "Running it in a loop.",
            calls=(
                Call(
                    "Bash",
                    {"command": "pytest tests/test_login_flow.py -q --count 50"},
                    "tests/test_login_flow.py ........F.....\n"
                    "E   TimeoutError: token refresh took longer than 2s",
                ),
            ),
        ),
        Turn("The login test flakes when the token refresh is slower than its two second timeout."),
    ],
    5: [
        Turn("Set up retries for the webhook sender.", source="user"),
        Turn(
            "Editing the sender's settings.",
            calls=(
                Call(
                    "Edit",
                    {
                        "file_path": "sender/settings.py",
                        "old_string": "RETRY_BACKOFF_MS = 0",
                        "new_string": "RETRY_BACKOFF_MS = 250",
                    },
                    "The file sender/settings.py has been updated.",
                ),
            ),
        ),
        Turn("The webhook sender now retries three times with a growing delay between attempts."),
    ],
    6: [
        Turn("Can we shrink the container image?", source="user"),
        Turn("Switched the base image to a slim one and removed the build tools from it."),
        Turn("The image went from large to small and still passes its smoke test."),
    ],
    7: [
        Turn("Search results come back in the wrong order.", source="user"),
        Turn("The ranking function sorted by date before score; I swapped the two keys."),
        Turn("Results are ordered by score again, newest first among equal scores."),
    ],
    8: [
        Turn("Document how to rotate the signing key.", source="user"),
        Turn(
            "Writing the runbook.",
            calls=(
                Call(
                    "Write",
                    {
                        "file_path": "docs/runbooks/key-rotation.md",
                        "content": "# Rotating the signing key\n\n1. Create the new key.\n"
                        "2. Publish its public half.\n3. Switch the signer.\n4. Retire the old key.",
                    },
                    "File created successfully at: docs/runbooks/key-rotation.md",
                ),
            ),
        ),
        Turn("The runbook for rotating the signing key is written and linked from the index."),
    ],
    9: [
        Turn("The importer duplicates customers.", source="user"),
        Turn("Each import run inserted every customer again because nothing checked the email."),
        Turn("Added a unique constraint on email and the importer now updates in place."),
    ],
    10: [
        Turn("Please tidy the changelog.", source="user"),
        Turn("Reordered the changelog entries by release and fixed three typos."),
    ],
    11: [
        Turn("Upgrade the linter.", source="user"),
        Turn("Upgraded the linter and silenced two new warnings about unused imports."),
    ],
    12: [
        Turn("The export button does nothing.", source="user"),
        Turn("The export button's handler was never attached; attached it and added a test."),
    ],
    13: [
        Turn("Which commit broke the build?", source="user"),
        Turn("Bisecting between the last two releases."),
        Turn(f"Commit {_COMMIT} broke the build. The image it produced has the digest {_DIGEST}."),
    ],
}


@dataclass(frozen=True, slots=True)
class Case:
    """One query and the step that answers it."""

    kind: str
    query: str
    session: int
    step: int
    #: What ``find`` is expected to do with the same words: find the step, or not.
    scan_finds: bool


EXACT = "exact identifier"
INFLECTED = "inflected form"
PARAPHRASE = "paraphrase"

CASES: tuple[Case, ...] = (
    Case(EXACT, "ERR_QUOTA_4471", 1, 2, scan_finds=True),
    Case(EXACT, "RETRY_BACKOFF_MS", 5, 2, scan_finds=True),
    Case(EXACT, "test_login_flow.py", 4, 2, scan_finds=True),
    Case(EXACT, "key-rotation.md", 8, 2, scan_finds=True),
    Case(EXACT, _COMMIT, 13, 3, scan_finds=True),
    Case(EXACT, _DIGEST, 13, 3, scan_finds=True),
    Case(INFLECTED, "migrating schemas", 2, 3, scan_finds=False),
    Case(INFLECTED, "cache evicted entry", 3, 3, scan_finds=False),
    Case(INFLECTED, "flaking tests", 4, 3, scan_finds=False),
    Case(INFLECTED, "retry webhooks", 5, 3, scan_finds=False),
    Case(INFLECTED, "duplicated customer imports", 9, 2, scan_finds=False),
    Case(PARAPHRASE, "why did the nightly billing export job fail", 1, 3, scan_finds=False),
    Case(PARAPHRASE, "how do I rotate our signing keys safely", 8, 3, scan_finds=False),
    Case(PARAPHRASE, "make the docker image smaller", 6, 3, scan_finds=False),
    Case(PARAPHRASE, "search ranking order is wrong, what was the bug", 7, 2, scan_finds=False),
    Case(
        PARAPHRASE, "what timeout makes the login token refresh unreliable", 4, 3, scan_finds=False
    ),
)


@pytest.fixture(scope="module")
def con(tmp_path_factory: pytest.TempPathFactory) -> Iterator[duckdb.DuckDBPyConnection]:
    root = tmp_path_factory.mktemp("search-quality")
    corpus = LakeCorpus(root=root / "corpus", agent="claude-code")
    for number, turns in SESSIONS.items():
        write_session(
            corpus.root, _sid(number), turns, start=DEFAULT_START + timedelta(hours=number)
        )
    layout = LakeLayout(root / "lake")
    rebuild_lake(layout, [corpus], text_index=TextIndexConfig())
    connection = duckdb.connect()
    reader = attach_lake_for_query(connection, layout, corpus_root=corpus.root, all_corpora=False)
    assert isinstance(reader, LakeReader), reader
    register(
        connection,
        corpus.root,
        lake=reader,
        skip_vss=True,
        text_index=TextIndexLayout.under(layout.root),
    )
    yield connection
    connection.close()


def _ranked(con: duckdb.DuckDBPyConnection, query: str) -> list[tuple[str, int]]:
    return [(hit["session_id"], hit["step_id"]) for hit in search(con, query, TOP)]


def _scanned(con: duckdb.DuckDBPyConnection, query: str) -> set[tuple[str, int]]:
    """The steps ``atif-sql find '<query>'`` returns: every term, every surface, all time."""
    rows = con.execute(
        "SELECT session_id, step_id FROM find_text(?, false, false, "
        "['message', 'arguments', 'results'], NULL, NULL, NULL)",
        [query.split()],
    ).fetchall()
    return {(str(session_id), int(step_id)) for session_id, step_id in rows}


@pytest.mark.parametrize("case", CASES, ids=[f"{case.kind}: {case.query}" for case in CASES])
def test_the_step_that_answers_is_among_the_first_few(
    case: Case, con: duckdb.DuckDBPyConnection
) -> None:
    ranked = _ranked(con, case.query)
    assert (_sid(case.session), case.step) in ranked, (
        f"{case.kind} query {case.query!r}: step {case.step} of session {case.session} is not "
        f"in the first {TOP}: {ranked}"
    )


def test_every_kind_of_query_is_covered() -> None:
    kinds = [case.kind for case in CASES]
    assert {kind: kinds.count(kind) for kind in (EXACT, INFLECTED, PARAPHRASE)} == {
        EXACT: 6,
        INFLECTED: 5,
        PARAPHRASE: 5,
    }


def test_an_exact_identifier_is_the_first_result(con: duckdb.DuckDBPyConnection) -> None:
    """The rarest word in the corpus is the best match for itself."""
    for case in CASES:
        if case.kind == EXACT:
            assert _ranked(con, case.query)[0] == (_sid(case.session), case.step), case.query


@pytest.mark.parametrize("case", CASES, ids=[f"{case.kind}: {case.query}" for case in CASES])
def test_the_scan_finds_identifiers_and_misses_the_rest(
    case: Case, con: duckdb.DuckDBPyConnection
) -> None:
    """What ``find`` does with the same words: the reason ``search`` is not the scan.

    If ``search`` matched words as typed, or required every word, it would
    return what this returns, and the ranking test above would fail for
    every inflected form and paraphrase.
    """
    found = (_sid(case.session), case.step) in _scanned(con, case.query)
    assert found is case.scan_finds
