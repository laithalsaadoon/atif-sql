# SPDX-License-Identifier: Apache-2.0

"""Derived, test-executed example queries for the atif-duck SQL surface.

Operator's principle: DON'T hardcode example strings — they rot the moment a
macro signature or view changes. Every example here is DERIVED from the
static catalogs (:data:`~atif_duck.domain.catalog.VIEW_NAMES`,
:data:`~atif_duck.domain.catalog.ANALYTICS_VIEW_NAMES`,
:data:`~atif_duck.domain.catalog.MACRO_SIGNATURES`,
:data:`~atif_duck.domain.catalog.ANALYTICS_MACRO_SIGNATURES`) plus one small
exemplar table mapping parameter NAMES to literal SQL argument text
(:data:`ARG_EXEMPLARS`). The catalogs are already drift-pinned against the
real DDL by the tests in ``tests/test_duck_views.py`` /
``tests/test_analytics_views.py``, so the examples inherit that freshness.

THE TEST IS THE CONTRACT: ``tests/test_examples.py`` EXECUTES every example
:func:`build_examples` emits against the fixture corpus (analytics parquets
registered, tiny Lance store attached). An example that stops running stops
shipping — the CLI surface (``atif-sql examples``) can honestly claim
"test-executed against this version".

The only hand-maintained prose is
:data:`~atif_duck.domain.catalog.DESCRIPTIONS` in ``catalog.py``; a coverage
drift test forces one description per catalog object.

After the one-object examples come the hops (:data:`HOPS`): a row of one
catalog object opened as the steps it points at, in one statement. They are
derived the same way, from the source object's own example and the
``transcript`` macro's signature, and executed by the same test.

Pure domain module: no duckdb import, no I/O — safe on the CLI's lean
import path (``schema`` / ``examples`` / ``--help``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast, get_args

from atif_duck.domain.catalog import (
    ANALYTICS_MACRO_SIGNATURES,
    ANALYTICS_VIEW_NAMES,
    ANALYTICS_VIEW_SCHEMA,
    DESCRIPTIONS,
    MACRO_SIGNATURES,
    TABLE_MACRO_NAMES,
    VIEW_NAMES,
    VIEW_SCHEMA,
)
from atif_duck.domain.spine import SPINE_VIEW_NAMES

#: What an example needs registered before it runs: the base corpus views
#: (``core``), the analytics parquet views (``analytics``), the Lance-backed
#: embeddings surface (``vss``), the text index ``materialize`` keeps under
#: the lake (``text``), both of those (``text+vss``, which the fused
#: ranking reads), or the lake itself (``lake``: the ATIF v2 spine views,
#: which bind without one and hold rows only with one).
Requires = Literal["core", "analytics", "vss", "text", "text+vss", "lake"]

#: Structural kind, derived from which catalog the object lives in and
#: whether its DDL is ``AS TABLE`` (see
#: :data:`~atif_duck.domain.catalog.TABLE_MACRO_NAMES`). ``hop`` is an example
#: that joins two objects: a row of one, read as steps by ``transcript``.
Category = Literal["view", "table-macro", "scalar-macro", "hop"]

REQUIRES_VALUES: tuple[str, ...] = cast("tuple[str, ...]", get_args(Requires))
CATEGORY_VALUES: tuple[str, ...] = cast("tuple[str, ...]", get_args(Category))

#: Exemplar SQL argument text per macro parameter NAME. The single seam
#: between the derived examples and real macro signatures: a new parameter
#: name lands here (one line) or ``build_examples`` fails loud — and the
#: executing test in ``tests/test_examples.py`` fails with it.
#:
#: * ``sid`` — a real session id, picked from the corpus itself so the
#:   example runs verbatim on ANY materialized corpus.
#: * ``sids``: the five newest session ids as a list, picked from the corpus
#:   for the same reason. A caller passes a list literal.
#: * ``query_vec`` — a stored embedding L2-NORMALIZED into a unit-norm probe,
#:   matching what ``embed_query`` returns, so the example runs on any corpus
#:   without fabricating a dim-wide literal. The normalization is not
#:   cosmetic: stored vectors are un-normalized, and a RAW stored vector is
#:   its own nearest neighbor under every metric, so an un-normalized probe
#:   would make this example score sim == 1.0 no matter which metric the macro
#:   ranks by — it could not tell a correct macro from a broken one. For TEXT
#:   queries the flow is two-step: embed the query text first (``atif-sql
#:   search`` wraps both steps); see
#:   :data:`~atif_duck.domain.catalog.DESCRIPTIONS`.
#: * ``terms`` through ``only_session``: ``find_text``'s arguments, two terms a
#:   text must both hold, every surface, the last 30 days, no upper bound and
#:   no single session. The window is the part to copy: the macro scans, so a
#:   call without one reads the whole corpus.
#: * ``query_text`` and ``top_k``: ``search_text``'s required arguments, a few
#:   plain words and how many steps to return. Its optional scope arguments
#:   reuse ``find_text``'s names, and the derived example leaves them out.
ARG_EXEMPLARS: dict[str, str] = {
    "sid": "(SELECT session_id FROM sessions LIMIT 1)",
    "from_step": "1",
    "to_step": "30",
    "sids": (
        "(SELECT list(session_id) FROM "
        "(SELECT session_id FROM sessions ORDER BY started_at DESC LIMIT 5))"
    ),
    "since_days": "30",
    "last_n_days": "30",
    "k": "10",
    "n": "10",
    "label_name": "'correction'",
    "signal_name": "'correction'",
    "src": "'user'",
    "msg": "'Stop hook feedback: the claim has no evidence'",
    "interval_text": "'7 days'",
    "terms": "['error', 'timeout']",
    "match_any": "false",
    "as_regex": "false",
    "surfaces": "['message', 'arguments', 'results']",
    "since_ts": "ago('30 days')",
    "until_ts": "NULL",
    "only_session": "NULL",
    "query_text": "'error reading the config file'",
    "top_k": "10",
    "query_vec": (
        "(SELECT list_transform("
        "me.embedding, lambda v: (v / sqrt(list_sum("
        "list_transform(me.embedding, lambda x: x::DOUBLE * x))))::FLOAT"
        ") FROM message_embeddings me LIMIT 1)"
    ),
}

#: Catalog objects DELIBERATELY without an example, mapped to the reason.
#: The coverage drift test treats these as documented exclusions; everything
#: else in the catalogs MUST yield an example. Currently empty — every view
#: and macro is exampled — but the seam stays so a future exclusion is a
#: reviewed one-liner instead of a silent coverage hole.
EXCLUSIONS: dict[str, str] = {}


@dataclass(frozen=True, slots=True)
class Hop:
    """A row of one catalog object, opened as the steps it points at.

    Every retrieval surface names a passage as a session id and step ids,
    and the ``transcript`` macro reads one. A hop example does both in one
    statement: it picks the first row of ``source`` under ``order`` and reads
    ``transcript`` over the step range that row names. ``atif-sql find``,
    ``search`` and ``sessions`` print the same pointer as a step reference
    and ``atif-sql read`` opens it; a hop is that move written as SQL.

    Attributes
    ----------
    source
        The view or table macro a row is picked from.
    order
        The ``ORDER BY`` that puts the row to open first.
    from_step, to_step
        Expressions over the picked row for the first and last step to read.
    description
        Agent-facing prose for the example.
    """

    source: str
    order: str
    from_step: str
    to_step: str
    description: str


#: The hop examples, in listing order. The statement text is derived (the
#: source's call from the catalog and :data:`ARG_EXEMPLARS`, the reader's
#: from ``transcript``'s signature); this table holds what can't be: which
#: row to open and which of its columns bound the steps.
HOPS: tuple[Hop, ...] = (
    Hop(
        source="find_text",
        order="terms_matched DESC, ts DESC",
        from_step="step_id - 2",
        to_step="step_id + 2",
        description=(
            "From a keyword hit to what happened around it: the best find_text hit, "
            "then that step with the two before it and the two after, each with its "
            "tool calls and tool results. atif-sql find prints a step reference per "
            "hit and atif-sql read opens one; this is the same hop in one statement."
        ),
    ),
    Hop(
        source="search_text",
        order="score DESC",
        from_step="step_id - 2",
        to_step="step_id + 2",
        description=(
            "From a ranked hit to what happened around it: the best search_text hit, "
            "then that step with the two before it and the two after, each with its "
            "tool calls and tool results. The search command prints a step reference per "
            "hit and atif-sql read opens one; this is the same hop in one statement."
        ),
    ),
    Hop(
        source="session_stories",
        order="started_at DESC",
        from_step="first_step_id",
        to_step="last_step_id",
        description=(
            "From a story to the steps it tells: the newest session story, then the "
            "steps from its first_step_id to its last_step_id. A story is a summary "
            "a model wrote; the steps are what was said and run, so read them before "
            "quoting the story as fact."
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class ExampleQuery:
    """One runnable example query, derived from the catalog.

    Attributes
    ----------
    name
        The catalog object (view or macro) the example demonstrates, or for
        a hop ``<source>_to_transcript``.
    sql
        A complete, runnable statement for ``atif-sql query``.
    description
        Agent-facing prose from :data:`~atif_duck.domain.catalog.DESCRIPTIONS`.
    requires
        ``core`` | ``analytics`` | ``vss`` | ``text``: what must be registered/populated.
    category
        ``view`` | ``table-macro`` | ``scalar-macro`` | ``hop``.
    """

    name: str
    sql: str
    description: str
    requires: Requires
    category: Category


#: Catalog objects that need the embeddings store (``atif-sql embed``).
_VSS_OBJECTS: frozenset[str] = frozenset({"message_embeddings", "semantic_search"})

#: Catalog objects that need the text index (``atif-sql materialize`` over a lake).
_TEXT_OBJECTS: frozenset[str] = frozenset({"search_text"})

#: Catalog objects that need the text index and the embeddings store.
_TEXT_AND_VSS_OBJECTS: frozenset[str] = frozenset({"hybrid_search"})


def object_requires(name: str) -> Requires:
    """What must be registered/populated before catalog object ``name`` binds.

    ``analytics`` for the parquet-gated analytics views and macros, ``vss``
    for the embeddings surface, ``text`` for ranked full-text search,
    ``text+vss`` for the fusion of the two, ``lake`` for the ATIF v2 spine
    views, ``core``
    for everything the corpus alone registers (the authorship views
    included). ``atif-sql schema`` prints this beside every view and macro,
    and each derived example carries it.
    """
    if name in ANALYTICS_VIEW_SCHEMA or name in ANALYTICS_MACRO_SIGNATURES:
        return "analytics"
    if name in _TEXT_AND_VSS_OBJECTS:
        return "text+vss"
    if name in _TEXT_OBJECTS:
        return "text"
    if name in SPINE_VIEW_NAMES:
        return "lake"
    return "vss" if name in _VSS_OBJECTS else "core"


def _view_sql(name: str) -> str:
    """Canonical top-N SELECT for one view.

    When the static :data:`~atif_duck.domain.catalog.VIEW_SCHEMA` (or
    :data:`~atif_duck.domain.catalog.ANALYTICS_VIEW_SCHEMA`) declares a
    timestamp column, the example orders by the FIRST one descending
    (newest-first is the agent's default question); otherwise a plain LIMIT.
    """
    schema = VIEW_SCHEMA.get(name) or ANALYTICS_VIEW_SCHEMA.get(name, ())
    ts_col = next((col for col, typ in schema if typ.startswith("TIMESTAMP")), None)
    if ts_col is not None:
        # The view name and its timestamp column both come from the static catalog.
        return f"SELECT * FROM {name} ORDER BY {ts_col} DESC LIMIT 10"  # noqa: S608  # nosec B608 - view name and column are VIEW_SCHEMA constants
    return f"SELECT * FROM {name} LIMIT 10"  # noqa: S608  # nosec B608 - view name is a VIEW_SCHEMA constant


def _macro_sql(name: str, params: tuple[str, ...]) -> str:
    """Runnable invocation for one macro, args filled from the exemplars."""
    try:
        args = ", ".join(ARG_EXEMPLARS[param] for param in params)
    except KeyError as exc:
        msg = (
            f"macro {name!r} has parameter {exc.args[0]!r} with no entry in "
            "ARG_EXEMPLARS — add an exemplar literal so build_examples() can "
            "derive a runnable example"
        )
        raise KeyError(msg) from exc
    if name in TABLE_MACRO_NAMES:
        # The macro name comes from MACRO_SIGNATURES and args from ARG_EXEMPLARS.
        return f"SELECT * FROM {name}({args}) LIMIT 10"  # noqa: S608  # nosec B608 - macro name from MACRO_SIGNATURES, args from ARG_EXEMPLARS
    return f"SELECT {name}({args}) AS {name}"


def _hop_sql(hop: Hop) -> str:
    """One statement for a hop: pick a row of the source, read its steps.

    The picked row is a materialized CTE, so the source runs once however
    many times ``transcript``'s body uses its arguments. The reader's
    arguments are filled by parameter NAME from ``transcript``'s signature,
    so a change to that signature fails here and not at run time.
    """
    params = MACRO_SIGNATURES.get(hop.source)
    source = hop.source
    if params is not None:
        source = f"{hop.source}({', '.join(ARG_EXEMPLARS[param] for param in params)})"
    # Every piece below is a catalog name, an exemplar, or a HOPS constant.
    picked = {
        "sid": "(SELECT session_id FROM picked)",
        "from_step": f"(SELECT {hop.from_step} FROM picked)",  # noqa: S608  # nosec B608 - a HOPS constant
        "to_step": f"(SELECT {hop.to_step} FROM picked)",  # noqa: S608  # nosec B608 - a HOPS constant
    }
    reader = ", ".join(picked[param] for param in MACRO_SIGNATURES["transcript"])
    return (
        f"WITH picked AS MATERIALIZED (SELECT * FROM {source} ORDER BY {hop.order} LIMIT 1) "  # noqa: S608  # nosec B608 - catalog names, ARG_EXEMPLARS and HOPS constants only
        f"SELECT * FROM transcript({reader})"
    )


def _description(name: str) -> str:
    """DESCRIPTIONS lookup that fails loud on a missing catalog object."""
    try:
        return DESCRIPTIONS[name]
    except KeyError as exc:
        msg = (
            f"catalog object {name!r} has no entry in "
            "atif_duck.domain.catalog.DESCRIPTIONS — add one (the drift test "
            "in tests/test_examples.py pins this coverage)"
        )
        raise KeyError(msg) from exc


def build_examples() -> tuple[ExampleQuery, ...]:
    """Derive the full example inventory from the catalogs.

    Order: core views, VSS view, analytics views, then core macros, VSS
    macro, analytics macros, then the hops. The order is stable, so the CLI
    listing and the JSON array are deterministic across runs.
    """
    examples: list[ExampleQuery] = []

    for view in VIEW_NAMES:
        if view in EXCLUSIONS:
            continue
        examples.append(
            ExampleQuery(
                name=view,
                sql=_view_sql(view),
                description=_description(view),
                requires=object_requires(view),
                category="view",
            )
        )

    for view in ANALYTICS_VIEW_NAMES:
        if view in EXCLUSIONS:
            continue
        examples.append(
            ExampleQuery(
                name=view,
                sql=_view_sql(view),
                description=_description(view),
                requires=object_requires(view),
                category="view",
            )
        )

    for macro, params in MACRO_SIGNATURES.items():
        if macro in EXCLUSIONS:
            continue
        examples.append(
            ExampleQuery(
                name=macro,
                sql=_macro_sql(macro, params),
                description=_description(macro),
                requires=object_requires(macro),
                category="table-macro" if macro in TABLE_MACRO_NAMES else "scalar-macro",
            )
        )

    for macro, params in ANALYTICS_MACRO_SIGNATURES.items():
        if macro in EXCLUSIONS:
            continue
        examples.append(
            ExampleQuery(
                name=macro,
                sql=_macro_sql(macro, params),
                description=_description(macro),
                requires=object_requires(macro),
                category="table-macro" if macro in TABLE_MACRO_NAMES else "scalar-macro",
            )
        )

    examples.extend(
        ExampleQuery(
            name=f"{hop.source}_to_transcript",
            sql=_hop_sql(hop),
            description=hop.description,
            requires=object_requires(hop.source),
            category="hop",
        )
        for hop in HOPS
    )

    return tuple(examples)


__all__ = [
    "ARG_EXEMPLARS",
    "CATEGORY_VALUES",
    "EXCLUSIONS",
    "HOPS",
    "REQUIRES_VALUES",
    "Category",
    "ExampleQuery",
    "Hop",
    "Requires",
    "build_examples",
    "object_requires",
]
