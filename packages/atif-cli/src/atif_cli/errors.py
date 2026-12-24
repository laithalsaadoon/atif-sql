# SPDX-License-Identifier: Apache-2.0

"""CLI error taxonomy: stable exit codes + the classified-error shape.

:data:`EXIT_CODES` is the workspace's ONE exit-code table. The numbers follow
the BSD ``sysexits.h`` range so a shell reading them gets the conventional
meaning: 64 for malformed input or SQL, 65 for a catalog miss (unknown
view/macro/column), 70 for a runtime error. No other package owns a mapping —
atif-converter raises typed :class:`~atif_converter.domain.errors.DomainError`
subclasses and deliberately carries no codes, so ``convert`` translates them
here and every command exits from the same dict. A usage error cyclopts
refuses exits ``invalid_input``: ``atif_cli.app.main`` maps cyclopts 5's own
exit 2, which this table gives to ``empty_session``.

A number in this dict is a WIRE CONTRACT. An agent branches on it, so
reassigning an existing key to a different number is a breaking change even
though nothing in this repo fails.

Pure module: no duckdb, no atif_* imports — the concrete ``duckdb.Error``
classifier lives in :mod:`atif_cli.duck_errors` so this module stays on the
lean import path (pinned by the fresh-interpreter lean-import test).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Exit codes agents can rely on. Add keys freely; never renumber one.
EXIT_CODES: dict[str, int] = {
    "ok": 0,
    "empty_session": 2,  # convert: session parsed but produced no trajectory
    "no_embeddings": 2,  # search --mode dense: the store is empty; the hint is EMBED_HINT
    "no_text_index": 2,  # search (and query's search_text): no text index to rank, or no lance
    # extension to read it with; the hint names the free command that builds it
    "invalid_input": 64,  # malformed user-supplied flags / paths
    "parse_error": 64,  # malformed SQL
    "catalog_error": 65,  # unknown view/macro/column
    "validation_error": 65,  # convert: the ATIF validator reported an error
    "embedding_mismatch": 65,  # query/search: Lance store written by another provider
    "runtime_error": 70,  # everything else duckdb (or the adapter) raises
    "sandbox_refused": 70,  # query: a statement kind the sandbox never runs (COPY, EXPORT,
    # ATTACH, INSTALL, LOAD, PREPARE, ...). Same number as runtime_error, which is what
    # every other sandbox refusal exits with; the distinct kind names the reason.
    "root_refused": 77,  # query/search/analyze: running as uid 0 without ATIF_SQL_ALLOW_ROOT=1.
    # EX_NOPERM by convention: the process has too MUCH permission for the file modes
    # that protect the corpus to mean anything.
    "extension_missing": 78,  # search: the Lance store exists but the lance DuckDB extension
    # is not installed; `atif-sql embed --install-extension` is the operator action, so the
    # same EX_CONFIG contract as terminal_state.
    "terminal_state": 78,  # embed: store/config state requires OPERATOR action (EX_CONFIG);
    # retrying without intervention cannot succeed — unattended lanes suppress
    # retries on this code instead of burning identical ticks
    "suspicious_scan": 78,  # materialize: the source scan found 0 sessions over a
    # non-empty corpus, so marking them source-removed was refused. Same EX_CONFIG contract as
    # terminal_state — a wrong source_root needs an operator, and a retry over the
    # same wrong root cannot succeed — but a distinct `kind` string, because the
    # remedy is a path, not a store. A separate code matters most for what it is
    # NOT: exit 1 here is an uncaught traceback, indistinguishable from a crash.
    "host_not_ready": 78,  # analyze --no-dry-run: a model host its stages call has no
    # credential (checked before anything is called), or answered the run with a named
    # misconfiguration: a refused key or permission, a model it does not have, a feature
    # it does not support, a used-up quota. EX_CONFIG, like terminal_state: an operator
    # sets the key or changes the setting. A request rejected for any other reason is
    # its one session's, queued for retry, and never this exit.
    "lake_mismatch": 65,  # lake verify: a session's lake rows differ from its artifacts
    # (EX_DATAERR). `atif-sql lake rebuild` reloads every corpus from its artifacts.
    "sessions_refused": 65,  # lake rebuild / ingest: the lake was written, and at least one
    # session was left out of it because its stored document cannot be loaded (EX_DATAERR).
    # Every other session is in the lake; the output names each refused one with the reason.
    # Also a command that read the per-session files (no lake): at least one stored session
    # could not be staged and is in no row of what the command printed.
    "lake_unavailable": 78,  # lake verify/compact: no lake, a stale one, or no ducklake
    # extension; an operator runs `atif-sql lake rebuild` (EX_CONFIG, like terminal_state).
    "ambiguous_session": 64,  # read: the given prefix starts more than one session id;
    # give more of it. EX_USAGE, like invalid_input: the call has to change.
    "session_not_found": 65,  # read: no session id in the corpus starts with the given text.
    # The catalog-class code: the named object does not exist here.
    "step_not_found": 65,  # read: --around or --uuid names no step of the session.
    "harbor_missing": 127,  # RETIRED, kept so this table never renumbers. It named
    # the loss of the private harbor method the converter used to be built on; the
    # conversion is ours now (atif_converter.domain.*_conversion), so no code path
    # raises it. EX_NOTFOUND by convention: a surface, not a datum.
}


#: What an embedding run costs, in the words every hint uses: who runs the
#: local provider and where each paid one's calls go. A literal, because this
#: module stays off atif-embed (the lean import path), and
#: ``tests/test_paid_hints.py`` holds it to atif-embed's provider table, so a
#: provider added there fails that test until it is named here.
EMBED_COST = (
    "embedding is free under the gemma provider, which runs on this machine, and calls a paid "
    "model under each of the others: cohere on Amazon Bedrock, openai on the OpenAI API, google "
    "on the Gemini API, cohere-api on the Cohere API"
)

#: How a hint tells a reader to fill the embeddings store: the free preview
#: first, then a run with an explicit scope, then what the run costs. A hint is
#: often followed to the letter by a coding agent, so none names a full paid
#: backfill as the one thing to run. ``tests/test_paid_hints.py`` holds every
#: message in the workspace that names such a run to these three parts.
EMBED_HINT = (
    "preview with `atif-sql embed --all --dry-run`, then embed with `atif-sql embed --limit N` "
    "or `--all`; embedding is free under the gemma provider, which runs on this machine, and "
    "calls a paid model under each of the others: cohere on Amazon Bedrock, openai on the OpenAI "
    "API, google on the Gemini API, cohere-api on the Cohere API"
)


@dataclass(frozen=True, slots=True)
class ClassifiedError:
    """The structured shape of a CLI error after classification."""

    kind: str  # "invalid_input" | "parse_error" | "catalog_error" | "runtime_error"
    exit_code: int
    message: str
    hint: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """The JSON error envelope emitted on non-TTY stderr."""
        return {
            "error": {
                "kind": self.kind,
                "message": self.message,
                "hint": self.hint,
            }
        }


__all__ = ["EMBED_COST", "EMBED_HINT", "EXIT_CODES", "ClassifiedError"]
