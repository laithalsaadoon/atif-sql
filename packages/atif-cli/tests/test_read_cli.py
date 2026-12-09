# SPDX-License-Identifier: Apache-2.0

"""``atif-sql read``: windows of one session through the real converter, materialize and lake.

Two corpora are materialized once for the module and loaded into one lake:

* ``corpus-one`` holds a long session (one user step, seventy steps that are
  only a tool call and its result, one closing message) and a short session
  whose id shares the long one's first block, so a prefix can be ambiguous;
* ``corpus-two`` holds one short session, so a step reference can name a
  corpus other than the selected one.

One tool result in the long session is far over the default character
budget and one is flagged as an error. The pure parts (references, window
planning, the budget, the text rendering) are tested on their own first.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

from atif_cli.app import app, materialize, query
from atif_cli.errors import EXIT_CODES
from atif_cli.lake import rebuild
from atif_cli.output import MIN_CELL_CHARS, OutputFormat, clip_middle
from atif_cli.read import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_STEPS,
    MIN_STEP_CHARS,
    SESSIONS_BY_PREFIX_SQL,
    ReadFormat,
    ReadResult,
    ReadStep,
    StepRef,
    Window,
    apply_budget,
    format_ref,
    format_ts,
    parse_ref,
    plan_window,
    read,
    share_budget,
)

pytestmark = pytest.mark.integration

LONG = "aaaa1111-0000-4000-8000-000000000001"
TWIN = "aaaa1111-0000-4000-8000-000000000002"
OTHER = "bbbb2222-0000-4000-8000-000000000003"

#: Tool-call-only steps in the long session, so it has ``TOOL_STEPS + 2`` steps.
TOOL_STEPS = 70
LONG_STEPS = TOOL_STEPS + 2
#: The step whose tool result is far over the default budget, and its size.
BIG_STEP = 4
BIG_RESULT = "HEAD" + "x" * 40_000 + "TAIL"
#: The step whose tool result the transcript flags as an error.
ERROR_STEP = 6
CLOSING = "all done, the summary is under [step 99] above"

_STALE_NS = 3_000 * 1_000_000_000
_T0 = datetime(2026, 8, 22, 0, 0, 0, tzinfo=UTC)


def _ts(offset: int) -> str:
    return (_T0 + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _user(uuid: str, parent: str | None, sid: str, offset: int, content: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": sid,
        "timestamp": _ts(offset),
        "cwd": "/home/alice/proj",
        "gitBranch": "main",
        "version": "2.0.0",
        "isSidechain": False,
        "message": {"role": "user", "content": content},
    }


def _assistant(
    uuid: str, parent: str, sid: str, offset: int, content: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": parent,
        "sessionId": sid,
        "timestamp": _ts(offset),
        "isSidechain": False,
        "requestId": f"req-{uuid}",
        "message": {
            "id": f"msg-{uuid}",
            "role": "assistant",
            "model": "claude-test-1",
            "content": content,
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }


def _long_session(sid: str) -> list[dict[str, Any]]:
    """Step 1 a user turn, steps 2..71 one tool call each with no text, step 72 a message."""
    events = [_user("l-u0", None, sid, 0, "please run every check and report")]
    parent = "l-u0"
    for index in range(1, TOOL_STEPS + 1):
        step = index + 1
        call_id = f"toolu_{index:03d}"
        events.append(
            _assistant(
                f"l-a{index}",
                parent,
                sid,
                2 * index,
                [
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": "Bash",
                        "input": {"command": f"run-check --number {index}"},
                    }
                ],
            )
        )
        result: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": BIG_RESULT if step == BIG_STEP else f"check {index} passed",
        }
        if step == ERROR_STEP:
            result["is_error"] = True
        events.append(_user(f"l-r{index}", f"l-a{index}", sid, 2 * index + 1, [result]))
        parent = f"l-r{index}"
    events.append(
        _assistant("l-z", parent, sid, 2 * TOOL_STEPS + 2, [{"type": "text", "text": CLOSING}])
    )
    return events


def _short_session(sid: str, tag: str) -> list[dict[str, Any]]:
    return [
        _user(f"{tag}-u1", None, sid, 0, f"a short question in session {tag}"),
        _assistant(
            f"{tag}-a1", f"{tag}-u1", sid, 1, [{"type": "text", "text": f"a short answer in {tag}"}]
        ),
    ]


def _write_session(source_root: Path, sid: str, events: list[dict[str, Any]]) -> None:
    project = source_root / "-tmp-proj"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{sid}.jsonl"
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    stale = time.time_ns() - _STALE_NS
    os.utime(path, ns=(stale, stale))


class Built:
    """The module's two corpora and the lake that holds them."""

    def __init__(self, base: Path) -> None:
        self.one = base / "corpus-one"
        self.two = base / "corpus-two"
        self.lake = base / "lake"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Built:
    base = tmp_path_factory.mktemp("read-cli")
    made = Built(base)
    source_one = base / "src-one" / "projects"
    _write_session(source_one, LONG, _long_session(LONG))
    _write_session(source_one, TWIN, _short_session(TWIN, "twin"))
    source_two = base / "src-two" / "projects"
    _write_session(source_two, OTHER, _short_session(OTHER, "other"))
    # The function-scoped fixture that quiets loguru hasn't run yet.
    logger.remove()
    with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(io.StringIO()):
        patch.setenv("ATIF_SQL_LAKE_ROOT", str(made.lake))
        patch.setenv("ATIF_SQL_CORPUS_BASE", str(base / "corpus-base"))
        for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_AGENT"):
            patch.delenv(var, raising=False)
        materialize(source_root=source_one, corpus_root=made.one, fmt=OutputFormat.JSON)
        materialize(source_root=source_two, corpus_root=made.two, fmt=OutputFormat.JSON)
        rebuild(corpus_root=[made.one, made.two], fmt=OutputFormat.JSON)
    return made


@pytest.fixture(autouse=True)
def _selected(  # pyright: ignore[reportUnusedFunction]
    built: Built, isolated_lake: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every test reads the module's lake, with ``corpus-one`` the selected corpus."""
    del isolated_lake
    monkeypatch.setenv("ATIF_SQL_LAKE_ROOT", str(built.lake))
    monkeypatch.setenv("ATIF_SQL_CORPUS_ROOT", str(built.one))
    monkeypatch.delenv("ATIF_SQL_AGENT", raising=False)


def _read(capsys: pytest.CaptureFixture[str], session: str, **kw: Any) -> dict[str, Any]:
    read(session, fmt=ReadFormat.JSON, **kw)
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    return payload


def _text(capsys: pytest.CaptureFixture[str], session: str, **kw: Any) -> str:
    read(session, fmt=ReadFormat.TEXT, **kw)
    return capsys.readouterr().out


def _fails(capsys: pytest.CaptureFixture[str], session: str, **kw: Any) -> tuple[int, str, str]:
    """``(exit code, error kind, message)`` of a ``read`` that must not succeed."""
    with pytest.raises(SystemExit) as info:
        read(session, fmt=ReadFormat.JSON, **kw)
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)["error"]
    return int(info.value.code or 0), str(error["kind"]), str(error["message"])


def _ids(payload: dict[str, Any]) -> list[int]:
    return [step["step_id"] for step in payload["steps"]]


# ---------------------------------------------------------------------------
# References
# ---------------------------------------------------------------------------


class TestStepReferences:
    def test_a_range_round_trips(self) -> None:
        ref = format_ref("corpus-one", LONG, 3, 9)
        assert ref == f"atif://corpus-one/{LONG}#3-9"
        assert parse_ref(ref) == StepRef("corpus-one", LONG, 3, 9)

    def test_one_step_and_a_whole_session(self) -> None:
        assert parse_ref(f"atif://c/{LONG}#7") == StepRef("c", LONG, 7, 7)
        assert parse_ref(f"atif://c/{LONG}") == StepRef("c", LONG)
        assert format_ref("c", LONG, None, None) == f"atif://c/{LONG}"

    def test_a_corpus_name_is_percent_encoded(self) -> None:
        ref = format_ref("my corpus#1", LONG, 1, 2)
        assert ref == f"atif://my%20corpus%231/{LONG}#1-2"
        assert parse_ref(ref).corpus == "my corpus#1"

    @pytest.mark.parametrize(
        "text",
        [
            "atif://",
            f"atif://{LONG}",
            f"atif://c/{LONG}#",
            f"atif://c/{LONG}#a-b",
            f"atif://c/{LONG}#9-3",
            f"atif://c/{LONG}#1-2-3",
            "atif://c/has space#1",
        ],
    )
    def test_a_malformed_reference_is_refused(self, text: str) -> None:
        with pytest.raises(ValueError, match="reference"):
            parse_ref(text)

    def test_timestamps_spell_utc(self) -> None:
        assert format_ts(datetime(2026, 8, 20, 10, 0, 0)) == "2026-08-20T10:00:00.000Z"  # noqa: DTZ001 - naive UTC is what the views hold
        assert format_ts(datetime(2026, 8, 20, 10, 0, 0, 123456)) == "2026-08-20T10:00:00.123456Z"  # noqa: DTZ001
        assert format_ts(datetime(2026, 8, 20, 12, 0, tzinfo=UTC)) == "2026-08-20T12:00:00.000Z"
        assert format_ts(None) is None


# ---------------------------------------------------------------------------
# Window planning
# ---------------------------------------------------------------------------


def _plan(**kw: Any) -> Window:
    args: dict[str, Any] = {
        "first": 1,
        "last": 100,
        "from_step": None,
        "to_step": None,
        "anchor": None,
        "context": 5,
        "max_steps": 60,
    }
    return plan_window(**{**args, **kw})


class TestPlanWindow:
    def test_no_range_reads_from_the_start_up_to_the_cap(self) -> None:
        assert _plan() == Window(1, 60, more_before=False, more_after=True)

    def test_a_range_is_clamped_to_the_session(self) -> None:
        assert _plan(from_step=95, to_step=400) == Window(
            95, 100, more_before=True, more_after=False
        )
        assert _plan(first=3, from_step=1, to_step=5) == Window(
            3, 5, more_before=False, more_after=True
        )

    def test_a_range_over_the_cap_keeps_its_first_steps(self) -> None:
        assert _plan(from_step=10, to_step=90) == Window(10, 69, more_before=True, more_after=True)

    def test_an_end_alone_keeps_the_steps_before_it(self) -> None:
        assert _plan(to_step=90) == Window(31, 90, more_before=True, more_after=True)
        assert _plan(to_step=20) == Window(1, 20, more_before=False, more_after=True)

    def test_an_anchor_gets_context_on_both_sides(self) -> None:
        assert _plan(anchor=50) == Window(45, 55, more_before=True, more_after=True)
        assert _plan(anchor=2) == Window(1, 7, more_before=False, more_after=True)

    def test_a_small_cap_keeps_the_anchor_in(self) -> None:
        window = _plan(anchor=50, context=40, max_steps=5)
        assert (window.from_step, window.to_step) == (48, 52)
        assert _plan(anchor=50, context=40, max_steps=1) == Window(
            50, 50, more_before=True, more_after=True
        )

    def test_a_range_past_the_end_is_empty(self) -> None:
        window = _plan(from_step=500)
        assert window.empty
        assert window.more_before
        assert not window.more_after


# ---------------------------------------------------------------------------
# The budget
# ---------------------------------------------------------------------------


class TestBudget:
    def test_what_fits_is_untouched(self) -> None:
        assert share_budget([10, 0, 30], 40) == [10, 0, 30]

    def test_short_items_stay_whole_and_long_ones_share_the_rest(self) -> None:
        assert share_budget([10, 500, 900], 410) == [10, 200, 200]
        assert sum(share_budget([10, 500, 900], 410)) <= 410

    def test_the_floor_wins_over_the_budget(self) -> None:
        assert share_budget([1000, 1000, 1000], 300, floor=256) == [256, 256, 256]

    def test_no_text_is_cut_below_what_the_shared_clip_helper_can_mark(self) -> None:
        """A step of many long texts: each keeps the helper's minimum, over the step's share."""
        step = ReadStep(
            step_id=1,
            ts=None,
            source="agent",
            uuid=None,
            is_sidechain=False,
            agent_id=None,
            message="",
            tool_calls=[(f"t{n}", "Bash", "c" * 500) for n in range(10)],
        )
        step.chars = sum(len(text) for text in step.texts())
        apply_budget([step], 100)
        assert step.truncated
        for _, _, arguments in step.tool_calls:
            assert len(arguments) <= MIN_CELL_CHARS
            assert re.fullmatch(r"c+\.\.\.\[\d+ chars clipped\]\.\.\.c+", arguments)

    def test_a_step_shares_its_budget_across_its_texts(self) -> None:
        step = ReadStep(
            step_id=1,
            ts=None,
            source="agent",
            uuid=None,
            is_sidechain=False,
            agent_id=None,
            message="m" * 100,
            tool_calls=[("t1", "Bash", "c" * 100)],
            tool_results=[("t1", "r" * 4000, None)],
        )
        step.chars = sum(len(text) for text in step.texts())
        short = ReadStep(
            step_id=2,
            ts=None,
            source="agent",
            uuid=None,
            is_sidechain=False,
            agent_id=None,
            message="tiny",
        )
        short.chars = 4
        apply_budget([step, short], 1004)
        assert (step.truncated, short.truncated) == (True, False)
        assert step.message == "m" * 100
        assert step.tool_calls == [("t1", "Bash", "c" * 100)]
        (result,) = step.tool_results
        assert "...[3226 chars clipped]..." in result[1]
        assert len(result[1]) == 800
        assert result[1] == clip_middle("r" * 4000, 800)[0]
        assert short.message == "tiny"

    def test_no_budget_cuts_nothing(self) -> None:
        step = ReadStep(
            step_id=1,
            ts=None,
            source="agent",
            uuid=None,
            is_sidechain=False,
            agent_id=None,
            message="m" * 90_000,
        )
        step.chars = 90_000
        apply_budget([step], None)
        assert not step.truncated
        assert len(step.message) == 90_000


class TestTextRendering:
    def test_a_subagent_step_says_whose_it_is(self) -> None:
        steps = [
            ReadStep(
                step_id=3,
                ts="2026-08-20T10:00:20.000Z",
                source="user",
                uuid="su-1",
                is_sidechain=True,
                agent_id="agent-r1",
                message="find it",
            ),
            ReadStep(
                step_id=4,
                ts=None,
                source="agent",
                uuid=None,
                is_sidechain=True,
                agent_id=None,
                message="found it",
            ),
        ]
        result = ReadResult(
            corpus="c",
            session_id=LONG,
            first_step=1,
            last_step=4,
            step_count=4,
            window=Window(3, 4, more_before=True, more_after=False),
            steps=steps,
            max_steps=DEFAULT_MAX_STEPS,
            max_chars=DEFAULT_MAX_CHARS,
        )
        assert result.text().splitlines() == [
            f"# atif://c/{LONG}#3-4",
            "# steps 3-4 of 1-4 | more before: --to 2",
            "[step 3 subagent agent-r1]",
            "[user 2026-08-20T10:00:20.000Z] find it",
            "[step 4 subagent]",
            "[agent -] found it",
            "# steps 3-4 of 1-4 | more before: --to 2",
        ]

    def test_the_prefix_statement_reads_one_row_more_than_an_error_lists(self) -> None:
        assert "LIMIT 6" in SESSIONS_BY_PREFIX_SQL


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


class TestWhichSteps:
    def test_the_fixture_session_has_the_steps_the_tests_assume(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = _read(capsys, LONG, from_step=1, to_step=3)
        assert payload["session"] == {"first_step": 1, "last_step": LONG_STEPS, "steps": LONG_STEPS}
        assert [step["source"] for step in payload["steps"]] == ["user", "agent", "agent"]

    def test_a_range_returns_those_steps_in_order(self, capsys: pytest.CaptureFixture[str]) -> None:
        payload = _read(capsys, LONG, from_step=2, to_step=5)
        assert _ids(payload) == [2, 3, 4, 5]
        assert (payload["from"], payload["to"]) == (2, 5)
        assert payload["corpus"] == "corpus-one"
        assert payload["session_id"] == LONG
        assert payload["ref"] == f"atif://corpus-one/{LONG}#2-5"
        assert (payload["more_before"], payload["prev_to"]) == (True, 1)
        assert (payload["more_after"], payload["next_from"]) == (True, 6)

    def test_a_step_that_is_only_a_tool_call_reads_whole(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (step,) = _read(capsys, LONG, from_step=2, to_step=2)["steps"]
        assert step["message"] == ""
        assert step["source"] == "agent"
        assert step["ts"] == "2026-08-22T00:00:02.000Z"
        (call,) = step["tool_calls"]
        assert call["name"] == "Bash"
        assert call["tool_use_id"] == "toolu_001"
        assert json.loads(call["arguments"]) == {"command": "run-check --number 1"}
        assert step["tool_results"] == [
            {"tool_use_id": "toolu_001", "content": "check 1 passed", "is_error": False}
        ]
        assert step["chars"] == len(call["arguments"]) + len("check 1 passed")
        assert step["truncated"] is False

    def test_an_error_result_is_flagged(self, capsys: pytest.CaptureFixture[str]) -> None:
        (step,) = _read(capsys, LONG, from_step=ERROR_STEP, to_step=ERROR_STEP)["steps"]
        assert [result["is_error"] for result in step["tool_results"]] == [True]

    def test_around_reads_context_on_both_sides(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert _ids(_read(capsys, LONG, around=20, context=2)) == [18, 19, 20, 21, 22]
        assert _ids(_read(capsys, LONG, around=20)) == list(range(15, 26))
        assert _ids(_read(capsys, LONG, around=1, context=1)) == [1, 2]

    def test_a_uuid_finds_its_step(self, capsys: pytest.CaptureFixture[str]) -> None:
        (step,) = _read(capsys, LONG, from_step=30, to_step=30)["steps"]
        assert step["uuid"]
        payload = _read(capsys, LONG, uuid=step["uuid"], context=1)
        assert _ids(payload) == [29, 30, 31]

    def test_an_end_alone_reads_the_steps_before_it(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = _read(capsys, LONG, to_step=LONG_STEPS)
        assert _ids(payload) == list(range(LONG_STEPS - DEFAULT_MAX_STEPS + 1, LONG_STEPS + 1))
        assert payload["steps"][-1]["message"] == CLOSING

    def test_a_range_with_no_steps_succeeds_empty(self, capsys: pytest.CaptureFixture[str]) -> None:
        payload = _read(capsys, LONG, from_step=500)
        assert payload["steps"] == []
        assert (payload["from"], payload["to"]) == (None, None)
        assert payload["ref"] == f"atif://corpus-one/{LONG}"
        assert (payload["more_before"], payload["more_after"]) == (True, False)

    def test_the_lake_and_the_per_session_files_agree(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from_lake = _read(capsys, LONG, from_step=1, to_step=8, full=True)
        from_files = _read(capsys, LONG, from_step=1, to_step=8, full=True, lake=False)
        assert from_lake == from_files


class TestWhichSession:
    def test_a_unique_prefix_resolves_in_the_corpus_a_flag_selects(
        self, built: Built, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = _read(capsys, OTHER[:6], corpus_root=built.two)
        assert (payload["corpus"], payload["session_id"]) == ("corpus-two", OTHER)
        assert payload["ref"] == f"atif://corpus-two/{OTHER}#1-2"

    def test_a_full_id_is_never_ambiguous(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert _read(capsys, LONG, from_step=1, to_step=1)["session_id"] == LONG

    def test_an_ambiguous_prefix_names_the_candidates(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, kind, message = _fails(capsys, "aaaa1111")
        assert (code, kind) == (EXIT_CODES["ambiguous_session"], "ambiguous_session")
        assert code == 64
        assert LONG in message
        assert TWIN in message

    def test_an_unknown_session_exits_65(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, kind, _ = _fails(capsys, "ffff9999")
        assert (code, kind) == (65, "session_not_found")

    def test_a_prefix_is_looked_up_in_the_selected_corpus_only(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, kind, _ = _fails(capsys, OTHER[:6])
        assert (code, kind) == (65, "session_not_found")


class TestCaps:
    def test_sixty_steps_by_default_and_the_flags_that_continue(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = _read(capsys, LONG)
        assert _ids(first) == list(range(1, DEFAULT_MAX_STEPS + 1))
        assert (first["more_before"], first["prev_to"]) == (False, None)
        assert (first["more_after"], first["next_from"]) == (True, DEFAULT_MAX_STEPS + 1)
        assert first["policy"] == {
            "max_steps": DEFAULT_MAX_STEPS,
            "max_chars": DEFAULT_MAX_CHARS,
            "min_step_chars": MIN_STEP_CHARS,
        }
        rest = _read(capsys, LONG, from_step=first["next_from"])
        assert _ids(rest) == list(range(DEFAULT_MAX_STEPS + 1, LONG_STEPS + 1))
        assert (rest["more_after"], rest["next_from"]) == (False, None)
        assert (rest["more_before"], rest["prev_to"]) == (True, DEFAULT_MAX_STEPS)

    def test_max_steps_moves_the_cap(self, capsys: pytest.CaptureFixture[str]) -> None:
        payload = _read(capsys, LONG, max_steps=3)
        assert _ids(payload) == [1, 2, 3]
        assert payload["next_from"] == 4
        assert len(_read(capsys, LONG, max_steps=LONG_STEPS)["steps"]) == LONG_STEPS

    def test_a_long_result_is_cut_in_the_middle_and_the_rest_stays_whole(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = _read(capsys, LONG, from_step=2, to_step=8)
        assert payload["truncated"] is True
        assert payload["chars_total"] > DEFAULT_MAX_CHARS
        assert payload["chars"] <= DEFAULT_MAX_CHARS
        by_id = {step["step_id"]: step for step in payload["steps"]}
        assert [sid for sid, step in by_id.items() if step["truncated"]] == [BIG_STEP]
        big = by_id[BIG_STEP]
        assert big["chars"] == len(big["tool_calls"][0]["arguments"]) + len(BIG_RESULT)
        content = big["tool_results"][0]["content"]
        assert content.startswith("HEAD")
        assert content.endswith("TAIL")
        assert re.search(r"\.\.\.\[\d+ chars clipped\]\.\.\.", content)
        assert json.loads(big["tool_calls"][0]["arguments"]) == {"command": "run-check --number 3"}
        assert by_id[3]["tool_results"][0]["content"] == "check 2 passed"

    def test_max_chars_moves_the_budget_and_the_floor_holds(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = _read(capsys, LONG, from_step=BIG_STEP, to_step=BIG_STEP, max_chars=100)
        (step,) = payload["steps"]
        assert step["truncated"] is True
        assert MIN_STEP_CHARS - 2 <= payload["chars"] <= MIN_STEP_CHARS
        assert payload["policy"]["max_chars"] == 100
        roomy = _read(capsys, LONG, from_step=BIG_STEP, to_step=BIG_STEP, max_chars=100_000)
        assert roomy["truncated"] is False

    def test_full_lifts_the_budget(self, capsys: pytest.CaptureFixture[str]) -> None:
        payload = _read(capsys, LONG, from_step=2, to_step=8, full=True)
        assert payload["truncated"] is False
        assert payload["chars"] == payload["chars_total"]
        assert payload["policy"]["max_chars"] is None
        big = next(step for step in payload["steps"] if step["step_id"] == BIG_STEP)
        assert big["tool_results"][0]["content"] == BIG_RESULT


class TestTextFormat:
    def test_a_labeled_transcript(self, capsys: pytest.CaptureFixture[str]) -> None:
        lines = _text(capsys, LONG, from_step=1, to_step=2).splitlines()
        assert lines == [
            f"# atif://corpus-one/{LONG}#1-2",
            f"# steps 1-2 of 1-{LONG_STEPS} | more after: --from 3",
            "[step 1]",
            "[user 2026-08-22T00:00:00.000Z] please run every check and report",
            "[step 2]",
            '[tool_use:Bash 2026-08-22T00:00:02.000Z] {"command":"run-check --number 1"}',
            "[tool_result toolu_001 2026-08-22T00:00:02.000Z] check 1 passed",
            f"# steps 1-2 of 1-{LONG_STEPS} | more after: --from 3",
        ]

    def test_an_error_result_and_a_cut_are_marked(self, capsys: pytest.CaptureFixture[str]) -> None:
        text = _text(capsys, LONG, from_step=BIG_STEP, to_step=ERROR_STEP)
        assert "[tool_result toolu_005 2026-08-22T00:00:10.000Z error] check 5 passed" in text
        assert " chars clipped]..." in text
        assert (
            f"truncated to {DEFAULT_MAX_CHARS} chars where marked: --max-chars N or --full"
            in text.splitlines()[1]
        )

    def test_a_step_cannot_forge_a_header(self, capsys: pytest.CaptureFixture[str]) -> None:
        text = _text(capsys, LONG, from_step=LONG_STEPS, to_step=LONG_STEPS)
        assert "under (step 99] above" in text
        assert [line for line in text.splitlines() if line.startswith("[step ")] == [
            f"[step {LONG_STEPS}]"
        ]
        payload = _read(capsys, LONG, from_step=LONG_STEPS, to_step=LONG_STEPS)
        assert payload["steps"][0]["message"] == CLOSING

    def test_a_pipe_gets_json_by_default(self, capsys: pytest.CaptureFixture[str]) -> None:
        read(LONG, from_step=1, to_step=1)
        assert json.loads(capsys.readouterr().out)["from"] == 1


class TestReferences:
    def test_a_printed_reference_reopens_its_window(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        first = _read(capsys, LONG, around=40, context=2)
        again = _read(capsys, first["ref"])
        assert again == first

    def test_one_step_and_a_whole_session(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert _ids(_read(capsys, f"atif://corpus-one/{LONG}#9")) == [9]
        assert _ids(_read(capsys, f"atif://corpus-one/{TWIN}")) == [1, 2]

    def test_a_reference_without_a_range_takes_the_flags(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert _ids(_read(capsys, f"atif://corpus-one/{LONG}", around=5, context=1)) == [4, 5, 6]

    def test_a_reference_opens_another_corpus_the_lake_holds(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        payload = _read(capsys, f"atif://corpus-two/{OTHER}#1-2")
        assert (payload["corpus"], payload["session_id"]) == ("corpus-two", OTHER)
        assert payload["steps"][1]["message"] == "a short answer in other"

    def test_a_range_given_twice_is_refused(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, kind, _ = _fails(capsys, f"atif://corpus-one/{LONG}#1-2", from_step=3)
        assert (code, kind) == (64, "invalid_input")

    def test_a_malformed_reference_is_refused(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, kind, message = _fails(capsys, f"atif://corpus-one/{LONG}#x")
        assert (code, kind) == (64, "invalid_input")
        assert "atif://<corpus>/<session>#<from>-<to>" in message

    def test_an_unknown_corpus_is_refused_naming_what_the_lake_holds(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, kind, message = _fails(capsys, f"atif://nowhere/{LONG}#1-2")
        assert (code, kind) == (64, "invalid_input")
        assert "corpus-one, corpus-two" in message

    def test_a_flag_that_picks_another_corpus_is_not_overridden(
        self, built: Built, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, kind, _ = _fails(capsys, f"atif://corpus-two/{OTHER}", corpus_root=built.one)
        assert (code, kind) == (64, "invalid_input")


class TestRefusals:
    @pytest.mark.parametrize(
        "flags",
        [
            {"from_step": 1, "around": 3},
            {"to_step": 4, "uuid": "l-a1"},
            {"around": 3, "uuid": "l-a1"},
            {"from_step": 9, "to_step": 3},
            {"context": -1},
            {"max_steps": 0},
            {"max_chars": 0},
        ],
    )
    def test_conflicting_or_malformed_flags_exit_64(
        self, flags: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, kind, _ = _fails(capsys, LONG, **flags)
        assert (code, kind) == (64, "invalid_input")

    def test_an_anchor_outside_the_session_exits_65(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, kind, message = _fails(capsys, LONG, around=LONG_STEPS + 1)
        assert (code, kind) == (65, "step_not_found")
        assert f"steps 1 to {LONG_STEPS}" in message

    def test_an_unknown_uuid_exits_65(self, capsys: pytest.CaptureFixture[str]) -> None:
        code, kind, _ = _fails(capsys, LONG, uuid="no-such-record")
        assert (code, kind) == (65, "step_not_found")

    def test_a_text_error_is_one_readable_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as info:
            read("ffff9999", fmt=ReadFormat.TEXT)
        assert info.value.code == 65
        assert capsys.readouterr().err.startswith("[session_not_found] ")


class TestCommandLine:
    def test_the_flags_bind(self) -> None:
        _, bound, *_ = app.parse_args(
            ["read", "aaaa", "--from", "3", "--to", "9", "--format", "text", "--full"]
        )
        assert bound.arguments["session"] == "aaaa"
        assert (bound.arguments["from_step"], bound.arguments["to_step"]) == (3, 9)
        assert bound.arguments["fmt"] is ReadFormat.TEXT
        assert bound.arguments["full"] is True

    def test_the_anchor_flags_bind(self) -> None:
        _, bound, *_ = app.parse_args(
            ["read", "aaaa", "--around", "12", "--context", "2", "--max-chars", "500"]
        )
        assert bound.arguments["around"] == 12
        assert bound.arguments["context"] == 2
        assert bound.arguments["max_chars"] == 500


class TestTheMacroThroughQuery:
    def test_query_returns_the_same_window_uncapped(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        query(
            f"SELECT step_id, len(tool_calls) AS calls, len(tool_results) AS results, "
            f"length(tool_results[1].content) AS chars FROM transcript('{LONG}', 3, 5)",
            fmt=OutputFormat.JSON,
        )
        rows = json.loads(capsys.readouterr().out)
        assert rows == [
            {"step_id": 3, "calls": 1, "results": 1, "chars": len("check 2 passed")},
            {"step_id": 4, "calls": 1, "results": 1, "chars": len(BIG_RESULT)},
            {"step_id": 5, "calls": 1, "results": 1, "chars": len("check 4 passed")},
        ]
