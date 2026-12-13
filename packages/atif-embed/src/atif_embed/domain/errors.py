# SPDX-License-Identifier: Apache-2.0

"""Domain error taxonomy for atif-embed.

Every failure that can reach the CLI must be a :class:`DomainError`: the
``embed`` command catches only that base class and turns it into a
classified ``{kind, exit_code, hint}`` envelope. Anything escaping the
taxonomy surfaces as a raw traceback instead.
"""

from __future__ import annotations


class DomainError(Exception):
    """Base class for atif-embed domain errors.

    ``terminal`` distinguishes conditions no retry can clear (the store or
    its config needs an operator) from transient runs the next tick may
    succeed at. The CLI maps terminal errors to their own exit code so an
    unattended lane can stop retrying instead of burning identical ticks —
    the 2026-08-24 schema-stale condition retried 400+ times over 3 days
    with zero escalation because every failure exited alike.
    """

    #: True when retrying without operator action cannot succeed.
    terminal: bool = False

    def __init__(self, *args: object, hint: str | None = None) -> None:
        super().__init__(*args)
        #: What the operator can do about it, when the raiser knows. The CLI
        #: prints it as the error's ``hint``, apart from the message.
        self.hint = hint


class EmbeddingProviderMismatch(DomainError):  # noqa: N818 — names a store state, not an "*Error"
    """Raised on a stamped-vs-active ``(model, dim)`` mismatch.

    The Lance store records the identity of the embedder that wrote it, and it
    differs from the identity of the embedder now asking to read or extend it.

    Different embedding models produce vectors in incompatible spaces, so
    appending or querying across a provider switch yields numerically valid
    but semantically garbage cosine scores. This error is terminal: the store
    must be dropped and re-embedded under the new provider.
    """

    terminal = True


class EmbeddingStoreSchemaStale(DomainError):  # noqa: N818 — names a store state, not an "*Error"
    """A Lance store's schema requires operator action before embeds can run.

    ADDITIVE drift no longer raises this: a store missing ``text_hash``
    migrates online via schema evolution + the sentinel staleness path (see
    ``infrastructure.lance_store``). The class stays in the taxonomy for
    schema states that genuinely cannot self-heal, and as the terminal
    exemplar the refresh lane's retry suppression keys on.
    """

    terminal = True


class EmbeddingStoreUnreadable(DomainError):  # noqa: N818 — names a store state, not an "*Error"
    """The store directory holds a Lance dataset the lance extension can't open.

    The extension leaves a dataset it can't open (a truncated manifest, for
    one) out of the catalog instead of failing, so the store would otherwise
    read as one with no table. Every corpus text would then look unembedded:
    the whole corpus would go to the embedder, and the write after it would
    fail on the dataset already on disk, on every run. Terminal, because
    only an operator can restore the store or move it aside.
    """

    terminal = True


class EmbeddingProviderUnavailable(DomainError):  # noqa: N818 — names a provider state, not an "*Error"
    """The embedding backend could not be reached or refused the request.

    Covers what escapes tenacity's retry budget plus the non-retryable
    botocore failures (expired or denied credentials, a rejected request
    shape). Terminal for this run; the next run's staleness anti-join
    re-picks whatever never got written.
    """


class EmbeddingProviderNotInstalled(DomainError):  # noqa: N818 — names an install state, not an "*Error"
    """The selected provider's libraries are not installed.

    EmbeddingGemma 2 runs through the optional ``local`` extra (ONNX Runtime,
    tokenizers, numpy, huggingface-hub). Selecting it without the extra
    cannot succeed on a retry: an operator installs the extra or selects
    another provider, so the error is terminal. Its ``hint`` names both.
    """

    terminal = True


class EmbeddingProviderUndecided(DomainError):  # noqa: N818 — names a configuration state, not an "*Error"
    """Which provider wrote a store can't be read, and nothing else names one.

    With ``ATIF_SQL_EMBED_PROVIDER`` unset the provider follows the store's
    recorded model. A store that holds vectors and can't be read (DuckDB's
    lance extension is not installed, or the dataset won't open) leaves that
    unknown, and a guess can bill the wrong account or refuse the right
    store. Terminal: an operator installs the extension or names the
    provider. ``store`` is the directory in question.
    """

    terminal = True

    def __init__(self, *args: object, hint: str | None = None, store: object = None) -> None:
        super().__init__(*args, hint=hint)
        self.store = store


class EmbeddingResponseInvalid(DomainError):  # noqa: N818 — names a response state, not an "*Error"
    """The backend answered, but not in the shape the adapter can read.

    Distinct from :class:`EmbeddingProviderUnavailable` because it points at
    a wire-format change rather than at credentials or capacity.
    """


class LanceExtensionMissing(DomainError):  # noqa: N818 — names an install state, not an "*Error"
    """DuckDB's lance extension isn't installed, and this call may not download it.

    The store is read and written only through that extension. A read-only
    call (a dry run, a dry prune) never reaches the network, so it stops here
    instead. That's terminal: retrying won't install anything, and
    ``atif-sql embed --install-extension`` (or any real embed run) will.
    """

    terminal = True


class LanceExtensionInstallFailed(DomainError):  # noqa: N818 — names an install state, not an "*Error"
    """Downloading DuckDB's lance extension failed.

    A real embed run installs the extension when it's absent. A failed
    download usually means the network or the extension repository was
    unavailable, so the next run may succeed: the error is transient.
    """


__all__ = [
    "DomainError",
    "EmbeddingProviderMismatch",
    "EmbeddingProviderNotInstalled",
    "EmbeddingProviderUnavailable",
    "EmbeddingProviderUndecided",
    "EmbeddingResponseInvalid",
    "EmbeddingStoreSchemaStale",
    "EmbeddingStoreUnreadable",
    "LanceExtensionInstallFailed",
    "LanceExtensionMissing",
]
