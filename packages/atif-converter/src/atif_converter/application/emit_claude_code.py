# SPDX-License-Identifier: Apache-2.0

"""A Claude Code session to ATIF v2: the events its records say, then the SDK's consolidation."""

from __future__ import annotations

from pathlib import Path

from atif_converter.application.v2_conversion import V2Conversion
from atif_converter.domain.fidelity import LossReport
from atif_converter.infrastructure.source_archive import SourceArchiveWriter


def emit_claude_code_v2(
    session_jsonl: Path,
    *,
    include_subagents: bool = True,
    archive: SourceArchiveWriter | None = None,
) -> tuple[V2Conversion, LossReport]:
    """Convert the session whose main transcript is ``session_jsonl``, with its subagents, to ATIF v2."""
    raise NotImplementedError
