# SPDX-License-Identifier: Apache-2.0

"""DuckDB error classification for the ``query`` and ``search`` commands.

The one piece of the exit-code taxonomy that needs ``import duckdb`` — kept
out of :mod:`atif_cli.errors` (pure) and :mod:`atif_cli.output` (rendering)
so the lean import path never touches the driver. Import this module ONLY
inside command bodies that already hold a DuckDB connection.

The mapping: ``ParserException`` -> parse_error (64), ``CatalogException`` ->
catalog_error (65), the error ``search_text`` raises when there is no text
index to read -> no_text_index (2), everything else under ``duckdb.Error`` ->
runtime_error (70). The distinction agents act on is 64 vs 65: a 64 means rewrite the SQL,
a 65 means the object does not exist, so run ``atif-sql schema`` first.

:data:`REGISTRATION_ERRORS` widens the caught set on the registration path.
``EmbeddingProviderMismatch`` derives from ``Exception``, not
``duckdb.Error``, so a bare ``except duckdb.Error`` lets it escape as an
unhandled traceback with exit 1 — a code outside :data:`EXIT_CODES`
entirely.

So does ``SessionStagingError``, which a registration that stages the
sessions itself raises when the machine fails under it (no memory, no disk):
a runtime_error (70) that names the session.
"""

from __future__ import annotations

import duckdb

from atif_cli.errors import EMBED_HINT, EXIT_CODES, ClassifiedError
from atif_duck.domain.embedding_guard import EmbeddingProviderMismatch
from atif_duck.infrastructure.lake import SessionStagingError

#: What ``register`` can raise: DuckDB DDL failures, the embedding-store
#: identity guard, and a staging failure that is the machine's. Catch this
#: tuple, then hand the exception to :func:`classify_registration_error`.
REGISTRATION_ERRORS: tuple[type[Exception], ...] = (
    duckdb.Error,
    EmbeddingProviderMismatch,
    SessionStagingError,
)

#: The hint a staging failure on the per-session path carries.
STAGING_FAILED_HINT = (
    "the machine failed while this session was staged from its stored document; free the "
    "memory or the disk the message names and run the command again. A lake answers "
    "without staging: `atif-sql lake rebuild`"
)


def classify_duckdb_error(exc: duckdb.Error) -> ClassifiedError:
    """Classify a ``duckdb.Error`` into a stable kind + exit code."""
    message = str(exc)
    if isinstance(exc, duckdb.InvalidInputException):
        # ``search_text`` called with no text index to read: the macro raises
        # what is missing and the free command that builds it.
        from atif_duck.infrastructure.text_search import Refusal

        refusal = Refusal.parse(message)
        if refusal is not None:
            return ClassifiedError(
                kind="no_text_index",
                exit_code=EXIT_CODES["no_text_index"],
                message=f"search_text: {refusal.message}",
                hint=refusal.hint,
            )
    if isinstance(exc, duckdb.ParserException):
        return ClassifiedError(
            kind="parse_error",
            exit_code=EXIT_CODES["parse_error"],
            message=message,
            hint="check SQL syntax; try `atif-sql schema --format json` for view/macro names",
        )
    if isinstance(exc, duckdb.CatalogException):
        return ClassifiedError(
            kind="catalog_error",
            exit_code=EXIT_CODES["catalog_error"],
            message=message,
            hint="unknown view or column; run `atif-sql schema --format json` for the catalog",
        )
    if isinstance(exc, duckdb.IOException):
        return ClassifiedError(
            kind="runtime_error",
            exit_code=EXIT_CODES["runtime_error"],
            message=message,
            hint="is the corpus materialized? run `atif-sql materialize` then `atif-sql status`",
        )
    return ClassifiedError(
        kind="runtime_error",
        exit_code=EXIT_CODES["runtime_error"],
        message=message,
        hint=None,
    )


def classify_registration_error(exc: Exception) -> ClassifiedError:
    """Classify anything :data:`REGISTRATION_ERRORS` catches.

    ``EmbeddingProviderMismatch`` maps to ``embedding_mismatch`` at exit 65
    (the catalog-class code: the store's stamped identity does not match the
    active embedder, so the requested object cannot be bound).
    ``SessionStagingError`` maps to ``runtime_error`` at exit 70 with the
    session it names. Everything else falls through to
    :func:`classify_duckdb_error`.
    """
    if isinstance(exc, SessionStagingError):
        return ClassifiedError(
            kind="runtime_error",
            exit_code=EXIT_CODES["runtime_error"],
            message=str(exc),
            hint=STAGING_FAILED_HINT,
        )
    if isinstance(exc, EmbeddingProviderMismatch):
        return ClassifiedError(
            kind="embedding_mismatch",
            exit_code=EXIT_CODES["embedding_mismatch"],
            message=str(exc),
            hint="point ATIF_SQL_EMBED_MODEL_ID at the model that wrote the store, or delete "
            f"the store and embed again: {EMBED_HINT}",
        )
    if isinstance(exc, duckdb.Error):
        return classify_duckdb_error(exc)
    return ClassifiedError(
        kind="runtime_error",
        exit_code=EXIT_CODES["runtime_error"],
        message=str(exc),
        hint=None,
    )


__all__ = [
    "REGISTRATION_ERRORS",
    "STAGING_FAILED_HINT",
    "classify_duckdb_error",
    "classify_registration_error",
]
