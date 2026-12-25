# SPDX-License-Identifier: Apache-2.0

"""Synthetic sessions in which the converter writes one step of a session as several steps.

A step's number in its session follows the rule the ATIF v1 conversion
followed, and the ATIF v2 emitters end a step where a model call ends. Where
the two disagree, one numbered step is written as several steps that state
the same number: the first is the row of the step-level relations and the
later ones are its parts. These are the shapes that make it happen, written
by hand with the converter's own fixture builders
(``packages/atif-converter/tests``):

* a Codex rollout none of whose responses is ended by a usage record or a
  ``token_count`` event, so a call, its output and the answer after it are
  one numbered step and two model calls;
* the same with usage on one turn only, and with one ``token_count`` at the
  end of a turn;
* a Claude Code transcript in which one ``message.id`` is on two sibling
  paths, so the response is one numbered step and two steps of the document.

Beside them, Codex rollouts that write the ``token_usage_record`` of one
response twice (:data:`REPEATED_USAGE`): the response is one numbered step and
one step of the document, wherever the second record sits.

And two shapes whose second step states no number of its own
(:data:`STRANDED_ROLLOUTS`, :data:`STRANDED_SESSIONS`): a Codex prompt written between a call and that
call's output, and two Claude Code assistant records with no ``message.id``
that continue from one record.

Not a test module: the tests that hold these shapes import it.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any, Final

_PACKAGES: Final = Path(__file__).resolve().parents[2]


def _test_module(package: str, name: str) -> Any:
    """A module of another package's tests tree, imported the way pytest imports it."""
    directory = str(_PACKAGES / package / "tests")
    if directory not in sys.path:
        sys.path.insert(0, directory)
    return importlib.import_module(name)


claude = _test_module("atif-converter", "v2_claude_code_fixtures")
codex = _test_module("atif-converter", "v2_codex_fixtures")

#: The two answers of every Codex rollout here, each after a tool output.
FIRST_ANSWER: Final = "The first answer names a zebra."
SECOND_ANSWER: Final = "The second answer names a quokka."


def _turn(rollout: Any, number: int, answer: str) -> None:
    """A prompt, reasoning, words before a call, the call, its output and the answer."""
    rollout.start_turn()
    rollout.user(f"Question {number}.")
    rollout.reasoning()
    rollout.assistant(f"Looking into question {number}.", phase="commentary")
    rollout.call("exec_command", {"cmd": f"make target{number}"}, f"call_{number}")
    rollout.output(f"call_{number}", "Process exited with code 0\nOutput:\nok\n")
    rollout.assistant(answer)


def _counted(rollout: Any, usage: dict[str, int]) -> None:
    """A ``token_count`` event for a response that used ``usage``."""
    rollout.respond("resp_unwritten", usage)
    rollout.token_count()


def no_usage() -> list[dict[str, Any]]:
    """Two turns, and no usage record or ``token_count`` event anywhere."""
    rollout = codex.Rollout(usage_records=False)
    for number, answer in ((1, FIRST_ANSWER), (2, SECOND_ANSWER)):
        _turn(rollout, number, answer)
        rollout.complete()
    return rollout.records


def usage_on_one_turn() -> list[dict[str, Any]]:
    """The first turn's responses each end with a ``token_count``; the second turn has none."""
    rollout = codex.Rollout(usage_records=False)
    rollout.start_turn()
    rollout.user("Question 1.")
    rollout.assistant("Looking into question 1.", phase="commentary")
    rollout.call("exec_command", {"cmd": "make target1"}, "call_1")
    _counted(rollout, codex.usage_block(1000, 40))
    rollout.output("call_1", "Process exited with code 0\nOutput:\nok\n")
    rollout.assistant(FIRST_ANSWER)
    _counted(rollout, codex.usage_block(1300, 12))
    rollout.complete()
    _turn(rollout, 2, SECOND_ANSWER)
    rollout.complete()
    return rollout.records


def usage_at_the_end_of_a_turn() -> list[dict[str, Any]]:
    """One turn whose only ``token_count`` follows its answer."""
    rollout = codex.Rollout(usage_records=False)
    _turn(rollout, 1, FIRST_ANSWER)
    _counted(rollout, codex.usage_block(1300, 12))
    rollout.complete()
    return rollout.records


def _usage_record_again(place: str) -> list[dict[str, Any]]:
    """A call's response whose ``token_usage_record`` is written a second time at ``place``."""
    rollout = codex.Rollout()
    rollout.start_turn()
    rollout.user("Question 1.")
    rollout.assistant("Looking into question 1.", phase="commentary")
    rollout.call("exec_command", {"cmd": "make target1"}, "call_1")
    usage = codex.usage_block(1000, 40)
    rollout.respond("resp_1", usage)
    again = {"response_id": "resp_1", "turn_id": codex.TURN, "usage": dict(usage)}
    if place == "record":
        rollout.add("token_usage_record", again)
    rollout.token_count()
    if place == "event":
        rollout.add("token_usage_record", again)
    rollout.output("call_1", "Process exited with code 0\nOutput:\nok\n")
    if place == "output":
        rollout.add("token_usage_record", again)
    rollout.assistant(FIRST_ANSWER)
    rollout.close("resp_2", codex.usage_block(1300, 12))
    rollout.complete()
    return rollout.records


def usage_record_again_after_the_record() -> list[dict[str, Any]]:
    """The second record directly follows the first."""
    return _usage_record_again("record")


def usage_record_again_after_the_event() -> list[dict[str, Any]]:
    """The second record follows the response's ``token_count`` event."""
    return _usage_record_again("event")


def usage_record_again_after_the_output() -> list[dict[str, Any]]:
    """The second record follows the output of the response's call."""
    return _usage_record_again("output")


def response_on_two_paths() -> Any:
    """A response whose ``message.id`` is on two sibling paths of a Claude Code transcript."""
    log = claude.Log()
    log.user("u1", 1, "go")
    log.assistant("a1", 2, [claude.text("first try")], message_id="msg_1")
    log.user("u2", 3, "next", parent="a1")
    log.assistant("a2", 4, [claude.text("second")], message_id="msg_2", parent="u2")
    log.assistant("a1r", 5, [claude.text("first try again")], message_id="msg_1", parent="u1")
    return claude.Session(main=log.records)


def prompt_between_a_call_and_its_output() -> list[dict[str, Any]]:
    """A Codex prompt written after a response's call and before that call's output."""
    rollout = codex.Rollout()
    rollout.start_turn()
    rollout.user("Question 1.")
    rollout.assistant("Looking into question 1.", phase="commentary")
    rollout.call("exec_command", {"cmd": "make target1"}, "call_1")
    rollout.close("resp_1", codex.usage_block(1000, 40))
    rollout.user("Check the second target as well.")
    rollout.output("call_1", "Process exited with code 0\nOutput:\nok\n")
    rollout.assistant(FIRST_ANSWER)
    rollout.close("resp_2", codex.usage_block(1300, 12))
    rollout.complete()
    return rollout.records


def answers_with_no_message_id_on_two_paths() -> Any:
    """Two Claude Code assistant records with no ``message.id`` that continue from one prompt.

    Neither states a stop reason, so the first is still open when the second is read.
    """
    log = claude.Log()
    log.user("u1", 1, "go")
    for uuid, second, said in (("a1", 2, "first try"), ("a2", 3, "second try")):
        record = log.assistant(
            uuid, second, [claude.text(said)], message_id="unused", stop=None, parent="u1"
        )
        del record["message"]["id"]
    log.user("u2", 4, "next", parent="a2")
    log.assistant("a3", 5, [claude.text("done")], message_id="msg_3", parent="u2")
    return claude.Session(main=log.records)


#: Each Codex rollout here, by name.
ROLLOUTS: Final = {
    "no_usage": no_usage,
    "usage_on_one_turn": usage_on_one_turn,
    "usage_at_the_end_of_a_turn": usage_at_the_end_of_a_turn,
}

#: Each Codex rollout here that states one response's usage record twice, by name.
REPEATED_USAGE: Final = {
    "usage_record_again_after_the_record": usage_record_again_after_the_record,
    "usage_record_again_after_the_event": usage_record_again_after_the_event,
    "usage_record_again_after_the_output": usage_record_again_after_the_output,
}

#: The Codex rollout and the Claude Code session here in which no step states
#: a number the ATIF v1 conversion gave one, by name.
STRANDED_ROLLOUTS: Final = {
    "prompt_between_a_call_and_its_output": prompt_between_a_call_and_its_output,
}
STRANDED_SESSIONS: Final = {
    "answers_with_no_message_id_on_two_paths": answers_with_no_message_id_on_two_paths,
}

#: Each Claude Code session here in which one numbered step is several steps, by name.
SESSIONS: Final = {"response_on_two_paths": response_on_two_paths}
