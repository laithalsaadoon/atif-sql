# SPDX-License-Identifier: Apache-2.0

"""The corpus's embeddable step texts with no lake, behind :class:`TextRowsPort`.

atif-embed may never import atif-duck (import-linter independence contract),
and it parses no stored ATIF document itself: a session's steps are read in
one place, atif-duck's loader, so the text and the key of a step are the same
whoever asks. :class:`CorpusTextRows` therefore takes its rows from a reader
the composition root hands over (:data:`StepTexts`; atif-cli passes one that
stages each session from its stored document through atif-duck), and adds
what is this package's: which of those rows still need embedding.

Selection semantics (CONTRACT-V2 §VSS), which the reader it is handed
applies:

* the embeddable unit is a step's text, its text parts joined (the ``steps``
  view's ``message``);
* main chain AND sidechain steps are included (no ``is_sidechain`` filter);
* only texts of >= :data:`MIN_TEXT_CHARS` characters qualify: shorter step
  texts are acks and noise;
* the row key is the step's PRIMARY uuid: the first raw record uuid the step
  kept, which is the uuid the ``messages`` view (edges.jsonl) can join back
  to. Steps without one are skipped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from atif_embed.domain.discovery import PendingSelection

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from atif_embed.domain.text_stamp import PendingText

    #: ``(corpus root, minimum characters) -> (uuid, text)`` rows for every
    #: qualifying step of the corpus, in a fixed order (session, then step).
    StepTexts = Callable[[Path, int], Iterable[tuple[str, str]]]

#: Minimum characters for a step text to be worth embedding.
MIN_TEXT_CHARS = 32


class CorpusTextRows:
    """:class:`~atif_embed.domain.ports.TextRowsPort` over a corpus read without a lake."""

    #: This reader has one path: every complete session of the corpus.
    discovery = "corpus"

    def __init__(self, step_texts: StepTexts) -> None:
        self._step_texts = step_texts

    def iter_unembedded(
        self,
        corpus_root: Path,
        *,
        embedded: dict[str, str] | None = None,
        limit: int | None = None,
    ) -> Iterator[PendingText]:
        """Yield the texts needing embedding, as the reader yields their rows.

        The staleness join against ``embedded`` (the store's
        ``{uuid: text_hash}`` map) happens in Python BEFORE ``limit`` is
        applied. Ordering matters: filtering first guarantees ``--limit N``
        always makes N rows of forward progress, whereas a limit ahead of the
        filter spends the cap on rows that are already embedded and a bounded
        run can make ZERO progress. A uuid whose stored hash differs from the
        current text is STALE and is re-yielded with
        ``replaces_existing=True``.

        Rows are de-duplicated on uuid (first occurrence wins) so the Lance
        store never receives two vectors for one key. The reader is a lazy
        iterable, so a consumer that stops early (``--limit``) stops the
        reads too.
        """
        selection = PendingSelection(embedded=embedded, limit=limit)
        yield from selection.select(iter(self._step_texts(corpus_root, MIN_TEXT_CHARS)))

    def commit(self, *, stored_rows: int) -> None:
        """Nothing to record: this reader has no watermark and re-reads every session."""
        del stored_rows


__all__ = ["MIN_TEXT_CHARS", "CorpusTextRows"]
