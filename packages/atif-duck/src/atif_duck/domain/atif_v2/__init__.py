# SPDX-License-Identifier: Apache-2.0

"""The ATIF v2.0 warehouse projection, vendored, and the DuckDB DDL generated from it.

Three files sit beside this module:

* ``warehouse.sql`` is upstream's informative SQL projection for ATIF v2.0,
  byte for byte, from https://github.com/harbor-framework/atif at
  :data:`UPSTREAM_COMMIT` (Apache-2.0, Copyright the ATIF authors). It is
  GoogleSQL: DuckDB refuses its ``STRUCT<...>``, ``ARRAY<...>`` and ``FLOAT64``
  spellings, so it is kept as the source and never executed.
* ``warehouse.duckdb.sql`` is that file transpiled to DuckDB by
  ``scripts/generate_spine_ddl.py`` (sqlglot, with every timestamp column a
  ``TIMESTAMPTZ``, because ATIF readers accept any RFC 3339 offset and
  DuckDB's plain ``TIMESTAMP`` drops one).
* ``spine_columns.json`` holds each table's columns as DuckDB reports them once
  that DDL has run: ``{table: [[name, type], ...]}``.

Nothing here is written by hand except the constants below. The generated
files are committed, and ``packages/atif-duck/tests/test_spine_ddl.py`` fails
when the vendored file's digest moves, when a regenerate differs from what is
committed, or when the DDL does not execute on the installed DuckDB.

sqlglot is a development dependency of the generator only. This module reads
the committed text, so no shipped module imports it.

Pure constants and package-data reads: no duckdb import.
"""

from __future__ import annotations

import json
from functools import cache
from importlib import resources

#: Where the vendored file comes from.
UPSTREAM_REPOSITORY: str = "https://github.com/harbor-framework/atif"
#: The upstream commit the vendored file was read at.
UPSTREAM_COMMIT: str = "8fae085020bd737a3fc712cfbcae032cb8433c49"
#: The vendored file's path in the upstream repository.
UPSTREAM_PATH: str = "spec/v2.0/schema/warehouse.sql"
#: The URL the vendored bytes were fetched from.
WAREHOUSE_SOURCE_URL: str = (
    f"https://raw.githubusercontent.com/harbor-framework/atif/{UPSTREAM_COMMIT}/{UPSTREAM_PATH}"
)
#: sha256 of ``warehouse.sql`` as vendored.
WAREHOUSE_SHA256: str = "eab10ad27ef15fd56f7854cf76f8843cfc911e8df8d7a85eab587c546e9d41e3"
#: The ATIF version the projection is for.
SPEC_VERSION: str = "ATIF-v2.0"

#: The vendored upstream projection (GoogleSQL).
WAREHOUSE_SQL_FILENAME: str = "warehouse.sql"
#: The generated DuckDB DDL.
DUCKDB_DDL_FILENAME: str = "warehouse.duckdb.sql"
#: The generated column listing.
COLUMNS_FILENAME: str = "spine_columns.json"

#: The four tables upstream's projection declares, in its order.
UPSTREAM_TABLES: tuple[str, ...] = ("sessions", "trajectories", "steps", "actions")


def _read(filename: str) -> bytes:
    return resources.files(__name__).joinpath(filename).read_bytes()


def warehouse_sql_bytes() -> bytes:
    """The vendored upstream projection, exactly as fetched."""
    return _read(WAREHOUSE_SQL_FILENAME)


def duckdb_ddl() -> str:
    """The generated DuckDB DDL: four ``CREATE TABLE IF NOT EXISTS`` statements."""
    return _read(DUCKDB_DDL_FILENAME).decode("utf-8")


@cache
def spine_columns() -> dict[str, tuple[tuple[str, str], ...]]:
    """Each upstream table's ``(name, DuckDB type)`` columns, in declaration order."""
    raw = json.loads(_read(COLUMNS_FILENAME))
    return {
        table: tuple((str(name), str(sql_type)) for name, sql_type in raw[table])
        for table in UPSTREAM_TABLES
    }


__all__ = [
    "COLUMNS_FILENAME",
    "DUCKDB_DDL_FILENAME",
    "SPEC_VERSION",
    "UPSTREAM_COMMIT",
    "UPSTREAM_PATH",
    "UPSTREAM_REPOSITORY",
    "UPSTREAM_TABLES",
    "WAREHOUSE_SHA256",
    "WAREHOUSE_SOURCE_URL",
    "WAREHOUSE_SQL_FILENAME",
    "duckdb_ddl",
    "spine_columns",
    "warehouse_sql_bytes",
]
