# SPDX-License-Identifier: Apache-2.0

"""A Codex rollout to ATIF v2: the events its records say, then the SDK's consolidation."""

from __future__ import annotations

from pathlib import Path

from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.fidelity import LossReport
from atif_converter.infrastructure.source_archive import SourceArchiveWriter


def emit_codex_v2(
    rollout_jsonl: Path, *, archive: SourceArchiveWriter | None = None
) -> tuple[V2Conversion, LossReport]:
    """Convert the rollout at ``rollout_jsonl`` (plain or zstd-compressed) to ATIF v2."""
    raise NotImplementedError
