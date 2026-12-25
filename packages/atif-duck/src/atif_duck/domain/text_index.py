# SPDX-License-Identifier: Apache-2.0

"""The text index: passages of what a session said, ran and got back, for ranked search.

``atif-sql search`` ranks by BM25 over one Lance dataset of passages kept
under the lake root. This module declares what a passage is, the dataset's
shape, the index options, the state file, and the statements that fill the
dataset from the lake's ``steps``, ``tool_calls`` and ``tool_results``
tables. :mod:`atif_duck.infrastructure.text_index` does the I/O.

Why passages and not one row per step
-------------------------------------
BM25 as the lance extension computes it ranks a long row above a short one
that says the same thing, so a step's text is cut into rows of even size:

* every :data:`PASSAGE_CHARS`-character window of a step's message;
* every window of each tool call's arguments, rendered as ``find_text``
  renders them (:data:`atif_duck.domain.find_text.ARGUMENTS_TEXT_SQL`);
* each tool result's opening and ending (:func:`capped_result`), cut into
  windows the same way. Whole results stay ``find``'s to search.

Windows of one text overlap by :data:`PASSAGE_OVERLAP` characters, which is
the longest word the index keeps (:data:`MAX_TOKEN_CHARS`), so a word that
crosses the end of one window is whole in the next.

A step's score is its best passage's score, and the passage's ``surface``
says where the match was (``matched_in``, as ``find`` reports it). Each
passage carries its session's ``kind``, by the rule ``session_outcomes``
applies (:data:`atif_duck.domain.authorship.SESSION_KIND_CASE_SQL`), so a
search can leave a kind out before it ranks.

The rule is written twice: as the pure functions below (:func:`windows`,
:func:`capped_result`, :func:`result_passages`), which the property tests
hold to their invariants, and as the SQL the writer runs (so no text passes
through Python on the way from the lake to the dataset). ``tests/
test_text_index.py`` runs both over the same texts and compares the passages.
Characters are code points in both: Python's ``len`` and slicing, DuckDB's
``length``, ``substr``, ``left`` and ``right``.

State
-----
``state.json`` beside the dataset records what the dataset was built with
(:data:`TEXT_INDEX_VERSION`, the index options, the passage size and the
result cap) and how much of the lake it has consumed: the lake snapshot id,
and each corpus's ``registered_at``, which changes whenever the lake loads a
corpus from scratch. A dataset built with other values is stale and is
rebuilt; one that has consumed an older snapshot is behind and catches up
from the sessions the lake changed since.

Pure constants, value objects and string building: no duckdb import, no
filesystem access.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from atif_duck.domain.authorship import session_kinds_select
from atif_duck.domain.find_text import ARGUMENTS_TEXT_SQL, FIND_SURFACES, RESULT_TEXT_SQL
from atif_duck.domain.lake import CORPORA_TABLE, LAKE_ALIAS, LAKE_COMPAT_SOURCE, SESSION_KEY
from atif_duck.domain.raw_readers import CORPUS_COLUMN
from atif_duck.domain.sql_literal import SqlFragment, sql_literal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: Bump when a passage's meaning changes in a way the options below do not
#: show (which texts are indexed, how one is rendered). A dataset recording
#: another value is rebuilt by the next ``materialize``. 2: windows overlap,
#: words of up to :data:`MAX_TOKEN_CHARS` characters are indexed, and a
#: passage carries its session's ``kind``. 3: a passage's ``kind`` is
#: ``turn_audit`` only under a configured author rule. A version 2 dataset
#: holds kinds from a built-in ``audit_prompt`` rule this version does not
#: have, and its state file records no rule for them.
TEXT_INDEX_VERSION: int = 3

#: The most characters one passage holds.
PASSAGE_CHARS: int = 2000

#: The longest word the index keeps. The extension's default is 40, which
#: drops a full commit hash (40) and a SHA-256 (64); a longer run of letters
#: and digits than this is not a word anyone types.
MAX_TOKEN_CHARS: int = 255

#: How many characters two consecutive windows of one text share: a word the
#: index keeps is at most this long, so one that crosses a window's end lies
#: whole in the next window.
PASSAGE_OVERLAP: int = MAX_TOKEN_CHARS

#: The most characters of one tool result the index reads
#: (``ATIF_SQL_TEXT_INDEX_RESULT_CHARS``); ``0`` reads whole results.
DEFAULT_RESULT_CHARS: int = 2000

#: The share of the cap a long result's ending gets: one part in this many.
RESULT_TAIL_DIVISOR: int = 4

#: What joins a long result's opening to its ending. One character, counted
#: inside the cap, so the default cap is still one passage.
RESULT_GAP: str = "\n"

#: The directory under the lake root that holds the dataset and its state.
TEXT_DIR: str = "text"

#: What ``kind`` holds for a session with no kind (no main-chain step). The
#: index compares ``kind`` with constants, and a comparison with NULL keeps
#: nothing, so the absence is a value.
NO_KIND: str = ""

#: The Lance table, and the dataset directory the lance extension gives it.
PASSAGES_TABLE: str = "passages"
PASSAGES_DATASET: str = f"{PASSAGES_TABLE}.lance"

#: The state file beside the dataset.
STATE_FILE: str = "state.json"

#: The name the WRITER attaches the text directory under. The query
#: connection never attaches it: ``search_text`` names the dataset by path,
#: so caller SQL has no table to write to.
TEXT_ALIAS: str = "atif_text"

#: The inverted index on :data:`TEXT_COLUMN`.
INDEX_NAME: str = "text_idx"

#: The indexed column.
TEXT_COLUMN: str = "text"

#: The dataset's columns, in order.
PASSAGE_COLUMNS: tuple[tuple[str, str], ...] = (
    (CORPUS_COLUMN, "VARCHAR"),
    (SESSION_KEY, "VARCHAR"),
    ("step_id", "BIGINT"),
    ("ts", "TIMESTAMP"),
    ("source", "VARCHAR"),
    ("surface", "VARCHAR"),
    ("tool_name", "VARCHAR"),
    ("kind", "VARCHAR"),
    ("part", "INTEGER"),
    (TEXT_COLUMN, "VARCHAR"),
)

#: The index options, each with its value as SQL text, written out because
#: the extension's defaults leave stemming off and drop a word of 40
#: characters or more. One stemmer language and one stop word list per index.
INDEX_OPTIONS: tuple[tuple[str, str], ...] = (
    ("base_tokenizer", "'simple'"),
    ("stem", "true"),
    ("language", "'English'"),
    ("remove_stop_words", "true"),
    ("max_token_length", str(MAX_TOKEN_CHARS)),
)

#: The session ids one sync replaces, as a TEMP table on the writer's connection.
SYNC_SESSIONS_TABLE: str = "text_sync_sessions"

#: The fully qualified passages table on the writer's connection.
_PASSAGES: str = f"{TEXT_ALIAS}.main.{PASSAGES_TABLE}"

#: The lake table whose rows say which sessions a snapshot wrote: the sink
#: deletes and re-inserts a session's row in every table, this one included,
#: and it is the smallest.
_CHANGES_TABLE: str = "session_meta"


# ---------------------------------------------------------------------------
# The passage rule, as pure functions
# ---------------------------------------------------------------------------


def windows(
    text: str, size: int = PASSAGE_CHARS, overlap: int = PASSAGE_OVERLAP
) -> tuple[str, ...]:
    """``text`` cut into windows of ``size`` characters, each sharing ``overlap`` with the next.

    A text of at most ``size`` characters is one window, and an empty text
    has none. A longer one has a window every ``size - overlap`` characters,
    each ``size`` long but the last, which ends where the text does and holds
    more than ``overlap`` characters (so it is never inside the one before).

    Every character is in a window, and every run of at most ``overlap + 1``
    characters lies whole in at least one: a word no longer than that is
    never cut in two in every window that holds part of it. A longer run can
    be.
    """
    if size < 1:
        msg = f"a passage holds at least one character (got {size})"
        raise ValueError(msg)
    if not 0 <= overlap < size:
        msg = f"windows overlap by at least 0 and less than their size (got {overlap} of {size})"
        raise ValueError(msg)
    if len(text) <= size:
        return (text,) if text else ()
    stride = size - overlap
    return tuple(text[start : start + size] for start in range(0, len(text) - overlap, stride))


def result_bounds(result_chars: int) -> tuple[int, int]:
    """``(head, tail)``: how many opening and ending characters a capped result keeps.

    The ending gets one part in :data:`RESULT_TAIL_DIVISOR` of the cap, and
    the opening the rest less the one character of :data:`RESULT_GAP`, so the
    capped text is exactly ``result_chars`` long: 1,499 and 500 at the
    default of 2,000.
    """
    if result_chars < 1:
        msg = f"a result cap is at least one character (got {result_chars})"
        raise ValueError(msg)
    tail = result_chars // RESULT_TAIL_DIVISOR
    return result_chars - tail - len(RESULT_GAP), tail


def capped_result(text: str, result_chars: int = DEFAULT_RESULT_CHARS) -> str:
    """The part of one tool result the index reads.

    A result no longer than ``result_chars`` is read whole, and so is every
    result when ``result_chars`` is ``0``. A longer one is its opening, a line
    break, and its ending (:func:`result_bounds`): the start of an output says
    what ran and the end says how it finished.
    """
    if result_chars <= 0 or len(text) <= result_chars:
        return text
    head, tail = result_bounds(result_chars)
    return text[:head] + RESULT_GAP + text[len(text) - tail :]


def result_passages(text: str, result_chars: int = DEFAULT_RESULT_CHARS) -> tuple[str, ...]:
    """The passages of one tool result: the capped text, in windows."""
    return windows(capped_result(text, result_chars))


def excluded_kind_values(
    only: tuple[str, ...] | None, excluded: tuple[str, ...], kinds: tuple[str, ...]
) -> tuple[str, ...]:
    """The ``kind`` values a search leaves out, as the index stores them.

    ``only`` is the kinds asked for by name (``None``: none were), ``excluded``
    the kinds a default rule leaves out, ``kinds`` every kind there is. Asking
    for kinds by name leaves out every other one and the sessions with no
    kind (:data:`NO_KIND`); a default rule leaves out its kinds only, so a
    session with no kind stays.
    """
    if only is not None:
        return (*(kind for kind in kinds if kind not in only), NO_KIND)
    return tuple(kind for kind in kinds if kind in excluded)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TextIndexIdentity:
    """What a dataset was built with. Two datasets with one identity hold the same passages."""

    version: int
    index_options: tuple[tuple[str, str], ...]
    passage_chars: int
    result_chars: int
    passage_overlap: int = 0
    #: The installation's own author rules (``ATIF_SQL_AUTHOR_PREFIX_RULES``):
    #: they decide each passage's ``kind``, so other rules make other passages.
    author_prefix_rules: tuple[tuple[str, str], ...] = ()

    @classmethod
    def current(
        cls,
        result_chars: int = DEFAULT_RESULT_CHARS,
        author_prefix_rules: Sequence[tuple[str, str]] = (),
    ) -> TextIndexIdentity:
        """The identity this code writes under ``result_chars`` and the configured author rules."""
        return cls(
            version=TEXT_INDEX_VERSION,
            index_options=INDEX_OPTIONS,
            passage_chars=PASSAGE_CHARS,
            result_chars=result_chars,
            passage_overlap=PASSAGE_OVERLAP,
            author_prefix_rules=tuple((author, prefix) for author, prefix in author_prefix_rules),
        )


@dataclass(frozen=True, slots=True)
class TextIndexState:
    """The state file: what the dataset was built with and the lake position it has consumed."""

    identity: TextIndexIdentity
    #: The lake snapshot the dataset reflects.
    snapshot_id: int
    #: ``{corpus: registered_at}`` for every corpus the dataset holds.
    corpora: dict[str, str] = field(default_factory=dict[str, str])
    #: ``{corpus: passages}`` as of the last write.
    passages: dict[str, int] = field(default_factory=dict[str, int])
    #: When the state was last written (ISO 8601, UTC).
    updated_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form, keys sorted by the writer.

        ``author_prefix_rules`` is written only when rules are configured, so
        a dataset built with none has the state file it always had.
        """
        record: dict[str, Any] = {
            "text_index_version": self.identity.version,
            "index_options": dict(self.identity.index_options),
            "passage_chars": self.identity.passage_chars,
            "passage_overlap": self.identity.passage_overlap,
            "result_chars": self.identity.result_chars,
            "lake_snapshot_id": self.snapshot_id,
            "corpora": dict(self.corpora),
            "passages": dict(self.passages),
            "updated_at": self.updated_at,
        }
        if self.identity.author_prefix_rules:
            record["author_prefix_rules"] = [
                list(rule) for rule in self.identity.author_prefix_rules
            ]
        return record


def _str_keyed(value: object) -> dict[str, Any] | None:
    """``value`` as a ``{str: ...}`` mapping, or ``None`` when it isn't one."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(key, str):
            return None
        out[key] = item
    return out


def _whole_number(value: object) -> int | None:
    """``value`` when it is an ``int`` and not a ``bool``."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_author_rules(value: object) -> tuple[tuple[str, str], ...] | None:
    """The ``author_prefix_rules`` a state file holds; ``()`` when it holds none."""
    if value is None:
        return ()
    if not isinstance(value, list):
        return None
    rules: list[tuple[str, str]] = []
    for rule in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(rule, list) or len(rule) != 2:  # noqa: PLR2004  # pyright: ignore[reportUnknownArgumentType]
            return None
        author, prefix = rule  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(author, str) or not isinstance(prefix, str):
            return None
        rules.append((author, prefix))
    return tuple(rules)


def _parse_identity(record: dict[str, Any]) -> TextIndexIdentity | None:
    options = _str_keyed(record.get("index_options"))
    version = _whole_number(record.get("text_index_version"))
    passage_chars = _whole_number(record.get("passage_chars"))
    result_chars = _whole_number(record.get("result_chars"))
    # Absent in a file written before windows overlapped: they did not.
    passage_overlap = _whole_number(record.get("passage_overlap", 0))
    # Absent in a file written with no rule configured.
    author_rules = _parse_author_rules(record.get("author_prefix_rules"))
    if (
        options is None
        or version is None
        or passage_chars is None
        or result_chars is None
        or passage_overlap is None
        or author_rules is None
    ):
        return None
    pairs: list[tuple[str, str]] = []
    for name, value in sorted(options.items()):
        if not isinstance(value, str):
            return None
        pairs.append((name, value))
    return TextIndexIdentity(
        version=version,
        index_options=tuple(pairs),
        passage_chars=passage_chars,
        result_chars=result_chars,
        passage_overlap=passage_overlap,
        author_prefix_rules=author_rules,
    )


def parse_state(payload: object) -> TextIndexState | None:
    """A decoded state file as a :class:`TextIndexState`, or ``None`` when it isn't one.

    A file from another version of the code still parses when it has the
    members below: the identity then differs from the running code's, which is
    how a stale dataset is told from a missing one.
    """
    record = _str_keyed(payload)
    if record is None:
        return None
    identity = _parse_identity(record)
    corpora = _str_keyed(record.get("corpora"))
    passages = _str_keyed(record.get("passages"))
    snapshot_id = _whole_number(record.get("lake_snapshot_id"))
    if identity is None or corpora is None or passages is None or snapshot_id is None:
        return None
    counts: dict[str, int] = {}
    for name, value in passages.items():
        count = _whole_number(value)
        if count is None:
            return None
        counts[name] = count
    if not all(isinstance(stamp, str) for stamp in corpora.values()):
        return None
    updated_at = record.get("updated_at")
    return TextIndexState(
        identity=identity,
        snapshot_id=snapshot_id,
        corpora={name: str(stamp) for name, stamp in corpora.items()},
        passages=counts,
        updated_at=updated_at if isinstance(updated_at, str) else "",
    )


def identity_matches(
    state: TextIndexState,
    result_chars: int,
    author_prefix_rules: Sequence[tuple[str, str]] = (),
) -> bool:
    """True when ``state``'s dataset was built the way this code builds one now.

    Now is ``result_chars`` and the configured author rules: a dataset built
    under other rules gave its sessions other kinds.
    """
    expected = TextIndexIdentity.current(result_chars, author_prefix_rules)
    recorded = state.identity
    return (
        recorded.version == expected.version
        and sorted(recorded.index_options) == sorted(expected.index_options)
        and recorded.passage_chars == expected.passage_chars
        and recorded.passage_overlap == expected.passage_overlap
        and recorded.result_chars == expected.result_chars
        and recorded.author_prefix_rules == expected.author_prefix_rules
    )


@dataclass(frozen=True, slots=True)
class SyncPlan:
    """What one sync has to do to make the dataset reflect the lake.

    Attributes
    ----------
    rebuild
        Throw the dataset away and build it from every corpus: there is no
        usable state, or the state's identity is not this code's.
    drop
        Corpora the dataset holds and the lake no longer does.
    reload
        Corpora to replace whole: new to the dataset, loaded from scratch by
        the lake since (their ``registered_at`` moved), or changed across
        snapshots the lake has since expired.
    changed
        Corpora to catch up session by session, from the lake's change feed.
    """

    rebuild: bool = False
    drop: tuple[str, ...] = ()
    reload: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()

    @property
    def idle(self) -> bool:
        """True when the dataset already reflects the lake."""
        return not (self.rebuild or self.drop or self.reload or self.changed)


def plan_sync(
    state: TextIndexState | None,
    *,
    result_chars: int,
    lake_corpora: Mapping[str, str],
    snapshot_id: int,
    oldest_snapshot_id: int,
    dataset_present: bool,
    author_prefix_rules: Sequence[tuple[str, str]] = (),
) -> SyncPlan:
    """Decide what a sync does, from the state file and the lake's position.

    ``lake_corpora`` maps each corpus the lake holds to its
    ``registered_at``, ``snapshot_id`` is the lake's newest snapshot and
    ``oldest_snapshot_id`` the oldest it still holds. The change feed between
    two snapshots can only be read while every snapshot after the first is
    still there, so a state older than that reloads its corpora.
    """
    if (
        state is None
        or not dataset_present
        or not identity_matches(state, result_chars, author_prefix_rules)
    ):
        return SyncPlan(rebuild=True)
    drop = tuple(sorted(name for name in state.corpora if name not in lake_corpora))
    reload = sorted(
        name for name, stamp in lake_corpora.items() if state.corpora.get(name) != stamp
    )
    kept = sorted(name for name in lake_corpora if name not in reload)
    changed: list[str] = []
    if state.snapshot_id != snapshot_id:
        readable = oldest_snapshot_id <= state.snapshot_id + 1 and state.snapshot_id < snapshot_id
        if readable:
            changed = kept
        else:
            reload = sorted({*reload, *kept})
    return SyncPlan(drop=drop, reload=tuple(reload), changed=tuple(changed))


#: The states ``status`` and ``lake status`` report under ``text_search``.
STATE_READY: str = "ready"
STATE_BEHIND: str = "behind"
STATE_NO_INDEX: str = "no_index"
STATE_EXTENSION_MISSING: str = "extension_missing"
TEXT_SEARCH_STATES: tuple[str, ...] = (
    STATE_READY,
    STATE_BEHIND,
    STATE_NO_INDEX,
    STATE_EXTENSION_MISSING,
)


# ---------------------------------------------------------------------------
# Statements. Module constants, so the AST audit in
# tests/test_sql_text_boundaries.py can prove every placeholder is catalog
# text. The corpus, the session ids and the result bounds are bound
# parameters; the dataset's path enters through sql_literal in the
# infrastructure module.
# ---------------------------------------------------------------------------

_COLUMN_NAMES: str = ", ".join(name for name, _ in PASSAGE_COLUMNS)

#: ``CREATE TABLE`` for the passages table on the writer's connection.
CREATE_PASSAGES_SQL: SqlFragment = SqlFragment(
    f"CREATE TABLE {_PASSAGES} "
    f"({', '.join(f'{name} {sql_type}' for name, sql_type in PASSAGE_COLUMNS)})"
)


#: The ``WITH (...)`` body of ``CREATE INDEX``: :data:`INDEX_OPTIONS`, spelled.
INDEX_OPTIONS_SQL: SqlFragment = SqlFragment(
    ", ".join(f"{name} = {value}" for name, value in INDEX_OPTIONS)
)

#: Restricts a lake scan to the sessions of :data:`SYNC_SESSIONS_TABLE`.
_IN_SYNC_SESSIONS: str = f" AND {SESSION_KEY} IN (SELECT {SESSION_KEY} FROM {SYNC_SESSIONS_TABLE})"  # noqa: S608  # nosec B608 - module constants only

_WINDOW: int = int(PASSAGE_CHARS)
_OVERLAP: int = int(PASSAGE_OVERLAP)
_STRIDE: int = _WINDOW - _OVERLAP


def _texts_sql(scope: str) -> str:
    """The three surfaces of one corpus as ``(identity, surface, tool_name, body)`` rows.

    Params, in order: corpus; corpus; the result cap twice (is it zero, is
    the result within it), the head and the tail; corpus. A tool call and its result belong to an agent step, as
    ``find_text`` has it.
    """
    message, arguments, results = FIND_SURFACES
    return (
        f"SELECT {CORPUS_COLUMN}, {SESSION_KEY}, step_id, ts, source, "  # noqa: S608  # nosec B608 - module constants only
        f"{sql_literal(message)} AS surface, CAST(NULL AS VARCHAR) AS tool_name, message AS body "
        f"FROM {LAKE_COMPAT_SOURCE['steps']} WHERE {CORPUS_COLUMN} = ?{scope} "
        f"UNION ALL "
        f"SELECT {CORPUS_COLUMN}, {SESSION_KEY}, step_id, ts, 'agent', "
        f"{sql_literal(arguments)}, tool_name, {ARGUMENTS_TEXT_SQL} "
        f"FROM {LAKE_COMPAT_SOURCE['tool_calls']} WHERE {CORPUS_COLUMN} = ?{scope} "
        f"UNION ALL "
        f"SELECT {CORPUS_COLUMN}, {SESSION_KEY}, step_id, ts, 'agent', "
        f"{sql_literal(results)}, CAST(NULL AS VARCHAR), "
        f"CASE WHEN CAST(? AS BIGINT) <= 0 OR length(body) <= CAST(? AS BIGINT) THEN body "
        f"ELSE left(body, CAST(? AS BIGINT)) || {sql_literal(RESULT_GAP)} "
        f"|| right(body, CAST(? AS BIGINT)) END "
        f"FROM (SELECT {CORPUS_COLUMN}, {SESSION_KEY}, step_id, ts, {RESULT_TEXT_SQL} AS body "
        f"FROM {LAKE_COMPAT_SOURCE['tool_results']} WHERE {CORPUS_COLUMN} = ?{scope})"
    )


#: One corpus's steps (param: corpus), and those of the sessions of
#: :data:`SYNC_SESSIONS_TABLE`: what a session's kind is worked out from.
_CORPUS_STEPS: SqlFragment = SqlFragment(
    f"(SELECT * FROM {LAKE_COMPAT_SOURCE['steps']} WHERE {CORPUS_COLUMN} = ?)"  # noqa: S608  # nosec B608 - module constants only
)
_SESSION_STEPS: SqlFragment = SqlFragment(
    f"(SELECT * FROM {LAKE_COMPAT_SOURCE['steps']} WHERE {CORPUS_COLUMN} = ?{_IN_SYNC_SESSIONS})"  # noqa: S608  # nosec B608 - module constants only
)


def _passages_sql(scope: str, kinds: SqlFragment) -> str:
    """Every passage of one corpus's texts, in the dataset's column order.

    The windows are :func:`windows`'s: one for a text of at most a window,
    otherwise one every stride, the last starting before the text's last
    ``overlap`` characters. Params: :func:`passage_params`.
    """
    return (
        f"SELECT cut.{CORPUS_COLUMN}, cut.{SESSION_KEY}, cut.step_id, cut.ts, cut.source, "  # noqa: S608  # nosec B608 - module constants only
        f"cut.surface, cut.tool_name, coalesce(kinds.kind, {sql_literal(NO_KIND)}) AS kind, "
        f"cut.part, cut.{TEXT_COLUMN} FROM ("
        f"SELECT {CORPUS_COLUMN}, {SESSION_KEY}, step_id, ts, source, surface, tool_name, "
        f"CAST(start // {_STRIDE} AS INTEGER) AS part, "
        f"substr(body, start + 1, {_WINDOW}) AS {TEXT_COLUMN} "
        f"FROM (SELECT *, unnest(CASE WHEN length(body) <= {_WINDOW} THEN [0] "
        f"ELSE range(0, length(body) - {_OVERLAP}, {_STRIDE}) END) AS start "
        f"FROM ({_texts_sql(scope)}) WHERE length(body) > 0)) AS cut "
        f"LEFT JOIN ({kinds}) AS kinds ON kinds.{SESSION_KEY} = cut.{SESSION_KEY}"
    )


def corpus_passages_sql(author_prefix_rules: Sequence[tuple[str, str]] = ()) -> SqlFragment:
    """Every passage of one corpus (params: :func:`passage_params`).

    ``author_prefix_rules`` is the installation's own rules, which decide
    each session's kind beside the built-in table.
    """
    kinds = session_kinds_select(_CORPUS_STEPS, author_prefix_rules)
    return SqlFragment(_passages_sql("", kinds))


def session_passages_sql(author_prefix_rules: Sequence[tuple[str, str]] = ()) -> SqlFragment:
    """Every passage of the sessions in :data:`SYNC_SESSIONS_TABLE`, for one corpus."""
    kinds = session_kinds_select(_SESSION_STEPS, author_prefix_rules)
    return SqlFragment(_passages_sql(_IN_SYNC_SESSIONS, kinds))


def insert_corpus_sql(author_prefix_rules: Sequence[tuple[str, str]] = ()) -> SqlFragment:
    """Append one corpus's passages (params: :func:`passage_params`)."""
    return SqlFragment(
        f"INSERT INTO {_PASSAGES} ({_COLUMN_NAMES}) {corpus_passages_sql(author_prefix_rules)}"  # nosec B608 - module constants and validated rules as literals
    )


def insert_sessions_sql(author_prefix_rules: Sequence[tuple[str, str]] = ()) -> SqlFragment:
    """Append the passages of the sessions in :data:`SYNC_SESSIONS_TABLE`."""
    return SqlFragment(
        f"INSERT INTO {_PASSAGES} ({_COLUMN_NAMES}) {session_passages_sql(author_prefix_rules)}"  # nosec B608 - module constants and validated rules as literals
    )


#: The four statements under the built-in rules alone.
CORPUS_PASSAGES_SQL: SqlFragment = corpus_passages_sql()
SESSION_PASSAGES_SQL: SqlFragment = session_passages_sql()
INSERT_CORPUS_SQL: SqlFragment = insert_corpus_sql()
INSERT_SESSIONS_SQL: SqlFragment = insert_sessions_sql()

#: Fill :data:`SYNC_SESSIONS_TABLE` from a bound list of session ids (param: ids).
SET_SYNC_SESSIONS_SQL: SqlFragment = SqlFragment(
    f"CREATE OR REPLACE TEMP TABLE {SYNC_SESSIONS_TABLE} AS "  # nosec B608 - module constants only
    f"SELECT DISTINCT unnest(CAST(? AS VARCHAR[])) AS {SESSION_KEY}"
)

#: Delete the passages of the sessions in :data:`SYNC_SESSIONS_TABLE` (param:
#: corpus). A ``MERGE`` and not ``DELETE ... WHERE session_id IN (...)``:
#: DuckDB plans a longer ``IN`` list as a join, which the extension's
#: ``DELETE`` refuses. One Lance commit.
DELETE_SESSIONS_SQL: SqlFragment = SqlFragment(
    f"MERGE INTO {_PASSAGES} AS stored USING "  # noqa: S608  # nosec B608 - module constants only
    f"(SELECT CAST(? AS VARCHAR) AS {CORPUS_COLUMN}, {SESSION_KEY} FROM {SYNC_SESSIONS_TABLE}) "
    f"AS gone ON stored.{CORPUS_COLUMN} = gone.{CORPUS_COLUMN} "
    f"AND stored.{SESSION_KEY} = gone.{SESSION_KEY} WHEN MATCHED THEN DELETE"
)

#: Delete every passage of one corpus (param: corpus).
DELETE_CORPUS_SQL: SqlFragment = SqlFragment(
    f"DELETE FROM {_PASSAGES} WHERE {CORPUS_COLUMN} = ?"  # noqa: S608  # nosec B608 - module constants only
)

#: Passages per corpus in the dataset.
COUNT_PASSAGES_SQL: SqlFragment = SqlFragment(
    f"SELECT {CORPUS_COLUMN}, count(*) FROM {_PASSAGES} GROUP BY 1"  # noqa: S608  # nosec B608 - module constants only
)

#: The sessions of one corpus that a snapshot in a range wrote (params: first
#: snapshot, last snapshot, corpus). Deletes count: a session the lake dropped
#: loses its passages.
CHANGED_SESSIONS_SQL: SqlFragment = SqlFragment(
    f"SELECT DISTINCT {SESSION_KEY} FROM ducklake_table_changes("  # noqa: S608  # nosec B608 - module constants only
    f"{sql_literal(LAKE_ALIAS)}, 'main', {sql_literal(_CHANGES_TABLE)}, ?, ?) "
    f"WHERE {CORPUS_COLUMN} = ?"
)

#: ``{corpus: registered_at}`` for every corpus the lake holds.
LAKE_CORPORA_SQL: SqlFragment = SqlFragment(
    f"SELECT {CORPUS_COLUMN}, registered_at FROM {LAKE_ALIAS}.{CORPORA_TABLE}"  # noqa: S608  # nosec B608 - module constants only
)

_HASHED: str = ", ".join(name for name, _ in PASSAGE_COLUMNS if name != CORPUS_COLUMN)


def expected_hash_sql(author_prefix_rules: Sequence[tuple[str, str]] = ()) -> SqlFragment:
    """Per session of one corpus: its passage count and an order-free hash of them.

    What the lake's texts make under ``author_prefix_rules`` (params:
    :func:`passage_params`).
    """
    return SqlFragment(
        f"SELECT {SESSION_KEY}, count(*) AS n, sum(CAST(hash({_HASHED}) AS HUGEINT)) AS h "  # noqa: S608  # nosec B608 - module constants and validated rules as literals
        f"FROM ({corpus_passages_sql(author_prefix_rules)}) GROUP BY 1"
    )


#: The same under the built-in rules alone.
EXPECTED_HASH_SQL: SqlFragment = expected_hash_sql()

#: The same over the dataset's rows for one corpus (param: corpus).
STORED_HASH_SQL: SqlFragment = SqlFragment(
    f"SELECT {SESSION_KEY}, count(*) AS n, sum(CAST(hash({_HASHED}) AS HUGEINT)) AS h "  # noqa: S608  # nosec B608 - module constants only
    f"FROM {_PASSAGES} WHERE {CORPUS_COLUMN} = ? GROUP BY 1"
)


def passage_params(corpus: str, result_chars: int) -> list[object]:
    """The bound parameters of a passages statement, in the order its text takes them."""
    head, tail = result_bounds(result_chars) if result_chars > 0 else (0, 0)
    return [corpus, corpus, int(result_chars), int(result_chars), head, tail, corpus, corpus]


__all__ = [
    "CHANGED_SESSIONS_SQL",
    "CORPUS_PASSAGES_SQL",
    "COUNT_PASSAGES_SQL",
    "CREATE_PASSAGES_SQL",
    "DEFAULT_RESULT_CHARS",
    "DELETE_CORPUS_SQL",
    "DELETE_SESSIONS_SQL",
    "EXPECTED_HASH_SQL",
    "INDEX_NAME",
    "INDEX_OPTIONS",
    "INDEX_OPTIONS_SQL",
    "INSERT_CORPUS_SQL",
    "INSERT_SESSIONS_SQL",
    "LAKE_CORPORA_SQL",
    "MAX_TOKEN_CHARS",
    "NO_KIND",
    "PASSAGES_DATASET",
    "PASSAGES_TABLE",
    "PASSAGE_CHARS",
    "PASSAGE_COLUMNS",
    "PASSAGE_OVERLAP",
    "RESULT_GAP",
    "RESULT_TAIL_DIVISOR",
    "SESSION_PASSAGES_SQL",
    "SET_SYNC_SESSIONS_SQL",
    "STATE_BEHIND",
    "STATE_EXTENSION_MISSING",
    "STATE_FILE",
    "STATE_NO_INDEX",
    "STATE_READY",
    "STORED_HASH_SQL",
    "SYNC_SESSIONS_TABLE",
    "TEXT_ALIAS",
    "TEXT_COLUMN",
    "TEXT_DIR",
    "TEXT_INDEX_VERSION",
    "TEXT_SEARCH_STATES",
    "SyncPlan",
    "TextIndexIdentity",
    "TextIndexState",
    "capped_result",
    "excluded_kind_values",
    "identity_matches",
    "parse_state",
    "passage_params",
    "plan_sync",
    "result_bounds",
    "result_passages",
    "windows",
]
