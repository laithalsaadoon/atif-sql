# SPDX-License-Identifier: Apache-2.0

"""Cross-use-case plumbing shared by the six LLM pipelines.

The six are ``PIPELINE_NAMES`` in
:mod:`atif_analytics.infrastructure.sqlite_state.checkpointer`: classify,
conflicts, user_friction, perceived, narrate, review.

The provider factory + per-pipeline usage/cost logging (one provider
instance per pipeline run, usage accumulated in the provider's
:class:`~atif_models.domain.ports.UsageAccumulator` and logged once at the
end), and the storage-port default builders.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from loguru import logger

from atif_analytics.infrastructure.parquet_cache import ParquetCache
from atif_analytics.infrastructure.sqlite_state.checkpointer import SqliteCheckpoint
from atif_analytics.infrastructure.sqlite_state.retry_queue import SqliteRetryQueue

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Generator, Sequence
    from pathlib import Path

    from atif_analytics.infrastructure.settings import AnalyticsSettings
    from atif_models.domain.ports import LlmStructuredProvider, ProviderMisconfigured
    from atif_models.domain.registry import ModelSpec


def build_provider(
    settings: AnalyticsSettings, pipeline: str, *, full_output: bool = False
) -> tuple[LlmStructuredProvider, ModelSpec]:
    """One provider per pipeline run, sized per atif-models settings.

    Size assignments (atif-models ``LlmSettings``): classify=small,
    conflicts=xlarge, friction=small, perceived=large, narrate=small, and
    review by model name (medium, another vendor's where the host serves
    one) — all resolved through the atif-models registry (no model id is
    written down here), on the host the settings name. The adapter is the
    one atif-models builds for the spec's host and family; building it makes
    no client and reads no credential, so a dry run holds one too.

    ``full_output`` sends the model's own output limit as the cap on every
    call instead of the registry's default (narrate asks for it, so a
    narration is never cut short by a cap we chose).
    """
    from atif_models.domain.registry import with_full_output
    from atif_models.infrastructure.providers import build_structured_provider

    llm = settings.llm()
    spec = llm.spec_for(pipeline)
    if full_output:
        spec = with_full_output(spec)
    provider = build_structured_provider(
        spec,
        region=llm.llm_region,
        concurrency=llm.llm_concurrency,
    )
    logger.info(
        "{}: host={} model={} concurrency={} max_output_tokens={} effort={}",
        pipeline,
        spec.host,
        spec.model_id,
        llm.llm_concurrency,
        spec.max_completion_tokens,
        spec.reasoning_effort,
    )
    return provider, spec


@contextmanager
def pipeline_usage(
    provider: LlmStructuredProvider, spec: ModelSpec, pipeline: str
) -> Generator[None]:
    """Log the accumulated usage + estimated cost once per pipeline run."""
    from atif_models.domain.registry import estimate_cost as spec_cost

    try:
        yield
    finally:
        summary = provider.usage.summary()
        cost = spec_cost(
            spec,
            input_tokens=summary["input_tokens"],
            output_tokens=summary["output_tokens"],
            long_input_tokens=summary.get("long_input_tokens", 0),
            long_output_tokens=summary.get("long_output_tokens", 0),
        )
        logger.info(
            "{}: usage calls={} in={} out={} reasoning={} cached={} est_cost={}",
            pipeline,
            summary["calls"],
            summary["input_tokens"],
            summary["output_tokens"],
            summary["reasoning_tokens"],
            summary["cached_tokens"],
            f"${cost:.4f}" if cost is not None else "n/a",
        )


class RunBudget:
    """Cross-pipeline dollar ceiling over the providers' UsageAccumulators.

    One instance per ``run_analyze`` LLM lane. Each pipeline registers its
    ``(provider, spec)`` via :meth:`watch` before dispatching; :meth:`spent_usd`
    prices every watched accumulator's RUNNING ACTUALS (not estimates), so
    :meth:`exhausted` is checked cheaply between dispatch batches. When it
    trips, pipelines stop dispatching — nothing is stamped (no checkpoint, no
    cache row, no retry entry) for units that never started, so the next run
    picks them up cleanly.

    OVERSHOOT BOUND. Actual spend is only observable after a call returns, so
    the ceiling is a stop-dispatch trigger, not a hard cap. Worst case the run
    ends at ``max_cost_usd`` plus the cost of the units already in flight when
    the crossing became visible — at most :data:`BUDGET_CHECK_BATCH` units on
    the most expensive watched model: :func:`gather_under_budget` sends units
    in batches of that size and checks the budget at each batch boundary, so
    the overshoot does NOT scale with the session ceiling or the write chunk
    size. Pinned by ``test_overshoot_never_exceeds_the_documented_budget_batch``.
    """

    def __init__(self, max_cost_usd: float) -> None:
        self.max_cost_usd = max_cost_usd
        self._watched: list[tuple[LlmStructuredProvider, ModelSpec]] = []

    def watch(self, provider: LlmStructuredProvider, spec: ModelSpec) -> None:
        """Track one pipeline's provider accumulator for the rest of the run."""
        self._watched.append((provider, spec))

    def spent_usd(self) -> float:
        """Total actual spend so far across every watched accumulator."""
        from atif_models.domain.registry import estimate_cost as spec_cost

        total = 0.0
        for provider, spec in self._watched:
            summary = provider.usage.summary()
            cost = spec_cost(
                spec,
                input_tokens=summary["input_tokens"],
                output_tokens=summary["output_tokens"],
                long_input_tokens=summary.get("long_input_tokens", 0),
                long_output_tokens=summary.get("long_output_tokens", 0),
            )
            total += cost or 0.0
        return total

    def exhausted(self) -> bool:
        """True once actual spend has crossed the ceiling."""
        return self.spent_usd() >= self.max_cost_usd


#: Units dispatched between budget re-checks. This is the overshoot unit of
#: the cost ceiling: the ceiling can only be observed after a call returns,
#: so whatever is in flight at the crossing is already bought. Small enough
#: that a stage's overshoot is a handful of calls rather than its whole
#: remaining batch; large enough to keep the provider's concurrency limiter
#: (default 16) fed.
BUDGET_CHECK_BATCH: int = 8


async def gather_under_budget[T, R](
    units: Sequence[T],
    *,
    make_coro: Callable[[T], Coroutine[Any, Any, R]],
    budget: RunBudget | None,
    batch_size: int = BUDGET_CHECK_BATCH,
) -> tuple[list[T], list[R | BaseException]]:
    """Dispatch ``units`` in budget-checked batches; return what actually ran.

    Returns ``(dispatched_units, results)`` — parallel lists, results in
    ``asyncio.gather(return_exceptions=True)`` form. Dispatch stops at the
    first batch boundary where the budget is exhausted, so the caller's
    zip over the pair never stamps a unit that was never sent.

    Dispatch also stops after a batch in which a unit failed on a
    misconfigured host (:func:`misconfiguration`): the next batch would be
    rejected the same way. The caller separates those units with
    :func:`hold_back_misconfigured` and ends the run.

    ``make_coro`` is called lazily per batch: a coroutine built for a unit
    that never gets dispatched would be an un-awaited coroutine warning.
    """
    dispatched: list[T] = []
    results: list[R | BaseException] = []
    for start in range(0, len(units), max(1, batch_size)):
        if budget is not None and budget.exhausted():
            break
        batch = list(units[start : start + max(1, batch_size)])
        batch_results = await asyncio.gather(
            *(make_coro(unit) for unit in batch), return_exceptions=True
        )
        dispatched.extend(batch)
        results.extend(batch_results)
        if any(misconfiguration(result) is not None for result in batch_results):
            break
    return dispatched, results


def misconfiguration(result: object) -> ProviderMisconfigured | None:
    """The run-ending error one dispatch result is or carries, if any.

    A pipeline that calls the provider once per unit gets the error itself
    as the result. Narrate and review make several calls per session and
    catch a failure into their session result's ``error``, so that is read
    too.
    """
    from atif_models.domain.ports import ProviderMisconfigured

    error = result if isinstance(result, BaseException) else getattr(result, "error", None)
    return error if isinstance(error, ProviderMisconfigured) else None


def hold_back_misconfigured[T, R](
    units: Sequence[T], results: Sequence[R | BaseException]
) -> tuple[list[T], list[R | BaseException], ProviderMisconfigured | None]:
    """Split one dispatch into the units to stamp and the error that ends the run.

    A missing key, a model id the host does not serve or an exhausted quota
    fails every unit alike, and no retry can fix it. So a unit that failed
    that way is left out of the returned pair: the caller's loop writes no
    row for it and queues no retry, exactly as for a unit that was never
    sent, and the next run picks it up. The first such error comes back as
    the third value; the caller raises it once it has written and stamped
    what the other units of the dispatch produced, which were paid for.
    """
    kept_units: list[T] = []
    kept_results: list[R | BaseException] = []
    first: ProviderMisconfigured | None = None
    for unit, result in zip(units, results, strict=True):
        error = misconfiguration(result)
        if error is None:
            kept_units.append(unit)
            kept_results.append(result)
        elif first is None:
            first = error
    return kept_units, kept_results, first


def build_cache(target: Path) -> ParquetCache:
    """Default cache port over one sharded parquet dir."""
    return ParquetCache(target)


def write_refusal_audit(
    refusals_dir: Path,
    *,
    pipeline: str,
    refusals: list[tuple[str, str]],
) -> None:
    """Append ``(unit_id, reason)`` refusal audit rows to ``analytics/refusals``.

    Refusal-skips must be queryable, not just log lines. Used by pipelines
    whose OUTPUT schema cannot hold an in-band sentinel row without bending
    view semantics — conflicts rows are uuid-keyed PAIRS, so a sentinel pair
    would poison the conversation-time joins. (classify writes an in-band
    sentinel instead: its row is session-keyed, so a documented
    ``goal='[refused]'`` row keeps ``session_classifications`` complete
    without touching any view.) Empty ``refusals`` is a no-op.
    """
    if not refusals:
        return
    from datetime import UTC, datetime

    import polars as pl

    now = datetime.now(UTC)
    ParquetCache(refusals_dir).write_part(
        pl.DataFrame(
            {
                "pipeline": [pipeline] * len(refusals),
                "unit_id": [uid for uid, _ in refusals],
                "reason": [reason[:500] for _, reason in refusals],
                "refused_at": [now] * len(refusals),
            },
            schema={
                "pipeline": pl.Utf8,
                "unit_id": pl.Utf8,
                "reason": pl.Utf8,
                "refused_at": pl.Datetime("us", "UTC"),
            },
        )
    )


def build_checkpoint(state_db: Path) -> SqliteCheckpoint:
    """Default checkpoint port over the corpus ``state.db``."""
    return SqliteCheckpoint(state_db)


def build_retry_queue(state_db: Path) -> SqliteRetryQueue:
    """Default retry-queue port over the corpus ``state.db``."""
    return SqliteRetryQueue(state_db)


def write_chunk_size(batch_size: int) -> int:
    """Crash-resilience write chunking: ``max(batch_size*4, 256)`` rows per part.

    This bounds how much completed work a crash can lose, NOT how much the
    run can spend — the budget ceiling is enforced per
    :data:`BUDGET_CHECK_BATCH` units inside each chunk, because the default
    chunk (384) is wider than the whole session ceiling (50).
    """
    return max(batch_size * 4, 256)


__all__ = [
    "BUDGET_CHECK_BATCH",
    "RunBudget",
    "build_cache",
    "build_checkpoint",
    "build_provider",
    "build_retry_queue",
    "gather_under_budget",
    "hold_back_misconfigured",
    "misconfiguration",
    "pipeline_usage",
    "write_chunk_size",
    "write_refusal_audit",
]
