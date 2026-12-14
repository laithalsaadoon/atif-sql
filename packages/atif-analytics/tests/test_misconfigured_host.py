# SPDX-License-Identifier: Apache-2.0

"""A host that rejects every call ends the run: nothing queued, nothing stamped, work kept.

``ProviderMisconfigured`` is the provider saying no retry can help: a missing
or refused key, a model the host does not serve, a used-up quota. Queueing
such a unit would spend its retry attempts on a failure that is not the
unit's, and a run that queued them all would end "successfully" having done
nothing. So the shared dispatch stops sending, each pipeline leaves the
rejected units exactly as if they had never been sent, writes and stamps what
the other units produced, and raises.

The shared path is tested once; then each of the six pipelines is run
against a provider that rejects every call, and against one that rejects one
session's calls only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
from analytics_fixtures import SESSION_IDS, FakeProvider

from atif_analytics.application.analyze import ProviderMisconfigured, run_analyze
from atif_analytics.application.use_cases._shared import (
    gather_under_budget,
    hold_back_misconfigured,
    misconfiguration,
)
from atif_analytics.application.use_cases.classify import classify_sessions
from atif_analytics.application.use_cases.conflicts import detect_conflicts
from atif_analytics.application.use_cases.friction import detect_user_friction
from atif_analytics.application.use_cases.narrate import narrate_sessions
from atif_analytics.application.use_cases.perceived import detect_perceived_errors
from atif_analytics.application.use_cases.review import review_sessions
from atif_analytics.infrastructure.sqlite_state import retry_queue
from atif_analytics.infrastructure.sqlite_state.checkpointer import load_as_map
from atif_models.domain.ports import ProviderUnavailable
from atif_models.domain.registry import resolve

if TYPE_CHECKING:
    from collections.abc import Callable

    from atif_analytics.infrastructure.settings import AnalyticsSettings

SPEC = resolve("medium")

#: Pipeline function, and the name its checkpoint and retry rows are stored under.
PIPELINES: dict[str, tuple[Callable[..., Any], str]] = {
    "classify": (classify_sessions, "classify"),
    "conflicts": (detect_conflicts, "conflicts"),
    "friction": (detect_user_friction, "user_friction"),
    "perceived": (detect_perceived_errors, "perceived"),
    "narrate": (narrate_sessions, "narrate"),
    "review": (review_sessions, "review"),
}

#: Text of session one's transcript and of no other session's.
SESSION_ONE_MARKER = "flaky auth test"

REJECTION = ProviderMisconfigured("the host refused the key", host="openai", hint="set a key")


def _run(name: str, settings: AnalyticsSettings, provider: FakeProvider) -> Any:
    fn, _ = PIPELINES[name]
    return fn(settings, dry_run=False, provider=provider, spec=SPEC)


def _prepare(name: str, settings: AnalyticsSettings) -> None:
    """Review reads narrations, so give it some from a provider that works."""
    if name == "review":
        narrate_sessions(settings, dry_run=False, provider=FakeProvider(), spec=SPEC)


def _stamped(name: str, settings: AnalyticsSettings) -> set[str]:
    return set(load_as_map(settings.layout().state_db_path, PIPELINES[name][1]))


def _queued(name: str, settings: AnalyticsSettings) -> int:
    return retry_queue.pending_count(settings.layout().state_db_path, pipeline=PIPELINES[name][1])


# ---------------------------------------------------------------------------
# The shared dispatch
# ---------------------------------------------------------------------------


@dataclass
class _SessionResult:
    """The shape narrate and review return: a failure travels in ``error``."""

    error: Exception | None = None


class TestSharedDispatch:
    def test_a_rejection_is_recognized_raw_and_inside_a_session_result(self):
        assert misconfiguration(REJECTION) is REJECTION
        assert misconfiguration(_SessionResult(error=REJECTION)) is REJECTION

    @pytest.mark.parametrize(
        "result",
        [
            ProviderUnavailable("throttled"),
            RuntimeError("anything else"),
            _SessionResult(error=ProviderUnavailable("throttled")),
            _SessionResult(),
            "a row",
            None,
        ],
    )
    def test_nothing_else_is_a_rejection(self, result: object):
        assert misconfiguration(result) is None

    def test_rejected_units_are_held_back_and_the_first_error_is_returned(self):
        other = ProviderMisconfigured("second", host="openai")
        throttled = ProviderUnavailable("throttled")
        units, results, error = hold_back_misconfigured(
            ["a", "b", "c", "d", "e"],
            ["row a", REJECTION, throttled, other, _SessionResult(error=REJECTION)],
        )
        assert units == ["a", "c"]
        assert results == ["row a", throttled], "a retryable failure stays for the caller to queue"
        assert error is REJECTION

    def test_a_dispatch_with_no_rejection_passes_through_whole(self):
        throttled = ProviderUnavailable("throttled")
        assert hold_back_misconfigured(["a", "b"], ["row", throttled]) == (
            ["a", "b"],
            ["row", throttled],
            None,
        )

    def test_dispatch_stops_after_the_batch_that_drew_a_rejection(self):
        """The next batch would be rejected the same way; sending it buys nothing."""
        import asyncio

        sent: list[int] = []

        async def call(unit: int) -> int:
            sent.append(unit)
            if unit == 3:
                raise REJECTION
            return unit

        dispatched, results = asyncio.run(
            gather_under_budget(list(range(20)), make_coro=call, budget=None, batch_size=8)
        )
        assert dispatched == list(range(8)), "the batch in flight finishes; no later batch starts"
        assert sent == list(range(8))
        assert [r for r in results if isinstance(r, BaseException)] == [REJECTION]
        assert [r for r in results if not isinstance(r, BaseException)] == [0, 1, 2, 4, 5, 6, 7]

    def test_a_retryable_failure_does_not_stop_dispatch(self):
        import asyncio

        async def call(unit: int) -> int:
            if unit == 3:
                msg = "throttled"
                raise ProviderUnavailable(msg)
            return unit

        dispatched, _ = asyncio.run(
            gather_under_budget(list(range(20)), make_coro=call, budget=None, batch_size=8)
        )
        assert dispatched == list(range(20))


# ---------------------------------------------------------------------------
# Each pipeline
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(PIPELINES))
class TestEveryCallRejected:
    """A bad key: the host rejects whatever it is sent."""

    def test_the_run_ends_with_the_providers_error(self, name: str, settings: AnalyticsSettings):
        _prepare(name, settings)
        provider = FakeProvider(misconfigured_prompts_containing="")
        with pytest.raises(ProviderMisconfigured, match="the host refused the key") as caught:
            _run(name, settings, provider)
        assert caught.value.host == "openai"
        assert caught.value.hint == "set OPENAI_API_KEY"
        assert provider.calls, "the pipeline did reach the provider"

    def test_no_rejected_unit_is_queued_for_retry(self, name: str, settings: AnalyticsSettings):
        _prepare(name, settings)
        with pytest.raises(ProviderMisconfigured):
            _run(name, settings, FakeProvider(misconfigured_prompts_containing=""))
        assert _queued(name, settings) == 0

    def test_the_next_run_sends_every_rejected_unit_again(
        self, name: str, settings: AnalyticsSettings
    ):
        """Neither stamped done nor held in a backoff: the fix is all the next run needs."""
        _prepare(name, settings)
        rejected = FakeProvider(misconfigured_prompts_containing="")
        with pytest.raises(ProviderMisconfigured):
            _run(name, settings, rejected)
        fixed = FakeProvider()
        _run(name, settings, fixed)
        assert set(rejected.calls) <= set(fixed.calls)
        assert _queued(name, settings) == 0

    def test_a_retryable_failure_is_still_queued(self, name: str, settings: AnalyticsSettings):
        """Anti-vacuity: the same run with ``ProviderUnavailable`` queues and does not raise."""
        _prepare(name, settings)
        _run(name, settings, FakeProvider(fail_prompts_containing=""))
        assert _queued(name, settings) > 0


@pytest.mark.parametrize("name", ["classify", "conflicts", "perceived", "narrate", "review"])
class TestOneSessionRejected:
    """Work the host did answer is paid for: it is written and stamped before the run ends."""

    def test_the_other_session_is_stamped_and_the_rejected_one_is_left_alone(
        self, name: str, settings: AnalyticsSettings
    ):
        _prepare(name, settings)
        provider = FakeProvider(misconfigured_prompts_containing=SESSION_ONE_MARKER)
        with pytest.raises(ProviderMisconfigured):
            _run(name, settings, provider)
        assert _stamped(name, settings) == {SESSION_IDS[1]}
        assert _queued(name, settings) == 0
        fixed = FakeProvider()
        _run(name, settings, fixed)
        assert fixed.calls, "the fixed run has session one left to do"
        assert _stamped(name, settings) == set(SESSION_IDS)


@pytest.mark.parametrize("name", ["classify", "conflicts", "perceived"])
def test_the_fixed_run_calls_for_the_rejected_session_and_for_no_other(
    name: str, settings: AnalyticsSettings
) -> None:
    """These three make one call per session, so the prompt says whose call it is."""
    with pytest.raises(ProviderMisconfigured):
        _run(name, settings, FakeProvider(misconfigured_prompts_containing=SESSION_ONE_MARKER))
    fixed = FakeProvider()
    _run(name, settings, fixed)
    assert len(fixed.calls) == 1
    assert SESSION_ONE_MARKER in fixed.calls[0][1]


def test_friction_leaves_a_session_with_a_rejected_message_unstamped(
    settings: AnalyticsSettings,
) -> None:
    """Friction's unit is a message; a session is stamped only when none of its messages is held."""
    rejected = FakeProvider(misconfigured_prompts_containing="")
    with pytest.raises(ProviderMisconfigured):
        _run("friction", settings, rejected)
    stamped_before = _stamped("friction", settings)
    fixed = FakeProvider()
    _run("friction", settings, fixed)
    assert rejected.calls
    assert {prompt for _, prompt in rejected.calls} == {prompt for _, prompt in fixed.calls}
    assert _stamped("friction", settings) > stamped_before, "the held sessions are stamped only now"


# ---------------------------------------------------------------------------
# run_analyze
# ---------------------------------------------------------------------------


def test_a_rejection_in_one_stage_ends_the_whole_analyze_run(
    settings: AnalyticsSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str] = []

    def fake_build(_settings: AnalyticsSettings, pipeline: str, **_: Any) -> tuple[Any, Any]:
        built.append(pipeline)
        marker = "" if pipeline == "conflicts" else None
        return FakeProvider(misconfigured_prompts_containing=marker), SPEC

    for module in ("classify", "conflicts", "friction", "perceived", "narrate", "review"):
        monkeypatch.setattr(
            f"atif_analytics.application.use_cases.{module}.build_provider", fake_build
        )
    with pytest.raises(ProviderMisconfigured):
        run_analyze(settings, dry_run=False, since_days=None, narrate=True, review=True)
    assert built == ["classify", "conflicts"], "no stage after the rejected one is started"
    assert _stamped("classify", settings) == set(SESSION_IDS), "the finished stage keeps its work"
    assert _stamped("conflicts", settings) == set()
