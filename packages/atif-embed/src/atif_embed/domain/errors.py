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

    Covers what escapes tenacity's retry budget, the non-retryable botocore
    failures on Bedrock (expired or denied credentials, a rejected request
    shape), and a vendor API whose account has run out of quota. It ends
    this run; the next run's staleness anti-join re-picks whatever never got
    written.
    """


class EmbeddingProviderNotInstalled(DomainError):  # noqa: N818 — names an install state, not an "*Error"
    """The selected provider's libraries are not installed.

    EmbeddingGemma 2 runs through the optional ``local`` extra (ONNX Runtime,
    tokenizers, numpy, huggingface-hub), and Cohere's own API through the
    optional ``cohere`` extra. Selecting either without its extra cannot
    succeed on a retry: an operator installs the extra or selects another
    provider, so the error is terminal. Its ``hint`` names both.
    """

    terminal = True


class EmbeddingProviderMisconfigured(DomainError):  # noqa: N818 — names a configuration state, not an "*Error"
    """The selected provider refuses every request as it is configured.

    The API key is missing or rejected, the model id names no model, the
    request itself is refused, or ``ATIF_SQL_EMBED_PROVIDER`` names no
    provider. No batch can succeed under it and no retry changes it, so the
    run ends here instead of filling every slot with ``None``. Terminal: an
    operator sets the key or corrects the setting. Its ``hint`` says which.
    """

    terminal = True


class EmbeddingProviderUndecided(DomainError):  # noqa: N818 — names a configuration state, not an "*Error"
    """The stores a corpus holds don't say which provider to use, and nothing else names one.

    With ``ATIF_SQL_EMBED_PROVIDER`` unset the provider follows the stores.
    Three states leave it unknown: a store that holds vectors and can't be
    read (DuckDB's lance extension is not installed, or the dataset won't
    open), a store whose recorded model belongs to no provider, and a corpus
    that holds stores from two or more paid providers. A guess can bill the
    wrong account or refuse the right store, so none is made. Terminal: an
    operator installs the extension or names the provider.

    ``store`` is the one directory in question, ``None`` when several are.
    ``candidates`` are the providers whose stores the corpus holds, empty
    when the stores name none.
    """

    terminal = True

    def __init__(
        self,
        *args: object,
        hint: str | None = None,
        store: object = None,
        candidates: tuple[str, ...] = (),
    ) -> None:
        super().__init__(*args, hint=hint)
        self.store = store
        self.candidates = candidates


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
    "EmbeddingProviderMisconfigured",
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
