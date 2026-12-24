# SPDX-License-Identifier: Apache-2.0

"""The fidelity policy: what harbor's Claude Code -> ATIF conversion loses.

Pure value objects — no harbor import, no I/O. This module NAMES the known
upstream gaps (verified empirically against harbor==0.22.0 on 2026-08-22)
rather than fixing them; the converter's job today is honest loss accounting,
not repair. The unit tests pin each gap so a harbor version bump that changes
behavior trips the suite.

Codex CLI has its own taxonomy and its own gaps, in
:mod:`atif_converter.domain.codex_fidelity`. :class:`LossReport` is shared by
both: it holds whichever agent's record types and gaps it was built with, and
``to_json()`` flattens either family to the same ``loss_report.json`` shape,
so atif-duck reads one projection for every agent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from atif_converter.domain.codex_fidelity import CodexFidelityGap, CodexRecordType


class RecordType(Enum):
    """Taxonomy of raw Claude Code session JSONL record types.

    ``type`` field values seen in the wild, plus ``OTHER`` for anything new.
    Only USER and ASSISTANT records are converted by harbor 0.22.0; everything
    else is silently dropped (:attr:`FidelityGap.NON_MESSAGE_RECORDS_DROPPED`).

    A member here means the converter has SEEN the type, not that it keeps
    it: the repository's ``conformance/known_shapes.json`` (development
    data, not shipped) records what happens to each one (converted, captured
    or dropped), and a test holds that file and this enum to the same set of
    names. ``OTHER`` stays reserved for a type no release of this converter
    has looked at, so a rising ``other`` count in a loss report means a CLI
    release wrote something new.
    """

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    ATTACHMENT = "attachment"
    QUEUE_OPERATION = "queue-operation"
    MODE = "mode"
    LAST_PROMPT = "last-prompt"
    SUMMARY = "summary"
    PR_LINK = "pr-link"
    STARTED = "started"
    RESULT = "result"
    #: Claude Code's running session cost (``totalCostUSD`` + per-model usage).
    COST_STATE = "cost-state"
    PERMISSION_MODE = "permission-mode"
    #: The request the model received, stored beside the transcript: one
    #: ``api-request`` per call, which names its system prompt and tool
    #: definitions by ``shapeHash`` (an ``api-request-shape`` record) and its
    #: messages by hash (``api-request-blob`` records). ``api-request-route``
    #: names the provider the session's requests went to.
    API_REQUEST = "api-request"
    API_REQUEST_BLOB = "api-request-blob"
    API_REQUEST_SHAPE = "api-request-shape"
    API_REQUEST_ROUTE = "api-request-route"
    ATIS_LATCH = "atis-latch"
    #: A list of tool names for the session.
    TOOLS_USED = "tools-used"
    #: A forked subagent's link to the session and record it forked from.
    FORK_CONTEXT_REF = "fork-context-ref"
    #: Workflow journal entry, beside ``started`` and ``result``.
    LAUNCHED = "launched"
    CUSTOM_TITLE = "custom-title"
    AGENT_NAME = "agent-name"
    FILE_HISTORY_SNAPSHOT = "file-history-snapshot"
    FILE_HISTORY_DELTA = "file-history-delta"
    #: The name of the agent a session runs as (``agentSetting``), written when
    #: the CLI is started as a named agent (``claude --agent <name>``).
    AGENT_SETTING = "agent-setting"
    #: A tool call the CLI started: the call's id, the tool's name and input, the prompt
    #: and the row it follows. First met in sessions a host starts as a named agent; a
    #: recording keeps one for a call that writes a file. The released binary holds the
    #: name from Claude Code 2.1.349; which release first writes it is not established.
    #: Not read (:attr:`FidelityGap.CALL_STARTED_RECORDS_UNREAD`).
    CALL_STARTED = "call-started"
    OTHER = "other"


#: Record types harbor 0.22.0 actually converts into ATIF steps.
CONVERTIBLE_RECORD_TYPES: frozenset[RecordType] = frozenset({RecordType.USER, RecordType.ASSISTANT})


class FidelityGap(Enum):
    """The known conversion gaps of a Claude Code session.

    Members 2 to 7 are inherited from harbor 0.22.0's converter: each
    documents one loss verified against harbor's Claude Code conversion. Our
    converter (:mod:`atif_converter.domain.claude_code_conversion`) is a
    parity port of it, so these losses are OURS now, by choice: the parity
    oracle holds the port to harbor's output, and fixing a gap means deciding
    to diverge from that oracle on purpose. Member 8 names a file neither
    converter reads, and members 9 and 10 a record type and a record member
    neither reads.
    """

    #: (1) RETIRED. ``workflow_subagents_missed`` named harbor's discovery,
    #: ``rglob("subagents/*.jsonl")``, which cannot see workflow-nested side
    #: files. Our converter discovers every ``*.jsonl`` under the session's side
    #: directory itself, so the gap has no mechanism left to describe. The value
    #: is not reused; a corpus materialized before the port still carries it.

    #: (2) Only user/assistant events are converted; system / attachment /
    #: queue-operation / mode / last-prompt / summary records are silently dropped.
    #: The ones :mod:`atif_converter.domain.session_events` keeps (hooks, injected
    #: context, API errors, compaction boundaries, cost-state, mode changes) land
    #: in ``session_events.jsonl`` and count as ``records_captured``; the gap is
    #: observed only when something is left over after that.
    NON_MESSAGE_RECORDS_DROPPED = "non_message_records_dropped"

    #: (3) The parentUuid tree is flattened by timestamp sort, not chain-walked,
    #: so branch/rewind structure is lost.
    PARENT_CHAIN_FLATTENED = "parent_chain_flattened"

    #: (4) Subagent events are INLINED into the flat step list (marked only via
    #: ``extra.is_sidechain``) instead of ``subagent_trajectories`` embedding.
    SUBAGENTS_INLINED = "subagents_inlined"

    #: (5) No ``isCompactSummary`` handling — compaction summaries are not
    #: distinguished from ordinary user messages.
    COMPACT_SUMMARY_UNHANDLED = "compact_summary_unhandled"

    #: (6) Cache split partially preserved: ``cached_tokens`` = cache_read only;
    #: cache_creation survives only inside ``metrics.extra``.
    CACHE_SPLIT_PARTIAL = "cache_split_partial"

    #: (7) The event-level ``uuid`` is read only for dedup and never lands in
    #: ``Step.extra`` — step-to-raw-record identity is unrecoverable.
    #: (Verified 2026-08-22: step.extra carries requestId / message id /
    #: is_sidechain, never the event uuid.)
    UUID_NOT_PRESERVED = "uuid_not_preserved"

    #: (8) Not harbor's: the session's side directory holds a ``*.jsonl.record``
    #: file. Claude Code 2.1.339 on writes one,
    #: ``subagents/model-calls/calls.jsonl.record``: the request, prompt, stop
    #: reason and token usage of a model call made outside the main thread. In
    #: a recording that call is a compaction's summary request; whether other
    #: kinds of call write the file is not established. The file is not read:
    #: its records are in no count of this report and make no step and no
    #: ``session_events`` row. No step carries the tokens of those calls, so
    #: the trajectory's token sums and ``total_cost_usd`` leave them out.
    #: Claude Code's ``cost-state`` record counts them (in a 2.1.346 recording
    #: its token totals are the assistant records' usage plus this file's), so
    #: ``reported_cost_usd`` includes their cost, and the two cost figures of
    #: a session that compacted differ by those calls. This file is the only
    #: place that itemizes their usage. The source archive keeps the file.
    MODEL_CALL_RECORDS_UNREAD = "model_call_records_unread"

    #: (9) Not harbor's: the session holds ``call-started`` records
    #: (:attr:`RecordType.CALL_STARTED`), which are counted and dropped. A step's
    #: tool calls come from the ``tool_use`` blocks of assistant records alone,
    #: so a call that has a ``call-started`` record and no ``tool_use`` block
    #: is in no step. Whether a finished session holds such a call, and
    #: whether it ran, is not established.
    CALL_STARTED_RECORDS_UNREAD = "call_started_records_unread"

    #: (10) Not harbor's: an assistant record carries ``wireToolInputs``, a
    #: second copy of its tool calls' inputs keyed by call id, and a copy there
    #: is another JSON value than the input of the ``tool_use`` block of that
    #: id in the same record, or has no such block to compare with (or the
    #: member is no object). A tool call's stored arguments are the block's,
    #: as they always were; the copy is not read into the trajectory. Which of
    #: the two ran is not established. Seen in sessions a host starts as a
    #: named agent; the release the key starts at is not established.
    WIRE_TOOL_INPUTS_UNREAD = "wire_tool_inputs_unread"


#: Either agent's raw-record taxonomy. ``LossReport.record_counts`` is keyed
#: by one of these, and ``to_json()`` reads only ``.value``, so a report built
#: from Codex records serializes to the same shape as a Claude Code one.
type AnyRecordType = RecordType | CodexRecordType

#: Either agent's gap taxonomy. The two enums' values are disjoint (the Codex
#: members are namespaced ``codex_*``), so a mixed ``gaps_observed`` array
#: stays unambiguous about which policy each entry came from.
type AnyFidelityGap = FidelityGap | CodexFidelityGap


@dataclass(frozen=True, slots=True)
class LossReport:
    """Per-session loss accounting: raw-side census vs converted output.

    ``record_counts`` is the raw census by :class:`RecordType`;
    ``records_converted`` (became steps), ``records_captured`` (became
    ``session_events`` rows) and ``records_dropped`` partition the total;
    ``gaps_observed`` names which :class:`FidelityGap` members this session
    actually exhibits (a session with no subagents cannot observe gap 1 or 4).

    CENSUS SCOPE: ``record_counts`` covers every record of every ``*.jsonl``
    discovered under the session's side directory, at ANY depth and whether
    or not a ``subagents/`` part appears in its path. That is the same file
    set the adapter stages into harbor and the same set edges.jsonl is built
    from, so ``records_total`` equals the edges line count for any session.
    A side-file outside ``subagents/`` therefore raises ``records_total``
    (and, for a non-message type, ``records_dropped``) relative to a census
    scoped to ``subagents/`` alone.
    """

    record_counts: dict[AnyRecordType, int] = field(default_factory=dict)
    records_converted: int = 0
    records_dropped: int = 0
    records_captured: int = 0
    gaps_observed: frozenset[AnyFidelityGap] = frozenset()
    subagent_files_found: int = 0
    subagent_files_convertible: int = 0
    workflow_subagent_files_found: int = 0

    @property
    def records_total(self) -> int:
        """Total raw records counted in the census."""
        return sum(self.record_counts.values())

    def to_json(self) -> dict[str, int | dict[str, int] | list[str]]:
        """The CONTRACT ``loss_report.json`` document, JSON-serializable.

        Named by docs/CONTRACT.md ("loss_report.json — atif_converter
        LossReport.to_json()") and read back by atif-duck's
        ``_LOSS_REPORT_COLUMNS`` projection, so the keys here are wire
        contract. Enum members flatten to their string values;
        ``gaps_observed`` is sorted for deterministic output.
        """
        return {
            "record_counts": {
                record_type.value: count
                for record_type, count in sorted(
                    self.record_counts.items(), key=lambda kv: kv[0].value
                )
            },
            "records_total": self.records_total,
            "records_converted": self.records_converted,
            "records_captured": self.records_captured,
            "records_dropped": self.records_dropped,
            "gaps_observed": sorted(gap.value for gap in self.gaps_observed),
            "subagent_files_found": self.subagent_files_found,
            "subagent_files_convertible": self.subagent_files_convertible,
            "workflow_subagent_files_found": self.workflow_subagent_files_found,
        }
