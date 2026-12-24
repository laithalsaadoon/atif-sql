# SPDX-License-Identifier: Apache-2.0

"""A synthetic corpus for the ``sessions`` and ``describe`` tests, built through the real pipeline.

Five Claude Code sessions, one a day, written as raw transcripts and taken
through the real converter, ``materialize`` and ``lake rebuild``: two a person
steered (two human turns each), two one-shot jobs, and one automated turn
audit. They differ in start day, working directory, model (one priced, the
rest not) and first ask, which is what the listing shows and filters on. Two
of them carry a story, written the way ``analyze --narrate`` writes one.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, NamedTuple

import duckdb
import pytest
from cli_fixtures import to_legacy_layout

from atif_cli.app import materialize
from atif_cli.lake import rebuild
from atif_duck.infrastructure.lake_settings import LakeSettings

#: One hour ago in epoch ns: quiescent at the default 300 s policy.
_STALE_OFFSET_NS = 3_600 * 1_000_000_000

LONG_ASK = (
    "Rename the config key   retry_limit to max_retries\n"
    "\teverywhere it is read,\n\n"
    "then update the docs and the changelog. " + "Keep every call site working. " * 8
)


class Spec(NamedTuple):
    """One synthetic session: its id, start day, where it ran, and what was typed."""

    session_id: str
    day: str
    cwd: str
    model: str
    asks: tuple[str, ...]


STEERED_EARLY = Spec(
    "a1000000-0000-4000-8000-000000000001",
    "2026-03-01",
    "/work/api",
    "claude-opus-4-6",
    (LONG_ASK, "Now run the tests."),
)
JOB_EARLY = Spec(
    "a2000000-0000-4000-8000-000000000002",
    "2026-03-02",
    "/work/web",
    "claude-test-1",
    ("Run the nightly report.",),
)
AUDIT = Spec(
    "a3000000-0000-4000-8000-000000000003",
    "2026-03-03",
    "/work/api",
    "claude-test-1",
    ("You are auditing an agent turn for integrity. Transcript: ...",),
)
JOB_LATE = Spec(
    "a4000000-0000-4000-8000-000000000004",
    "2026-03-04",
    "/work/web",
    "claude-test-1",
    ("Post the weekly digest.",),
)
STEERED_LATE = Spec(
    "a5000000-0000-4000-8000-000000000005",
    "2026-03-05",
    "/work/api/tools",
    "claude-test-1",
    ("Why does the importer skip empty rows?", "Fix it."),
)

#: Oldest first; the listing shows them in the reverse order.
SPECS: tuple[Spec, ...] = (STEERED_EARLY, JOB_EARLY, AUDIT, JOB_LATE, STEERED_LATE)

#: Sessions for the paging tests: three that start at the same instant, one a
#: day either side of them, and two whose records carry no timestamp. The ids
#: are the only thing that orders the three, and the only thing that orders
#: the two: ATIF v2 requires a time on every step, so the converter stamps an
#: undated record at the epoch, and the listing sorts a session with no start
#: time at the epoch too. ``tied_corpus`` stores one of the two each way.
TIE_DAY = "2026-04-02"
TIED: tuple[Spec, ...] = tuple(
    Spec(f"b{n}000000-0000-4000-8000-00000000000{n}", TIE_DAY, "/work/api", "claude-test-1", (ask,))
    for n, ask in ((1, "Sort the imports."), (2, "Run the linter."), (3, "Bump the version."))
)
BEFORE_TIE = Spec(
    "b4000000-0000-4000-8000-000000000004",
    "2026-04-01",
    "/work/api",
    "claude-test-1",
    ("Draft the release notes.",),
)
AFTER_TIE = Spec(
    "b5000000-0000-4000-8000-000000000005",
    "2026-04-03",
    "/work/api",
    "claude-test-1",
    ("Tag the release.",),
)
UNDATED: tuple[Spec, ...] = tuple(
    Spec(f"b{n}000000-0000-4000-8000-00000000000{n}", "", "/work/api", "claude-test-1", (ask,))
    for n, ask in ((6, "Archive the old logs."), (7, "Rotate the keys."))
)

#: The start the listing shows for a session whose records carry no timestamp.
EPOCH_START = "1970-01-01 00:00:00"
#: The undated session ``tied_corpus`` stores as an earlier version did, an
#: ATIF v1 trajectory whose steps have no timestamp: it has no start time.
#: Its id is the greater of the two, so it is listed before the one stamped
#: at the epoch only because a missing start sorts as the epoch.
UNDATED_WITH_NO_START = UNDATED[1]

#: The order the listing shows them in: newest first, equal starts by id
#: descending, and the undated sessions after every dated one.
TIED_NEWEST_FIRST: tuple[str, ...] = tuple(
    spec.session_id for spec in (AFTER_TIE, *reversed(TIED), BEFORE_TIE, *reversed(UNDATED))
)

STORY_EARLY = (
    "The user asked for a config key to be renamed across the codebase. "
    + "The agent searched for every reader of the key and edited each one in turn. " * 3
    + "The tests passed."
)
STORY_LATE = (
    "A question about the importer led to a fix, e.g. the empty-row check in v1.2 of it. "
    + "The agent traced the skip to a filter that ran before parsing. " * 3
)


def write_session(source_root: Path, spec: Spec) -> Path:
    """One convertible transcript: each ask answered by one assistant message.

    A spec with no ``day`` writes records with no ``timestamp``: the
    converter stamps each of its steps at the epoch.
    """
    project_dir = source_root / "-work-proj"
    project_dir.mkdir(parents=True, exist_ok=True)
    main = project_dir / f"{spec.session_id}.jsonl"
    sid = spec.session_id
    events: list[dict[str, Any]] = []
    parent: str | None = None
    for turn, ask in enumerate(spec.asks, start=1):
        events.append(
            {
                "type": "user",
                "uuid": f"{sid}-u{turn}",
                "parentUuid": parent,
                "sessionId": sid,
                "timestamp": f"{spec.day}T10:00:{turn * 10:02d}Z",
                "cwd": spec.cwd,
                "gitBranch": "main",
                "version": "2.0.0",
                "isSidechain": False,
                "message": {"role": "user", "content": ask},
            }
        )
        events.append(
            {
                "type": "assistant",
                "uuid": f"{sid}-a{turn}",
                "parentUuid": f"{sid}-u{turn}",
                "sessionId": sid,
                "timestamp": f"{spec.day}T10:00:{turn * 10 + 5:02d}Z",
                "isSidechain": False,
                "requestId": f"req_{turn:03d}",
                "message": {
                    "id": f"msg{turn}_{sid[:8]}",
                    "role": "assistant",
                    "model": spec.model,
                    "content": [{"type": "text", "text": f"Done with request {turn}."}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1000, "output_tokens": 200},
                },
            }
        )
        parent = f"{sid}-a{turn}"
    if not spec.day:
        for event in events:
            del event["timestamp"]
    main.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    stale_ns = time.time_ns() - _STALE_OFFSET_NS
    os.utime(main, ns=(stale_ns, stale_ns))
    return main


def write_stories(corpus_root: Path) -> Path:
    """Stories for the two steered sessions, in the narrate stage's parquet shape."""
    path = corpus_root / "analytics" / "session_stories" / "part-1.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    values = ", ".join(
        f"('{spec.session_id}', '{story}', CAST(1 AS INTEGER), CAST(4 AS INTEGER), "
        "CAST(0 AS INTEGER), CAST(0 AS INTEGER), "
        f"'{spec.session_id}-u1', '{spec.session_id}-a2', "
        f"TIMESTAMPTZ '{spec.day} 10:00:10+00', TIMESTAMPTZ '{spec.day} 10:00:25+00', "
        "'global.openai.gpt-6-luna', 'fedcba9876543210', TIMESTAMPTZ '2026-03-06 02:00:00+00')"
        for spec, story in ((STEERED_EARLY, STORY_EARLY), (STEERED_LATE, STORY_LATE))
    )
    literal = "'" + str(path).replace("'", "''") + "'"
    scratch = duckdb.connect()
    try:
        scratch.execute(
            f"COPY (SELECT * FROM (VALUES {values}) t(session_id, story, window_count, "
            "step_count, subagent_count, subagent_window_count, first_step_uuid, "
            "last_step_uuid, started_at, ended_at, model_id, prompt_digest, narrated_at)) "
            f"TO {literal} (FORMAT PARQUET);"
        )
    finally:
        scratch.close()
    return path


@pytest.fixture(scope="module")
def built_listing(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """``(corpus, lake)``: the five sessions materialized and the lake rebuilt, once a module.

    Read-only from here on: :func:`listing_corpus` hands each test the corpus
    and a private copy of the lake.
    """
    base = tmp_path_factory.mktemp("listing")
    source = base / "src" / "projects"
    for spec in SPECS:
        write_session(source, spec)
    corpus = base / "corpus-listing"
    lake_root = base / "lake"
    with pytest.MonkeyPatch.context() as patch:
        for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
            patch.delenv(var, raising=False)
        patch.setenv("ATIF_SQL_LAKE_ROOT", str(lake_root))
        patch.setenv("ATIF_SQL_CORPUS_BASE", str(base / "corpus-base"))
        with contextlib.redirect_stdout(io.StringIO()):
            materialize(source_root=source, corpus_root=corpus, fmt="json")  # type: ignore[arg-type]
            rebuild(corpus_root=[corpus], fmt="json")  # type: ignore[arg-type]
    write_stories(corpus)
    return corpus, lake_root


@pytest.fixture
def listing_corpus(built_listing: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    """The module's corpus, with a copy of its lake at this test's own lake root."""
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
        monkeypatch.delenv(var, raising=False)
    corpus, lake_root = built_listing
    shutil.copytree(lake_root, LakeSettings().lake_root)
    return corpus


@pytest.fixture
def bare_corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two sessions materialized with no lake and no analytics: the per-session path."""
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
        monkeypatch.delenv(var, raising=False)
    source = tmp_path / "bare-src" / "projects"
    write_session(source, STEERED_EARLY)
    write_session(source, JOB_EARLY)
    corpus = tmp_path / "corpus-bare"
    with contextlib.redirect_stdout(io.StringIO()):
        materialize(source_root=source, corpus_root=corpus, fmt="json")  # type: ignore[arg-type]
    return corpus


@pytest.fixture(scope="module")
def tied_corpus(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The paging sessions materialized with no lake, once a module; read-only.

    ``UNDATED_WITH_NO_START`` is then rewritten into the ATIF v1 trajectory an
    earlier version stored for it, whose steps have no timestamp.
    """
    base = tmp_path_factory.mktemp("tied")
    source = base / "src" / "projects"
    for spec in (*TIED, BEFORE_TIE, AFTER_TIE, *UNDATED):
        write_session(source, spec)
    corpus = base / "corpus-tied"
    with pytest.MonkeyPatch.context() as patch:
        for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
            patch.delenv(var, raising=False)
        with contextlib.redirect_stdout(io.StringIO()):
            materialize(source_root=source, corpus_root=corpus, fmt="json")  # type: ignore[arg-type]
    to_legacy_layout(corpus, UNDATED_WITH_NO_START.session_id, parquet=False, plain=False)
    return corpus


def run_json(capsys: pytest.CaptureFixture[str], command: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a command with ``--format json`` and return its parsed stdout."""
    capsys.readouterr()
    command(*args, fmt="json", **kwargs)
    return json.loads(capsys.readouterr().out)


def run_error(
    capsys: pytest.CaptureFixture[str], command: Any, *args: Any, **kwargs: Any
) -> tuple[int, dict[str, Any]]:
    """Run a command that must exit; return its exit code and its JSON error body."""
    capsys.readouterr()
    with pytest.raises(SystemExit) as info:
        command(*args, fmt="json", **kwargs)
    return int(info.value.code or 0), json.loads(capsys.readouterr().err)["error"]


#: What ``conftest.py`` re-exports: the fixtures. Tests import the rest by name.
__all__ = ["bare_corpus", "built_listing", "listing_corpus", "tied_corpus"]
