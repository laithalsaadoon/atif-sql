# SPDX-License-Identifier: Apache-2.0

"""The step every emitter ends with, held to the official SDK's own whole-document passes.

:func:`atif_converter.infrastructure.atif_sdk.consolidate_events` types the
consolidated document's actions where they are and reads each record as a
JSON-mode dump. The SDK's reference for the same result is
``normalize_document_actions`` (a copy of the whole document) followed by
``dump_record`` and a parse of every line. Held here, on every hand-built
session of both agents: the two give the same records, member for member and
in the same order, and the shorter path loads no events document, copies no
document, parses no line, and runs with the cyclic garbage collector paused.
"""

from __future__ import annotations

import gc
import io
import json
from pathlib import Path
from typing import Any

import pytest
from v2_claude_code_fixtures import FIXTURES
from v2_codex_fixtures import ROLLOUTS, write_rollout

from atif_converter.application import v2_conversion
from atif_converter.application.emit_claude_code import emit_claude_code_v2
from atif_converter.application.emit_codex import emit_codex_v2
from atif_converter.application.v2_conversion import (
    V2Conversion,
    build_documents,
    collector_paused,
    forks_inside_a_step,
)
from atif_converter.domain.v2 import ACTION_EXIT_CODE, ACTION_INTERRUPTED, EXTENSION_NAMESPACE
from atif_converter.domain.v2.events import (
    SOURCE_AGENT,
    SOURCE_USER,
    action_event,
    meta_record,
    namespaced,
    step_event,
    text_part,
    trajectory_event,
)
from atif_converter.infrastructure import atif_sdk
from atif_converter.infrastructure.atif_sdk import (
    DowngradeLoss,
    consolidate_events,
    downgrade_to_v1,
)

SESSION = "5e551000-0000-4000-8000-000000000016"


def _at(second: int) -> str:
    return f"2026-11-02T10:00:{second:02d}Z"


def _stream(*, typed_by_the_emitter: bool = False) -> list[dict[str, Any]]:
    """A question, one shell command with its output, an answer."""
    root = {"session_id": SESSION, "trajectory_id": SESSION}
    action: dict[str, Any] = {
        "action_id": "call_a",
        "name": "Bash",
        "arguments": {"command": "ls"},
        "output": [text_part("README.md")],
        "start_time": _at(2),
        "end_time": _at(3),
    }
    if typed_by_the_emitter:
        action["canonical"] = {"type": "shell_command", "shell_command": {"command": "ls"}}
    return [
        meta_record(),
        trajectory_event(
            **root, event_id="init", timestamp=_at(0), patch={"agent": {"name": "claude-code"}}
        ),
        step_event(
            **root,
            event_id="u1",
            timestamp=_at(1),
            step={"source": SOURCE_USER, "content": [text_part("list the files")]},
        ),
        action_event(
            **root, event_id="a1", timestamp=_at(2), response_id="msg_0001", action=action
        ),
        step_event(
            **root,
            event_id="a2",
            timestamp=_at(4),
            response_id="msg_0002",
            step={"source": SOURCE_AGENT, "content": [text_part("One file.")]},
        ),
    ]


def _create_time(conversion: V2Conversion) -> str | None:
    meta = json.loads(conversion.trajectories_document.splitlines()[0])["meta"]
    create_time = meta.get("create_time")
    return create_time if isinstance(create_time, str) else None


def _sdk_reference(events_document: bytes, create_time: str | None) -> list[dict[str, Any]]:
    """The records by the SDK's whole-document passes: copy to normalize, dump each line, parse it."""
    import atif

    events: Any = atif.load(io.BytesIO(events_document))
    document = atif.consolidate(events, create_time=create_time)
    document = atif.normalize_document_actions(document, atif_sdk._ActionNormalizer())
    return [json.loads(atif.dump_record(record)) for record in document.to_records()]


def _assert_same_records(conversion: V2Conversion) -> None:
    create_time = _create_time(conversion)
    records, _noted = consolidate_events(conversion.events_document, create_time=create_time)
    reference = _sdk_reference(conversion.events_document, create_time)
    assert records == reference
    # Equal objects can still differ in member order, which the stored bytes keep.
    assert json.dumps(records) == json.dumps(reference)


def _refusing(what: str) -> Any:
    """A stand-in for an SDK function the shorter path must not call."""

    def refuse(*_: Any, **__: Any) -> Any:
        pytest.fail(what)

    return refuse


class TestTheRecordsAreTheSdks:
    @pytest.mark.parametrize("name", sorted(FIXTURES))
    def test_a_claude_code_session_gives_the_records_of_the_sdks_own_passes(
        self, name: str, tmp_path: Path
    ) -> None:
        conversion, _report = emit_claude_code_v2(FIXTURES[name]().write(tmp_path))
        _assert_same_records(conversion)

    @pytest.mark.parametrize("name", sorted(ROLLOUTS))
    def test_a_codex_rollout_gives_the_records_of_the_sdks_own_passes(
        self, name: str, tmp_path: Path
    ) -> None:
        conversion, _report = emit_codex_v2(write_rollout(tmp_path, ROLLOUTS[name]()))
        _assert_same_records(conversion)


class TestNoPassThatChangesNothing:
    def test_the_events_reach_the_consolidator_as_a_stream_not_a_loaded_document(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        monkeypatch.setattr(atif, "load", _refusing("the events document was loaded whole"))
        _events, trajectories, findings = build_documents(_stream())
        assert findings == ()
        assert json.loads(trajectories.splitlines()[0])["meta"]["document_type"] == "trajectories"

    def test_a_document_that_is_not_an_events_document_is_refused(self) -> None:
        _events, trajectories, _findings = build_documents(_stream())
        with pytest.raises(atif_sdk.ConsolidationError, match="events"):
            consolidate_events(trajectories)

    def test_typing_the_actions_copies_no_document(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import atif

        monkeypatch.setattr(
            atif,
            "normalize_document_actions",
            _refusing("the whole document was copied to type its actions"),
        )
        _events, trajectories, findings = build_documents(_stream())
        assert findings == ()
        action = json.loads(trajectories.splitlines()[-2])["step"]["actions"][0]
        assert action["canonical"]["type"] == "shell_command"

    def test_an_action_is_typed_from_a_copy_that_carries_no_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        seen: list[tuple[str, int]] = []
        normalize_action = atif.normalize_action

        def watch(action: Any, normalizer: Any) -> Any:
            seen.append((action.action_id, len(action.output)))
            return normalize_action(action, normalizer)

        monkeypatch.setattr(atif, "normalize_action", watch)
        _events, trajectories, _findings = build_documents(_stream())
        assert seen == [("call_a", 0)]
        action = json.loads(trajectories.splitlines()[-2])["step"]["actions"][0]
        assert [part["text"] for part in action["output"]] == ["README.md"]

    def test_a_document_in_which_every_action_has_an_overlay_is_not_copied_at_all(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        monkeypatch.setattr(
            atif, "normalize_action", _refusing("an action that has an overlay was copied")
        )
        _events, trajectories, findings = build_documents(_stream(typed_by_the_emitter=True))
        assert findings == ()
        action = json.loads(trajectories.splitlines()[-2])["step"]["actions"][0]
        assert action["canonical"] == {
            "type": "shell_command",
            "shell_command": {"command": "ls"},
        }

    def test_no_record_is_written_as_text_and_parsed_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import atif

        monkeypatch.setattr(
            atif, "dump_record", _refusing("a record was dumped as text to be parsed again")
        )
        records, _noted = consolidate_events(build_documents(_stream())[0])
        assert [record["type"] for record in records] == [
            "meta",
            "session",
            "trajectory",
            "step",
            "step",
            "step",
        ]


class TestTheCollectorIsPaused:
    def test_the_documents_are_built_with_the_collector_off_and_it_is_on_again_after(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        states: list[bool] = []
        consolidate = v2_conversion.consolidate_events
        validate = v2_conversion.strict_findings

        def consolidating(*args: Any, **kwargs: Any) -> Any:
            states.append(gc.isenabled())
            return consolidate(*args, **kwargs)

        def validating(*args: Any, **kwargs: Any) -> Any:
            states.append(gc.isenabled())
            return validate(*args, **kwargs)

        monkeypatch.setattr(v2_conversion, "consolidate_events", consolidating)
        monkeypatch.setattr(v2_conversion, "strict_findings", validating)
        assert gc.isenabled()
        build_documents(_stream())
        assert states == [False, False]
        assert gc.isenabled()

    def test_the_collector_is_on_again_after_a_stream_the_sdk_refuses(self) -> None:
        assert gc.isenabled()
        with pytest.raises(atif_sdk.ConsolidationError):
            build_documents([{"type": "event"}])
        assert gc.isenabled()

    def test_a_collector_that_was_off_stays_off(self) -> None:
        gc.disable()
        try:
            with collector_paused():
                assert not gc.isenabled()
            assert not gc.isenabled()
        finally:
            gc.enable()


def _document(*records: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def _trajectory_record(trajectory_id: str, **members: Any) -> dict[str, Any]:
    return {"type": "trajectory", "trajectory_id": trajectory_id, "trajectory": members}


def _step_record(trajectory_id: str, *event_ids: str, **members: Any) -> dict[str, Any]:
    step = {"step_id": 1, "source": "agent", "event_ids": list(event_ids), **members}
    return {"type": "step", "trajectory_id": trajectory_id, "step": step}


class TestForksInsideAStep:
    """A copy that holds an event of no own step names the event its trajectory branched after."""

    ROOT = _trajectory_record("s")
    RETRY = _trajectory_record("s#retry-1", parent_trajectory_id="s", parent_event_id="result")

    def test_a_copy_with_an_event_the_abandoned_records_added_names_its_fork(self) -> None:
        document = _document(
            self.ROOT,
            _step_record("s", "result", "second answer"),
            self.RETRY,
            _step_record("s#retry-1", "result", "first answer", original_trajectory_id="s"),
        )
        assert forks_inside_a_step(document) == {"result"}

    def test_an_event_of_an_action_counts(self) -> None:
        late = {"action_id": "toolu_a", "event_ids": ["call", "late result"]}
        document = _document(
            self.ROOT,
            _step_record("s", "call", actions=[{"action_id": "toolu_a", "event_ids": ["call"]}]),
            _trajectory_record("s#rewind-1", parent_trajectory_id="s", parent_event_id="prompt"),
            _step_record("s#rewind-1", "call", original_trajectory_id="s", actions=[late]),
        )
        assert forks_inside_a_step(document) == {"prompt"}

    def test_a_copy_of_the_step_as_it_stood_names_nothing(self) -> None:
        document = _document(
            self.ROOT,
            _step_record("s", "result", "late result"),
            _step_record("s", "second answer"),
            self.RETRY,
            _step_record("s#retry-1", "result", original_trajectory_id="s"),
            _step_record("s#retry-1", "first answer"),
        )
        assert forks_inside_a_step(document) == frozenset()

    def test_a_sibling_of_a_sibling_is_not_named_for_the_copy_it_repeats(self) -> None:
        document = _document(
            self.ROOT,
            _step_record("s", "result", "second answer"),
            self.RETRY,
            _step_record("s#retry-1", "result", "first answer", original_trajectory_id="s"),
            _step_record("s#retry-1", "its second step"),
            _trajectory_record(
                "s#retry-1#retry-1",
                parent_trajectory_id="s#retry-1",
                parent_event_id="first answer",
            ),
            _step_record("s#retry-1#retry-1", "result", "first answer", original_trajectory_id="s"),
            _step_record("s#retry-1#retry-1", "left behind"),
        )
        assert forks_inside_a_step(document) == {"result"}

    def test_a_copy_of_a_thread_outside_the_document_names_nothing(self) -> None:
        document = _document(
            self.ROOT, _step_record("s", "copied", original_trajectory_id="parent thread")
        )
        assert forks_inside_a_step(document) == frozenset()

    def test_a_document_with_no_copy_is_not_parsed(self) -> None:
        assert forks_inside_a_step(b"not json\n") == frozenset()

    def test_a_branch_between_two_steps_is_kept(self, tmp_path: Path) -> None:
        """A retry of a whole response is a trajectory of its own, and names no event."""
        session = FIXTURES["retry"]()
        conversion, _report = emit_claude_code_v2(session.write(tmp_path / "retry"))
        assert forks_inside_a_step(conversion.trajectories_document) == frozenset()
        assert b"#retry-1" in conversion.trajectories_document


def _two_calls() -> list[dict[str, Any]]:
    """One response with two shell commands: one fails and is interrupted, one succeeds."""
    root = {"session_id": SESSION, "trajectory_id": SESSION}

    def call(event_id: str, action: dict[str, Any]) -> dict[str, Any]:
        return action_event(
            **root, event_id=event_id, timestamp=_at(2), response_id="msg_0001", action=action
        )

    return [
        meta_record(),
        trajectory_event(
            **root, event_id="init", timestamp=_at(0), patch={"agent": {"name": "claude-code"}}
        ),
        step_event(
            **root,
            event_id="u1",
            timestamp=_at(1),
            step={"source": SOURCE_USER, "content": [text_part("build, then list")]},
        ),
        call(
            "a1",
            {
                "action_id": "call_a",
                "name": "Bash",
                "arguments": {"command": "make"},
                "output": [text_part("make: *** [all] Error 2")],
                "errored": True,
                "extensions": namespaced(
                    EXTENSION_NAMESPACE, {ACTION_EXIT_CODE: 2, ACTION_INTERRUPTED: True}
                ),
            },
        ),
        call(
            "a1#1",
            {
                "action_id": "call_b",
                "name": "Bash",
                "arguments": {"command": "ls"},
                "output": [text_part("README.md")],
                "errored": False,
            },
        ),
    ]


def _results(trajectory: dict[str, Any]) -> dict[str, Any]:
    """Each result's ``extra`` by the call it answers, the embedded subagents' included."""
    found: dict[str, Any] = {}
    pending = [trajectory]
    while pending:
        current = pending.pop()
        for step in current["steps"]:
            for result in (step.get("observation") or {}).get("results", []):
                found[result["source_call_id"]] = result.get("extra")
        pending.extend(current.get("subagent_trajectories", []))
    return found


class TestDowngradeToV1:
    def test_each_result_says_how_its_call_ended(self) -> None:
        _events, trajectories, _findings = build_documents(_two_calls())
        (trajectory,), _losses = downgrade_to_v1(trajectories)
        assert trajectory["schema_version"].startswith("ATIF-v1.")
        assert _results(trajectory) == {
            "call_a": {"is_error": True, "exit_code": 2, "interrupted": True},
            "call_b": {"is_error": False},
        }

    def test_a_subagents_results_say_it_too(self, tmp_path: Path) -> None:
        conversion, _report = emit_claude_code_v2(
            FIXTURES["subagent_with_sidecar"]().write(tmp_path)
        )
        (trajectory,), _losses = downgrade_to_v1(conversion.trajectories_document)
        assert trajectory["subagent_trajectories"]
        assert _results(trajectory) == {
            "toolu_spawn": {"is_error": False},
            "toolu_ls": {"is_error": False},
        }

    def test_a_call_the_document_says_nothing_of_gets_no_extra(self) -> None:
        _events, trajectories, _findings = build_documents(_stream())
        (trajectory,), _losses = downgrade_to_v1(trajectories)
        assert _results(trajectory) == {"call_a": None}

    def test_the_losses_are_one_entry_per_kind_with_its_count(self) -> None:
        _events, trajectories, _findings = build_documents(_two_calls())
        _trajectories, losses = downgrade_to_v1(trajectories)
        assert DowngradeLoss("actions", "Dropped v2-only fields on Action", 2) in losses
        assert (
            DowngradeLoss(
                "actions.canonical",
                "Dropped v2 canonical action overlay (type='shell_command') on Action",
                2,
            )
            in losses
        )
        # Two steps and two actions were each made from source records.
        assert (
            DowngradeLoss(
                "event_ids",
                "Dropped the ids of the source records a step or an action was made from",
                4,
            )
            in losses
        )
        kinds = [(loss.where, loss.what) for loss in losses]
        assert len(kinds) == len(set(kinds))
        assert kinds == sorted(kinds)
        assert not [loss for loss in losses if "call_a" in str(loss) or SESSION in str(loss)]

    def test_a_loss_reads_as_where_what_and_times(self) -> None:
        loss = DowngradeLoss("metrics", "Dropped v2-only StepMetrics fields", 3)
        assert str(loss) == "metrics: Dropped v2-only StepMetrics fields (3)"
