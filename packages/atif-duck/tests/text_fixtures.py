# SPDX-License-Identifier: Apache-2.0

"""Synthetic sessions with chosen text, for the text index and ranked search tests.

``duck_fixtures.build_corpus`` writes two fixed sessions. The tests here need
sessions whose messages, tool arguments and tool results say particular
things, so :func:`write_session` writes one from a short description: a list
of :class:`Turn`, each a step with a message and any number of tool calls.
The artifacts are the contract-shaped four a corpus session holds, with no
dependency on atif-corpus or atif-converter. Every word in them is made up
for the tests.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    import duckdb

    from atif_duck.infrastructure.lake import LakeLayout

#: When the first step of a session written without ``start`` happens.
DEFAULT_START = datetime(2026, 8, 20, 10, 0, 0, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Call:
    """One tool call of a step: its name, its arguments, and what came back."""

    name: str
    arguments: dict[str, Any]
    result: str = "ok"


@dataclass(frozen=True, slots=True)
class Turn:
    """One step: who wrote it, what it says, and the tool calls it made."""

    message: str = ""
    source: str = "agent"
    calls: tuple[Call, ...] = field(default=())


def trajectory(
    session_id: str, turns: list[Turn], *, start: datetime = DEFAULT_START
) -> dict[str, Any]:
    """An ATIF trajectory whose steps are ``turns``, one minute apart from ``start``."""
    steps: list[dict[str, Any]] = []
    for index, turn in enumerate(turns, start=1):
        moment = start + timedelta(minutes=index - 1)
        step: dict[str, Any] = {
            "step_id": index,
            "timestamp": moment.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "source": turn.source,
            "message": turn.message,
            "extra": {"is_sidechain": False, "source_uuids": [f"{session_id[:8]}-{index}"]},
        }
        if turn.source == "agent":
            step["model_name"] = "claude-opus-4-6"
            step["metrics"] = {"prompt_tokens": 10, "completion_tokens": 2, "cached_tokens": 0}
            step["llm_call_count"] = 1
        if turn.calls:
            step["tool_calls"] = [
                {
                    "tool_call_id": f"call-{index}-{position}",
                    "function_name": call.name,
                    "arguments": call.arguments,
                }
                for position, call in enumerate(turn.calls)
            ]
            step["observation"] = {
                "results": [
                    {"source_call_id": f"call-{index}-{position}", "content": call.result}
                    for position, call in enumerate(turn.calls)
                ]
            }
        steps.append(step)
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": session_id,
        "agent": {
            "name": "claude-code",
            "version": "2.1.218",
            "model_name": "claude-opus-4-6",
            "extra": {"cwds": ["/home/alice/proj"], "git_branches": ["main"]},
        },
        "steps": steps,
        "final_metrics": {
            "total_prompt_tokens": 10 * len(steps),
            "total_completion_tokens": 2 * len(steps),
            "total_cached_tokens": 0,
            "total_cost_usd": 0.0,
            "total_steps": len(steps),
            "extra": {},
        },
    }


def write_session(
    corpus_root: Path, session_id: str, turns: list[Turn], *, start: datetime = DEFAULT_START
) -> Path:
    """Write (or replace) one session's artifacts under ``corpus_root``; return its directory."""
    session_dir = corpus_root / "sessions" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    document = trajectory(session_id, turns, start=start)
    (session_dir / "trajectory.json").write_text(json.dumps(document, separators=(",", ":")))
    edges = [
        {
            "uuid": f"{session_id[:8]}-{index}",
            "parent_uuid": f"{session_id[:8]}-{index - 1}" if index > 1 else None,
            "message_id": None,
            "type": "user" if turn.source == "user" else "assistant",
            "ts": document["steps"][index - 1]["timestamp"],
            "is_sidechain": False,
            "is_compact_summary": False,
            "source_file": "transcript.jsonl",
            "tool_use_ids": [],
        }
        for index, turn in enumerate(turns, start=1)
    ]
    (session_dir / "edges.jsonl").write_text("".join(json.dumps(edge) + "\n" for edge in edges))
    (session_dir / "loss_report.json").write_text(
        json.dumps(
            {
                "record_counts": {"user": 1, "assistant": max(len(turns) - 1, 0)},
                "records_total": len(turns),
                "records_converted": len(turns),
                "records_dropped": 0,
                "gaps_observed": [],
                "subagent_files_found": 0,
                "subagent_files_convertible": 0,
                "workflow_subagent_files_found": 0,
            }
        )
    )
    (session_dir / "meta.json").write_text(
        json.dumps(
            {
                "session_id": session_id,
                "source_mtime_ns": 1755861600000000000,
                "source_files": ["transcript.jsonl"],
                "harbor_version": "0.22.0",
                "converter_version": "0.1.0",
                "materialized_at": "2026-08-22T00:00:00Z",
            }
        )
    )
    return session_dir


def stored_passages(layout: LakeLayout) -> list[tuple[Any, ...]]:
    """Every row of the lake's text index, sorted: what a build or a sync left on disk."""
    import duckdb as _duckdb

    from atif_duck.domain.sql_literal import sql_literal
    from atif_duck.infrastructure.text_index import TextIndexLayout

    con = _duckdb.connect()
    try:
        con.execute("LOAD lance")
        dataset = TextIndexLayout.under(layout.root).dataset_path
        rows = con.execute(
            "SELECT corpus, session_id, step_id, surface, tool_name, part, text, ts, source, kind "
            f"FROM {sql_literal(str(dataset))}"
        ).fetchall()
    finally:
        con.close()
    return sorted(rows, key=repr)


def search(
    con: duckdb.DuckDBPyConnection, query: str, top_k: int = 10, scope: str = ""
) -> list[dict[str, Any]]:
    """``search_text(query, top_k[, scope])`` as row dicts, in rank order."""
    cursor = con.execute(f"SELECT * FROM search_text(?, ?{scope})", [query, top_k])
    columns = [d[0] for d in cursor.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
