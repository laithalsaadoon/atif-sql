# SPDX-License-Identifier: Apache-2.0

"""A unit the host rejects is that unit's failure; a host that rejects everything is the run's.

The real adapter over a mock HTTP transport, on the default route (GPT-6 Luna
on Amazon Bedrock), through the real ``classify`` pipeline on the two-session
fixture corpus. Nothing leaves the process and the credentials are made-up
values that only have to sign.

One provider is built per stage, so every stage of every run starts with a
provider that has parsed no answer, and pending sessions are walked newest
first, so the same session is in the first batch of every run. A rejection
that ended the run there would end every later run at the same session: it
would never be stamped, never be queued, and no later stage would start.

The other direction is tested here too. A host that rejects every request
and names no cause (an account its terms do not cover, an effort the model
lacks) would have each unit queued and, five runs later, retired, with every
run exiting 0. Three such units and no answer end the run instead, with the
attempt of each counted, so a backlog of units no host will ever take is
still retired by the cap.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from analytics_fixtures import SESSION_IDS, build_fixture_corpus, write_session

from atif_analytics.application.use_cases._shared import BUDGET_CHECK_BATCH
from atif_analytics.application.use_cases.classify import classify_sessions
from atif_analytics.infrastructure.settings import AnalyticsSettings
from atif_analytics.infrastructure.sqlite_state import retry_queue
from atif_analytics.infrastructure.sqlite_state.checkpointer import load_as_map
from atif_models.domain.ports import ProviderMisconfigured
from atif_models.domain.registry import resolve
from atif_models.infrastructure.pydantic_ai_provider import (
    RETRY_WAIT,
    PydanticAiStructuredProvider,
    build_model,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

SPEC = resolve("small")  # what classify calls when nothing is set: gpt-6-luna on bedrock

#: Text of session one's transcript and of no other session's.
SESSION_ONE_MARKER = "flaky auth test"

ANSWER = json.dumps({"work_category": "sde", "goal": "Fix the flaky auth test.", "confidence": 0.9})

#: A rejection with no category of its own: OpenAI's wording for a prompt its policy flags.
FLAGGED = {
    "error": {
        "message": "Invalid prompt: your prompt was flagged as potentially violating our "
        "usage policy.",
        "type": "invalid_request_error",
        "code": "invalid_prompt",
    }
}

DENIED = {"message": "User is not authorized to perform: bedrock:InvokeModel"}

#: A rejection about the account, in Bedrock's wording, which no class of pydantic-ai's names.
NOT_ALLOWED = {"message": "Operation not allowed"}

#: Text of every session ``_more_sessions`` writes with ``poison=True``, and of no other.
POISON = "POISON-UNIT"

LONG_AGO = "2026-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def made_up_aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real credential or AWS setting is read; the made-up pair only has to sign."""
    for name in [name for name in os.environ if name.startswith(("AWS_", "ATIF_SQL_", "OPENAI_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAMADEUPMADEUPMADE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "made-up-not-a-secret")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws/config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/aws/credentials")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(RETRY_WAIT, "min", 0)
    monkeypatch.setattr(RETRY_WAIT, "max", 0)


def _responses_body(text: str) -> dict[str, Any]:
    """A Responses API answer holding ``text``."""
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "model": "gpt-6-luna",
        "status": "completed",
        "incomplete_details": None,
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 30,
            "output_tokens_details": {"reasoning_tokens": 10},
            "total_tokens": 1030,
        },
    }


class Host:
    """A stand-in for the host: answers a request, or rejects the ones ``rejects`` picks."""

    def __init__(
        self,
        rejects: Callable[[str], bool] = lambda _request: False,
        *,
        status: int = 400,
        body: dict[str, Any] = FLAGGED,
        unavailable: Callable[[str], bool] = lambda _request: False,
    ) -> None:
        self._rejects = rejects
        self._status = status
        self._body = body
        self._unavailable = unavailable
        self.requests: list[str] = []

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        text = request.content.decode()
        self.requests.append(text)
        if self._unavailable(text):
            return httpx2.Response(503, json={"message": "Service unavailable"})
        if self._rejects(text):
            return httpx2.Response(self._status, json=self._body)
        # A model takes longer to answer than a host takes to reject.
        await asyncio.sleep(0.05)
        return httpx2.Response(200, json=_responses_body(ANSWER))

    def provider(self) -> PydanticAiStructuredProvider:
        """A provider as a run builds it: new, with no answer parsed yet."""
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle), timeout=600)
        return PydanticAiStructuredProvider(
            SPEC,
            region="us-east-1",
            model_factory=lambda: build_model(SPEC, region="us-east-1", http_client=client),
        )

    def run(self, settings: AnalyticsSettings) -> int:
        """One ``classify`` run; returns how many requests it sent."""
        before = len(self.requests)
        classify_sessions(settings, dry_run=False, provider=self.provider(), spec=SPEC)
        return len(self.requests) - before


def _settings(tmp_path: Path) -> AnalyticsSettings:
    return AnalyticsSettings(corpus_root=build_fixture_corpus(tmp_path / "corpus"))


def _more_sessions(root: Path, count: int, *, poison: bool = False) -> list[str]:
    """Write ``count`` more interactive sessions under ``root``; return their ids."""
    subject = POISON if poison else "the import step"
    kind = "f" if poison else "e"
    ids = [f"{kind}{n:03d}{kind * 4}-0000-4000-8000-{n:012d}" for n in range(count)]
    for n, session_id in enumerate(ids):
        turns = [
            ("user", f"why does {subject} drop rows in case {n}"),
            ("agent", "It skips rows with no id."),
            ("user", "keep them"),
        ]
        write_session(root, session_id, turns, day=1 + n)
    return ids


def _stamped(settings: AnalyticsSettings) -> set[str]:
    return set(load_as_map(settings.layout().state_db_path, "classify"))


def _attempts(settings: AnalyticsSettings) -> dict[str, int]:
    """The attempt count of every classify unit in the retry queue that is not done."""
    if not settings.layout().state_db_path.exists():
        return {}
    with closing(sqlite3.connect(settings.layout().state_db_path)) as con, con:
        rows = con.execute(
            "SELECT unit_id, attempts FROM retry_queue "
            "WHERE pipeline = 'classify' AND completed_at IS NULL"
        ).fetchall()
    return {str(unit): int(attempts) for unit, attempts in rows}


def _make_retries_due(settings: AnalyticsSettings) -> None:
    """Stand in for the backoff having passed before the next run."""
    with closing(sqlite3.connect(settings.layout().state_db_path)) as con, con:
        con.execute("UPDATE retry_queue SET next_attempt_at = ?", [LONG_AGO])


def _rejects_session_one(request: str) -> bool:
    return SESSION_ONE_MARKER in request


def test_a_session_the_host_rejects_is_queued_and_the_other_is_stamped(tmp_path: Path):
    """Both sessions are in the provider's first batch; the rejection arrives first."""
    settings = _settings(tmp_path)
    host = Host(_rejects_session_one)
    assert host.run(settings) == 2
    assert _stamped(settings) == {SESSION_IDS[1]}
    assert _attempts(settings) == {SESSION_IDS[0]: 1}


def test_the_attempt_count_rises_run_over_run_and_the_cap_retires_the_session(tmp_path: Path):
    settings = _settings(tmp_path)
    host = Host(_rejects_session_one)
    host.run(settings)
    for attempts in range(2, retry_queue.MAX_ATTEMPTS_DEFAULT + 1):
        _make_retries_due(settings)
        assert host.run(settings) == 1, "only the queued session is sent again"
        assert _attempts(settings) == {SESSION_IDS[0]: attempts}
    # At the cap the session is retired: due or not, no later run sends it.
    _make_retries_due(settings)
    assert host.run(settings) == 0
    assert _attempts(settings) == {SESSION_IDS[0]: retry_queue.MAX_ATTEMPTS_DEFAULT}
    assert _stamped(settings) == {SESSION_IDS[1]}
    blocked = retry_queue.blocked_units(settings.layout().state_db_path, pipeline="classify")
    assert blocked == {SESSION_IDS[0]}


def test_a_session_queued_on_an_earlier_day_is_counted_when_it_is_rejected_again(tmp_path: Path):
    """The retry is due and the backlog is small, so it is the first call of the new provider."""
    settings = _settings(tmp_path)
    db = settings.layout().state_db_path
    db.parent.mkdir(parents=True, exist_ok=True)
    retry_queue.enqueue(db, pipeline="classify", unit_id=SESSION_IDS[0], error="day one")
    _make_retries_due(settings)
    Host(_rejects_session_one).run(settings)
    assert _attempts(settings) == {SESSION_IDS[0]: 2}
    assert _stamped(settings) == {SESSION_IDS[1]}


def test_a_session_whose_transcript_holds_a_lone_surrogate_is_classified(tmp_path: Path):
    """A JavaScript harness that cuts a string mid-emoji writes the escape of half a pair."""
    settings = _settings(tmp_path)
    path = settings.corpus_root / "sessions" / SESSION_IDS[0] / "trajectory.json"
    raw = path.read_text()
    assert "please fix the flaky auth test" in raw
    path.write_text(
        raw.replace("please fix the flaky auth test", "please fix the flaky auth test \\ud83d", 1)
    )
    host = Host()
    assert host.run(settings) == 2
    assert _stamped(settings) == set(SESSION_IDS)
    assert _attempts(settings) == {}
    [session_one] = [request for request in host.requests if SESSION_ONE_MARKER in request]
    assert "flaky auth test \ufffd" in json.dumps(json.loads(session_one), ensure_ascii=False)


def test_two_rejected_units_and_nothing_answered_are_queued_and_the_run_carries_on(tmp_path: Path):
    """Two rejections are too few to tell an account from two bad units.

    Each is counted against its unit, so the attempt cap is what stops a
    unit that can never succeed.
    """
    settings = _settings(tmp_path)
    host = Host(lambda _request: True)
    assert host.run(settings) == 2
    assert _stamped(settings) == set()
    assert _attempts(settings) == dict.fromkeys(SESSION_IDS, 1)
    _make_retries_due(settings)
    assert host.run(settings) == 2
    assert _attempts(settings) == dict.fromkeys(SESSION_IDS, 2)


def test_a_host_that_rejects_every_request_ends_the_run_after_one_batch(tmp_path: Path):
    """Twelve sessions and an account the host will not serve: eight are sent, none after."""
    settings = _settings(tmp_path)
    _more_sessions(settings.corpus_root, 10)
    host = Host(lambda _request: True, body=NOT_ALLOWED)
    with pytest.raises(ProviderMisconfigured) as caught:
        host.run(settings)
    assert caught.value.host == "bedrock"
    assert "rejected every request" in str(caught.value)
    assert "Operation not allowed" in str(caught.value), "the first rejection is quoted"
    assert len(str(caught.value)) < 800
    assert caught.value.hint
    assert len(host.requests) == BUDGET_CHECK_BATCH
    attempts = _attempts(settings)
    assert len(attempts) == BUDGET_CHECK_BATCH, "one batch of units carries an attempt"
    assert set(attempts.values()) == {1}
    assert _stamped(settings) == set()


def test_after_the_account_is_repaired_every_unit_is_analyzed(tmp_path: Path):
    settings = _settings(tmp_path)
    extra = _more_sessions(settings.corpus_root, 10)
    with pytest.raises(ProviderMisconfigured):
        Host(lambda _request: True, body=NOT_ALLOWED).run(settings)
    queued = set(_attempts(settings))
    repaired = Host()
    # The units never sent need no backoff to pass: the next run takes them at once.
    assert repaired.run(settings) == 12 - BUDGET_CHECK_BATCH
    assert _stamped(settings) == {*SESSION_IDS, *extra} - queued
    _make_retries_due(settings)
    assert repaired.run(settings) == BUDGET_CHECK_BATCH
    assert _stamped(settings) == {*SESSION_IDS, *extra}
    assert _attempts(settings) == {}


def test_a_backlog_of_three_units_no_host_will_take_ends_runs_until_the_cap_retires_them(
    tmp_path: Path,
):
    """The attempt counted on each run is what stops this backlog ending every run forever."""
    root = tmp_path / "corpus"
    poisoned = _more_sessions(root, 3, poison=True)
    settings = AnalyticsSettings(corpus_root=root)
    host = Host(lambda request: POISON in request)
    for attempts in range(1, retry_queue.MAX_ATTEMPTS_DEFAULT + 1):
        if attempts > 1:
            _make_retries_due(settings)
        with pytest.raises(ProviderMisconfigured, match="rejected every request"):
            host.run(settings)
        assert _attempts(settings) == dict.fromkeys(poisoned, attempts)
    _make_retries_due(settings)
    assert host.run(settings) == 0, "at the cap the three are retired and the run returns"
    blocked = retry_queue.blocked_units(settings.layout().state_db_path, pipeline="classify")
    assert blocked == set(poisoned)


def test_three_rejected_units_among_good_ones_are_queued_and_the_run_exits_normally(
    tmp_path: Path,
):
    """The host answered the others, so the three rejections are about the three units."""
    settings = _settings(tmp_path)
    poisoned = _more_sessions(settings.corpus_root, 3, poison=True)
    host = Host(lambda request: POISON in request)
    assert host.run(settings) == 5
    assert _stamped(settings) == set(SESSION_IDS)
    assert _attempts(settings) == dict.fromkeys(poisoned, 1)


def test_a_host_that_is_unavailable_for_one_unit_has_not_rejected_everything(tmp_path: Path):
    """A request that failed transiently says the host was not asked properly, not that it said no."""
    root = tmp_path / "corpus"
    poisoned = _more_sessions(root, 4, poison=True)
    settings = AnalyticsSettings(corpus_root=root)
    host = Host(lambda request: POISON in request, unavailable=lambda request: "case 0" in request)
    host.run(settings)
    assert _attempts(settings) == dict.fromkeys(poisoned, 1)
    assert _stamped(settings) == set()


def test_a_denied_credential_still_ends_the_run_with_nothing_queued(tmp_path: Path):
    """The named classes keep their meaning: no unit pays an attempt for a refused key."""
    settings = _settings(tmp_path)
    host = Host(lambda _request: True, status=403, body=DENIED)
    with pytest.raises(ProviderMisconfigured) as caught:
        host.run(settings)
    assert caught.value.host == "bedrock"
    assert "not authorized" not in str(caught.value), "the host's own text stays out"
    assert _stamped(settings) == set()
    assert _attempts(settings) == {}


@pytest.mark.parametrize(
    ("region", "variables"),
    [
        ("US-EAST-1", {}),
        ("us-east1", {}),
        ("", {"AWS_DEFAULT_REGION": "us-west-2"}),
        (
            "us-east-1",
            {"AWS_ENDPOINT_URL_BEDROCK_RUNTIME": "https://bedrock-runtime.us-west-2.amazonaws.com"},
        ),
        ("us-east-1", {"AWS_BEARER_TOKEN_BEDROCK": " "}),
    ],
    ids=[
        "region-in-upper-case",
        "region-missing-a-hyphen",
        "region-empty",
        "endpoint-of-another-region",
        "bedrock-key-of-one-space",
    ],
)
def test_a_client_that_cannot_be_built_ends_the_run_with_nothing_queued(
    region: str, variables: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The real ``build_model`` on the default route: it fails on a setting, before any request.

    Queued per unit, the setting would shut every session out after five
    runs that each exit 0.
    """
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    settings = _settings(tmp_path)
    provider = PydanticAiStructuredProvider(SPEC, region=region)
    with pytest.raises(ProviderMisconfigured) as caught:
        classify_sessions(settings, dry_run=False, provider=provider, spec=SPEC)
    assert caught.value.host == "bedrock"
    assert caught.value.hint
    assert "[credential]" not in str(caught.value)
    assert _attempts(settings) == {}
    assert _stamped(settings) == set()
