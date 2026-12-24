# SPDX-License-Identifier: Apache-2.0

"""No text of a stored session is left out of the step-level relations.

``steps.message`` is what ``read`` prints, what ``search`` ranks and what
``embed`` sends to a model. The converter numbers a session's steps by the
rule the ATIF v1 conversion followed and ends a step of the document where a
model call ends, so one numbered step can be several steps of the stored
document that state the same number (``several_part_sessions.py`` has the
shapes). The first of them is the row; the text, the records and the token
counts of the later ones are read through it.

Held here, each through the REAL ``materialize`` pass:

* THE INVARIANT, in two halves, both read straight from the stored document.
  NO STEP IS OUTSIDE THE NUMBERED LIST BY ACCIDENT: every step that is not a
  copy and holds text or an action states its number, unless it is one of
  the kinds the converter documents as a row of ``atif_steps`` alone
  (:func:`documented_outside`: a ``system`` step that is an error or a
  compaction, a Claude Code result that names neither a call nor a tool, the
  calls and results only a Claude Code record with a repeated ``uuid``
  holds, a Codex response that is only calls no output answers).
  EVERY NUMBERED STEP IS WHOLE IN THE RELATIONS: the text of the steps that
  state a number, joined per number in session order, is the ``message`` of
  that number's row, the token counts summed per number are the row's, every
  action of those steps is a ``tool_calls`` row of that number and every
  output a ``tool_results`` row of it. On both read paths (a registration
  that stages the session itself, and a lake), with the rows ``embed`` reads
  holding the same text. Over the shapes that write a step as several, over
  every fixture of both agents, and over fixtures Hypothesis reorders,
  re-parents and cuts.
* THROUGH THE CLI. A session stored as an earlier schema stored it and then
  converted again: ``read`` prints each answer, ``search`` finds a word of
  each, ``human_turns`` holds what was typed, every record of the step joins
  ``messages``, and ``lake verify`` is clean.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import duckdb
import pytest
import several_part_sessions as several
import zstandard
from hypothesis import HealthCheck, assume, given, settings as hyp_settings, strategies as st
from test_key_stability import as_schema_20_stored_it

from atif_cli.app import materialize as materialize_command, query, search
from atif_cli.converter_adapter import RealConverter
from atif_cli.lake import rebuild, verify
from atif_cli.output import OutputFormat
from atif_cli.read import ReadFormat, read
from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
from atif_corpus.application.materialize import materialize
from atif_corpus.domain.agents import AgentSource
from atif_corpus.domain.source_layout import layout_for
from atif_duck.infrastructure.lake import (
    LakeCorpus,
    LakeLayout,
    LakeReader,
    attach_lake_for_query,
    corpus_agent,
    rebuild_lake,
)
from atif_duck.infrastructure.lake_steps import LakeSteps, open_lake_steps, staged_step_texts
from atif_duck.infrastructure.registry import register

claude = several.claude
codex = several.codex

CLAUDE: Final = "claude"
CODEX: Final = "codex"
_NAMESPACE: Final = "io.github.laithalsaadoon.atif-sql"
_BLANK_LINE: Final = "\n\n"

#: ``step_id -> (message, prompt_tokens, completion_tokens)``.
type StepFacts = dict[int, tuple[str, int | None, int | None]]
#: ``(step_id, tool_use_id)`` of each call, or of each result.
type ActionKeys = set[tuple[int, str]]
#: The action name the Claude Code emitter gives a result that names neither a call nor a tool.
_UNNAMED_RESULT: Final = "tool_output"
#: ``trajectory.agent.name`` of a Codex rollout's document.
_CODEX_AGENT: Final = "codex"
#: How the Claude Code emitter ends the event id of a record whose ``uuid`` or response another holds.
_COPY_EVENT: Final = "#copy"

# --------------------------------------------------------------------------- the stored document


def _converted(source_root: Path, corpus: Path, agent: AgentSource) -> bool:
    """Convert the one session under ``source_root`` with the real pass; whether it was stored."""
    report = materialize(
        source_root=source_root,
        corpus_root=corpus,
        converter=RealConverter(agent=agent.value),
        source_layout=layout_for(agent),
        materialized_at="2026-11-02T12:00:00Z",
        harbor_version="0.31.0",
        converter_version="test",
        converter_schema=CONVERTER_SCHEMA_VERSION,
        quiesce_seconds=0,
        workers=1,
    )
    return report.failures == () and report.materialized_count == 1


def _corpus(agent: str, session: Any, base: Path) -> Path | None:
    """A corpus holding ``session`` (a Claude Code session or a rollout's records), if it converts."""
    if agent == CLAUDE:
        session.write(base / "source")
        corpus = base / "projects"
        stored = _converted(base / "source" / "projects", corpus, AgentSource.CLAUDE_CODE)
    else:
        codex.write_rollout(base / "sessions" / "2026" / "11" / "02", session)
        corpus = base / "codex"
        stored = _converted(base / "sessions", corpus, AgentSource.CODEX)
    return corpus if stored else None


def _records(corpus: Path) -> list[dict[str, Any]]:
    """The records of the one stored document of ``corpus``."""
    (document,) = (corpus / "sessions").glob("*/trajectory.atif.jsonl.zst")
    with document.open("rb") as handle, zstandard.ZstdDecompressor().stream_reader(handle) as raw:
        text = raw.read().decode("utf-8")
    return [json.loads(line) for line in text.split("\n") if line]


def _own_text(step: dict[str, Any]) -> str:
    parts: list[str] = [
        str(part["text"])
        for part in step.get("content") or ()
        if part.get("type", "text") == "text" and isinstance(part.get("text"), str)
    ]
    return _BLANK_LINE.join(parts)


def _summed(steps: list[dict[str, Any]], name: str) -> int | None:
    counts = [step["metrics"][name] for step in steps if name in (step.get("metrics") or {})]
    return sum(counts) if counts else None


def _ours(holder: dict[str, Any]) -> dict[str, Any]:
    """What the converter wrote under its namespace on a step or an action."""
    return (holder.get("extensions") or {}).get(_NAMESPACE) or {}


def _own_steps(corpus: Path) -> list[dict[str, Any]]:
    """The steps of the stored document that are not copies of another trajectory's."""
    steps = [record["step"] for record in _records(corpus) if record["type"] == "step"]
    return [step for step in steps if step.get("original_trajectory_id") is None]


def _agent_name(corpus: Path) -> str:
    """The agent the stored document's trajectories name."""
    records = [record for record in _records(corpus) if record["type"] == "trajectory"]
    (name,) = {record["trajectory"]["agent"]["name"] for record in records}
    return str(name)


def _of_a_repeated_record(event_id: str) -> bool:
    """Whether an event id is one the Claude Code emitter gives a record whose ``uuid`` was read before.

    The assistant record of a repeated ``uuid`` or of another trajectory's
    response writes ``<uuid>#copy``, and any event whose id its trajectory
    has already used gets ``~`` appended.
    """
    return event_id.endswith(("~", _COPY_EVENT))


def _no_output(action: dict[str, Any]) -> bool:
    return "end_time" not in action and not action.get("output")


def documented_outside(step: dict[str, Any], agent: str, unanswered: frozenset[str]) -> bool:
    """Whether a step that states no number is a kind the converter documents as outside the numbered list.

    The ATIF v1 conversion made no step of these, so they take no number and
    are rows of ``atif_steps`` alone: a ``system`` step that is an error (an
    API error, a Codex ``error`` event) or a compaction; the agent step the
    Claude Code emitter makes of a result that names neither a call nor a
    tool, or of the calls and results only a record with a repeated ``uuid``
    holds (:func:`_of_a_repeated_record`); and a Codex response that holds
    no text and only calls no output answers, a script's own calls with it
    (``unanswered`` names every call of the document with no output). Any
    other step with text or an action and no number has dropped out of
    ``steps``, ``tool_calls`` and ``tool_results``.
    """
    if step["source"] == "system":
        return "error" in step or "compaction" in step
    actions = step.get("actions") or []
    if step["source"] != "agent" or _own_text(step) or not actions:
        return False
    if agent == _CODEX_AGENT:
        return all(
            _no_output(action) or action.get("parent_action_id") in unanswered for action in actions
        )
    repeated = any(_of_a_repeated_record(event_id) for event_id in step["event_ids"])
    return all(
        repeated
        or (action.get("name") == _UNNAMED_RESULT and _ours(action).get("orphan_result") is True)
        for action in actions
    )


def left_out_steps(corpus: Path) -> list[str]:
    """Each step of the stored document that holds text or an action, states no number and may not."""
    agent = _agent_name(corpus)
    steps = _own_steps(corpus)
    unanswered = frozenset(
        action["action_id"]
        for step in steps
        for action in step.get("actions") or []
        if _no_output(action)
    )
    return [
        f"step {step['step_id']} ({step['source']}): {_own_text(step)[:60]!r}, "
        f"actions {[action['action_id'] for action in step.get('actions') or []]}, "
        f"marks {sorted(_ours(step))}"
        for step in steps
        if _ours(step).get("session_step_id") is None
        and (_own_text(step) or step.get("actions"))
        and not documented_outside(step, agent, unanswered)
    ]


def stored_actions(corpus: Path) -> tuple[ActionKeys, ActionKeys]:
    """``(calls, results)`` of the numbered steps of the stored document, read without the loader.

    Every action of a step that states a number is a call of that number,
    and one with an output is a result of it too.
    """
    calls: ActionKeys = set()
    results: ActionKeys = set()
    for step in _own_steps(corpus):
        number = _ours(step).get("session_step_id")
        if number is None:
            continue
        for action in step.get("actions") or []:
            calls.add((number, action["action_id"]))
            if action.get("output"):
                results.add((number, action["action_id"]))
    return calls, results


def stored_steps(corpus: Path) -> StepFacts:
    """What the stored document says of each numbered step, read without the loader.

    The steps that are not copies are grouped by the number they state and
    taken in session order (by start, then the document's trajectory order,
    then ``step_id``). A number's text is its steps' texts, joined by one
    blank line where both sides have text; its token counts are its steps'
    summed.
    """
    order: dict[str, int] = {}
    grouped: dict[int, list[tuple[tuple[datetime, int, int], dict[str, Any]]]] = {}
    for record in _records(corpus):
        if record["type"] not in {"trajectory", "step"}:
            continue
        position = order.setdefault(record["trajectory_id"], len(order))
        step = record.get("step")
        if step is None or step.get("original_trajectory_id") is not None:
            continue
        number = _ours(step).get("session_step_id")
        if number is not None:
            when = datetime.fromisoformat(step["start_time"])
            grouped.setdefault(number, []).append(((when, position, step["step_id"]), step))
    facts: StepFacts = {}
    for number, members in grouped.items():
        steps = [step for _key, step in sorted(members, key=lambda member: member[0])]
        texts = [
            text.removeprefix(_BLANK_LINE) if index else text
            for index, text in enumerate(map(_own_text, steps))
        ]
        facts[number] = (
            _BLANK_LINE.join(text for text in texts if text),
            _summed(steps, "input_tokens"),
            _summed(steps, "output_tokens"),
        )
    return facts


# --------------------------------------------------------------------------- the two read paths

_STEP_FACTS: Final = "SELECT step_id, message, prompt_tokens, completion_tokens FROM steps"
_CALL_KEYS: Final = "SELECT step_id, tool_use_id FROM tool_calls"
_RESULT_KEYS: Final = "SELECT step_id, tool_use_id FROM tool_results"

#: What one read path returns: the ``steps`` rows, the calls and the results.
type Read = tuple[StepFacts, ActionKeys, ActionKeys]


def _view(connection: duckdb.DuckDBPyConnection) -> Read:
    try:
        rows = connection.execute(_STEP_FACTS).fetchall()
        calls = connection.execute(_CALL_KEYS).fetchall()
        results = connection.execute(_RESULT_KEYS).fetchall()
    finally:
        connection.close()
    facts: StepFacts = {
        step_id: (message, prompt, completion) for step_id, message, prompt, completion in rows
    }
    call_keys: ActionKeys = {(step_id, call_id) for step_id, call_id in calls}
    result_keys: ActionKeys = {(step_id, call_id) for step_id, call_id in results}
    return facts, call_keys, result_keys


def staged(corpus: Path) -> Read:
    """The relations of a registration that stages the corpus's session itself (no lake)."""
    connection = duckdb.connect(":memory:")
    sources = register(connection, corpus, skip_vss=True)
    assert sources.unstaged_session_ids == ()
    assert not sources.from_lake
    return _view(connection)


def staged_steps(corpus: Path) -> StepFacts:
    """The ``steps`` rows of a registration that stages the corpus's session itself (no lake)."""
    return staged(corpus)[0]


def laked(corpus: Path, layout: LakeLayout) -> Read:
    """The relations of a lake loaded from the corpus."""
    report = rebuild_lake(layout, [LakeCorpus(root=corpus, agent=corpus_agent(corpus))])
    assert not report.refused
    connection = duckdb.connect(":memory:")
    reader = attach_lake_for_query(connection, layout, corpus_root=corpus, all_corpora=False)
    assert isinstance(reader, LakeReader), reader
    assert register(connection, corpus, lake=reader, skip_vss=True).from_lake
    return _view(connection)


def assert_the_relations_hold_the_document(corpus: Path, read: Read) -> StepFacts:
    """No step is left out of the numbered list, and one read path returns every numbered step whole."""
    assert left_out_steps(corpus) == []
    stored = stored_steps(corpus)
    if not stored:
        # None of the document's steps states a number (a session that is one result with no
        # call, say): the loader numbers such a document itself, as it does any producer's.
        return stored
    facts, calls, results = read
    assert facts == stored
    stored_calls, stored_results = stored_actions(corpus)
    assert calls == stored_calls
    assert stored_results <= results <= stored_calls
    return stored


def assert_no_text_is_left_out(corpus: Path, lake_root: Path) -> StepFacts:
    """Both read paths, and both readers of the text ``embed`` sends, hold what the document holds."""
    stored = assert_the_relations_hold_the_document(corpus, staged(corpus))
    assert stored, "a converted session states its steps' numbers"
    layout = LakeLayout(lake_root)
    assert_the_relations_hold_the_document(corpus, laked(corpus, layout))
    texts = sorted(text for text, _prompt, _completion in stored.values() if text)
    assert sorted(text for _uuid, text in staged_step_texts(corpus, min_chars=1)) == texts
    steps = open_lake_steps(layout, corpus)
    assert isinstance(steps, LakeSteps), steps
    with steps:
        embedded = [text for _uuid, text in steps.step_texts(min_chars=1, since_snapshot=None)]
    assert sorted(embedded) == texts
    return stored


# --------------------------------------------------------------------------- the invariant

SEVERAL: Final[list[tuple[str, str]]] = [
    *((CODEX, name) for name in several.ROLLOUTS),
    *((CLAUDE, name) for name in several.SESSIONS),
]
FIXTURES: Final[list[tuple[str, str]]] = [
    *((CLAUDE, name) for name in claude.FIXTURES),
    *((CODEX, name) for name in codex.ROLLOUTS),
    *((CODEX, name) for name in several.REPEATED_USAGE),
]
_SESSIONS: Final[dict[str, dict[str, Any]]] = {
    CLAUDE: {**claude.FIXTURES, **several.SESSIONS},
    CODEX: {**codex.ROLLOUTS, **several.ROLLOUTS, **several.REPEATED_USAGE},
}


@pytest.mark.parametrize(("agent", "name"), SEVERAL, ids=[f"{a}-{n}" for a, n in SEVERAL])
def test_a_step_written_as_several_steps_keeps_every_parts_text(
    tmp_path: Path, agent: str, name: str
) -> None:
    corpus = _corpus(agent, _SESSIONS[agent][name](), tmp_path)
    assert corpus is not None
    stored = assert_no_text_is_left_out(corpus, tmp_path / "lake")
    document_steps = sum(
        1
        for record in _records(corpus)
        if record["type"] == "step" and "original_trajectory_id" not in record["step"]
    )
    assert len(stored) < document_steps, "the shape writes one numbered step as several"


def test_each_answer_of_a_rollout_with_no_usage_is_in_its_step(tmp_path: Path) -> None:
    corpus = _corpus(CODEX, several.no_usage(), tmp_path)
    assert corpus is not None
    assert {number: text for number, (text, _p, _c) in staged_steps(corpus).items()} == {
        1: "Question 1.",
        2: f"Looking into question 1.\n\n{several.FIRST_ANSWER}",
        3: "Question 2.",
        4: f"Looking into question 2.\n\n{several.SECOND_ANSWER}",
    }


def test_usage_that_ends_a_turn_is_counted_on_the_turns_step(tmp_path: Path) -> None:
    corpus = _corpus(CODEX, several.usage_at_the_end_of_a_turn(), tmp_path)
    assert corpus is not None
    assert staged_steps(corpus)[2] == (
        f"Looking into question 1.\n\n{several.FIRST_ANSWER}",
        1300,
        12,
    )


def test_a_response_on_two_paths_reads_as_its_paragraphs(tmp_path: Path) -> None:
    corpus = _corpus(CLAUDE, several.response_on_two_paths(), tmp_path)
    assert corpus is not None
    assert staged_steps(corpus)[2] == ("first try\n\nfirst try again", 130, 5)


@pytest.mark.parametrize(("agent", "name"), FIXTURES, ids=[f"{a}-{n}" for a, n in FIXTURES])
def test_every_fixture_keeps_every_steps_text(tmp_path: Path, agent: str, name: str) -> None:
    corpus = _corpus(agent, _SESSIONS[agent][name](), tmp_path)
    assert corpus is not None
    assert_no_text_is_left_out(corpus, tmp_path / "lake")


# --------------------------------------------------------------------------- mutated fixtures

_PROPERTY: Final = hyp_settings(
    max_examples=30,
    deadline=None,
    derandomize=True,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.filter_too_much,
    ],
)

_CLAUDE_CHANGES: Final = ("swap", "drop", "reparent", "same_response", "resend")
_CODEX_CHANGES: Final = ("swap", "drop", "drop_usage", "drop_every_usage", "again")


def _is_usage(record: dict[str, Any]) -> bool:
    """A record that ends a Codex response: a usage record or a ``token_count`` event."""
    payload: dict[str, Any] = record.get("payload") or {}
    kinds = {record.get("type"), payload.get("type")}
    return "token_usage_record" in kinds or "token_count" in kinds


@st.composite
def changed_claude_sessions(draw: st.DrawFn) -> Any:
    """A Claude Code fixture with records swapped, dropped, re-parented, merged into one response or sent again."""
    session = copy.deepcopy(_SESSIONS[CLAUDE][draw(st.sampled_from(sorted(_SESSIONS[CLAUDE])))]())
    files = [session.main, *session.side.values()]
    for _ in range(draw(st.integers(min_value=1, max_value=3))):
        records = files[draw(st.integers(min_value=0, max_value=len(files) - 1))]
        change = draw(st.sampled_from(_CLAUDE_CHANGES))
        assistant = [record for record in records if record.get("type") == "assistant"]
        if change == "resend" and assistant:
            # A part of a response is written again at the end, beside the first: a sibling path.
            again = copy.deepcopy(draw(st.sampled_from(assistant)))
            again["uuid"] = f"{again['uuid']}-again"
            if "timestamp" in records[-1]:
                again["timestamp"] = records[-1]["timestamp"]
            records.append(again)
            continue
        if change == "same_response":
            # Two assistant records, anywhere in the transcript, become one response.
            records = assistant
        if not records or change == "resend":
            continue
        index = st.integers(min_value=0, max_value=len(records) - 1)
        first, second = draw(index), draw(index)
        if change == "swap":
            records[first], records[second] = records[second], records[first]
        elif change == "drop":
            del records[first]
        elif change == "reparent":
            records[first]["parentUuid"] = records[second].get("uuid")
        else:
            records[first]["message"]["id"] = records[second]["message"]["id"]
    return session


@st.composite
def changed_codex_rollouts(draw: st.DrawFn) -> list[dict[str, Any]]:
    """A Codex fixture with records swapped, dropped or written again, its usage records among them."""
    records = copy.deepcopy(_SESSIONS[CODEX][draw(st.sampled_from(sorted(_SESSIONS[CODEX])))]())
    for _ in range(draw(st.integers(min_value=1, max_value=3))):
        change = draw(st.sampled_from(_CODEX_CHANGES))
        if change == "drop_every_usage":
            records = [record for record in records if not _is_usage(record)]
            continue
        index = st.integers(min_value=1, max_value=len(records) - 1)
        first, second = draw(index), draw(index)
        if change == "swap":
            records[first], records[second] = records[second], records[first]
        elif change == "again":
            # A record is written a second time, anywhere after the session's first record.
            records.insert(second, copy.deepcopy(records[first]))
        elif change == "drop" or _is_usage(records[first]):
            del records[first]
    return records


@_PROPERTY
@given(session=changed_claude_sessions())
def test_a_changed_claude_code_session_keeps_every_steps_text(session: Any) -> None:
    with tempfile.TemporaryDirectory() as directory:
        corpus = _corpus(CLAUDE, session, Path(directory))
        assume(corpus is not None)
        assert corpus is not None
        assert_the_relations_hold_the_document(corpus, staged(corpus))


@_PROPERTY
@given(records=changed_codex_rollouts())
def test_a_changed_codex_rollout_keeps_every_steps_text(records: list[dict[str, Any]]) -> None:
    with tempfile.TemporaryDirectory() as directory:
        corpus = _corpus(CODEX, records, Path(directory))
        assume(corpus is not None)
        assert corpus is not None
        assert_the_relations_hold_the_document(corpus, staged(corpus))


# --------------------------------------------------------------------------- through the CLI


def _quiet(call: Any, *arguments: Any, **flags: Any) -> None:
    with contextlib.redirect_stdout(io.StringIO()):
        call(*arguments, **flags)


def _json(capsys: pytest.CaptureFixture[str], call: Any, *arguments: Any, **flags: Any) -> Any:
    capsys.readouterr()
    call(*arguments, **flags)
    return json.loads(capsys.readouterr().out)


@pytest.mark.integration
class TestAfterASessionIsConvertedAgain:
    """A rollout with no usage, stored by an earlier schema, then converted again by this one."""

    @pytest.fixture
    def corpus(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> Path:
        for name in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT"):
            monkeypatch.delenv(name, raising=False)
        source = tmp_path / "sessions"
        codex.write_rollout(source / "2026" / "11" / "02", several.no_usage())
        corpus = tmp_path / "codex"

        def convert() -> Any:
            return _json(
                capsys,
                materialize_command,
                agent="codex",
                source_root=source,
                corpus_root=corpus,
                quiesce_seconds=0,
                fmt=OutputFormat.JSON,
            )

        assert convert()["materialized"] == 1
        session_dir = corpus / "sessions" / codex.SESSION_ID
        as_schema_20_stored_it(corpus, codex.SESSION_ID, CODEX)
        meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
        meta["converter_schema"] = CONVERTER_SCHEMA_VERSION - 1
        (session_dir / "meta.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")
        _quiet(rebuild, corpus_root=[corpus], fmt=OutputFormat.JSON)
        before = self._read(capsys, corpus, lake=True)
        assert several.FIRST_ANSWER in before
        assert several.SECOND_ANSWER in before

        report = convert()
        assert (report["materialized"], report["failed"]) == (1, 0)
        assert (session_dir / "trajectory.atif.jsonl.zst").exists()
        assert not (session_dir / "trajectory.json.zst").exists()
        return corpus

    @staticmethod
    def _read(capsys: pytest.CaptureFixture[str], corpus: Path, *, lake: bool) -> str:
        capsys.readouterr()
        read(codex.SESSION_ID, corpus_root=corpus, lake=lake, fmt=ReadFormat.TEXT)
        return capsys.readouterr().out

    @pytest.mark.parametrize("lake", [True, False], ids=["lake", "per-session"])
    def test_read_prints_each_answer(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], lake: bool
    ) -> None:
        printed = self._read(capsys, corpus, lake=lake)
        assert several.FIRST_ANSWER in printed
        assert several.SECOND_ANSWER in printed

    @pytest.mark.parametrize("lake", [True, False], ids=["lake", "per-session"])
    def test_search_finds_a_word_of_each_answer(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], lake: bool
    ) -> None:
        for word, step_id in (("zebra", 2), ("quokka", 4)):
            answer = _json(
                capsys, search, word, corpus_root=corpus, lake=lake, fmt=OutputFormat.JSON
            )
            assert [(hit["session_id"], hit["step_id"]) for hit in answer["hits"]] == [
                (codex.SESSION_ID, step_id)
            ]

    @pytest.mark.parametrize("lake", [True, False], ids=["lake", "per-session"])
    def test_the_turns_and_the_records_of_each_step_are_the_sessions(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], lake: bool
    ) -> None:
        def rows(sql: str) -> Any:
            return _json(capsys, query, sql, corpus_root=corpus, lake=lake, fmt=OutputFormat.JSON)

        assert rows("SELECT step_id, message FROM human_turns ORDER BY step_id") == [
            {"step_id": 1, "message": "Question 1."},
            {"step_id": 3, "message": "Question 2."},
        ]
        assert rows("SELECT step_id, message FROM steps WHERE source = 'agent' ORDER BY 1") == [
            {"step_id": 2, "message": f"Looking into question 1.\n\n{several.FIRST_ANSWER}"},
            {"step_id": 4, "message": f"Looking into question 2.\n\n{several.SECOND_ANSWER}"},
        ]
        # Every message record of the rollout is a record of the step that holds its text.
        assert rows(
            "SELECT s.step_id, count(*) AS records FROM steps s, messages m "
            "WHERE m.type IN ('user', 'assistant') "
            "AND list_contains(CAST(s.source_uuids AS VARCHAR[]), m.uuid) "
            "GROUP BY ALL ORDER BY 1"
        ) == [
            {"step_id": 1, "records": 1},
            {"step_id": 2, "records": 2},
            {"step_id": 3, "records": 1},
            {"step_id": 4, "records": 2},
        ]

    def test_the_rows_embed_reads_hold_each_answer(self, corpus: Path, isolated_lake: Path) -> None:
        staged = [text for _uuid, text in staged_step_texts(corpus, min_chars=1)]
        steps = open_lake_steps(LakeLayout(isolated_lake), corpus)
        assert isinstance(steps, LakeSteps), steps
        with steps:
            laked = [text for _uuid, text in steps.step_texts(min_chars=1, since_snapshot=None)]
        for texts in (staged, laked):
            assert any(several.FIRST_ANSWER in text for text in texts)
            assert any(several.SECOND_ANSWER in text for text in texts)

    def test_lake_verify_is_clean(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        report = _json(capsys, verify, fmt=OutputFormat.JSON)
        assert report["mismatched_sessions"] == 0
