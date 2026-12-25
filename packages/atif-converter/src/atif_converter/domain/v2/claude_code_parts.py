# SPDX-License-Identifier: Apache-2.0

"""What one Claude Code record's fields are in ATIF v2: content parts, metrics, approvals, stop reasons.

The pure, stateless half of the Claude Code map
(:mod:`atif_converter.domain.v2.claude_code` holds the walk over a session and
the table of every field). Each function here reads one raw value and returns
the ATIF v2 value for it, or ``None`` when the log does not state one.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from atif_converter.domain import pricing
from atif_converter.domain.blobs import BlobRef
from atif_converter.domain.v2 import EXTENSION_NAMESPACE
from atif_converter.domain.v2.claude_code_paths import Instant
from atif_converter.domain.v2.events import (
    data_part,
    reasoning_part,
    text_part,
    utc_timestamp,
    without_none,
)

type Record = dict[str, Any]
type Part = dict[str, Any]

#: The model name Claude Code gives a message it wrote itself (an API error, an
#: interruption notice): no model was called.
SYNTHETIC_MODEL: Final = "<synthetic>"

#: The namespace the ATIF specification reads an explicit call count from: a
#: step that states ``llm_call_count`` there is counted as that many model
#: calls, and one with no metrics is otherwise counted as one.
V1_NAMESPACE: Final = "com.harborframework.v1"

#: The text of a user record the harness writes when the user interrupts.
INTERRUPT_MARKERS: Final = frozenset(
    {"[Request interrupted by user]", "[Request interrupted by user for tool use]"}
)

#: Anthropic ``stop_reason`` -> ATIF ``stop_reason``. The second member says
#: whether the raw value is kept beside it because the map is not one to one.
_STOP_REASONS: Final[Mapping[str, tuple[str, bool]]] = {
    "tool_use": ("tools", False),
    "end_turn": ("completed", False),
    "stop_sequence": ("completed", True),
    "max_tokens": ("max_tokens", False),
    "refusal": ("refused", False),
    "model_context_window_exceeded": ("context_limit", True),
}

#: The ``effort`` values of an assistant record that are ATIF ``reasoning_effort`` values.
_REASONING_EFFORTS: Final = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})

#: ``compactMetadata.trigger`` -> ATIF ``compaction.trigger``.
_COMPACTION_TRIGGERS: Final[Mapping[str, str]] = {"auto": "limit", "manual": "manual"}

#: ``permissionDecision.decision`` -> ATIF ``approval.decision``.
_APPROVAL_DECISIONS: Final[Mapping[str, str]] = {"accept": "approved", "reject": "rejected"}

#: What the harness writes when the user refuses a call at the permission
#: prompt: the record's ``toolUseResult``, and the first words of the result.
_USER_REJECTION_RESULT: Final = "User rejected tool use"
_USER_REJECTION_TEXT: Final = "The user doesn't want to proceed with this tool use"

#: The usage members ATIF has typed fields for; the rest of ``usage`` is kept as written.
_TYPED_USAGE_KEYS: Final = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    }
)

#: Claude Code's first line on a failed ``Bash`` call.
_EXIT_CODE_RE: Final = re.compile(r"\A(?:Error: )?Exit code (-?\d+)\b")
_EXIT_CODE_TOOLS: Final = frozenset({"Bash"})

_OPENROUTER_REASONING: Final = "openrouter.reasoning:"
_EPOCH: Final = Instant(datetime.fromtimestamp(0, tz=UTC), "1970-01-01T00:00:00Z")


def text_of(value: object) -> str | None:
    """``value`` when it is a non-empty string."""
    return value if isinstance(value, str) and value else None


def mapping_of(value: object) -> dict[str, Any] | None:
    """``value`` when it is a JSON object."""
    return value if isinstance(value, dict) else None


def count_of(value: object) -> int:
    """A token count: ``value`` when it is a non-negative integer, else zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def instant_of(value: object) -> Instant | None:
    """A record's ``timestamp`` as an :class:`Instant`, or ``None`` when it is not a time."""
    stamp = utc_timestamp(value)
    if stamp is None:
        return None
    parseable = f"{stamp[:-1]}+00:00" if stamp.endswith(("Z", "z")) else stamp
    try:
        return Instant(datetime.fromisoformat(parseable), stamp)
    except ValueError:
        return None


def epoch() -> Instant:
    """The time given to a record when no record before it states one."""
    return _EPOCH


def ours(members: Mapping[str, Any]) -> dict[str, Any] | None:
    """``extensions`` holding ``members`` under this project's namespace, or ``None`` when empty."""
    kept = without_none(members)
    return {EXTENSION_NAMESPACE: kept} if kept else None


def blob_part(ref: BlobRef) -> Part:
    """An attachment the blob store holds: an ``image`` part, or a ``document`` part for other bytes."""
    source = {
        "digest": f"urn:sha256:{ref.sha256}",
        "media_type": ref.media_type,
        "size_bytes": ref.byte_count,
    }
    return {"type": "image" if ref.is_image else "document", "source": source}


def image_entries(refs: Sequence[BlobRef]) -> list[dict[str, Any]]:
    """The ``images`` member for ``refs``: one entry per ``image/*`` attachment."""
    return [
        without_none(
            {
                "media_type": ref.media_type,
                "sha256": ref.sha256,
                "bytes": ref.byte_count,
                "width": ref.width,
                "height": ref.height,
            }
        )
        for ref in refs
        if ref.is_image
    ]


def _placeholders(refs: Sequence[BlobRef]) -> dict[str, BlobRef]:
    return {ref.placeholder(): ref for ref in refs}


def _joined(parts: list[Part], text: str) -> None:
    """Add ``text`` to ``parts``, on its own paragraph when the part before it is text too."""
    if parts and parts[-1].get("type") == "text":
        parts[-1]["text"] = f"{parts[-1]['text']}\n\n{text}"
    else:
        parts.append(text_part(text))


def user_parts(content: object, refs: Sequence[BlobRef]) -> list[Part]:
    """The content parts of a user record's message, tool results left out.

    A string is one text part, byte for byte. In a list, a text block is a
    text part (blocks that follow each other are one part, a blank line
    between them, as the v1 step's ``message`` joined them), a block the blob
    pass replaced is the attachment's part, and any other block is a ``data``
    part. Text that is empty or all whitespace is no part.
    """
    if isinstance(content, str):
        return [text_part(content)] if content.strip() else []
    if not isinstance(content, list):
        if content in (None, ""):
            return []
        text = json.dumps(content, ensure_ascii=False)
        return [text_part(text)]
    held = _placeholders(refs)
    parts: list[Part] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            continue
        text = block.get("text") if isinstance(block, dict) else None
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(text, str):
            ref = held.get(text)
            if ref is not None:
                parts.append(blob_part(ref))
            elif text.strip():
                _joined(parts, text)
        elif isinstance(block, dict):
            parts.append(data_part(block))
        elif isinstance(block, str):
            if block.strip():
                _joined(parts, block)
        elif block is not None:
            _joined(parts, json.dumps(block, ensure_ascii=False))
    return parts


def result_parts(content: object, refs: Sequence[BlobRef]) -> list[Part]:
    """The ``output`` parts of a tool result's ``content``, in block order."""
    if isinstance(content, str):
        return [text_part(content)] if content else []
    if isinstance(content, dict):
        return [data_part(content)]
    if not isinstance(content, list):
        return [] if content is None else [text_part(json.dumps(content, ensure_ascii=False))]
    held = _placeholders(refs)
    parts: list[Part] = []
    for item in content:
        text = item.get("text") if isinstance(item, dict) else item
        if isinstance(item, dict) and not (item.get("type") == "text" and isinstance(text, str)):
            parts.append(data_part(item))
        elif isinstance(text, str):
            ref = held.get(text)
            if ref is not None:
                parts.append(blob_part(ref))
            elif text:
                parts.append(text_part(text))
        elif item is not None:
            parts.append(text_part(json.dumps(item, ensure_ascii=False)))
    return parts


def _redacted_reasoning(block: Record) -> Part | None:
    """A ``redacted_thinking`` block: the provider's opaque payload as the part's signature.

    OpenRouter passes plain reasoning from other models through this envelope
    (``openrouter.reasoning:<base64 JSON>``); its ``text`` is the part's text.
    """
    data = text_of(block.get("data"))
    if data is None:
        return None
    text: str | None = None
    if data.startswith(_OPENROUTER_REASONING):
        payload = data[len(_OPENROUTER_REASONING) :]
        try:
            inner = json.loads(base64.b64decode(payload + "==").decode("utf-8", "replace"))
        except (binascii.Error, ValueError):
            inner = None
        text = text_of(inner.get("text")) if isinstance(inner, dict) else None
    part = reasoning_part(text, signature=data)
    part["extensions"] = {EXTENSION_NAMESPACE: {"redacted": True}}
    return part


def _reasoning(block: Record) -> Part | None:
    """A ``thinking`` block: its text and the provider's signature; ``None`` when it has neither."""
    raw = block.get("thinking") if block.get("text") is None else block.get("text")
    text = text_of(raw)
    signature = text_of(block.get("signature"))
    if text is None and signature is None:
        return None
    return reasoning_part(text, signature=signature)


def assistant_part(block: object) -> Part | None:
    """The content part of one assistant block that is not a tool call, or ``None`` for an empty one."""
    if not isinstance(block, dict):
        return text_part(str(block)) if block is not None and str(block).strip() else None
    kind = text_of(block.get("type"))
    if kind in {"thinking", "reasoning", "analysis"}:
        return _reasoning(block)
    if kind == "redacted_thinking":
        return _redacted_reasoning(block)
    text = block.get("code") if kind == "code" else block.get("text")
    if isinstance(text, str) and kind in {"text", "code"}:
        return text_part(text) if text.strip() else None
    return data_part(block)


def tool_arguments(block: Record) -> dict[str, Any]:
    """A ``tool_use`` block's ``input`` as the action's arguments: itself, or wrapped when not an object."""
    raw = block.get("input")
    if isinstance(raw, dict):
        return raw
    return {} if raw is None else {"input": raw}


def stop_reason_of(message: Record, *, api_error: bool) -> tuple[str | None, str | None]:
    """``(ATIF stop_reason, raw value to keep beside it)`` for an assistant message."""
    raw = text_of(message.get("stop_reason"))
    if api_error:
        return "errored", raw
    if raw is None:
        return None, None
    mapped = _STOP_REASONS.get(raw)
    if mapped is None:
        return None, raw
    return mapped[0], raw if mapped[1] else None


def model_of(record: Record, message: Record) -> dict[str, Any] | None:
    """The step's ``model``: its name, and the reasoning effort the record states."""
    name = text_of(message.get("model"))
    if name is None or name == SYNTHETIC_MODEL:
        return None
    effort = record.get("effort")
    model: dict[str, Any] = {"name": name}
    if isinstance(effort, str) and effort in _REASONING_EFFORTS:
        model["reasoning_effort"] = effort
    return model


def unmapped_effort(record: Record) -> object:
    """A record's ``effort`` when it is not an ATIF ``reasoning_effort`` value, else ``None``."""
    effort = record.get("effort")
    return None if isinstance(effort, str) and effort in _REASONING_EFFORTS else effort


def _cache_split(usage: Record) -> pricing.CacheCreationSplit | None:
    creation = usage.get("cache_creation")
    if not isinstance(creation, dict):
        return None

    def count(key: str) -> int | None:
        value = creation.get(key)
        return value if type(value) is int else None

    return pricing.CacheCreationSplit(
        ephemeral_5m_input_tokens=count("ephemeral_5m_input_tokens"),
        ephemeral_1h_input_tokens=count("ephemeral_1h_input_tokens"),
    )


def _estimated_cost(model: str | None, usage: Record, prompt: int, completion: int) -> float | None:
    """The price of one response from the price table, or ``None`` when it cannot be priced."""
    if model is None or (prompt <= 0 and completion <= 0):
        return None
    tier = usage.get("service_tier")
    try:
        priced = pricing.priced_cost_per_token(
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            cache_creation_input_tokens=count_of(usage.get("cache_creation_input_tokens")),
            cache_read_input_tokens=count_of(usage.get("cache_read_input_tokens")),
            service_tier=tier if isinstance(tier, str) else None,
            cache_creation_split=_cache_split(usage),
        )
    except Exception:  # noqa: BLE001 - a response no rule prices is unpriced, never a failed session
        return None
    return None if priced is None else priced[0] + priced[1]


def metrics_of(usage: object, model: str | None) -> dict[str, Any] | None:
    """One response's ``metrics`` from its last ``usage``.

    ``input_tokens`` counts every prompt token: the uncached ones, the ones
    read from the cache and the ones written to it. ``reasoning_tokens`` is
    ``usage.output_tokens_details.thinking_tokens`` when it does not exceed
    the output count. The cost is the price table's estimate.
    """
    if not isinstance(usage, dict):
        return None
    cache_read = count_of(usage.get("cache_read_input_tokens"))
    cache_write = count_of(usage.get("cache_creation_input_tokens"))
    prompt = count_of(usage.get("input_tokens")) + cache_read + cache_write
    completion = count_of(usage.get("output_tokens"))
    details = usage.get("output_tokens_details")
    thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
    reasoning = thinking if isinstance(thinking, int) and 0 <= thinking <= completion else None
    cost = _estimated_cost(model, usage, prompt, completion)
    rest = {key: value for key, value in usage.items() if key not in _TYPED_USAGE_KEYS}
    members: dict[str, Any] = {"usage": rest}
    if cost is not None:
        members["price_source"] = pricing.cost_source_label([model])
    return without_none(
        {
            "input_tokens": prompt,
            "output_tokens": completion,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "reasoning_tokens": None if isinstance(reasoning, bool) else reasoning,
            "cost_usd": cost,
            "cost_source": None if cost is None else "estimated",
            "extensions": ours(members),
        }
    )


def approval_of(decision: object) -> dict[str, Any] | None:
    """A tool result record's ``permissionDecision`` as the action's ``approval``.

    ``decision`` is ``accept`` or ``reject``. The authority is the user when
    the decision's ``source`` names one (``user_temporary``), else policy: a
    configured permission mode or rule, a hook, a safety check. The reason is
    the decision's ``reasonType`` and ``reasonCode``, and the object as
    written is kept under the approval's extensions.
    """
    if not isinstance(decision, dict):
        return None
    verdict = decision.get("decision")
    mapped = _APPROVAL_DECISIONS.get(verdict) if isinstance(verdict, str) else None
    if mapped is None:
        return None
    source = decision.get("source")
    by_user = isinstance(source, str) and source.startswith("user")
    reasons = [text for key in ("reasonType", "reasonCode") if (text := text_of(decision.get(key)))]
    return without_none(
        {
            "decision": mapped,
            "authority": "user" if by_user else "policy",
            "reason": ": ".join(reasons) or None,
            "extensions": ours({"permission_decision": decision}),
        }
    )


def user_rejection_of(block: Record, tool_use_result: object) -> dict[str, Any] | None:
    """The ``approval`` of a call the user refused at the prompt, where no decision was recorded.

    Older logs carry no ``permissionDecision``. The harness marks the refusal
    twice: the record's ``toolUseResult`` is a fixed string, and the errored
    result starts with a fixed sentence. Either one is read.
    """
    if block.get("is_error") is not True:
        return None
    content = block.get("content")
    first: object = content
    if isinstance(content, list):
        first = next(
            (item.get("text") for item in content if isinstance(item, dict) and "text" in item),
            None,
        )
    said = isinstance(first, str) and first.lstrip().startswith(_USER_REJECTION_TEXT)
    if tool_use_result != _USER_REJECTION_RESULT and not said:
        return None
    return {"decision": "rejected", "authority": "user", "reason": _USER_REJECTION_RESULT}


def exit_code_of(tool_name: str | None, block: Record, tool_use_result: object) -> int | None:
    """The exit code a failed ``Bash`` result states in its first line, else ``None``."""
    if tool_name not in _EXIT_CODE_TOOLS or block.get("is_error") is not True:
        return None
    content = block.get("content")
    first: object = content
    if isinstance(content, list):
        first = next(
            (
                item.get("text")
                for item in content
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ),
            None,
        )
    for text in (first, tool_use_result):
        match = _EXIT_CODE_RE.match(text) if isinstance(text, str) else None
        if match is not None:
            return int(match.group(1))
    return None


def compaction_of(boundary: Record | None, summary: str | None) -> dict[str, Any]:
    """The ``compaction`` of a boundary record, with the summary when it is the summary's event."""
    metadata = mapping_of(boundary.get("compactMetadata")) if boundary is not None else None
    metadata = metadata or {}
    trigger = metadata.get("trigger")
    mapped = _COMPACTION_TRIGGERS.get(trigger) if isinstance(trigger, str) else None
    rest = {
        key: value
        for key, value in metadata.items()
        if key not in {"preTokens", "postTokens"} and not (key == "trigger" and mapped is not None)
    }
    before, after = metadata.get("preTokens"), metadata.get("postTokens")
    return without_none(
        {
            "trigger": mapped,
            "boundary": "replace",
            "summary": summary,
            "tokens_before": before if type(before) is int and before >= 0 else None,
            "tokens_after": after if type(after) is int and after >= 0 else None,
            "extensions": ours({"compact_metadata": rest}) if boundary is not None else None,
        }
    )


def api_error_of(record: Record) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """``(text, error, kept members)`` of a ``system`` record with ``subtype: api_error``."""
    error = mapping_of(record.get("error")) or {}
    message = text_of(error.get("message")) or text_of(error.get("formatted"))
    if message is None:
        raw = record.get("error") or record.get("content") or "API error"
        message = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    status = error.get("status")
    code = str(status) if isinstance(status, int) and not isinstance(status, bool) else None
    kept = {
        "retry_attempt": record.get("retryAttempt"),
        "max_retries": record.get("maxRetries"),
        "retry_in_ms": record.get("retryInMs"),
        "level": record.get("level"),
    }
    return message, without_none({"code": code, "message": message}), without_none(kept)


def user_text(parts: Sequence[Part]) -> str:
    """The text of a user step's parts, for telling an interruption notice from a prompt."""
    return "\n".join(str(part["text"]) for part in parts if part.get("type") == "text").strip()


__all__ = [
    "INTERRUPT_MARKERS",
    "SYNTHETIC_MODEL",
    "V1_NAMESPACE",
    "Part",
    "Record",
    "api_error_of",
    "approval_of",
    "assistant_part",
    "blob_part",
    "compaction_of",
    "count_of",
    "epoch",
    "exit_code_of",
    "image_entries",
    "instant_of",
    "mapping_of",
    "metrics_of",
    "model_of",
    "ours",
    "result_parts",
    "stop_reason_of",
    "text_of",
    "tool_arguments",
    "unmapped_effort",
    "user_parts",
    "user_rejection_of",
    "user_text",
]
