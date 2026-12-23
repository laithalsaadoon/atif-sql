# SPDX-License-Identifier: Apache-2.0

"""Drift pin between the two price tables.

atif-converter prices a session's steps from its vendored table
(``model_prices.json``, which becomes ``sessions.total_cost_usd``), and
atif-duck's ``cost_estimate`` macro prices them from ``DEFAULT_PRICING``. The
independence contract keeps each package from importing the other, and
atif-cli may import both, so the pin lives here.

A model the vendored table holds and ``DEFAULT_PRICING`` lacks is a model
whose sessions carry a ``total_cost_usd`` while ``cost_estimate`` counts every
one of their steps as unpriced. No other check sees that: the fixture corpus
names two models, and the oracle in atif-duck's tests lists only what
``DEFAULT_PRICING`` already holds.

What is compared is the bare Claude ids: a name that is ``claude-`` and then
letters, digits and hyphens, which is the form ``cost_estimate``'s join can
match. The vendored table's Bedrock-style ids (``us.anthropic.claude-...``)
and prefixed keys are out of the macro's reach, and they and every id that is
not a Claude one (a ``gpt-`` id a Codex session names) are out of this pin.
Every rate of a row is compared with what the converter
charges for that token class: uncached input, output, a cache hit, a 5-minute
cache write and a 1-hour one, under the model's prompt-length threshold and,
where its row holds a second tier, over it.

The last test converts three one-step sessions and holds the cost the converter
wrote for each against the two figures ``cost_estimate`` returns for it: equal
to the lower one when every cache write was a 5-minute one, equal to the higher
one when every write was a 1-hour one, and between the two when the step wrote
both.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import pytest

from atif_cli.app import materialize, query
from atif_cli.output import OutputFormat
from atif_converter.domain import pricing
from atif_duck.domain.catalog import DEFAULT_PRICING

#: A bare Claude id as a transcript names the model: ``claude-fable-5-2``,
#: ``claude-opus-5``, ``claude-mythos-preview``, or a dated snapshot such as
#: ``claude-opus-4-5-20251101``.
_BARE_CLAUDE_ID = re.compile(r"claude-[a-z0-9-]+")

#: The date ``cost_estimate`` strips from a model name before it joins.
_DATE_SUFFIX = re.compile(r"-\d{8}$")

#: Bare Claude ids the converter prices and ``cost_estimate`` leaves unpriced on
#: purpose, each with its reason. ``DEFAULT_PRICING``'s oracle is transcribed from
#: the "Model pricing" table of Anthropic's pricing page, which has no row for
#: Claude Mythos Preview (read 2026-12-22). The rate Anthropic gives for it at
#: anthropic.com/glasswing ($25/$125) is not the vendored table's ($10/$50), so
#: no row could equal both. Its steps are counted in ``unpriced_steps``.
_LEFT_UNPRICED = frozenset({"claude-mythos-preview"})

#: Tokens priced per probe of the base rates: under every prompt-length
#: threshold in either table (Claude Haiku 5.5 changes rate above 100,000).
_PROBE_TOKENS = 1_000

#: A row's base rates, or its second tier's, are five numbers in this order.
_RATE_NAMES = ("input", "output", "cache read", "5-minute cache write", "1-hour cache write")


def _bare_claude_ids() -> set[str]:
    """Every bare Claude id the vendored table holds, under the name the macro joins on."""
    table = pricing.load_table()
    assert table is not None
    return {_DATE_SUFFIX.sub("", name) for name in table.entries if _BARE_CLAUDE_ID.fullmatch(name)}


def _converter_rates(model: str, tokens: int, padding: int) -> tuple[float, ...]:
    """What the converter charges per million tokens of each class, in ``_RATE_NAMES`` order.

    Each class is priced alone, as ``tokens`` of it in one request. ``padding``
    is uncached input added to that request to take its prompt over a
    threshold; its cost is taken off again, so the answer is the rate of the
    class at that prompt length.
    """

    def prompt_side(*, reads: int = 0, writes_5m: int = 0, writes_1h: int = 0) -> float:
        split = None
        if writes_1h:
            split = pricing.CacheCreationSplit(
                ephemeral_5m_input_tokens=0, ephemeral_1h_input_tokens=writes_1h
            )
        priced = pricing.priced_cost_per_token(
            model=model,
            prompt_tokens=padding + reads + writes_5m + writes_1h,
            completion_tokens=0,
            cache_creation_input_tokens=writes_5m + writes_1h,
            cache_read_input_tokens=reads,
            cache_creation_split=split,
        )
        assert priced is not None, model
        return priced[0]

    plain = pricing.priced_cost_per_token(
        model=model,
        prompt_tokens=padding + tokens,
        completion_tokens=tokens,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    assert plain is not None, model
    in_rate = plain[0] / (padding + tokens)
    padded = in_rate * padding
    per_million = 1_000_000 / tokens
    return (
        in_rate * 1_000_000,
        plain[1] * per_million,
        (prompt_side(reads=tokens) - padded) * per_million,
        (prompt_side(writes_5m=tokens) - padded) * per_million,
        (prompt_side(writes_1h=tokens) - padded) * per_million,
    )


def test_the_bare_claude_ids_are_read_from_the_vendored_table() -> None:
    # Three ids a transcript names are read from the vendored table, so a failure
    # in a test after this one is not a table that was never read.
    assert {"claude-fable-5-2", "claude-opus-4-6", "claude-haiku-4-5"} <= _bare_claude_ids()


def test_cost_estimate_prices_every_bare_claude_id_the_converter_prices_but_the_listed() -> None:
    assert set(DEFAULT_PRICING) == _bare_claude_ids() - _LEFT_UNPRICED


def test_an_id_left_unpriced_is_one_the_converter_still_prices() -> None:
    # An exception that names an id the vendored table dropped, or one
    # DEFAULT_PRICING gained, would excuse nothing and should go.
    assert _bare_claude_ids() >= _LEFT_UNPRICED
    assert not _LEFT_UNPRICED & set(DEFAULT_PRICING)


@pytest.mark.parametrize("model", sorted(DEFAULT_PRICING))
def test_cost_estimate_rates_are_the_converter_s_base_rates(model: str) -> None:
    ours = DEFAULT_PRICING[model][:5]
    theirs = _converter_rates(model, _PROBE_TOKENS, padding=0)
    for name, mine, converter in zip(_RATE_NAMES, ours, theirs, strict=True):
        assert converter == pytest.approx(mine, rel=1e-9), (model, name)


def test_the_models_with_a_second_tier_are_the_ones_the_converter_prices_by_prompt_length() -> None:
    table = pricing.load_table()
    assert table is not None
    # A key such as input_cost_per_token_above_100k_tokens; the 1-hour cache write's
    # key (..._above_1hr) names a lifetime, not a prompt length.
    by_length = {
        model
        for model in DEFAULT_PRICING
        if any(key.endswith("_tokens") and "_above_" in key for key in table.entries[model])
    }
    assert {model for model, row in DEFAULT_PRICING.items() if len(row) > 5} == by_length
    assert by_length, "Claude Haiku 5.5 is priced by prompt length"


@pytest.mark.parametrize("model", sorted(m for m, row in DEFAULT_PRICING.items() if len(row) > 5))
def test_cost_estimate_second_tier_is_the_converter_s_rates_over_the_threshold(model: str) -> None:
    row = DEFAULT_PRICING[model]
    over, ours = int(row[5]), row[6:]
    # A prompt of exactly the length is still charged the base rates, and a prompt one
    # token longer the second tier's, on every token of the request.
    at = _converter_rates(model, _PROBE_TOKENS, padding=over - _PROBE_TOKENS)
    for name, mine, converter in zip(_RATE_NAMES, row[:5], at, strict=True):
        assert converter == pytest.approx(mine, rel=1e-6), (model, name, "at the threshold")
    above = _converter_rates(model, _PROBE_TOKENS, padding=over - _PROBE_TOKENS + 1)
    for name, mine, converter in zip(_RATE_NAMES, ours, above, strict=True):
        assert converter == pytest.approx(mine, rel=1e-6), (model, name, "over the threshold")


#: The model of the converted sessions, and its five rates per million tokens.
_MODEL = "claude-fable-5-2"

#: One request's usage as Claude Code records it, less the cache writes: 100
#: input tokens that touched no cache, 5,000 read from it, 200 of output.
_USAGE = {"input_tokens": 100, "output_tokens": 200, "cache_read_input_tokens": 5_000}

#: Session id to the (5-minute, 1-hour) cache-write tokens of its one request.
_WRITES = {
    "c5000000-0000-4000-8000-000000000001": (3_000, 0),
    "c1000000-0000-4000-8000-000000000002": (0, 3_000),
    "cb000000-0000-4000-8000-000000000003": (1_000, 2_000),
}


def _write_session(source_root: Path, session_id: str, writes_5m: int, writes_1h: int) -> None:
    """One convertible transcript: one ask, one answer whose usage holds the cache writes."""
    project = source_root / "-work-proj"
    project.mkdir(parents=True, exist_ok=True)
    usage: dict[str, Any] = {
        **_USAGE,
        "cache_creation_input_tokens": writes_5m + writes_1h,
        "cache_creation": {
            "ephemeral_5m_input_tokens": writes_5m,
            "ephemeral_1h_input_tokens": writes_1h,
        },
    }
    events = [
        {
            "type": "user",
            "uuid": f"{session_id}-u1",
            "parentUuid": None,
            "sessionId": session_id,
            "timestamp": "2026-03-01T10:00:10Z",
            "cwd": "/work/proj",
            "gitBranch": "main",
            "version": "2.0.0",
            "isSidechain": False,
            "message": {"role": "user", "content": "Summarize the importer."},
        },
        {
            "type": "assistant",
            "uuid": f"{session_id}-a1",
            "parentUuid": f"{session_id}-u1",
            "sessionId": session_id,
            "timestamp": "2026-03-01T10:00:15Z",
            "isSidechain": False,
            "requestId": "req_001",
            "message": {
                "id": f"msg1_{session_id[:8]}",
                "role": "assistant",
                "model": _MODEL,
                "content": [{"type": "text", "text": "It reads rows and skips empty ones."}],
                "stop_reason": "end_turn",
                "usage": usage,
            },
        },
    ]
    transcript = project / f"{session_id}.jsonl"
    transcript.write_text("\n".join(json.dumps(event) for event in events) + "\n")
    # An hour old, so the session is quiescent at the default policy.
    stale_ns = time.time_ns() - 3_600 * 1_000_000_000
    os.utime(transcript, ns=(stale_ns, stale_ns))


@pytest.fixture(scope="module")
def priced_corpus(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The three sessions of ``_WRITES`` materialized by the real converter, once a module."""
    base = tmp_path_factory.mktemp("priced")
    source = base / "src" / "projects"
    for session_id, (writes_5m, writes_1h) in _WRITES.items():
        _write_session(source, session_id, writes_5m, writes_1h)
    corpus = base / "corpus-priced"
    with pytest.MonkeyPatch.context() as patch:
        for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
            patch.delenv(var, raising=False)
        patch.setenv("ATIF_SQL_LAKE_ROOT", str(base / "lake"))
        patch.setenv("ATIF_SQL_CORPUS_BASE", str(base / "corpus-base"))
        with contextlib.redirect_stdout(io.StringIO()):
            materialize(source_root=source, corpus_root=corpus, fmt=OutputFormat.JSON)
    return corpus


def _costs(
    corpus: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, tuple[float, float, float]]:
    """Session id to (the converter's cost, ``est_cost_usd``, ``est_cost_usd_high``)."""
    for var in ("ATIF_SQL_CORPUS_ROOT", "ATIF_SQL_LANCE_URI", "ATIF_SQL_EMBED_MODEL_ID"):
        monkeypatch.delenv(var, raising=False)
    found: dict[str, tuple[float, float, float]] = {}
    for session_id in _WRITES:
        capsys.readouterr()
        query(
            "SELECT (SELECT total_cost_usd FROM sessions "
            f"WHERE session_id = '{session_id}') AS converted, "
            "est_cost_usd, est_cost_usd_high, priced_steps, unpriced_steps "
            f"FROM cost_estimate('{session_id}')",
            corpus_root=corpus,
            fmt=OutputFormat.JSON,
        )
        (row,) = json.loads(capsys.readouterr().out)
        assert (row["priced_steps"], row["unpriced_steps"]) == (1, 0), session_id
        found[session_id] = (row["converted"], row["est_cost_usd"], row["est_cost_usd_high"])
    return found


def test_the_converter_s_cost_sits_on_or_between_cost_estimate_s_two_figures(
    priced_corpus: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    in_rate, out_rate, read_rate, write_5m_rate, write_1h_rate = DEFAULT_PRICING[_MODEL]
    costs = _costs(priced_corpus, capsys, monkeypatch)
    for session_id, (writes_5m, writes_1h) in _WRITES.items():
        converted, low, high = costs[session_id]
        rest = (
            _USAGE["input_tokens"] * in_rate
            + _USAGE["cache_read_input_tokens"] * read_rate
            + _USAGE["output_tokens"] * out_rate
        )
        written = writes_5m + writes_1h
        assert low == pytest.approx((rest + written * write_5m_rate) / 1e6), session_id
        assert high == pytest.approx((rest + written * write_1h_rate) / 1e6), session_id
        billed = (rest + writes_5m * write_5m_rate + writes_1h * write_1h_rate) / 1e6
        assert converted == pytest.approx(billed), session_id
        assert low <= converted + 1e-12, session_id
        assert converted <= high + 1e-12, session_id

    only_5m, only_1h, both = (costs[session_id] for session_id in _WRITES)
    assert only_5m[0] == pytest.approx(only_5m[1])
    assert only_5m[0] < only_5m[2]
    assert only_1h[0] == pytest.approx(only_1h[2])
    assert only_1h[1] < only_1h[0]
    assert both[1] < both[0] < both[2]
