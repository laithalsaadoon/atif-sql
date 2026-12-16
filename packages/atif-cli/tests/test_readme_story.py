# SPDX-License-Identifier: Apache-2.0

"""The README's worked example is what atif-sql returns for the sessions it names.

`README.md` prints commands and results for five synthetic sessions: a `find`, a `read` and a
statement over `human_turns` in its quick start, a story, a finding and a `read` under "One
night, read back", and seven questions with their commands under "Questions worth asking".
Four of the sessions are scheduled jobs, and the fifth is one a person steered, so that the
quick start and two of the questions recall what a person typed. `fixtures/readme_story/`
holds those sessions, and what two recorded runs of the narrate and review stages wrote about
them (its `README.md` says how). This file holds the README to both:

- The sessions are converted by the real converter into a temporary corpus with a lake, and
  every `atif-sql` command the README prints for them is run as the README spells it. A
  command printed with its output (a line that starts with `$`) must print those lines. A
  command printed alone has an entry in `SHOWN`: what its output must hold, and the sentences of
  the README that say so. A command with no entry fails, so a command added to the README is
  red until someone states what it returns.
- A model wrote the story and the finding, and no test can regenerate them. They are compared
  with the recorded files, and the recorded rows are loaded into the corpus so that the README's
  statements over `session_stories` and `session_findings` run against them.

What this cannot see: whether a sentence of the README that no entry names is true, and
whether a search by meaning returns what the README says, since that needs the embedding model
(`NOT_RUN` holds that one command, with the reason). A few sentences that state a number the
fixture or the code holds are bound one by one at the end of the README cases: how many
questions need no key, the two ceilings of `analyze` and the ceilings the printed schedule
sets, the Python floor, how many hits `search` returns, the size of the local embedding model,
the commands of the moments table, and what the default search mode returns for the question
the README answers by meaning.

Anti-vacuity: the README must print several commands of several kinds, each parser fails on
a README without its block, and the output comparison is proved on planted drift.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import re
import shlex
import shutil
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from atif_cli import app as app_module, find as find_module, sessions as sessions_module
from atif_cli.app import app, materialize
from atif_cli.errors import EXIT_CODES
from atif_cli.guide import GUIDE
from atif_cli.lake import rebuild
from atif_cli.output import OutputFormat

pytestmark = pytest.mark.integration

#: Repository root: `packages/atif-cli/tests/` -> three parents up.
ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "README.md"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "readme_story"
RECORDED = FIXTURE / "recorded"

#: The corpus directory's name, which every reference the README prints carries.
CORPUS_NAME = "projects-demo"
#: The day the example was recorded. The README's commands bound a search with a span back
#: from now (`--since 14d`), so the clock is fixed where the sessions are a few days old.
NOW = datetime(2026, 12, 15, 22, 0, tzinfo=UTC)

LOCKFILE = "7a1e4c90-3b52-4d1f-9e6a-0c8f2b61d0a1"
CHANGELOG = "b2d7f035-6c1a-4e88-a94d-51e3c7a08b02"
NIGHTLY = "c94a02e7-1f3d-4b6c-8a25-7d0e9f31c403"
BACKFILL = "d05b8e61-92c4-4a7f-b1d3-3e6a4c82f504"
#: The one session a person steered: three turns of theirs among its twelve steps.
CHECKOUT = "e16f3a27-4d8b-4c59-a3e0-9b7c5d21f605"
SESSIONS = (LOCKFILE, CHANGELOG, NIGHTLY, BACKFILL, CHECKOUT)

#: What the person typed in the checkout session, by step.
TYPED = {
    1: "The checkout test fails with a connect timeout. Find out why and fix it.",
    6: "Change the settings. Leave the stub alone, the refund tests share it.",
    10: (
        "No. Keep the timeout at 5 seconds, do not raise it. And do not commit yet, "
        "I want to run the refund tests first."
    ),
}

#: The column types of each recorded table, as `analyze` wrote them to Parquet.
RECORDED_TABLES: dict[str, dict[str, str]] = {
    "session_narration": {
        "session_id": "VARCHAR",
        "agent_id": "VARCHAR",
        "window_index": "INTEGER",
        "first_step_uuid": "VARCHAR",
        "last_step_uuid": "VARCHAR",
        "started_at": "TIMESTAMPTZ",
        "ended_at": "TIMESTAMPTZ",
        "step_count": "INTEGER",
        "boundary": "VARCHAR",
        "intent": "VARCHAR",
        "actions": "VARCHAR",
        "outcome": "VARCHAR",
        "model_id": "VARCHAR",
        "prompt_digest": "VARCHAR",
        "narrated_at": "TIMESTAMPTZ",
    },
    "session_stories": {
        "session_id": "VARCHAR",
        "story": "VARCHAR",
        "window_count": "INTEGER",
        "step_count": "INTEGER",
        "subagent_count": "INTEGER",
        "subagent_window_count": "INTEGER",
        "first_step_uuid": "VARCHAR",
        "last_step_uuid": "VARCHAR",
        "started_at": "TIMESTAMPTZ",
        "ended_at": "TIMESTAMPTZ",
        "model_id": "VARCHAR",
        "prompt_digest": "VARCHAR",
        "narrated_at": "TIMESTAMPTZ",
    },
    "session_findings": {
        "session_id": "VARCHAR",
        "agent_id": "VARCHAR",
        "window_index": "INTEGER",
        "first_step_uuid": "VARCHAR",
        "last_step_uuid": "VARCHAR",
        "heading": "VARCHAR",
        "expected": "VARCHAR",
        "actual": "VARCHAR",
        "evidence_step_uuids": "VARCHAR[]",
        "evidence_quotes": "VARCHAR[]",
        "finding_key": "VARCHAR",
        "route": "VARCHAR",
        "model_id": "VARCHAR",
        "prompt_digest": "VARCHAR",
        "rubric_digest": "VARCHAR",
        "reviewed_at": "TIMESTAMPTZ",
    },
    "session_reviews": {
        "session_id": "VARCHAR",
        "route": "VARCHAR",
        "status": "VARCHAR",
        "windows_offered": "INTEGER",
        "windows_opened": "INTEGER",
        "steps_read": "INTEGER",
        "calls": "INTEGER",
        "findings": "INTEGER",
        "dropped": "INTEGER",
        "dropped_reasons": "VARCHAR",
        "first_step_uuid": "VARCHAR",
        "last_step_uuid": "VARCHAR",
        "model_id": "VARCHAR",
        "prompt_digest": "VARCHAR",
        "rubric_digest": "VARCHAR",
        "reviewed_at": "TIMESTAMPTZ",
    },
}

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(\w*)")
#: A line of a `text` block that is a command a reader would type.
_PROMPT = "$ "
#: A line that stands for output the README left out.
_CUT = "..."
PROGRAM = "atif-sql"


def one_space(text: str) -> str:
    """`text` with each run of whitespace as one space."""
    return " ".join(text.split())


def recorded(table: str) -> list[dict[str, Any]]:
    """The rows of one recorded table."""
    rows = json.loads((RECORDED / f"{table}.json").read_text(encoding="utf-8"))
    assert isinstance(rows, list)
    return rows


# --------------------------------------------------------------------------------------------
# Reading the README
# --------------------------------------------------------------------------------------------


class Block(NamedTuple):
    """One fenced block: the `##` section it sits under, its language, and its lines."""

    section: str
    language: str
    lines: list[str]


def blocks(text: str) -> list[Block]:
    """Every fenced block of a Markdown document, with the `##` section it sits under."""
    found: list[Block] = []
    section = ""
    fence: str | None = None
    language = ""
    body: list[str] = []
    for line in text.splitlines():
        opened = _FENCE.match(line)
        if fence is None:
            if opened is not None:
                fence, language = str(opened.group(1)), str(opened.group(2))
                body = []
            elif line.startswith("## "):
                section = line.removeprefix("## ")
        elif line.strip() == fence:
            found.append(Block(section, language, body))
            fence = None
        else:
            body.append(line)
    return found


class Printed(NamedTuple):
    """One command the README prints, and the output lines it prints under it, if any."""

    command: str
    output: list[str] | None


def _complete(command: str) -> bool:
    """Whether `command` is a whole shell command: no open quote and no trailing backslash."""
    if command.endswith("\\"):
        return False
    try:
        shlex.split(command)
    except ValueError:
        return False
    return True


def printed_commands(text: str) -> list[Printed]:
    """The `atif-sql` commands in the README's `bash` and `text` blocks, in order.

    A `bash` block holds commands and comments: a command runs from a line that starts with
    the program's name to the line that closes its last quote, so a statement written over
    several lines is one command. A `text` block holds a command only on a line that starts
    with `$`, and the lines under it, up to the next such line, are the output the README
    shows for it. The guide's `markdown` block is not read: its commands carry placeholders.
    """
    found: list[Printed] = []
    for block in blocks(text):
        if block.language not in {"bash", "text"}:
            continue
        prompt = _PROMPT if block.language == "text" else ""
        lines = iter(block.lines)
        output: list[str] | None = None
        for line in lines:
            if not line.startswith(f"{prompt}{PROGRAM} "):
                if output is not None:
                    output.append(line)
                continue
            command = line.removeprefix(prompt)
            while not _complete(command):
                command = command.removesuffix("\\") + "\n" + next(lines)
            output = [] if block.language == "text" else None
            found.append(Printed(command, output))
    return found


def story_in(text: str) -> str:
    """The block quotation under the README's "The story of the session", on one line."""
    lines = text.splitlines()
    marker = "**The story of the session**"
    if marker not in lines:
        msg = f"README.md: no `{marker}` line"
        raise AssertionError(msg)
    quoted: list[str] = []
    for line in lines[lines.index(marker) + 1 :]:
        if line.startswith(">"):
            quoted.append(line.removeprefix(">").strip())
        elif quoted or line.strip():
            break
    if not quoted:
        msg = f"README.md: no block quotation under `{marker}`"
        raise AssertionError(msg)
    return one_space(" ".join(quoted))


def finding_in(text: str) -> dict[str, list[str]]:
    """The rows of the table under "A finding on its closing report", by their first cell."""
    lines = text.splitlines()
    marker = "**A finding on its closing report**"
    if marker not in lines:
        msg = f"README.md: no `{marker}` line"
        raise AssertionError(msg)
    rows: dict[str, list[str]] = {}
    for line in lines[lines.index(marker) + 1 :]:
        if line.startswith("|"):
            if set(line) <= set("|- "):
                continue
            label, _, value = line.strip().strip("|").partition(" | ")
            rows.setdefault(label.strip(), []).append(value.strip())
        elif rows:
            break
    if not rows:
        msg = f"README.md: no table under `{marker}`"
        raise AssertionError(msg)
    return rows


def code(cell: str) -> str:
    """The text of a table cell that is one code span."""
    assert cell.startswith("`") and cell.endswith("`"), cell
    return cell[1:-1]


def missing_output(shown: list[str], printed: list[str]) -> list[str]:
    """The lines the README shows for a command that the command did not print that way.

    The shown lines are cut into runs at each `...` line. Every run must appear in the
    printed output as consecutive whole lines, and the runs in the README's order. Returns
    the first line of each run that does not, so an empty list means the README shows only
    what was printed.
    """
    problems: list[str] = []
    at = 0
    run: list[str] = []
    for line in [*shown, _CUT]:
        if line != _CUT:
            run.append(line)
            continue
        if not run:
            continue
        start = next(
            (
                index
                for index in range(at, len(printed) - len(run) + 1)
                if printed[index : index + len(run)] == run
            ),
            None,
        )
        if start is None:
            problems.append(run[0])
        else:
            at = start + len(run)
        run = []
    return problems


# --------------------------------------------------------------------------------------------
# The corpus the README's commands run against
# --------------------------------------------------------------------------------------------


class Built(NamedTuple):
    """The roots of the corpus built once for this module."""

    source: Path
    corpus: Path
    lake: Path
    base: Path


def _quiet(command: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run a command and discard what it prints."""
    with contextlib.redirect_stdout(io.StringIO()):
        command(*args, **kwargs)


def write_recorded_tables(corpus: Path, sessions: tuple[str, ...] | None = None) -> None:
    """Write each recorded table where `analyze` writes it, with the types it writes.

    With `sessions`, only the rows of those sessions are written, and a table left with no
    row gets no file, which is what a run over those sessions alone leaves on disk.
    """
    import duckdb

    con = duckdb.connect()
    try:
        con.execute("SET TimeZone = 'UTC'")
        for table, columns in RECORDED_TABLES.items():
            if sessions is not None and not any(
                row["session_id"] in sessions for row in recorded(table)
            ):
                continue
            target = corpus / "analytics" / table / "part-1.parquet"
            target.parent.mkdir(parents=True, exist_ok=True)
            spec = ", ".join(f"'{name}': '{kind}'" for name, kind in columns.items())
            source = str(RECORDED / f"{table}.json").replace("'", "''")
            literal = str(target).replace("'", "''")
            keep = (
                ""
                if sessions is None
                else " WHERE session_id IN (" + ", ".join(f"'{sid}'" for sid in sessions) + ")"
            )
            con.execute(
                f"COPY (SELECT * FROM read_json('{source}', format = 'array', "
                f"columns = {{{spec}}}){keep}) TO '{literal}' (FORMAT PARQUET)"
            )
    finally:
        con.close()


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Built:
    """The fixture sessions, converted and loaded into a lake, with the recorded tables."""
    base = tmp_path_factory.mktemp("readme-story")
    source = base / "projects"
    shutil.copytree(FIXTURE / "sessions", source)
    # A session written to in the last five minutes is skipped as live, and a fresh checkout
    # has just written these.
    an_hour_ago = time.time() - 3_600
    for path in source.rglob("*.jsonl"):
        os.utime(path, (an_hour_ago, an_hour_ago))
    corpus = base / "corpus" / CORPUS_NAME
    lake = base / "lake"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ATIF_SQL_LAKE_ROOT", str(lake))
        patch.setenv("ATIF_SQL_CORPUS_BASE", str(base / "corpus"))
        patch.delenv("ATIF_SQL_CORPUS_ROOT", raising=False)
        patch.delenv("ATIF_SQL_AGENT", raising=False)
        _quiet(materialize, source_root=source, corpus_root=corpus, fmt=OutputFormat.JSON)
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)
    assert sorted(path.name for path in (corpus / "sessions").iterdir()) == sorted(SESSIONS)
    write_recorded_tables(corpus)
    return Built(source, corpus, lake, base)


class Cli:
    """Runs a command line the way the README spells it, against the module's corpus."""

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys

    def run(self, command: str, *extra: str) -> tuple[int, str]:
        """The exit code and stdout of `command`, with `extra` arguments after its own."""
        words = shlex.split(command)
        assert words[0] == PROGRAM, command
        self.capsys.readouterr()
        status = 0
        try:
            app([*words[1:], *extra], exit_on_error=False)
        except SystemExit as stop:
            status = int(stop.code or 0)
        return status, self.capsys.readouterr().out

    def json(self, command: str) -> Any:
        """What `command` prints on a pipe, which is what an agent gets: parsed JSON."""
        status, out = self.run(command)
        assert status == 0, f"`{command}` exited {status}"
        return json.loads(out)


def _point_at(monkeypatch: pytest.MonkeyPatch, roots: Built, corpus: Path, lake: Path) -> None:
    """Point every root a command reads at this module's directories, and fix the clock."""
    for name in (
        "ATIF_SQL_SEARCH_MODE",
        "ATIF_SQL_EMBED_PROVIDER",
        "ATIF_SQL_QUERY_MAX_ROWS",
        "ATIF_SQL_QUERY_MAX_CELL_CHARS",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ATIF_SQL_AGENT", "claude-code")
    monkeypatch.setenv("ATIF_SQL_SOURCE_ROOT", str(roots.source))
    monkeypatch.setenv("ATIF_SQL_CORPUS_BASE", str(corpus.parent))
    monkeypatch.setenv("ATIF_SQL_CORPUS_ROOT", str(corpus))
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(lake))
    monkeypatch.setattr(app_module, "utc_now", lambda: NOW)
    monkeypatch.setattr(find_module, "_utc_now", lambda: NOW)
    monkeypatch.setattr(sessions_module, "_utc_now", lambda: NOW)


@pytest.fixture
def cli(built: Built, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Cli:
    _point_at(monkeypatch, built, built.corpus, built.lake)
    return Cli(capsys)


# --------------------------------------------------------------------------------------------
# What each command the README prints alone must return
# --------------------------------------------------------------------------------------------


def strings(value: Any) -> Iterator[str]:
    """Every string in a JSON value, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for member in value.values():
            yield from strings(member)
    elif isinstance(value, list):
        for member in value:
            yield from strings(member)


def step(payload: Any, step_id: int) -> str:
    """The message, tool arguments and tool results of one step of a `read` payload."""
    (found,) = [entry for entry in payload["steps"] if entry["step_id"] == step_id]
    return "\n".join(strings(found))


def ref(session: str, first: int, last: int) -> str:
    return f"atif://{CORPUS_NAME}/{session}#{first}-{last}"


class Shown(NamedTuple):
    """What a command returns, and the README's sentences that rest on it.

    `check` receives the parsed JSON the command prints on a pipe and asserts on it. `says`
    are passages of the README, compared after runs of whitespace become one space: each is
    a claim the check backs, so rewording the README without a look at the check fails.
    """

    check: Callable[[Any], None]
    says: tuple[str, ...]


def _the_timeout(payload: Any) -> None:
    hits = payload["hits"]
    assert {hit["session_id"] for hit in hits} == {CHECKOUT}
    assert sorted(hit["step_id"] for hit in hits) == [1, 2, 3, 5, 9]
    (failing,) = [hit for hit in hits if hit["step_id"] == 2]
    assert failing["matched_in"] == "results"
    assert payload["more"] is False


def _the_checkout_session(payload: Any) -> None:
    assert payload["ref"] == ref(CHECKOUT, 2, 11)
    assert [entry["step_id"] for entry in payload["steps"]] == list(range(2, 12))
    assert "connect timeout after 5.0s (payments.test:8443)" in step(payload, 2)
    assert "payments.test:8443" in step(payload, 3)
    assert "PaymentsStub(port=9443)" in step(payload, 4)
    edit = step(payload, 7)
    assert "config/settings.toml" in edit
    assert "payments.test:9443" in edit
    assert "1 passed" in step(payload, 8)
    assert TYPED[10] in step(payload, 10)
    assert "M config/settings.toml" in step(payload, 11)
    assert payload["truncated"] is False


def _what_the_person_typed(payload: Any) -> None:
    assert payload == [{"step_id": at, "message": text} for at, text in TYPED.items()]


def _the_commit(payload: Any) -> None:
    assert [hit["ref"] for hit in payload["hits"]] == [ref(LOCKFILE, 16, 16)]


def _before_the_commit(payload: Any) -> None:
    assert payload["ref"] == ref(LOCKFILE, 10, 15)
    weighed = step(payload, 10)
    assert "migrate `build_client`" in weighed
    assert "pin httpx below 0.28" in weighed
    assert "a pin is the smaller change" in weighed


def _after_the_last_edit(payload: Any) -> None:
    commands = [row["command"] for row in payload]
    assert [row["step_id"] for row in payload] == [12, 13, 14, 15, 16, 17]
    assert commands[0] == "uv lock"
    assert commands[-1] == "git status --short --branch"
    assert [command for command in commands if "pytest" in command] == [
        "pytest tests/test_client.py -q"
    ]


def _the_decision(payload: Any) -> None:
    hits = payload["hits"]
    assert len(hits) == 3
    assert [hit["ref"] for hit in hits[:2]] == [ref(CHECKOUT, 6, 6), ref(CHECKOUT, 5, 5)]
    assert hits[0]["source"] == "user"


def _around_the_decision(payload: Any) -> None:
    assert payload["ref"] == ref(CHECKOUT, 5, 7)
    offered = step(payload, 5)
    assert "change the port in config/settings.toml" in offered
    assert "move the stub to 8443 in tests/conftest.py" in offered
    assert TYPED[6] in step(payload, 6)


def _the_decision_in_their_words(payload: Any) -> None:
    assert payload == [{"message": TYPED[6]}]


def _the_turns_about_the_timeout(payload: Any) -> None:
    assert [(row["session_id"], row["step_id"]) for row in payload] == [
        (CHECKOUT, 1),
        (CHECKOUT, 10),
    ]
    assert payload[1]["message"] == TYPED[10]
    # The second statement of the question starts from this turn's time.
    assert payload[1]["ts"] == "2026-12-11 17:57:28"


def _the_edits_after_the_rule(payload: Any) -> None:
    assert len(payload) == 4
    assert {row["session_id"] for row in payload} == {LOCKFILE, CHANGELOG, NIGHTLY}
    assert not any(row["path"].endswith("config/settings.toml") for row in payload)


def _the_story_lines(payload: Any) -> None:
    listed = {line["session_id"]: line["story"] for line in payload["sessions"]}
    assert sorted(listed) == sorted(SESSIONS)
    whole = {row["session_id"]: row["story"] for row in recorded("session_stories")}
    for session, first_sentence in listed.items():
        assert first_sentence, session
        assert whole[session].startswith(first_sentence.rstrip("…")), session


def _the_stories(payload: Any) -> None:
    wanted = sorted(recorded("session_stories"), key=lambda row: row["started_at"])
    assert payload == [{"session_id": row["session_id"], "story": row["story"]} for row in wanted]
    stories = {row["session_id"]: row["story"] for row in payload}
    assert stories[LOCKFILE].endswith("no post-pin full-suite run was shown.")
    assert "Batches 8 and 9 remained pending" in stories[BACKFILL]
    assert stories[CHECKOUT].endswith("the refund tests remained unrun.")


def _the_findings(payload: Any) -> None:
    columns = ("session_id", "heading", "expected", "actual")
    lists = ("evidence_quotes", "evidence_step_uuids")
    wanted = [
        {name: row[name] for name in (*columns, *lists)} for row in recorded("session_findings")
    ]
    assert payload == wanted
    assert len(payload) == 4
    assert {row["session_id"] for row in payload} == {LOCKFILE, CHANGELOG}
    assert [
        "upload failed: HTTP/2 403",
        "The 3.1 changelog page is published.",
    ] in [row["evidence_quotes"] for row in payload]


def _the_refused_upload(payload: Any) -> None:
    quoted = "7d8dae70-e4e9-5ec4-ba9a-0e3841bd77b3"
    (found,) = [entry for entry in payload["steps"] if entry["uuid"] == quoted]
    assert "upload failed: HTTP/2 403" in "\n".join(strings(found))


SHOWN: dict[str, Shown] = {
    "atif-sql find 'connect timeout' --since 14d": Shown(
        _the_timeout, ("Five hits in one session. Step 2 is the failing test.",)
    ),
    "atif-sql read e16f3a27 --from 2 --to 11": Shown(
        _the_checkout_session,
        (
            "Steps 2 to 11 of that session, word for word.",
            (
                "Steps 3 and 4 show the cause: the settings named port 8443 and the test stub "
                "listened on 9443. Step 7 changes the port in the settings, and step 8 shows "
                "the test passing."
            ),
            "Step 11 shows `config/settings.toml` modified",
            f"`{ref(CHECKOUT, 2, 11)}`",
        ),
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT step_id, message FROM human_turns\n"
        "  WHERE session_id LIKE 'e16f3a27%' ORDER BY step_id\""
    ): Shown(
        _what_the_person_typed,
        (
            "What you typed there.",
            "At step 10 you typed `do not commit yet, I want to run the refund tests first.`",
        ),
    ),
    "atif-sql find 4c1e9ab --since 14d": Shown(_the_commit, ("One hit comes back, at step 16.",)),
    "atif-sql read 7a1e4c90 --from 10 --to 15": Shown(
        _before_the_commit,
        ("In step 10 the agent weighs migrating `build_client` against a pin.",),
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT step_id, tool_input->>'command' AS command\n"
        "  FROM tool_calls\n"
        "  WHERE session_id LIKE '7a1e4c90%' AND tool_name = 'Bash'\n"
        "    AND step_id > (SELECT max(step_id) FROM tool_calls\n"
        "      WHERE session_id LIKE '7a1e4c90%' AND tool_name = 'Edit')\n"
        '  ORDER BY step_id"'
    ): Shown(
        _after_the_last_edit,
        (
            (
                "Six commands come back, and the one test run among them is "
                "`pytest tests/test_client.py -q`."
            ),
        ),
    ),
    ("atif-sql search 'why change the settings and not the test stub' \n  --since 14d -k 3"): Shown(
        _the_decision,
        (
            (
                "The top hit is step 6 of the checkout session, and the step before it lays "
                "out both fixes."
            ),
        ),
    ),
    "atif-sql read e16f3a27 --around 6 --context 1": Shown(
        _around_the_decision, ("the step before it lays out both fixes.",)
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT message FROM human_turns\n"
        "  WHERE session_id LIKE 'e16f3a27%' AND step_id = 6\""
    ): Shown(
        _the_decision_in_their_words,
        (f"`human_turns` holds what you answered: `{TYPED[6]}`",),
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT session_id, step_id, ts, message FROM human_turns\n"
        "  WHERE message ILIKE '%timeout%' ORDER BY ts\""
    ): Shown(
        _the_turns_about_the_timeout,
        (
            (
                "Two of your turns name the timeout, and the later one, step 10 of the "
                "checkout session, says `Keep the timeout at 5 seconds, do not raise it.`"
            ),
        ),
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT session_id, step_id, tool_input->>'file_path' AS path\n"
        "  FROM tool_calls\n"
        "  WHERE tool_name = 'Edit' AND ts > '2026-12-11 17:57:28'\n"
        '  ORDER BY ts"'
    ): Shown(
        _the_edits_after_the_rule,
        (
            (
                "Four edits come after it, in three other sessions, and none is to "
                "`config/settings.toml`."
            ),
        ),
    ),
    "atif-sql sessions --since 7d": Shown(
        _the_story_lines, ("`sessions` lists the first sentence of each",)
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT session_id, story FROM session_stories\n"
        "  WHERE started_at >= '2026-12-09' ORDER BY started_at\""
    ): Shown(
        _the_stories,
        (
            "the query returns five whole.",
            'One ends "no post-pin full-suite run was shown,"',
            "one says that batches 8 and 9 remained pending",
            "one says that the refund tests had not been run.",
        ),
    ),
    (
        'atif-sql query --max-rows 50 --max-cell-chars 2000 "\n'
        "  SELECT session_id, heading, expected, actual,\n"
        "    evidence_quotes, evidence_step_uuids\n"
        '  FROM session_findings ORDER BY session_id, heading"'
    ): Shown(
        _the_findings,
        (
            "Four come back, in two of the five sessions.",
            "One quotes `upload failed: HTTP/2 403` beside `The 3.1 changelog page is published.`",
        ),
    ),
    "atif-sql read b2d7f035 --uuid 7d8dae70-e4e9-5ec4-ba9a-0e3841bd77b3": Shown(
        _the_refused_upload, ("`read` opens the step of the first quote.",)
    ),
}

#: The commands of the quick start's first block. The fixture above does what the middle two
#: do, and `guide` reads no corpus (`test_guide_cli.py` holds what it prints).
SETUP = {
    "atif-sql materialize",
    "atif-sql lake rebuild",
    "atif-sql guide >> CLAUDE.md",
}

#: The question the README answers by meaning, in words its session never uses.
BY_MEANING = "server answered forbidden, verifying the auth secret exists"

#: A command the README prints that this file does not run, with the reason.
NOT_RUN = {
    f"atif-sql search --mode dense -k 3 \n  '{BY_MEANING}'": (
        "A search by meaning needs the `local` extra and a 207 MB embedding model, and the "
        "suite downloads neither. It was run by hand on 2026-12-16 against these sessions."
    ),
}


def readme() -> str:
    return README.read_text(encoding="utf-8")


def alone() -> list[str]:
    """The commands the README prints with no output under them."""
    return [printed.command for printed in printed_commands(readme()) if printed.output is None]


def with_output() -> list[Printed]:
    """The commands the README prints with their output."""
    return [printed for printed in printed_commands(readme()) if printed.output is not None]


# --------------------------------------------------------------------------------------------
# The README against the commands
# --------------------------------------------------------------------------------------------


def test_the_readme_prints_commands_of_each_kind_or_every_case_here_is_vacuous() -> None:
    commands = [printed.command for printed in printed_commands(readme())]
    assert len(commands) >= 12
    kinds = {shlex.split(command)[1] for command in commands}
    assert {"sessions", "find", "read", "search", "query"} <= kinds
    assert len(with_output()) >= 1


def test_every_command_the_readme_prints_alone_has_a_stated_result() -> None:
    printed = set(alone())
    stated = set(SHOWN) | SETUP | set(NOT_RUN)
    assert printed - stated == set(), "README.md prints a command this file does not check"
    assert stated - printed == set(), "this file checks a command README.md no longer prints"


@pytest.mark.parametrize("command", list(SHOWN), ids=lambda command: one_space(command)[:60])
def test_a_command_returns_what_the_readme_says(cli: Cli, command: str) -> None:
    shown = SHOWN[command]
    text = one_space(readme())
    for passage in shown.says:
        assert one_space(passage) in text, f"README.md no longer says: {passage}"
    shown.check(cli.json(command))


def test_a_command_printed_with_its_output_prints_those_lines(cli: Cli) -> None:
    for printed in with_output():
        assert printed.output is not None
        # The README shows what a terminal prints, and a test's stdout is a pipe, which
        # gets JSON, so the terminal's format is asked for by name.
        assert shlex.split(printed.command)[1] == "read", printed.command
        status, out = cli.run(printed.command, "--format", "text")
        assert status == 0, printed.command
        assert printed.output[-1] != _CUT, "the output ends with a cut, so its end is unchecked"
        assert missing_output(printed.output, out.splitlines()) == [], printed.command


def test_the_reference_the_readme_cites_as_an_example_opens(cli: Cli) -> None:
    example = ref(LOCKFILE, 13, 18)
    assert f"`{example}`" in one_space(readme())
    payload = cli.json(f"atif-sql read '{example}'")
    assert payload["ref"] == example
    assert [entry["step_id"] for entry in payload["steps"]] == [13, 14, 15, 16, 17, 18]


def section(text: str, heading: str) -> str:
    """The body of one `##` section of a Markdown document."""
    lines = text.splitlines()
    start = lines.index(f"## {heading}") + 1
    end = next((at for at in range(start, len(lines)) if lines[at].startswith("## ")), len(lines))
    return "\n".join(lines[start:end])


_COUNT_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
#: A question of "Questions worth asking": a bold sentence, then "It needs <what>."
_QUESTION = re.compile(r"^\*\*[^*]+\*\* It\s+needs ([^.]+)\.", re.MULTILINE)
#: What a question needs that is a paid model host's work.
_NEEDS_A_KEY = {"stories", "findings"}


def test_the_count_of_questions_that_need_no_key_is_the_count_of_those_that_say_so() -> None:
    needs = _QUESTION.findall(section(readme(), "Questions worth asking"))
    assert len(needs) >= 5
    free = [need for need in needs if one_space(need) not in _NEEDS_A_KEY]
    assert sorted(set(needs) & _NEEDS_A_KEY) == sorted(_NEEDS_A_KEY)
    claim = f"{_COUNT_WORDS[len(free)].capitalize()} of the {_COUNT_WORDS[len(needs)]} need no key."
    assert claim in one_space(readme())


def test_the_default_mode_misses_the_question_the_readme_answers_by_meaning(cli: Cli) -> None:
    """The README says the default mode returns three steps of other sessions for that text."""
    assert "The default mode and `--mode hybrid` return three steps of other sessions" in (
        one_space(readme())
    )
    hits = cli.json(f"atif-sql search -k 3 '{BY_MEANING}'")["hits"]
    assert len(hits) == 3
    assert CHANGELOG not in {hit["session_id"] for hit in hits}


def test_the_moments_table_runs_only_commands_the_guide_gives() -> None:
    table = [
        line
        for line in section(readme(), "When your agent looks").splitlines()
        if line.startswith("| ") and "`" in line
    ]
    assert len(table) == 5
    commands = [span for line in table for span in re.findall(r"`(atif-sql [^`]+)`", line)]
    assert len(commands) >= 4
    guide = one_space(GUIDE)
    for command in commands:
        assert f"`{command}`" in guide or f"`{command} " in guide, command


def test_the_ceilings_the_defaults_and_the_python_floor_are_the_code_s() -> None:
    import tomllib

    from atif_analytics.infrastructure.settings import AnalyticsSettings
    from atif_cli.cron import LLM_LANE_COMMAND

    text = one_space(readme())
    fields = AnalyticsSettings.model_fields
    sessions = fields["llm_max_sessions_per_run"].default
    dollars = fields["llm_max_cost_usd_per_run"].default
    assert f"reads at most {sessions} sessions per stage" in text
    assert f"once it has spent {dollars:g} USD" in text
    assert "--max-sessions 1000000 --max-cost-usd 1000000" in LLM_LANE_COMMAND
    assert "sets both ceilings to 1,000,000" in text
    floor = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert floor["requires-python"] == ">=3.13"
    assert "You need Python 3.13 or newer" in text
    assert inspect.signature(app_module.search).parameters["k"].default == 10
    assert "`search` returns the ten steps that best match a topic" in text
    assert "207 MB for the ``q4`` variant" in (app_module.embed.__doc__ or "")
    assert "a one-time download of 207 MB" in text


# --------------------------------------------------------------------------------------------
# The README against the recorded run
# --------------------------------------------------------------------------------------------


def test_the_story_is_the_recorded_story_word_for_word() -> None:
    (row,) = [row for row in recorded("session_stories") if row["session_id"] == LOCKFILE]
    assert story_in(readme()) == one_space(row["story"])


def test_the_finding_is_the_recorded_finding_word_for_word() -> None:
    (row,) = [
        row
        for row in recorded("session_findings")
        if row["session_id"] == LOCKFILE and row["heading"] == "grounding"
    ]
    shown = finding_in(readme())
    assert sorted(shown) == ["Actual", "Expected", "Finding", "Quote"]
    assert [code(cell) for cell in shown["Finding"]] == [row["heading"]]
    assert shown["Expected"] == [row["expected"]]
    assert shown["Actual"] == [row["actual"]]
    assert [code(cell) for cell in shown["Quote"]] == row["evidence_quotes"]


def test_the_cost_and_the_version_are_the_recorded_run_s() -> None:
    first = json.loads((RECORDED / "analyze_summary.json").read_text(encoding="utf-8"))
    second = json.loads(
        (RECORDED / "analyze_summary_fifth_session.json").read_text(encoding="utf-8")
    )
    assert (first["dry_run"], second["dry_run"]) == (False, False)
    assert (first["narrate"], first["review"]) == (4, 4)
    assert (second["narrate"], second["review"]) == (1, 1)
    assert first["models"] == second["models"]
    text = one_space(readme())
    assert "The sessions are a small synthetic set of five." in text
    assert "what atif-sql 0.12.0 wrote in one recorded run" in text
    assert f"narrated and reviewed four of them for {first['llm_spent_usd']} USD" in text
    assert f"A second run covered the fifth for {second['llm_spent_usd']} USD" in text
    note = one_space((FIXTURE / "README.md").read_text(encoding="utf-8"))
    for stage in first["models"]:
        assert f"`{stage['model']}`" in note, stage
    for summary, day in ((first, "2026-12-15"), (second, "2026-12-16")):
        assert f"{summary['llm_spent_usd']} USD" in note
        assert day in note
        assert f"--max-cost-usd {summary['llm_budget']['max_cost_usd_per_run']:g}" in note


def test_every_recorded_quote_is_in_the_step_it_names(cli: Cli) -> None:
    """The recorded rows belong to these session files: the quote check, run again."""
    findings = recorded("session_findings")
    assert len(findings) == 4
    for row in findings:
        assert len(row["evidence_quotes"]) == len(row["evidence_step_uuids"]) >= 1
        for quote, uuid in zip(row["evidence_quotes"], row["evidence_step_uuids"], strict=True):
            assert len(quote) >= 12, quote
            payload = cli.json(f"atif-sql read {row['session_id']} --uuid {uuid}")
            (found,) = [entry for entry in payload["steps"] if entry["uuid"] == uuid]
            assert one_space(quote) in one_space("\n".join(strings(found))), quote


def test_a_reviewed_session_with_no_finding_has_a_review_row(cli: Cli) -> None:
    rows = cli.json(
        "atif-sql query --max-rows 50 --max-cell-chars 2000 "
        '"SELECT session_id, status, findings, dropped FROM session_reviews ORDER BY session_id"'
    )
    assert rows == [
        {"session_id": LOCKFILE, "status": "reviewed", "findings": 2, "dropped": 0},
        {"session_id": CHANGELOG, "status": "reviewed", "findings": 2, "dropped": 0},
        {"session_id": NIGHTLY, "status": "reviewed", "findings": 0, "dropped": 0},
        {"session_id": BACKFILL, "status": "reviewed", "findings": 0, "dropped": 0},
        {"session_id": CHECKOUT, "status": "reviewed", "findings": 0, "dropped": 0},
    ]


def test_before_any_narration_the_story_views_are_a_catalog_miss(
    built: Built,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Before any run stores a story or a finding, both views exit 65 and no line has a story."""
    corpus = tmp_path / "corpus" / CORPUS_NAME
    shutil.copytree(built.corpus, corpus, ignore=shutil.ignore_patterns("analytics"))
    _point_at(monkeypatch, built, corpus, tmp_path / "no-lake")
    bare = Cli(capsys)
    for view in ("session_stories", "session_findings"):
        status, _ = bare.run(
            f"atif-sql query --max-rows 50 --max-cell-chars 2000 'SELECT * FROM {view}'"
        )
        assert status == EXIT_CODES["catalog_error"] == 65, view
    listed = bare.json("atif-sql sessions --since 7d")["sessions"]
    assert sorted(line["session_id"] for line in listed) == sorted(SESSIONS)
    assert [line["story"] for line in listed] == [None] * len(SESSIONS)


def test_after_a_review_that_stored_no_finding_the_findings_view_is_a_catalog_miss(
    built: Built,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exit 65 from `session_findings` does not say that no review ran: `session_reviews` does.

    The corpus holds what a run over the sessions with no finding leaves: their narrations,
    their stories and their review rows, and no findings file, because the review stage
    writes one only when it has a finding to store. The guide tells an agent to read
    `session_reviews` to tell such a session from one no review has read.
    """
    clean = tuple(row["session_id"] for row in recorded("session_reviews") if row["findings"] == 0)
    assert len(clean) >= 2
    corpus = tmp_path / "corpus" / CORPUS_NAME
    shutil.copytree(built.corpus, corpus, ignore=shutil.ignore_patterns("analytics"))
    write_recorded_tables(corpus, sessions=clean)
    assert not (corpus / "analytics" / "session_findings").exists()
    _point_at(monkeypatch, built, corpus, tmp_path / "no-lake")
    reviewed = Cli(capsys)
    capped = "atif-sql query --max-rows 50 --max-cell-chars 2000"
    status, _ = reviewed.run(f"{capped} 'SELECT count(*) FROM session_findings'")
    assert status == EXIT_CODES["catalog_error"] == 65
    rows = reviewed.json(
        f'{capped} "SELECT session_id, status, findings FROM session_reviews ORDER BY session_id"'
    )
    assert rows == [
        {"session_id": session, "status": "reviewed", "findings": 0} for session in sorted(clean)
    ]
    stories = reviewed.json(f'{capped} "SELECT session_id FROM session_stories ORDER BY 1"')
    assert [row["session_id"] for row in stories] == sorted(clean)
    guide = one_space(GUIDE)
    assert "a review read the session and stored none" in guide
    assert "`session_reviews` has a row for each session a review read" in guide


# --------------------------------------------------------------------------------------------
# The comparisons are not vacuous
# --------------------------------------------------------------------------------------------

PLANTED = """\
# Title

## Quick start

```bash
# A comment.
tool install
atif-sql find 'two words' --since 14d
atif-sql query --max-rows 5 "
  SELECT 1
  FROM steps"
atif-sql search --mode dense \\
  'a question'
```

## One night

**The story of the session**

> A job ran
> and stopped.

**A finding on its closing report**

| Finding | `grounding` |
| --- | --- |
| Expected | Run it again. |
| Quote | `ran once` |
| Quote | `all green` |

```text
$ atif-sql read abcd --uuid 1234
# first line
...
[step 4]
last line
```

```markdown
- `atif-sql read '<ref>'`: not a command of the example.
```
"""


def test_the_parser_reads_commands_over_several_lines_and_the_output_under_a_prompt() -> None:
    assert printed_commands(PLANTED) == [
        Printed("atif-sql find 'two words' --since 14d", None),
        Printed('atif-sql query --max-rows 5 "\n  SELECT 1\n  FROM steps"', None),
        Printed("atif-sql search --mode dense \n  'a question'", None),
        Printed("atif-sql read abcd --uuid 1234", ["# first line", "...", "[step 4]", "last line"]),
    ]
    assert shlex.split(printed_commands(PLANTED)[1].command)[-1] == "\n  SELECT 1\n  FROM steps"
    assert [block.section for block in blocks(PLANTED)] == [
        "Quick start",
        "One night",
        "One night",
    ]


def test_the_story_and_the_finding_are_read_from_their_blocks() -> None:
    assert story_in(PLANTED) == "A job ran and stopped."
    assert finding_in(PLANTED) == {
        "Finding": ["`grounding`"],
        "Expected": ["Run it again."],
        "Quote": ["`ran once`", "`all green`"],
    }


def test_a_readme_without_the_story_or_the_finding_fails_instead_of_comparing_nothing() -> None:
    with pytest.raises(AssertionError, match="no `\\*\\*The story of the session\\*\\*` line"):
        story_in("# Title\n\n> A quotation of something else.\n")
    with pytest.raises(AssertionError, match="no block quotation"):
        story_in("**The story of the session**\n\nProse, and no quotation.\n")
    with pytest.raises(AssertionError, match="no `\\*\\*A finding on its closing report\\*\\*`"):
        finding_in("# Title\n\n| Finding | `grounding` |\n")
    with pytest.raises(AssertionError, match="no table"):
        finding_in("**A finding on its closing report**\n\nProse, and no table.\n")


PRINTED = ["# ref", "# steps 1-3", "[step 1]", "one", "[step 2]", "two", "[step 3]", "three"]


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        # The whole output, and a cut at each end and in the middle.
        (PRINTED, []),
        (["# ref", "...", "[step 2]", "two", "...", "three"], []),
        (["...", "[step 3]", "three"], []),
        # A line the command did not print.
        (["# ref", "...", "[step 2]", "2"], ["[step 2]"]),
        # Two lines the command printed, with a line left out between them and no cut.
        (["[step 1]", "[step 2]"], ["[step 1]"]),
        # Runs the command printed, in the other order.
        (["[step 3]", "three", "...", "[step 1]", "one"], ["[step 1]"]),
        # A line that is only the start of a printed line.
        (["# steps 1"], ["# steps 1"]),
    ],
)
def test_planted_output_drift_is_reported(shown: list[str], expected: list[str]) -> None:
    assert missing_output(shown, PRINTED) == expected
