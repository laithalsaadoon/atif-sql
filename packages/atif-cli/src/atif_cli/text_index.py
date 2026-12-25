# SPDX-License-Identifier: Apache-2.0

"""How the commands keep and report the text index that ``atif-sql search`` ranks.

The index lives under the lake root and atif-duck owns it
(:mod:`atif_duck.infrastructure.text_index`). This module is the glue the
commands share: where it is, how it is configured, what ``materialize`` does
with it once its pass is over, and the words each report uses for its state,
so ``materialize``, ``lake rebuild``, ``lake compact``, ``status`` and ``lake
status`` say the same thing the same way.

Lean at import like the sub-app modules: ``atif_cli.app`` imports this module
at start, so everything from atif-duck is imported inside the functions.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeLayout
    from atif_duck.infrastructure.lake_settings import LakeSettings
    from atif_duck.infrastructure.text_index import (
        TextIndexConfig,
        TextIndexLayout,
        TextIndexOutcome,
        TextVerifyReport,
    )

#: What a hint tells a reader to run when the index is behind or missing.
#: Both commands are free: neither calls a model.
MATERIALIZE_HINT = "run `atif-sql materialize` (it calls no model)"
REBUILD_HINT = (
    "run `atif-sql lake rebuild` (it calls no model; it downloads DuckDB's lance extension once)"
)

#: What ``lake verify`` says beside sessions whose passages differ from the
#: lake's. ``materialize`` compares positions, not passages: an index at the
#: lake's snapshot reads as current to it whatever it holds.
VERIFY_REPAIR = (
    "`atif-sql lake rebuild` rebuilds the index from the lake and calls no model; "
    "`atif-sql materialize` catches up an index that is behind and leaves one that differs "
    "as it is"
)


def text_index_config(settings: LakeSettings | None = None) -> TextIndexConfig:
    """How a writer builds the index.

    From ``ATIF_SQL_TEXT_INDEX_RESULT_CHARS`` and ``ATIF_SQL_AUTHOR_PREFIX_RULES``.
    """
    from atif_duck.infrastructure.lake_settings import LakeSettings
    from atif_duck.infrastructure.text_index import TextIndexConfig

    chosen = settings if settings is not None else LakeSettings()
    return TextIndexConfig(
        result_chars=chosen.text_index_result_chars,
        author_prefix_rules=chosen.author_prefix_rules,
    )


def text_index_layout(lake_root: Path | None = None) -> TextIndexLayout:
    """The index of the lake at ``lake_root`` (default ``ATIF_SQL_LAKE_ROOT``)."""
    from atif_duck.infrastructure.lake_settings import LakeSettings
    from atif_duck.infrastructure.text_index import TextIndexLayout

    return TextIndexLayout.under(lake_root if lake_root is not None else LakeSettings().lake_root)


def finish_materialize(
    sink: DuckLakeSessionSink, settings: LakeSettings, memory_limit_bytes: int
) -> TextIndexOutcome | None:
    """Bring the index up to the lake once a ``materialize`` pass is over.

    The sink syncs it after each batch it publishes, so this usually finds
    nothing to do. It is what builds the index the first time, and what
    catches up an index an earlier pass left behind when this pass had no
    session to hand over. ``None`` without a lake: the index is built when
    one is. It never raises: a failure of any kind is an outcome that says
    the index is behind, and why.
    """
    from loguru import logger

    from atif_duck.infrastructure.text_index import (
        OUTCOME_BEHIND,
        TextIndexOutcome,
        sync_text_index,
    )

    if sink.text_index is None or not sink.layout.exists():
        return None
    try:
        return sync_text_index(
            sink.layout,
            sink.text_index,
            lock_timeout_seconds=settings.lake_lock_timeout_seconds,
            memory_limit_bytes=memory_limit_bytes,
        )
    except Exception as exc:  # noqa: BLE001 - the text index never fails a materialize pass
        # The pass has converted and synced by now. Whatever went wrong here,
        # the report still prints, the index reads as behind, and the next
        # pass tries again: the same promise the sink keeps for each batch.
        reason = f"{type(exc).__name__}: {exc}".splitlines()[0]
        logger.warning("text index: the end-of-pass sync failed: {}", reason)
        return TextIndexOutcome(state=OUTCOME_BEHIND, error=reason)


def warn_if_behind(con: Any, command: str) -> None:
    """Log one warning when the text index is behind the lake attached on ``con``.

    For ``search`` and for a ``query`` that calls ``search_text``: the hits
    are right for what the index holds, and the reader should know that the
    lake holds more.
    """
    from loguru import logger

    from atif_duck.infrastructure.lake_settings import LakeSettings
    from atif_duck.infrastructure.text_index import text_index_lag

    lag = text_index_lag(con, LakeSettings().lake_root, text_index_config())
    if lag is not None:
        logger.warning("{}: the text index is {}", command, lag)


def outcome_payload(outcome: TextIndexOutcome | None) -> dict[str, Any] | None:
    """An outcome as the ``text_index`` member of a JSON report (``None``: not attempted)."""
    return None if outcome is None else outcome.as_dict()


def outcome_line(outcome: TextIndexOutcome | None) -> str | None:
    """An outcome as the ``text index:`` line of a human report (``None``: nothing to say)."""
    return None if outcome is None else f"text index: {outcome.summary()}"


def text_search_surface(corpus_root: Path, lake_layout: LakeLayout | None = None) -> dict[str, Any]:
    """What ``status`` reports under ``text_search`` for one corpus.

    The state is the index's (``ready``, ``behind``, ``no_index``,
    ``extension_missing``); ``corpus_passages`` counts this corpus's passages.
    Reads the state file and the lake's position, and installs nothing.
    """
    from atif_duck.infrastructure.lake import LakeLayout
    from atif_duck.infrastructure.lake_settings import LakeSettings
    from atif_duck.infrastructure.text_index import text_index_status

    settings = LakeSettings()
    layout = lake_layout if lake_layout is not None else LakeLayout(settings.lake_root)
    status = text_index_status(layout, text_index_config(settings))
    block = status.as_dict()
    block["corpus_passages"] = status.passages.get(corpus_root.name, 0)
    return block


def verify_payload(report: TextVerifyReport, limit: int) -> dict[str, Any]:
    """A verify report as the ``text_index`` member of ``lake verify``'s JSON."""
    return {
        "state": report.state,
        "note": report.note,
        "compared": report.compared,
        "clean": report.clean,
        "corpora": [{"corpus": name, "sessions": n} for name, n in report.corpora],
        "mismatched_sessions": len(report.mismatches),
        "repair": VERIFY_REPAIR if report.mismatches else None,
        "mismatches": [
            {
                "corpus": m.corpus,
                "session_id": m.session_id,
                "lake_passages": m.lake_passages,
                "stored_passages": m.stored_passages,
            }
            for m in report.mismatches[: max(0, limit)]
        ],
    }


__all__ = [
    "MATERIALIZE_HINT",
    "REBUILD_HINT",
    "finish_materialize",
    "outcome_line",
    "outcome_payload",
    "text_index_config",
    "text_index_layout",
    "text_search_surface",
    "verify_payload",
]
