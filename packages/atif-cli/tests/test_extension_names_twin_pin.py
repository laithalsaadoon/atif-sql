# SPDX-License-Identifier: Apache-2.0

"""Drift pin for the extension members the converter writes and the lake reads by name.

atif-converter writes what ATIF v2 has no typed field for under one extension
namespace, and atif-duck's compatibility relations read those members by
name. The independence contract keeps each package from importing the other,
so atif-duck holds a copy of the names (``atif_duck.domain.atif_sql_extension``)
and this test, in the one package that may import both, holds the copies
together. ``test_converter_documents.py`` reads each one back from a document
the converter wrote.
"""

from __future__ import annotations

from atif_converter.domain import blobs, v2
from atif_converter.domain.v2 import codex
from atif_duck.domain import atif_sql_extension as lake_names, spine, spine_rows


def test_the_namespace_is_the_same() -> None:
    assert v2.EXTENSION_NAMESPACE == spine.EXTENSION_NAMESPACE


def test_the_member_names_are_the_converters() -> None:
    assert lake_names.STEP_IS_META == v2.STEP_IS_META
    assert lake_names.STEP_ORIGIN == v2.STEP_ORIGIN
    assert lake_names.STEP_PRIMARY_UUID == v2.STEP_PRIMARY_UUID
    assert lake_names.STEP_RECORDED_TIME == v2.MEMBER_RECORDED_TIME
    assert lake_names.STEP_SESSION_STEP_ID == v2.STEP_SESSION_STEP_ID
    assert spine_rows.SESSION_STEP_ID_KEY == v2.STEP_SESSION_STEP_ID
    assert lake_names.IMAGES == v2.IMAGES
    assert lake_names.ACTION_INTERRUPTED == v2.ACTION_INTERRUPTED
    assert lake_names.ACTION_EXIT_CODE == v2.ACTION_EXIT_CODE
    assert lake_names.TRAJECTORY_AGENT_ID == v2.TRAJECTORY_AGENT_ID
    assert lake_names.TRAJECTORY_LINK_SOURCE == v2.TRAJECTORY_LINK_SOURCE
    assert lake_names.TRAJECTORY_SPAWN_DEPTH == codex.TRAJECTORY_SPAWN_DEPTH


def test_the_blob_extension_table_is_the_converters() -> None:
    assert lake_names.BLOB_EXTENSIONS == blobs._EXTENSIONS
    unknown = blobs.BlobRef(sha256="0" * 64, media_type="application/x-unknown", byte_count=1)
    assert unknown.extension == lake_names.BLOB_EXTENSION_FALLBACK
