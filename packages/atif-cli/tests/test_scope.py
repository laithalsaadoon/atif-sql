# SPDX-License-Identifier: Apache-2.0

"""The scope flags ``sessions``, ``find`` and ``search`` share: one grammar, parsed once."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest

from atif_cli import find as find_module, sessions as sessions_module
from atif_cli.app import search
from atif_cli.scope import ALL, KindScope, ScopeError, kind_scope, parse_when, parse_window
from atif_duck.domain import find_text as find_text_domain
from atif_duck.domain.authorship import AUDIT_KINDS, SESSION_KINDS

NOW = datetime(2026, 10, 10, tzinfo=UTC)


class TestWhen:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("90m", "2026-10-09T22:30:00"),
            ("12h", "2026-10-09T12:00:00"),
            ("30d", "2026-09-10T00:00:00"),
            ("2w", "2026-09-26T00:00:00"),
            ("30 D", "2026-09-10T00:00:00"),
            ("2026-10-01", "2026-10-01T00:00:00"),
            ("2026-10-01T10:02:00", "2026-10-01T10:02:00"),
            ("2026-10-01 10:02", "2026-10-01T10:02:00"),
            ("2026-10-01T10:02:00Z", "2026-10-01T10:02:00"),
            ("2026-10-01T12:02:00+02:00", "2026-10-01T10:02:00"),
        ],
    )
    def test_a_span_or_an_iso_instant_becomes_naive_utc(self, text: str, expected: str) -> None:
        moment = parse_when("--since", text, now=NOW)
        assert moment is not None
        assert moment.tzinfo is None
        assert moment.isoformat() == expected

    def test_absent_and_all_are_no_bound(self) -> None:
        assert parse_when("--since", None, now=NOW) is None
        assert parse_when("--until", ALL, now=NOW) is None
        assert parse_when("--until", " All ", now=NOW) is None

    @pytest.mark.parametrize("text", ["yesterday", "30", "d30", "2026-13-01", ""])
    def test_anything_else_is_refused_naming_the_flag(self, text: str) -> None:
        with pytest.raises(ScopeError, match="--until takes a span back from now"):
            parse_when("--until", text, now=NOW)

    @pytest.mark.parametrize(
        "text",
        [
            "999999999d",
            "99999999999d",
            "99999999999w",
            pytest.param("9" * 5000 + "m", id="a 5000-digit span"),
            "0001-01-01T00:00:00+05:00",
            "9999-12-31T23:59:59-05:00",
        ],
    )
    def test_an_instant_outside_the_calendar_is_refused_naming_the_flag(self, text: str) -> None:
        with pytest.raises(
            ScopeError, match="--since names an instant outside the years 1 to 9999"
        ):
            parse_when("--since", text, now=NOW)

    def test_the_calendars_first_and_last_instants_are_read(self) -> None:
        first = parse_when("--since", "0001-01-01T00:00:00Z", now=NOW)
        last = parse_when("--until", "9999-12-31T23:59:59", now=NOW)
        assert first == datetime.fromisoformat("0001-01-01")
        assert last == datetime.fromisoformat("9999-12-31T23:59:59")

    def test_a_window_is_half_open_and_must_run_forward(self) -> None:
        since, until = parse_window("2026-10-01", "2026-10-02", now=NOW)
        assert (since, until) == (
            datetime.fromisoformat("2026-10-01"),
            datetime.fromisoformat("2026-10-02"),
        )
        assert parse_window(None, None, now=NOW) == (None, None)
        with pytest.raises(ScopeError, match="is not after --since"):
            parse_window("2026-10-05", "2026-10-01", now=NOW)
        with pytest.raises(ScopeError, match="is not after --since"):
            parse_window("2026-10-05", "2026-10-05", now=NOW)


class TestKinds:
    def test_absent_is_the_commands_own_rule(self) -> None:
        assert kind_scope(None) == KindScope(only=None, excluded=())
        assert not kind_scope(None).filters
        audits_out = kind_scope(None, default_excluded=AUDIT_KINDS)
        assert audits_out == KindScope(only=None, excluded=("turn_audit",))
        assert audits_out.filters

    def test_all_lifts_the_rule_and_a_list_replaces_it(self) -> None:
        assert kind_scope("all", default_excluded=AUDIT_KINDS) == KindScope()
        chosen = kind_scope("turn_audit, interactive,interactive", default_excluded=AUDIT_KINDS)
        assert chosen == KindScope(only=("interactive", "turn_audit"), excluded=())
        assert chosen.filters

    @pytest.mark.parametrize("value", ["audit", "interactive,robot", "", " , ", "all,interactive"])
    def test_an_unknown_kind_is_refused_naming_the_kinds(self, value: str) -> None:
        with pytest.raises(ScopeError, match="--kind takes one or more of interactive"):
            kind_scope(value)

    def test_the_kinds_are_defined_once(self) -> None:
        assert find_text_domain.SESSION_KINDS is SESSION_KINDS
        assert find_text_domain.AUDIT_KINDS is AUDIT_KINDS
        assert set(AUDIT_KINDS) < set(SESSION_KINDS)


@pytest.mark.parametrize("command", [search, find_module.find, sessions_module.sessions])
def test_every_command_that_scopes_documents_the_shared_forms(command: object) -> None:
    """One grammar means one description: each help text names the span form and ``all``."""
    doc = inspect.getdoc(command)
    assert doc is not None
    flat = " ".join(doc.split())
    assert "90m, 12h, 30d, 2w" in flat
    for kind in SESSION_KINDS:
        assert kind in flat
    assert "``all``" in flat or '"all"' in flat
