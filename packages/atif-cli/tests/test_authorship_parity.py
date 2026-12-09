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
flag, every origin and the meta flag.
"""

from __future__ import annotations

import itertools

import duckdb
import pytest

from atif_analytics.domain import authorship as py_authorship
from atif_duck.domain.authorship import (
    AUTHOR_PREFIX_RULES,
    HUMAN_ORIGIN,
    ORIGIN_AUTHOR_RULES,
    STEP_AUTHOR_CASE_SQL,
    USER_STEP_AUTHOR_SQL,
)


def _samples() -> list[tuple[str, str | None]]:
    samples: list[tuple[str, str | None]] = []
    for _, prefix in AUTHOR_PREFIX_RULES:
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
    connection.execute(f"CREATE MACRO step_author(src, msg) AS ({STEP_AUTHOR_CASE_SQL});")
    return connection


def test_sql_and_python_agree_on_every_sample(con: duckdb.DuckDBPyConnection) -> None:
    disagreements = []
    for source, message in _samples():
        row = con.execute("SELECT step_author(?, ?)", [source, message]).fetchone()
        assert row is not None
        sql = row[0]
        py = py_authorship.step_author(source, message)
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
        *dict(AUTHOR_PREFIX_RULES).values(),
    ]
    origins = [
        None,
        HUMAN_ORIGIN,
        "coordinator",
        "peer",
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
            message, is_compact_summary=compact, origin=origin, is_meta=meta
        )
        if sql != py:
            disagreements.append((message, compact, origin, meta, sql, py))
    assert not disagreements, disagreements
    # The grid reaches every label, or agreement would prove little.
    assert {sql for (sql,) in rows} == set(py_authorship.AUTHOR_VALUES)


def test_a_non_user_step_has_no_author_whatever_it_carries(con: duckdb.DuckDBPyConnection) -> None:
    row = con.execute(
        f"SELECT {USER_STEP_AUTHOR_SQL} FROM (SELECT 'agent' AS source, "  # nosec B608 - a domain SqlFragment constant
        "true AS is_compact_summary, 'peer' AS origin, true AS is_meta, "
        "step_author('agent', 'done') AS text_author)"
    ).fetchone()
    assert row == (None,)
