# SPDX-License-Identifier: Apache-2.0

"""Infrastructure layer: DuckDB registry over the materialized ATIF corpus.

Also :class:`ColumnarArtifactProducer`, which types a session's
``session_events.jsonl`` into the parquet file the loader stages beside the
session's spine rows.
"""

from atif_duck.infrastructure.columnar import ColumnarArtifactProducer
from atif_duck.infrastructure.registry import (
    RawSources,
    register,
    register_macros,
    register_raw,
    register_views,
)

__all__ = [
    "ColumnarArtifactProducer",
    "RawSources",
    "register",
    "register_macros",
    "register_raw",
    "register_views",
]
