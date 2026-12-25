# SPDX-License-Identifier: Apache-2.0

"""The keys a store outside the corpus can hold, and each step's text, survive a session being converted again.

A corpus written by converter schema 20 holds each session as an ATIF v1
trajectory; schema 21 converts every session again and stores an ATIF v2
trajectories document. Between the two, programs and notes outside the corpus
keep keys they read from it: a step's number (``atif://<corpus>/<session>#3-7``
references, a narration window's ``first_step_id``), a step's primary uuid
(the embedding store, hybrid search, narration windows and review findings
key on ``source_uuids[0]``), a raw record's uuid (``read --uuid``), a tool
call's id, a subagent's id, a session event's sequence number.

STABLE means: every such key the stored v1 session returns, the v2 session
returns for the same thing, and a step both conversions make reads the same
text. This module holds that for every synthetic session of both agents (the
converter's fixtures, the conformance fixtures, and the sessions in which one
numbered step is several steps of the stored document and the rollouts that
write one response's usage record twice, ``several_part_sessions.py``):

1. the session is converted by the ATIF v1 use case and stored the way a
   schema 20 corpus holds it, and read through the loader's v1 ingestion
   path;
2. the same raw session goes through the real ``materialize`` pass (the ATIF
   v2 emitter) and is read through the same loader;
3. each key of the first read is looked up in the second.

A difference that cannot be removed is a row of :data:`EXCEPTIONS`, with its
reason; any difference outside that table fails, and so does a row of the
table that does not differ.

What is compared, per session (:class:`Held`):

``step``
    ``steps.step_id`` -> the step's ``source`` and primary uuid.
``text``
    ``steps.step_id`` -> ``steps.message``, for a step both reads return.
``record``
    every uuid of ``steps.source_uuids`` -> the step ``read --uuid`` answers with.
``embedding``
    the keys the embedding store reads from a lake (one per step).
``agent``
    ``steps.step_id`` -> ``agent_id`` (which subagent a step belongs to).
``call`` / ``result``
    ``tool_use_id`` -> the step that holds the call, and its tool; the step that
    holds its result.
``subagent``
    ``subagents.agent_id`` -> the call that spawned it and that call's step.
``event``
    ``session_events``: ``seq`` -> the record's uuid and type.

What the v2 read returns beyond the v1 read (a step for a record v1 made none
of, a call v1 dropped) is not a difference: no stored key points at it.
"""

from __future__ import annotations

import importlib
import json
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import duckdb
import pytest
import several_part_sessions as several
import zstandard

from atif_cli.converter_adapter import RealConverter
from atif_cli.read import STEP_BY_RESULT_UUID_SQL, STEP_BY_UUID_SQL
from atif_converter.application.convert_and_audit import convert_and_audit
from atif_converter.application.convert_codex import convert_codex_and_audit
from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
from atif_corpus.application.materialize import materialize
from atif_corpus.domain.agents import AgentSource
from atif_corpus.domain.source_layout import layout_for
from atif_corpus.infrastructure.source_archive import restore_session_sources
from atif_duck.infrastructure.lake import LakeCorpus, LakeLayout, corpus_agent, rebuild_lake
from atif_duck.infrastructure.lake_steps import LakeSteps, open_lake_steps, staged_step_texts
from atif_duck.infrastructure.registry import register

_REPO: Final = Path(__file__).resolve().parents[3]
_PACKAGES: Final = _REPO / "packages"
_CONFORMANCE: Final = _REPO / "conformance" / "fixtures"


def _test_module(package: str, name: str) -> Any:
    """A module of another package's tests tree, imported the way pytest imports it."""
    directory = str(_PACKAGES / package / "tests")
    if directory not in sys.path:
        sys.path.insert(0, directory)
    return importlib.import_module(name)


claude = _test_module("atif-converter", "v2_claude_code_fixtures")
codex = _test_module("atif-converter", "v2_codex_fixtures")

CLAUDE: Final = "claude"
CODEX: Final = "codex"

# --------------------------------------------------------------------------- the sessions


def _conformance_claude() -> dict[str, Path]:
    """Each conformance Claude Code session: its name -> its main transcript."""
    root = _CONFORMANCE / "claude-code" / "projects"
    return {f"conformance-{path.stem[-2:]}": path for path in sorted(root.glob("*/*.jsonl"))}


def _conformance_codex() -> dict[str, Path]:
    """Each conformance Codex session: its name -> its rollout."""
    root = _CONFORMANCE / "codex" / "sessions"
    return {
        f"conformance-{path.name.split('.')[0][-2:]}": path
        for path in sorted(root.glob("*/*/*/rollout-*"))
    }


_CONFORMANCE_SESSIONS: Final[dict[str, dict[str, Path]]] = {
    CLAUDE: _conformance_claude(),
    CODEX: _conformance_codex(),
}

#: The converter's fixtures and the shapes of ``several_part_sessions.py``.
_CLAUDE_SESSIONS: Final[dict[str, Any]] = {
    **claude.FIXTURES,
    **several.SESSIONS,
    **several.STRANDED_SESSIONS,
}
_CODEX_ROLLOUTS: Final[dict[str, Any]] = {
    **codex.ROLLOUTS,
    **several.ROLLOUTS,
    **several.REPEATED_USAGE,
    **several.STRANDED_ROLLOUTS,
}

SESSIONS: Final[list[tuple[str, str]]] = [
    *((CLAUDE, name) for name in _CLAUDE_SESSIONS),
    *((CLAUDE, name) for name in _CONFORMANCE_SESSIONS[CLAUDE]),
    *((CODEX, name) for name in _CODEX_ROLLOUTS),
    *((CODEX, name) for name in _CONFORMANCE_SESSIONS[CODEX]),
]


def _write_source(agent: str, name: str, base: Path) -> Path:
    """Write the named session's raw files under ``base``; the source root to materialize."""
    committed = _CONFORMANCE_SESSIONS[agent].get(name)
    if agent == CLAUDE:
        if committed is None:
            _CLAUDE_SESSIONS[name]().write(base)
            return base / "projects"
        project = base / "projects" / committed.parent.name
        project.mkdir(parents=True)
        shutil.copy(committed, project / committed.name)
        side = committed.with_suffix("")
        if side.is_dir():
            shutil.copytree(side, project / side.name)
        return base / "projects"
    if committed is None:
        codex.write_rollout(base / "sessions" / "2026" / "11" / "02", _CODEX_ROLLOUTS[name]())
        return base / "sessions"
    day = base / "sessions" / committed.relative_to(_CONFORMANCE / "codex" / "sessions").parent
    day.mkdir(parents=True)
    shutil.copy(committed, day / committed.name)
    return base / "sessions"


def _materialize(source_root: Path, corpus_root: Path, agent: AgentSource) -> str:
    """Convert the one session under ``source_root`` with the real pass; its session id."""
    report = materialize(
        source_root=source_root,
        corpus_root=corpus_root,
        converter=RealConverter(agent=agent.value),
        source_layout=layout_for(agent),
        materialized_at="2026-11-02T12:00:00Z",
        harbor_version="0.31.0",
        converter_version="test",
        converter_schema=CONVERTER_SCHEMA_VERSION,
        quiesce_seconds=0,
        workers=1,
    )
    assert report.failures == ()
    assert report.materialized_count == 1
    (session_dir,) = (corpus_root / "sessions").iterdir()
    return session_dir.name


def _compressed(text: str) -> bytes:
    return zstandard.ZstdCompressor(write_content_size=True).compress(text.encode("utf-8"))


def as_schema_20_stored_it(corpus: Path, session_id: str, agent: str) -> None:
    """Replace a stored session's document and sidecars with what converter schema 20 stored.

    That schema ran the ATIF v1 use case and stored its trajectory as
    ``trajectory.json.zst`` beside the ``edges.jsonl.zst`` and
    ``session_events.jsonl.zst`` the same conversion returned. The use case
    is run here on the session's own archived source.
    """
    session_dir = corpus / "sessions" / session_id
    restored = Path(tempfile.mkdtemp(prefix="schema-20-source-"))
    try:
        main = restore_session_sources(session_dir, restored)
        use_case = convert_and_audit if agent == CLAUDE else convert_codex_and_audit
        result, _report = use_case(main)
    finally:
        shutil.rmtree(restored, ignore_errors=True)
    (session_dir / "trajectory.atif.jsonl.zst").unlink()
    trajectory = json.dumps(result.trajectory, separators=(",", ":"), default=str) + "\n"
    (session_dir / "trajectory.json.zst").write_bytes(_compressed(trajectory))
    for name, lines in (
        ("edges.jsonl.zst", result.edges_lines),
        ("session_events.jsonl.zst", result.events_lines),
    ):
        path = session_dir / name
        if path.exists():
            path.chmod(0o644)
        path.write_bytes(_compressed("".join(f"{line}\n" for line in lines)))


# --------------------------------------------------------------------------- what a store holds


@dataclass(slots=True)
class Held:
    """The keys of one stored session that a store outside the corpus can hold."""

    #: ``step_id`` -> (``source``, primary uuid).
    step: dict[int, tuple[str, str | None]] = field(
        default_factory=dict[int, tuple[str, str | None]]
    )
    #: ``step_id`` -> ``message``.
    text: dict[int, str] = field(default_factory=dict[int, str])
    #: A raw record's uuid -> the step ``read --uuid`` answers with.
    record: dict[str, int] = field(default_factory=dict[str, int])
    #: The embedding store's keys, as a lake of the corpus gives them.
    embedding: set[str] = field(default_factory=set[str])
    #: ``step_id`` -> ``agent_id``.
    agent: dict[int, str | None] = field(default_factory=dict[int, str | None])
    #: ``tool_use_id`` -> each (step, tool name) of a call with that id.
    call: dict[str, set[tuple[int, str]]] = field(default_factory=dict[str, set[tuple[int, str]]])
    #: ``tool_use_id`` -> each step that holds a result with that id.
    result: dict[str, set[int]] = field(default_factory=dict[str, set[int]])
    #: ``subagents.agent_id`` -> (the spawning call, that call's step).
    subagent: dict[str, tuple[str | None, int | None]] = field(
        default_factory=dict[str, tuple[str | None, int | None]]
    )
    #: ``session_events.seq`` -> (the record's uuid, its type).
    event: dict[int, tuple[str | None, str]] = field(
        default_factory=dict[int, tuple[str | None, str]]
    )


def _staged(corpus: Path) -> duckdb.DuckDBPyConnection:
    """The views over a registration that stages the corpus's session itself (no lake)."""
    connection = duckdb.connect(":memory:")
    sources = register(connection, corpus, skip_vss=True)
    assert sources.unstaged_session_ids == ()
    return connection


def _step_of_record(connection: duckdb.DuckDBPyConnection, session_id: str, uuid: str) -> int:
    """The step ``read --uuid`` answers with (its two statements, in its order); -1 for none."""
    row = connection.execute(STEP_BY_UUID_SQL, [session_id, uuid]).fetchone()
    if row is None:
        row = connection.execute(STEP_BY_RESULT_UUID_SQL, [session_id, session_id, uuid]).fetchone()
    return -1 if row is None else int(row[0])


def _read(corpus: Path, session_id: str, lake_root: Path, records: set[str] | None = None) -> Held:
    """The keys one stored session returns; ``records`` are the uuids to look up (its own, if none)."""
    held = Held()
    connection = _staged(corpus)
    try:
        own: set[str] = set()
        for step_id, source, uuids, agent_id, message in connection.execute(
            "SELECT step_id, source, CAST(source_uuids AS VARCHAR[]), agent_id, message FROM steps"
        ).fetchall():
            held.step[step_id] = (source, uuids[0] if uuids else None)
            held.agent[step_id] = agent_id
            held.text[step_id] = message
            own.update(uuids or ())
        for uuid in sorted(own if records is None else records):
            held.record[uuid] = _step_of_record(connection, session_id, uuid)
        for tool_use_id, step_id, tool_name in connection.execute(
            "SELECT tool_use_id, step_id, tool_name FROM tool_calls"
        ).fetchall():
            held.call.setdefault(tool_use_id, set()).add((step_id, tool_name))
        for tool_use_id, step_id in connection.execute(
            "SELECT tool_use_id, step_id FROM tool_results WHERE tool_use_id IS NOT NULL"
        ).fetchall():
            held.result.setdefault(tool_use_id, set()).add(step_id)
        for agent_id, call_id, step_id in connection.execute(
            "SELECT agent_id, parent_tool_call_id, parent_step_id FROM subagents"
        ).fetchall():
            held.subagent[agent_id] = (call_id, step_id)
        for seq, uuid, event_type in connection.execute(
            "SELECT seq, uuid, event_type FROM session_events"
        ).fetchall():
            held.event[seq] = (uuid, event_type)
    finally:
        connection.close()
    held.embedding = _embedding_keys(corpus, lake_root)
    return held


def _embedding_keys(corpus: Path, lake_root: Path) -> set[str]:
    """The step keys the embedding store reads: from a lake of ``corpus``, and with none.

    The lake read lists every step's key; the read without a lake lists the
    steps that have text. Both are what ``embed`` keys a vector by.
    """
    layout = LakeLayout(lake_root)
    report = rebuild_lake(layout, [LakeCorpus(root=corpus, agent=corpus_agent(corpus))])
    assert not report.refused
    steps = open_lake_steps(layout, corpus)
    assert isinstance(steps, LakeSteps), steps
    with steps:
        keys = set(steps.step_keys())
    keys.update(uuid for uuid, _text in staged_step_texts(corpus, min_chars=1))
    return keys


type Difference = tuple[str, str, str, str]


def differences(v1: Held, v2: Held) -> set[Difference]:
    """Every key the v1 read holds that the v2 read does not return for the same thing.

    Each is ``(kind, key, what v1 returned, what v2 returned)``, all as text;
    ``-`` stands for a key the v2 read does not have. A member the v1 read
    left empty (a step with no record id, a subagent with no known call) is
    no key anyone holds, and is not compared. A step's text is compared
    where both reads return the step: a step the v2 read does not have is a
    ``step`` difference already.
    """
    found: set[Difference] = set()
    for kind in ("step", "record", "agent", "subagent", "event"):
        before: dict[Any, Any] = getattr(v1, kind)
        after: dict[Any, Any] = getattr(v2, kind)
        for key, value in before.items():
            now = after.get(key, "-")
            if not _same_keys(value, now):
                found.add((kind, str(key), _shown(value), _shown(now)))
    found.update(
        ("text", str(step_id), text, v2.text[step_id])
        for step_id, text in v1.text.items()
        if step_id in v2.text and v2.text[step_id] != text
    )
    for kind in ("call", "result"):
        listed: dict[str, set[Any]] = getattr(v1, kind)
        returned: dict[str, set[Any]] = getattr(v2, kind)
        for key, members in listed.items():
            now = returned.get(key, set())
            found.update(
                (kind, key, _shown(member), ", ".join(sorted(_shown(m) for m in now)) or "-")
                for member in members - now
            )
    found.update(("embedding", key, "kept", "-") for key in v1.embedding - v2.embedding)
    return found


def _same_keys(before: object, after: object) -> bool:
    if isinstance(before, tuple) and isinstance(after, tuple):
        pairs = zip(before, after, strict=True)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        return all(old is None or old == new for old, new in pairs)  # pyright: ignore[reportUnknownVariableType]
    return before is None or before == after


def _shown(value: object) -> str:
    if isinstance(value, tuple):
        return "/".join(str(member) for member in value)
    return str(value)


# --------------------------------------------------------------------------- the one table

#: Why a key differs, by reason id.
REASONS: Final[dict[str, str]] = {
    "compaction-is-a-system-step": (
        "ATIF v2 has a place for a compaction: the summary's step is a system step with "
        "`compaction` set, where the v1 conversion wrote the summary as a user step. Its "
        "number and its primary uuid are kept; only `source` reads differently."
    ),
    "injected-context-is-a-system-step": (
        "A Codex `role: user` message the harness wrote (the environment block, AGENTS.md) "
        "is a system step, so `human_turns` holds what a person typed. Its number and its "
        "primary uuid are kept; only `source` reads differently."
    ),
    "a-second-result-is-dropped": (
        "A call keeps its first result. The record of a second result for it (a repeat, or "
        "a forked subagent's copy of its parent's result under a new uuid) writes nothing, "
        "so its uuid is in no step; the v1 conversion listed it beside the first result's "
        "in the call's step. `read --uuid` with it finds no step."
    ),
    "a-record-of-two-steps": (
        "A user record that holds a tool result and text of its own belongs to two steps: "
        "the call's, through the result, and the step of its text. `read --uuid` answers "
        "with the step of the record's own text, which is the step keyed by it; over a v1 "
        "session it answered with the earlier of the two."
    ),
    "one-call-id-on-two-calls": (
        "A rollout that uses one `call_id` for two calls. The v1 conversion kept both calls "
        "under that one id and attributed the records of both to each of their steps, so the "
        "id, and the first call's record id, named two steps. Each call now has an id of its "
        "own (`<call_id>#2` for the second) and each record belongs to the one step that "
        "holds it. The shared id and the shared record id still name the first call's step."
    ),
    "a-forks-copied-step-is-its-parents": (
        "A Codex fork whose rollout holds a copy of its parent thread's records. The v1 "
        "conversion made steps of the copy as if the fork had taken them, so the parent's "
        "steps, calls and record ids were the fork's too. The copies are marked with the "
        "thread they come from (`original_trajectory_id`) and are rows of `atif_steps` only: "
        "the step-level relations hold a step once, in the session that took it. The fork's "
        "own steps keep their numbers, which start after the copy's."
    ),
    "the-image-marker-is-not-text": (
        "The v1 conversion ended the text of a prompt that carried an image with a line "
        "naming the image (`[image sha256:<digest> <media type> <size>]`). The image is the "
        "step's `images` entry and a row of the `images` view; the step's text is what was "
        "typed."
    ),
    "a-request-with-no-usage-shared-its-messages": (
        "A rollout in which no `token_count` event ends a response is one model request by "
        "the v1 conversion's count, and that conversion listed every assistant message of a "
        "request among the records of each of the request's steps, so `read --uuid` with a "
        "message of a later step answered with the request's first step. Each record belongs "
        "to the one step that holds it."
    ),
    "a-call-is-in-its-responses-step": (
        "A Codex message that is not the assistant's, written between a call and that call's "
        "output. The v1 conversion wrote the call as a step of its own after the message and "
        "stamped it with the call's earlier time, so read in time order the call's step is "
        "one number before the message. The call is an action of its response's step, which "
        "the message follows: the call, its result and their records are under that step's "
        "number, the message is the step after it, and one number the v1 conversion gave is "
        "stated by no step. No text and no call is lost."
    ),
    "loose-answers-on-two-paths-share-a-number": (
        "Two Claude Code assistant records with no `message.id` that continue from one "
        "record, the first still open (no stop reason) when the second is read. The first is "
        "a retry's trajectory, and the second states the first's number, as a record with no "
        "`message.id` does when it follows another. The step-level relations read both under "
        "that number, their texts joined by a blank line, and no step states the number the "
        "v1 conversion gave the second. No text is lost. Claude Code writes a `message.id` on "
        "every assistant record, and with one each answer keeps its own number."
    ),
}

_COMPACTION: Final = "compaction-is-a-system-step"
_INJECTED: Final = "injected-context-is-a-system-step"
_ONE_ID: Final = "one-call-id-on-two-calls"
_SECOND_RESULT: Final = "a-second-result-is-dropped"
_TWO_STEPS: Final = "a-record-of-two-steps"
_PARENTS: Final = "a-forks-copied-step-is-its-parents"
_IMAGE_MARKER: Final = "the-image-marker-is-not-text"
_SHARED_MESSAGES: Final = "a-request-with-no-usage-shared-its-messages"
_CALL_IN_RESPONSE: Final = "a-call-is-in-its-responses-step"
_LOOSE_ANSWERS: Final = "loose-answers-on-two-paths-share-a-number"

#: Every difference that stays: ``(agent, session)`` -> ``{difference: reason id}``.
EXCEPTIONS: Final[dict[tuple[str, str], dict[Difference, str]]] = {
    (CLAUDE, "compaction"): {("step", "3", "user/s1", "system/s1"): _COMPACTION},
    (CLAUDE, "copied_history"): {("record", "f_r0", "5", "-1"): _SECOND_RESULT},
    (CLAUDE, "orphan_result"): {("record", "r1_again", "2", "-1"): _SECOND_RESULT},
    (CLAUDE, "interrupted_parallel_call"): {("record", "r_a", "2", "3"): _TWO_STEPS},
    (CLAUDE, "note_beside_parallel_result"): {("record", "r_a", "2", "3"): _TWO_STEPS},
    (CLAUDE, "conformance-07"): {("record", "r-3b", "5", "-1"): _SECOND_RESULT},
    (CLAUDE, "conformance-13"): {("record", "fr-0", "8", "-1"): _SECOND_RESULT},
    (CLAUDE, "conformance-15"): {("record", "r-1", "2", "3"): _TWO_STEPS},
    (CLAUDE, "conformance-02"): {("step", "3", "user/u-2", "system/u-2"): _COMPACTION},
    (CLAUDE, "conformance-08"): {("step", "3", "user/u-2", "system/u-2"): _COMPACTION},
    (CLAUDE, "slash_command"): {("step", "5", "user/s1", "system/s1"): _COMPACTION},
    (CLAUDE, "images"): {
        (
            "text",
            "1",
            (
                "what is this?\n\n[image sha256:"
                "bec0a6d0ee7a1ed8744b4843f02c044833f2b45bd3443e9cb175400f82c100ac "
                "image/png 69 bytes]"
            ),
            "what is this?",
        ): _IMAGE_MARKER
    },
    (CLAUDE, "conformance-05"): {
        (
            "text",
            "1",
            (
                "Plan the work in this sketch, track it, and write the report.\n\n[image sha256:"
                "b1ff9c8ea3a780bad09b346c423d2d0e46815926879b18e841d928376a946640 "
                "image/png 69 bytes]"
            ),
            "Plan the work in this sketch, track it, and write the report.",
        ): _IMAGE_MARKER
    },
    (CLAUDE, "conformance-20"): {("step", "5", "user/u-2", "system/u-2"): _COMPACTION},
    (CODEX, "injected_context_and_empty_message"): {
        ("step", "1", "user/msg_0001", "system/msg_0001"): _INJECTED,
        ("step", "2", "user/msg_0002", "system/msg_0002"): _INJECTED,
    },
    (CODEX, "no_usage"): {
        ("record", "msg_0008", "2", "4"): _SHARED_MESSAGES,
        ("record", "msg_0010", "2", "4"): _SHARED_MESSAGES,
    },
    (CLAUDE, "answers_with_no_message_id_on_two_paths"): {
        ("step", "3", "agent/a2", "-"): _LOOSE_ANSWERS,
        ("record", "a2", "3", "2"): _LOOSE_ANSWERS,
        ("text", "2", "first try", "first try\n\nsecond try"): _LOOSE_ANSWERS,
        ("embedding", "a2", "kept", "-"): _LOOSE_ANSWERS,
    },
    (CODEX, "prompt_between_a_call_and_its_output"): {
        ("call", "call_1", "3/exec_command", "2/exec_command"): _CALL_IN_RESPONSE,
        ("result", "call_1", "3", "2"): _CALL_IN_RESPONSE,
        ("record", "fc_0003", "3", "2"): _CALL_IN_RESPONSE,
        ("record", "response_item:9", "3", "2"): _CALL_IN_RESPONSE,
        ("record", "msg_0004", "4", "3"): _CALL_IN_RESPONSE,
        ("step", "3", "agent/fc_0003", "user/msg_0004"): _CALL_IN_RESPONSE,
        ("step", "4", "user/msg_0004", "-"): _CALL_IN_RESPONSE,
        ("text", "3", "", "Check the second target as well."): _CALL_IN_RESPONSE,
        ("embedding", "fc_0003", "kept", "-"): _CALL_IN_RESPONSE,
    },
    (CODEX, "fork_with_copied_history"): {
        ("step", "1", "user/msg_0001", "-"): _PARENTS,
        ("step", "2", "agent/fc_0002", "-"): _PARENTS,
        ("step", "3", "agent/msg_0003", "-"): _PARENTS,
        ("record", "msg_0001", "1", "-1"): _PARENTS,
        ("record", "fc_0002", "2", "-1"): _PARENTS,
        ("record", "response_item:8", "2", "-1"): _PARENTS,
        ("record", "msg_0003", "3", "-1"): _PARENTS,
        ("embedding", "msg_0001", "kept", "-"): _PARENTS,
        ("embedding", "fc_0002", "kept", "-"): _PARENTS,
        ("embedding", "msg_0003", "kept", "-"): _PARENTS,
        ("call", "call_parent", "2/exec_command", "-"): _PARENTS,
        ("result", "call_parent", "2", "-"): _PARENTS,
    },
    (CODEX, "repeated_call_id"): {
        ("call", "call_a", "3/exec_command", "2/exec_command"): _ONE_ID,
        ("result", "call_a", "3", "2"): _ONE_ID,
        ("record", "fc_0003", "2", "3"): _ONE_ID,
        ("record", "response_item:L9", "2", "3"): _ONE_ID,
        ("step", "3", "agent/fc_0002", "agent/fc_0003"): _ONE_ID,
    },
    (CODEX, "conformance-10"): {
        ("step", "1", "user/msg_env_7", "system/msg_env_7"): _INJECTED,
        ("step", "2", "user/msg_goal_7", "system/msg_goal_7"): _INJECTED,
        ("step", "3", "user/msg_note_7", "system/msg_note_7"): _INJECTED,
        ("call", "call_list", "8/exec_command", "7/exec_command"): _ONE_ID,
        ("result", "call_list", "8", "7"): _ONE_ID,
        ("record", "fc_72", "7", "8"): _ONE_ID,
        ("record", "response_item:23", "7", "8"): _ONE_ID,
        ("step", "8", "agent/fc_71", "agent/fc_72"): _ONE_ID,
    },
}


def _both_reads(agent: str, name: str, base: Path) -> tuple[Held, Held]:
    source = AgentSource.CLAUDE_CODE if agent == CLAUDE else AgentSource.CODEX
    corpus_name = "projects" if agent == CLAUDE else "codex"
    new = base / "v2" / corpus_name
    session_id = _materialize(_write_source(agent, name, base / "source"), new, source)
    old = base / "v1" / corpus_name
    shutil.copytree(new, old)
    as_schema_20_stored_it(old, session_id, agent)

    v1 = _read(old, session_id, base / "lake-v1")
    v2 = _read(new, session_id, base / "lake-v2", records=set(v1.record))
    return v1, v2


@pytest.mark.parametrize(("agent", "name"), SESSIONS, ids=[f"{a}-{n}" for a, n in SESSIONS])
def test_a_session_converted_again_keeps_every_key_a_store_holds(
    tmp_path: Path, agent: str, name: str
) -> None:
    v1, v2 = _both_reads(agent, name, tmp_path)
    assert v1.step, "the v1 read has steps"
    found = differences(v1, v2)
    allowed = EXCEPTIONS.get((agent, name), {})
    unnamed = "\n".join(repr(row) for row in sorted(found - set(allowed)))
    assert not unnamed, f"keys changed that the table does not name:\n{unnamed}"
    gone = "\n".join(repr(row) for row in sorted(set(allowed) - found))
    assert not gone, f"the table names differences that are gone:\n{gone}"


def test_a_step_the_v1_conversion_never_made_is_outside_the_step_level_relations(
    tmp_path: Path,
) -> None:
    """An API error is a step of the document; no ``step_id`` moves for it."""
    corpus = tmp_path / "projects"
    session_id = _materialize(
        _write_source(CLAUDE, "api_error", tmp_path / "source"), corpus, AgentSource.CLAUDE_CODE
    )
    connection = _staged(corpus)
    try:
        listed = connection.execute("SELECT step_id, source FROM steps ORDER BY step_id").fetchall()
        outside = connection.execute(
            "SELECT source, error.message FROM atif_steps WHERE source = 'system'"
        ).fetchall()
        in_document = connection.execute(
            "SELECT count(*) FROM atif_steps WHERE original_trajectory_id IS NULL"
        ).fetchall()
        events = connection.execute(
            "SELECT count(*) FROM session_events WHERE subtype = 'api_error'"
        ).fetchall()
    finally:
        connection.close()
    assert [step_id for step_id, _source in listed] == list(range(1, len(listed) + 1))
    assert "system" not in {source for _step_id, source in listed}
    assert outside == [("system", "Overloaded")]
    assert in_document == [(len(listed) + 1,)]
    assert events == [(1,)]
    assert session_id == claude.SESSION_ID


def test_a_forks_own_steps_keep_the_numbers_that_follow_its_copied_ones(tmp_path: Path) -> None:
    """The copy's numbers are not handed to the fork's own steps."""
    v1, v2 = _both_reads(CODEX, "fork_with_copied_history", tmp_path)
    copied = {1, 2, 3}
    assert copied < set(v1.step)
    own = set(v1.step) - copied
    assert set(v2.step) == own
    assert {number: v2.step[number] for number in own} == {
        number: v1.step[number] for number in own
    }


def test_the_steps_only_the_v2_document_holds_take_no_number(tmp_path: Path) -> None:
    """A response with no items, a stream error and a compaction are steps of the document alone."""
    corpus = tmp_path / "codex"
    source = _write_source(CODEX, "response_without_items", tmp_path / "source")
    _materialize(source, corpus, AgentSource.CODEX)
    numbered = "json_extract(extensions, '$.\"io.github.laithalsaadoon.atif-sql\".session_step_id')"
    connection = _staged(corpus)
    try:
        listed = connection.execute(
            "SELECT step_id, source, prompt_tokens FROM steps ORDER BY step_id"
        ).fetchall()
        outside = connection.execute(
            "SELECT source, compaction IS NOT NULL, error IS NOT NULL, metrics.input_tokens "
            f"FROM atif_steps WHERE {numbered} IS NULL ORDER BY start_time, step_id"
        ).fetchall()
        tokens = connection.execute("SELECT sum(metrics.input_tokens) FROM atif_steps").fetchall()
    finally:
        connection.close()
    assert listed == [(1, "user", None), (2, "user", None), (3, "agent", 1100)]
    assert outside == [
        ("agent", False, False, 1000),
        ("system", False, True, None),
        ("system", True, False, None),
    ]
    assert tokens == [(2100,)]


def test_every_exception_states_a_reason() -> None:
    known = set(SESSIONS)
    for session, rows in EXCEPTIONS.items():
        assert session in known, session
        for difference, reason in rows.items():
            assert reason in REASONS, (session, difference)
