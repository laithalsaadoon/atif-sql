# SPDX-License-Identifier: Apache-2.0

"""The lake's DuckDB DDL is generated from the vendored upstream projection, and stays so.

Three files sit in ``atif_duck/domain/atif_v2/``: upstream's ``warehouse.sql``
byte for byte, and the two files ``scripts/generate_spine_ddl.py`` writes from
it. These tests are what keeps them one thing:

* the vendored file still has the digest recorded for it, so nobody edited it;
* a regenerate, with the locked sqlglot, gives exactly the committed files;
* the committed DDL runs on the installed DuckDB, and what it creates is what
  the column listing says;
* upstream's file as published does NOT run on DuckDB, which is why the
  generated one exists (if a DuckDB release ever takes it, this says so).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import duckdb
import pytest

from atif_duck.domain import atif_v2
from atif_duck.domain.spine import SPINE_TABLES, SpineType, parse_type

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "generate_spine_ddl.py"


@pytest.fixture(scope="module")
def generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_spine_ddl", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_vendored_file_has_the_recorded_digest() -> None:
    raw = atif_v2.warehouse_sql_bytes()
    assert hashlib.sha256(raw).hexdigest() == atif_v2.WAREHOUSE_SHA256
    assert atif_v2.UPSTREAM_COMMIT in atif_v2.WAREHOUSE_SOURCE_URL
    assert atif_v2.WAREHOUSE_SOURCE_URL.endswith(atif_v2.UPSTREAM_PATH)


def test_a_regenerate_gives_the_committed_files(generator: ModuleType) -> None:
    ddl, columns = generator.generate()
    assert ddl == atif_v2.duckdb_ddl()
    assert json.loads(columns) == {
        table: [list(column) for column in listed]
        for table, listed in atif_v2.spine_columns().items()
    }
    assert generator.main(["--check"]) == 0


def test_the_generator_refuses_a_file_that_is_not_the_recorded_one(
    generator: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GUARD: an edit to the vendored file is caught by its digest, not carried into the DDL."""
    edited = tmp_path / "warehouse.sql"
    edited.write_bytes(atif_v2.warehouse_sql_bytes() + b"-- an edit\n")
    monkeypatch.setattr(generator, "WAREHOUSE_SQL", edited)
    with pytest.raises(generator.GenerationError, match="sha256"):
        generator.generate()


def test_a_naive_timestamp_is_named(generator: ModuleType) -> None:
    """GUARD: the timestamp check sees a column, top level or nested, that lost its offset."""
    columns = {
        "steps": [
            ["start_time", "TIMESTAMP WITH TIME ZONE"],
            ["end_time", "TIMESTAMP"],
            ["approval", "STRUCT(decision VARCHAR, decision_time TIMESTAMP)"],
        ]
    }
    assert generator.naive_timestamps(columns) == ["steps.end_time", "steps.approval"]


def test_the_committed_ddl_runs_and_creates_the_listed_columns() -> None:
    con = duckdb.connect(":memory:")
    try:
        con.execute(atif_v2.duckdb_ddl())
        for table, listed in atif_v2.spine_columns().items():
            described = [
                (str(row[0]), str(row[1])) for row in con.execute(f"DESCRIBE {table}").fetchall()
            ]
            assert tuple(described) == listed, table
    finally:
        con.close()


def test_every_timestamp_column_keeps_its_offset() -> None:
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(atif_v2.duckdb_ddl())
        con.execute(
            "INSERT INTO steps (trajectory_id, step_id, source, start_time) "
            "VALUES ('t', 1, 'user', '2026-10-30T20:00:01+02:00')"
        )
        (stored,) = con.execute("SELECT CAST(start_time AS VARCHAR) FROM steps").fetchone() or ("",)
    finally:
        con.close()
    assert stored == "2026-10-30 18:00:01+00"


def test_upstreams_file_as_published_does_not_run_on_duckdb() -> None:
    """Why the generated DDL exists. If this ever passes unmodified, the generator can go."""
    con = duckdb.connect(":memory:")
    try:
        with pytest.raises(duckdb.Error):
            con.execute(atif_v2.warehouse_sql_bytes().decode("utf-8"))
    finally:
        con.close()


def test_the_upstream_tables_are_the_four_the_file_declares() -> None:
    assert set(atif_v2.spine_columns()) == set(atif_v2.UPSTREAM_TABLES)
    assert atif_v2.warehouse_sql_bytes().count(b"CREATE TABLE IF NOT EXISTS") == len(
        atif_v2.UPSTREAM_TABLES
    )


def _leaves(column: SpineType) -> int:
    if column.kind == "struct":
        return sum(_leaves(member) for _, member in column.fields)
    if column.kind == "list":
        assert column.element is not None
        return _leaves(column.element)
    return 1


@pytest.mark.parametrize("table", sorted(SPINE_TABLES))
def test_every_column_type_parses_to_a_tree_that_spells_itself(table: str) -> None:
    for name, sql_type in SPINE_TABLES[table].columns:
        parsed = parse_type(sql_type)
        assert parsed.sql == sql_type, (table, name)
        assert _leaves(parsed) >= 1


def test_a_struct_type_parses_field_by_field() -> None:
    parsed = parse_type(
        'STRUCT("name" VARCHAR, parts STRUCT("text" VARCHAR, extensions JSON)[], n BIGINT)'
    )
    assert [name for name, _ in parsed.fields] == ["name", "parts", "n"]
    parts = parsed.field_type("parts")
    assert parts is not None
    assert parts.kind == "list"
    assert parts.element is not None
    assert parts.element.field_type("extensions") == SpineType(kind="json", sql="JSON")
    assert parsed.field_type("absent") is None
