# SPDX-License-Identifier: Apache-2.0

"""Per-text invariants the store must record: the content stamp and the cap.

Two rules, both about not losing information silently.

**The stamp.** A step's uuid is stable across re-conversions but its flattened
text is not: a harbor or converter fix changes the text under the same uuid.
Keying the store on uuid alone therefore makes the first vector permanent —
the anti-join sees the uuid, calls it embedded, and semantic search keeps
ranking against pre-fix text with nothing in the store to reveal it. Every
row also stamps :func:`text_hash` of the exact text it was built from, so a
mismatch means STALE and the row is replaced.

**The cap.** A text over the provider's character cap is sent head-only, so
its vector cannot match content past the cap. Every row records whether it
was capped, which turns an otherwise unexplainable search miss into an
attributable one. The cap is the provider's ``max_chars`` in
:mod:`atif_embed.domain.provider_table`; :data:`MAX_EMBEDDABLE_CHARS` is the
largest any provider has.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import blake2b

#: 16 bytes (128 bit) of blake2b, hex-encoded. Collision risk is negligible
#: at corpus scale and the digest is a third the width of sha256 in a column
#: read in full on every discovery pass.
_DIGEST_BYTES = 16

#: The most characters of a text that reach any embedder, and the cap of the
#: providers that take a long text whole. Bedrock's body ceiling is 20 MB and
#: a full batch is 96 texts, so 50K each leaves headroom. A provider with a
#: shorter input limit has a lower cap in its table row. The row's
#: ``truncated`` stamp and the adapter's wire-level clip read the same cap, so
#: the flag agrees with the characters that were sent.
MAX_EMBEDDABLE_CHARS = 50_000


def text_hash(text: str) -> str:
    """Return the stable content stamp for one embeddable text."""
    return blake2b(text.encode("utf-8"), digest_size=_DIGEST_BYTES).hexdigest()


def clip_text(text: str, cap: int = MAX_EMBEDDABLE_CHARS) -> tuple[str, bool]:
    """Return ``(text_to_send, was_truncated)`` for one embeddable text under ``cap`` characters."""
    if len(text) <= cap:
        return text, False
    return text[:cap], True


@dataclass(frozen=True, slots=True)
class PendingText:
    """One text the backfill must embed, with its staleness verdict.

    ``replaces_existing`` is True when the store already holds a row for
    this uuid under a DIFFERENT hash: that row must be deleted before the
    new vector is appended, or the uuid would fan out to two vectors and the
    kNN join would rank against both.
    """

    uuid: str
    text: str
    text_hash: str
    replaces_existing: bool

    @property
    def truncated(self) -> bool:
        """True when this text exceeds the largest cap and embeds head-only under every provider."""
        return self.cut_at(MAX_EMBEDDABLE_CHARS)

    def cut_at(self, cap: int) -> bool:
        """True when this text exceeds ``cap`` characters and embeds head-only under it."""
        return len(self.text) > cap


__all__ = ["MAX_EMBEDDABLE_CHARS", "PendingText", "clip_text", "text_hash"]
