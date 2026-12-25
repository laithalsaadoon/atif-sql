# SPDX-License-Identifier: Apache-2.0

"""The SQL authorship rules and their Python twin agree on every sample.

atif-duck renders the macro from its rule table; atif-analytics classifies
the steps its LLM pipelines read with a Python copy of the same table (the
independence contract keeps the two packages apart, and atif-duck's
``test_authorship_twin_pin.py`` pins the tables as source text). atif-cli is
the one package that imports both, so this is where the two IMPLEMENTATIONS
run side by side: one sample per rule with and without leading whitespace,
the rule prefix quoted inside human text, and the edge cases. The second test
does the same for the whole decision over a user step (``user_steps.author``
against ``user_step_author``): every text label crossed with the compaction
flag, every origin and the meta flag, with the wrapper of a person's mid-turn
message among the texts.
"""

from __future__ import annotations

import itertools

import duckdb
import pytest

from atif_analytics.domain import authorship as py_authorship
from atif_duck.domain.authorship import (
    HUMAN_META_PREFIXES,
    HUMAN_ORIGIN,
    ORIGIN_AUTHOR_RULES,
    USER_STEP_AUTHOR_SQL,
    prefix_rules,
    step_author_case_sql,
)

#: One rule an installation configures, tried before the built-in table on
#: both sides: the only rule that gives ``audit_prompt``.
CONFIGURED = (("audit_prompt", "Audit this turn"),)
RULES = prefix_rules(CONFIGURED)


def _samples() -> list[tuple[str, str | None]]:
    samples: list[tuple[str, str | None]] = []
    for _, prefix in RULES:
        samples += [
            ("user", prefix),
            ("user", f"{prefix} and more"),
            ("user", f" \t\r\n{prefix}\nbody"),
            ("user", f"quoting it: {prefix}"),
            ("user", prefix[:-1]),
            ("agent", prefix),
        ]
    samples += [
        ("user", None),
        ("user", ""),
        ("user", " \n\t "),
        ("user", "go"),
        ("user", "\u00a0Stop hook feedback"),  # NBSP: stripped on neither side
        ("system", "hi"),
        ("agent", None),
    ]
    return samples


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect()
    connection.execute(
        f"CREATE MACRO step_author(src, msg) AS ({step_author_case_sql(CONFIGURED)});"
    )
    return connection


def test_sql_and_python_agree_on_every_sample(con: duckdb.DuckDBPyConnection) -> None:
    disagreements = []
    for source, message in _samples():
        row = con.execute("SELECT step_author(?, ?)", [source, message]).fetchone()
        assert row is not None
        sql = row[0]
        py = py_authorship.step_author(source, message, CONFIGURED)
        if sql != py:
            disagreements.append((source, message, sql, py))
    assert not disagreements, disagreements


def _marked_samples() -> list[tuple[str | None, bool, str | None, bool]]:
    """``(message, is_compact_summary, origin, is_meta)`` for user steps."""
    messages = [
        "go",
        None,
        "",
        # One prefix per text label (the last rule of each).
        *dict(RULES).values(),
        # A person's words inside a meta record, plain, indented and cut short.
        *(f"{prefix}\nuse the staging database" for prefix in HUMAN_META_PREFIXES),
        *(f" \n\t{prefix}\nuse the staging database" for prefix in HUMAN_META_PREFIXES),
        *(prefix[:-1] for prefix in HUMAN_META_PREFIXES),
    ]
    origins = [
        None,
        HUMAN_ORIGIN,
        "an-origin-no-rule-names",
        "",
        *(origin for origin, _ in ORIGIN_AUTHOR_RULES),
    ]
    return list(itertools.product(messages, (False, True), origins, (False, True)))


def test_sql_and_python_agree_on_every_marked_user_step(con: duckdb.DuckDBPyConnection) -> None:
    samples = _marked_samples()
    con.execute(
        "CREATE TABLE marked (n INTEGER, source VARCHAR, message VARCHAR, "
        "is_compact_summary BOOLEAN, origin VARCHAR, is_meta BOOLEAN)"
    )
    con.executemany(
        "INSERT INTO marked VALUES (?, 'user', ?, ?, ?, ?)",
        [[n, *sample] for n, sample in enumerate(samples)],
    )
    rows = con.execute(
        f"SELECT {USER_STEP_AUTHOR_SQL} FROM "  # nosec B608 - a domain SqlFragment constant
        "(SELECT *, step_author(source, message) AS text_author FROM marked) ORDER BY n"
    ).fetchall()
    assert len(rows) == len(samples)
    disagreements = []
    for (sql,), (message, compact, origin, meta) in zip(rows, samples, strict=True):
        py = py_authorship.user_step_author(
            message, is_compact_summary=compact, origin=origin, is_meta=meta, configured=CONFIGURED
        )
        if sql != py:
            disagreements.append((message, compact, origin, meta, sql, py))
    assert not disagreements, disagreements
    # The grid reaches every label, or agreement would prove little.
    assert {sql for (sql,) in rows} == set(py_authorship.AUTHOR_VALUES)


def test_a_mid_turn_message_stays_human_only_without_a_machine_origin(
    con: duckdb.DuckDBPyConnection,
) -> None:
    """The one meta record that is a person's: the grid above can't say which side is right."""
    message = f"{HUMAN_META_PREFIXES[0]}\nuse the staging database"
    expected = {
        (None, True): "human",
        (HUMAN_ORIGIN, True): "human",
        (HUMAN_ORIGIN, False): "human",
        ("peer", True): "harness",
        ("task-notification", True): "task_notification",
    }
    for (origin, meta), author in expected.items():
        py = py_authorship.user_step_author(message, origin=origin, is_meta=meta)
        row = con.execute(
            f"SELECT {USER_STEP_AUTHOR_SQL} FROM (SELECT 'user' AS source, "  # nosec B608 - a domain SqlFragment constant
            "? AS message, false AS is_compact_summary, ? AS origin, ? AS is_meta, "
            "step_author('user', ?) AS text_author)",
            [message, origin, meta, message],
        ).fetchone()
        assert (py, row) == (author, (author,)), (origin, meta)
    # Any other text in a meta record a person's origin is on stays machine-written.
    assert (
        py_authorship.user_step_author("# Skill reference", origin=HUMAN_ORIGIN, is_meta=True)
        == "harness"
    )


def test_a_non_user_step_has_no_author_whatever_it_carries(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute(
        f"SELECT {USER_STEP_AUTHOR_SQL} FROM (SELECT 'agent' AS source, "  # nosec B608 - a domain SqlFragment constant
        "'done' AS message, true AS is_compact_summary, 'peer' AS origin, true AS is_meta, "
        "step_author('agent', 'done') AS text_author)"
    ).fetchone()
    assert row == (None,)
