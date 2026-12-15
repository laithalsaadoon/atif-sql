# SPDX-License-Identifier: Apache-2.0

"""The structured-output provider port + error taxonomy + usage accounting.

The seam is narrow on purpose: a system prompt, a user prompt, and a
pydantic schema in; a validated instance of that schema out. Everything
provider-specific (the host, the model id, the region, the reasoning effort,
the client, the concurrency limiter) is owned by the adapter and fixed at
construction.

Error taxonomy follows the atif-converter ``DomainError`` pattern, and each
class says what the caller does with the unit of work that raised it:

* :class:`RefusalError` is terminal for the unit (content filter / model
  refusal): record it as refused and move on.
* :class:`ProviderUnavailable` is retryable: the caller's retry queue owns
  the second chance after the adapter's in-process retry budget is spent. It
  is also what a request the host rejects for its own content raises, so the
  queue's attempt cap retires a unit that can never succeed.
* :class:`RequestRejected` is the :class:`ProviderUnavailable` for a request
  the host rejected without naming a cause. One is about its unit and is
  queued like any other. The caller counts them: several, from a host that
  has answered nothing, are about the account, and end the run.
* :class:`ProviderMisconfigured` is terminal for the run: the host rejects
  the request for a named reason no unit and no retry can change, or the
  client cannot be built at all, so the caller stops and tells the person
  what to fix.

Usage accounting: each call yields one frozen :class:`CallUsage`;
:class:`UsageAccumulator` sums them per pipeline behind a ``threading.Lock``,
so an accumulator that is read or fed from another thread stays consistent.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeVar, runtime_checkable

if TYPE_CHECKING:
    from pydantic import BaseModel

#: A structured-output schema, bound to ``BaseModel`` so the adapter can
#: both derive the wire schema and ``model_validate`` the response.
SchemaT = TypeVar("SchemaT", bound="BaseModel")


class DomainError(Exception):
    """Base for every atif-models domain error."""


class RefusalError(DomainError):
    """Terminal: the model refused (content filter / refusal finish reason).

    Never retried — the input itself is the problem. Callers record the
    unit as refused and move on.
    """


class ProviderUnavailable(DomainError):  # noqa: N818 — names a provider state, not an "*Error"
    """Retryable: transport/service failure or an unusable response.

    Raised after the adapter's in-process tenacity budget is exhausted,
    or immediately for non-retryable-but-recoverable shapes (e.g. a
    ``length`` finish reason — bump ``max_completion_tokens`` or shrink
    the prompt), and for a request the host rejects without naming a cause
    that is about the account or the configuration (an input over the
    context window, a prompt its policy flags). Callers enqueue the unit on
    the retry queue, which counts the attempt.
    """


class RequestRejected(ProviderUnavailable):
    """Retryable through the queue: the host rejected this request and named no cause.

    An HTTP 400, 413 or 422 with no category, or any other status no wait
    repairs. The host may mean the request (a prompt its policy flags, a
    string over a limit) or the account (a location its terms exclude, an
    effort the model lacks, a schema its strict mode refuses); the one
    response does not say which. Callers queue the unit like any
    :class:`ProviderUnavailable`, with the attempt counted, and count these
    across a stage to tell the two apart.

    ``host`` is the host that rejected the request.
    """

    def __init__(self, message: str, *, host: str) -> None:
        super().__init__(message)
        self.host = host


class ProviderMisconfigured(DomainError):  # noqa: N818 — names a provider state, not an "*Error"
    """Terminal for the run: the host rejects the request, and no retry can fix it.

    A missing, malformed or rejected credential, AWS credentials that do not
    resolve, a model id the host does not know or the account may not call, a
    feature the model lacks, an exhausted quota or unpaid bill, a host SDK
    that is not installed, or a setting no client can be built from. Only a
    cause with such a name raises this from a provider; a rejection that
    names none is :class:`RequestRejected`. The next unit would fail the same
    way, so callers queue nothing, stop the run, and report ``host`` and
    ``hint``.

    ``host`` is the host that was called. ``hint`` says what to change, and
    never holds a credential value.
    """

    def __init__(self, message: str, *, host: str, hint: str = "") -> None:
        super().__init__(message)
        self.host = host
        self.hint = hint


@dataclass(frozen=True, slots=True)
class CallUsage:
    """Token accounting for one structured-output call.

    ``input_tokens`` counts every input token the request billed, cached
    ones included. ``reasoning_tokens`` is the reasoning or thinking count
    (a subset of ``output_tokens``, already billed as output);
    ``cached_tokens`` is the cache-read count (a subset of ``input_tokens``
    billed at the cached rate). Both are 0 when the provider does not report
    them. ``long_context`` is True when the request crossed the model's
    long-context threshold, so the whole call bills at the long rates.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    long_context: bool = False


class UsageAccumulator:
    """Thread-safe per-pipeline accumulation of :class:`CallUsage`.

    One instance per pipeline run; the adapter calls :meth:`add` for every
    response it receives, a refused or truncated one included, and the
    pipeline reads :meth:`summary` for the cost ceiling and the usage log
    line.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls = 0
        self._input_tokens = 0
        self._output_tokens = 0
        self._reasoning_tokens = 0
        self._cached_tokens = 0
        self._long_input_tokens = 0
        self._long_output_tokens = 0

    def add(self, usage: CallUsage) -> None:
        """Fold one call's usage into the totals (safe from any thread)."""
        with self._lock:
            self._calls += 1
            self._input_tokens += usage.input_tokens
            self._output_tokens += usage.output_tokens
            self._reasoning_tokens += usage.reasoning_tokens
            self._cached_tokens += usage.cached_tokens
            if usage.long_context:
                self._long_input_tokens += usage.input_tokens
                self._long_output_tokens += usage.output_tokens

    def summary(self) -> dict[str, int]:
        """Snapshot of the totals: calls + the token counters.

        ``long_input_tokens`` / ``long_output_tokens`` are the part of the
        input and output totals from long-context calls, the split
        :func:`atif_models.domain.registry.estimate_cost` prices.
        """
        with self._lock:
            return {
                "calls": self._calls,
                "input_tokens": self._input_tokens,
                "output_tokens": self._output_tokens,
                "reasoning_tokens": self._reasoning_tokens,
                "cached_tokens": self._cached_tokens,
                "long_input_tokens": self._long_input_tokens,
                "long_output_tokens": self._long_output_tokens,
            }


@runtime_checkable
class LlmStructuredProvider(Protocol):
    """Port: one structured-output call.

    The seam is deliberately narrow — everything provider-specific is
    fixed at adapter construction.
    """

    @property
    def usage(self) -> UsageAccumulator:
        """The running token totals of every call this provider has made.

        On the port because the cost ceiling prices a run from it: a
        provider without it would make the ceiling read zero spend.
        """
        ...

    async def classify_structured(
        self, *, system: str, prompt: str, schema: type[SchemaT]
    ) -> SchemaT:
        """Run one structured-output call and return a validated ``schema`` instance.

        ``system`` goes in as the system prompt; ``prompt`` is the per-call
        user payload. Raises :class:`RefusalError` (terminal for the unit),
        :class:`ProviderUnavailable` (retryable) or
        :class:`ProviderMisconfigured` (terminal for the run).
        """
        ...


__all__ = [
    "CallUsage",
    "DomainError",
    "LlmStructuredProvider",
    "ProviderMisconfigured",
    "ProviderUnavailable",
    "RefusalError",
    "RequestRejected",
    "SchemaT",
    "UsageAccumulator",
]
