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
)
from atif_converter.domain.v2.events import (
    SOURCE_AGENT,
    SOURCE_USER,
    action_event,
    meta_record,
    step_event,
    text_part,
    trajectory_event,
)
from atif_converter.infrastructure import atif_sdk
from atif_converter.infrastructure.atif_sdk import consolidate_events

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
