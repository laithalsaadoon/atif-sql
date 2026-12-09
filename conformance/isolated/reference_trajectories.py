# SPDX-License-Identifier: Apache-2.0

"""Write ATIF trajectories with harbor's own models, and say which of their fields stay unset.

The engine leg loads what this prints into a corpus and a lake with no
transcript and none of this repository's conversion behind it: ATIF as the
reference implementation writes it, at the newest schema version the
installed harbor release writes.

It runs twice over the same text: with the harbor release ``uv.lock`` pins
(the development environment's interpreter), and with any other release in a
throwaway environment (``uv run --isolated --with harbor==X``). So it imports
the standard library and harbor, and nothing from this repository.

Two trajectories. The first sets every field the models of harbor 0.24.0
declare: a system, a user and several agent steps, tool calls with their
results, reasoning, metrics with token ids and log probabilities, a message
and a tool result made of content parts (text, image, audio), subagent
references in both forms, an embedded subagent trajectory, a step that made
no model call, and final metrics. The second sets only what the models
require, so a column that assumed an optional field shows up.

Each is built as plain data, validated by ``Trajectory.model_validate`` and
written back by ``Trajectory.to_json_dict``, so what is printed is what
harbor's own validators accepted and its own serializer wrote.

A newer release can declare a field these trajectories never set; loading
them then says nothing about that field. ``unset_fields`` lists every such
field, found by walking the model classes and the validated objects, so the
gap is reported instead of passing unseen.

Prints one JSON document::

    {
        "harbor_version": "0.24.0",
        "schema_version": "ATIF-v1.8",
        "trajectories": [{"id": "...", "trajectory": {...}}, ...],
        "rejected": ["<id>: <why the release's models refused it>", ...],
        "unset_fields": ["Step.some_new_field", ...],
    }
"""

from __future__ import annotations

import importlib.metadata
import json
import re
import sys
import typing
from typing import Any

from harbor.models.trajectories import Trajectory

#: The corpus session ids the two trajectories are stored under.
FULL_ID = "00000000-0000-7000-8000-0000000000a1"
MINIMAL_ID = "00000000-0000-7000-8000-0000000000a2"

_SUBAGENT_ID = "00000000-0000-7000-8000-0000000000b1"
_VERSION_NUMBER = re.compile(r"(\d+)\.(\d+)$")


def _version_key(schema_version: str) -> tuple[int, int]:
    match = _VERSION_NUMBER.search(schema_version)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


def newest_schema_version() -> str:
    """The newest ATIF schema version the installed models accept in ``schema_version``."""
    field = Trajectory.model_fields["schema_version"]
    accepted = [value for value in typing.get_args(field.annotation) if isinstance(value, str)]
    if not accepted:
        return str(field.default)
    return max(accepted, key=_version_key)


def _metrics(prompt: int, completion: int, cached: int, cost: float) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "cost_usd": cost,
        "prompt_token_ids": [101, 102, 103],
        "completion_token_ids": [201, 202],
        "logprobs": [-0.25, -1.5],
        "extra": {"cache_creation_input_tokens": 40},
    }


def _subagent(schema_version: str) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "session_id": FULL_ID,
        "trajectory_id": _SUBAGENT_ID,
        "agent": {"name": "reference-subagent", "version": "1.0.0"},
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-01-01T00:00:21Z",
                "source": "user",
                "message": "Count the lines of every file in the project.",
            },
            {
                "step_id": 2,
                "timestamp": "2026-01-01T00:00:22Z",
                "source": "agent",
                "message": "The project holds 2 files and 30 lines.",
                "metrics": {"prompt_tokens": 50, "completion_tokens": 12},
            },
        ],
    }


def _full_steps() -> list[dict[str, Any]]:
    return [
        {
            "step_id": 1,
            "timestamp": "2026-01-01T00:00:00Z",
            "source": "system",
            "message": "You are a coding agent working in a small example project.",
            "extra": {"kind": "system-prompt"},
        },
        {
            "step_id": 2,
            "timestamp": "2026-01-01T00:00:01Z",
            "source": "user",
            "message": "List the files in the project, then read the README.",
        },
        {
            "step_id": 3,
            "timestamp": "2026-01-01T00:00:05+00:00",
            "source": "agent",
            "model_name": "reference-model",
            "reasoning_effort": "medium",
            "message": "I will list the files and read the README.",
            "reasoning_content": "Two independent reads; run both.",
            "tool_calls": [
                {
                    "tool_call_id": "call_0001",
                    "function_name": "list_files",
                    "arguments": {"path": "."},
                    "extra": {"origin": "model"},
                },
                {
                    "tool_call_id": "call_0002",
                    "function_name": "read_file",
                    "arguments": {"path": "README.md", "limit": 20},
                },
            ],
            "observation": {
                "results": [
                    {
                        "source_call_id": "call_0001",
                        "content": "README.md\nmain.py",
                        "extra": {"exit_code": 0},
                    },
                    {"source_call_id": "call_0002", "content": "# Example\n\nA small project."},
                ]
            },
            "metrics": _metrics(1200, 80, 900, 0.0042),
            "is_copied_context": False,
            "llm_call_count": 1,
            "extra": {"turn": 1},
        },
        {
            "step_id": 4,
            "timestamp": "2026-01-01T00:00:10Z",
            "source": "user",
            "message": [
                {"type": "text", "text": "Here is a screenshot and a voice note."},
                {
                    "type": "image",
                    "source": {"media_type": "image/png", "path": "images/screenshot.png"},
                },
                {
                    "type": "audio",
                    "source": {
                        "media_type": "audio/wav",
                        "path": "audio/note.wav",
                        "duration_sec": 2.5,
                    },
                },
            ],
        },
        {
            "step_id": 5,
            "timestamp": "2026-01-01T00:00:20Z",
            "source": "agent",
            "model_name": "reference-model",
            "reasoning_effort": 0.5,
            "message": "I will hand the line count to a subagent and render the chart.",
            "tool_calls": [
                {
                    "tool_call_id": "call_0003",
                    "function_name": "delegate",
                    "arguments": {"task": "count lines"},
                },
                {
                    "tool_call_id": "call_0004",
                    "function_name": "render_chart",
                    "arguments": {"kind": "bar"},
                },
            ],
            "observation": {
                "results": [
                    {
                        "source_call_id": "call_0003",
                        "content": "The project holds 2 files and 30 lines.",
                        "subagent_trajectory_ref": [
                            {"trajectory_id": _SUBAGENT_ID, "session_id": FULL_ID},
                            {
                                "trajectory_path": "subagents/second.json",
                                "extra": {"note": "stored beside this trajectory"},
                            },
                        ],
                    },
                    {
                        "source_call_id": "call_0004",
                        "content": [
                            {"type": "text", "text": "The chart is attached."},
                            {
                                "type": "image",
                                "source": {"media_type": "image/jpeg", "path": "images/chart.jpg"},
                            },
                        ],
                    },
                ]
            },
            "metrics": _metrics(2000, 150, 1800, 0.0061),
            "llm_call_count": 2,
        },
        {
            "step_id": 6,
            "timestamp": "2026-01-01T00:00:30Z",
            "source": "agent",
            "message": "Formatting the answer.",
            "tool_calls": [
                {
                    "tool_call_id": "call_0005",
                    "function_name": "format_text",
                    "arguments": {"style": "plain"},
                }
            ],
            "observation": {"results": [{"source_call_id": "call_0005", "content": "done"}]},
            "llm_call_count": 0,
        },
        {
            "step_id": 7,
            "timestamp": "2026-01-01T00:00:31Z",
            "source": "agent",
            "model_name": "reference-model",
            "message": "The project has a README and one module; the chart is attached.",
            "metrics": {"prompt_tokens": 2300, "completion_tokens": 40},
            "llm_call_count": 1,
        },
    ]


def full_document(schema_version: str) -> dict[str, Any]:
    """A trajectory that sets every field the models of harbor 0.24.0 declare."""
    return {
        "schema_version": schema_version,
        "session_id": FULL_ID,
        "trajectory_id": FULL_ID,
        "agent": {
            "name": "reference-agent",
            "version": "1.0.0",
            "model_name": "reference-model",
            "tool_definitions": [
                {"type": "function", "function": {"name": "list_files", "parameters": {}}},
                {"type": "function", "function": {"name": "read_file", "parameters": {}}},
            ],
            "extra": {"cwd": "/home/dev/example", "git": {"branch": "main"}},
        },
        "steps": _full_steps(),
        "notes": "Written by the reference implementation; no transcript is behind it.",
        "final_metrics": {
            "total_prompt_tokens": 5500,
            "total_completion_tokens": 270,
            "total_cached_tokens": 2700,
            "total_cost_usd": 0.0103,
            "total_steps": 7,
            "extra": {"reported_cost_usd": 0.0103},
        },
        "continued_trajectory_ref": "continued/next.json",
        "extra": {"purpose": "conformance"},
        "subagent_trajectories": [_subagent(schema_version)],
    }


def minimal_document(schema_version: str) -> dict[str, Any]:
    """A trajectory that sets only what the models require."""
    return {
        "schema_version": schema_version,
        "agent": {"name": "reference-agent", "version": "1.0.0"},
        "steps": [{"step_id": 1, "source": "user", "message": "Say hello."}],
    }


def _is_model(candidate: object) -> bool:
    return isinstance(candidate, type) and hasattr(candidate, "model_fields")


def _models_in(annotation: object) -> list[type]:
    """Every model class an annotation mentions, at any depth of its type arguments."""
    if _is_model(annotation):
        return [typing.cast("type", annotation)]
    return [model for argument in typing.get_args(annotation) for model in _models_in(argument)]


def declared_fields(root: type) -> set[str]:
    """``Model.field`` for every field of ``root`` and of every model it can hold."""
    declared: set[str] = set()
    seen: set[type] = set()
    pending = [root]
    while pending:
        model = pending.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, field in typing.cast("Any", model).model_fields.items():
            declared.add(f"{model.__name__}.{name}")
            pending.extend(_models_in(field.annotation))
    return declared


def set_fields(value: object, found: set[str]) -> None:
    """Add ``Model.field`` for every field holding a value, in ``value`` and all it holds."""
    if isinstance(value, list):
        for item in typing.cast("list[object]", value):
            set_fields(item, found)
        return
    if not _is_model(type(value)):
        return
    for name in type(typing.cast("Any", value)).model_fields:
        held = getattr(value, name)
        if held is not None:
            found.add(f"{type(value).__name__}.{name}")
            set_fields(held, found)


def build_report() -> dict[str, Any]:
    """The document this script prints."""
    schema_version = newest_schema_version()
    documents = {
        FULL_ID: full_document(schema_version),
        MINIMAL_ID: minimal_document(schema_version),
    }
    trajectories: list[dict[str, Any]] = []
    rejected: list[str] = []
    found: set[str] = set()
    for identifier, document in documents.items():
        try:
            trajectory = Trajectory.model_validate(document)
        except ValueError as exc:
            rejected.append(f"{identifier}: {str(exc).splitlines()[0]}")
            continue
        set_fields(trajectory, found)
        trajectories.append({"id": identifier, "trajectory": trajectory.to_json_dict()})
    return {
        "harbor_version": importlib.metadata.version("harbor"),
        "schema_version": schema_version,
        "trajectories": trajectories,
        "rejected": rejected,
        "unset_fields": sorted(declared_fields(Trajectory) - found),
    }


if __name__ == "__main__":
    json.dump(build_report(), sys.stdout)
    sys.stdout.write("\n")
