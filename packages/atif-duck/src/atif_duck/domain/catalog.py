# SPDX-License-Identifier: Apache-2.0

"""Static view/macro catalog for the atif-duck DuckDB surface.

Why a static catalog, not runtime introspection?
------------------------------------------------
``DESCRIBE`` over every view re-binds the raw trajectory reader and re-runs
JSON work per call, which puts the schema dump on the same cost curve as the
corpus size. Answering from this module instead keeps the agent-facing
``atif-sql schema`` command under 50 ms with zero DuckDB connection cost. The
price is that this file can lie, so drift against the actual DDL is caught by
two CI tests in ``tests/test_duck_views.py``:

* ``test_view_schema_matches_describe`` — registers the views over a
  synthetic contract-shaped fixture corpus and asserts ``DESCRIBE`` output
  equals :data:`VIEW_SCHEMA` column-for-column.
* ``test_macro_signatures_match_ddl`` — regex-parses ``CREATE OR REPLACE
  MACRO <name>(<args>)`` out of the registry source and asserts equality
  with :data:`MACRO_SIGNATURES`.
"""

from __future__ import annotations

from atif_duck.domain.spine import SPINE_TABLE_NAMES, SPINE_TABLES, SPINE_VIEW_NAMES

# Business-level views emitted by ``atif_duck.infrastructure.registry``.
# The raw readers (``v_raw_trajectories``, ``v_raw_edges``,
# ``v_raw_loss_reports``, ``v_raw_meta``) are deliberately absent: they
# describe the corpus files rather than being queryable business surface. A
# ``v_raw_*`` name added here would appear in ``atif-sql schema`` and in the
# derived examples, promising a stable surface the registry does not offer.
VIEW_NAMES: tuple[str, ...] = (
    "sessions",
    "steps",
    "messages",
    "tool_calls",
    "tool_results",
    "todo_events",
    "todo_state_current",
    "subagent_spawns",
    "task_creations",
    "task_updates",
    "tasks_state_current",
    "skill_invocations",
    "skill_usage",
    "subagent_steps",
    "subagents",
    "images",
    "loss_reports",
    "session_events",
    "message_embeddings",
    "user_steps",
    "human_turns",
    "session_outcomes",
    # The ATIF v2 spine, the lake's base tables: ``atif_sessions``,
    # ``atif_trajectories``, ``atif_steps``, ``atif_actions``,
    # ``atif_extensions``. Their columns are not written here: they come from
    # the DDL generated from upstream's warehouse projection.
    *SPINE_VIEW_NAMES,
)

#: The column a spine view ends with: the lake's own key for the session,
#: which is ``session_id`` in every other view. A v2 document may leave its
#: ``session_id`` out, so the spine's own ``session_id`` column can be NULL.
SPINE_SESSION_KEY_COLUMN: str = "lake_session_id"

#: The two columns every spine view carries after upstream's.
SPINE_VIEW_TRAILING_COLUMNS: tuple[tuple[str, str], ...] = (
    ("corpus", "VARCHAR"),
    (SPINE_SESSION_KEY_COLUMN, "VARCHAR"),
)

# Hand-maintained column schema for every view in :data:`VIEW_NAMES`.
# Column ORDER matters — the drift test asserts tuple equality with
# ``DESCRIBE`` output, so a contributor who edits view DDL without updating
# this dict gets a hard CI failure rather than a runtime mystery.
VIEW_SCHEMA: dict[str, tuple[tuple[str, str], ...]] = {
    "sessions": (
        ("session_id", "VARCHAR"),
        ("agent", "VARCHAR"),
        ("agent_version", "VARCHAR"),
        ("cwd", "VARCHAR"),
        ("git_branch", "VARCHAR"),
        ("started_at", "TIMESTAMP"),
        ("ended_at", "TIMESTAMP"),
        ("agent_steps", "BIGINT"),
        ("step_count", "BIGINT"),
        ("model_name", "VARCHAR"),
        ("total_cost_usd", "DOUBLE"),
        ("reported_cost_usd", "DOUBLE"),
        ("trajectory_path", "VARCHAR"),
        ("corpus", "VARCHAR"),
    ),
    "steps": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("source", "VARCHAR"),
        ("model_name", "VARCHAR"),
        ("message", "VARCHAR"),
        ("is_sidechain", "BOOLEAN"),
        ("is_compact_summary", "BOOLEAN"),
        ("prompt_tokens", "BIGINT"),
        ("completion_tokens", "BIGINT"),
        ("cached_tokens", "BIGINT"),
        ("cache_creation", "BIGINT"),
        ("llm_call_count", "BIGINT"),
        ("source_uuids", "JSON"),
        ("agent_id", "VARCHAR"),
        ("images", "JSON"),
        ("origin", "VARCHAR"),
        ("is_meta", "BOOLEAN"),
    ),
    "messages": (
        ("uuid", "VARCHAR"),
        ("parent_uuid", "VARCHAR"),
        ("session_id", "VARCHAR"),
        ("ts", "TIMESTAMP"),
        ("type", "VARCHAR"),
        ("is_sidechain", "BOOLEAN"),
        ("is_compact_summary", "BOOLEAN"),
        ("message_id", "VARCHAR"),
        ("source_file", "VARCHAR"),
    ),
    "tool_calls": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("tool_name", "VARCHAR"),
        ("tool_use_id", "VARCHAR"),
        ("tool_input", "JSON"),
    ),
    "tool_results": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("tool_use_id", "VARCHAR"),
        ("content", "JSON"),
        ("is_error", "BOOLEAN"),
        ("exit_code", "BIGINT"),
        ("interrupted", "BOOLEAN"),
        ("images", "JSON"),
    ),
    "todo_events": (
        ("session_id", "VARCHAR"),
        ("written_at", "TIMESTAMP"),
        ("step_id", "BIGINT"),
        ("subject", "VARCHAR"),
        ("status", "VARCHAR"),
        ("active_form", "VARCHAR"),
        ("snapshot_ix", "BIGINT"),
    ),
    "todo_state_current": (
        ("session_id", "VARCHAR"),
        ("subject", "VARCHAR"),
        ("status", "VARCHAR"),
        ("active_form", "VARCHAR"),
        ("written_at", "TIMESTAMP"),
    ),
    "subagent_spawns": (
        ("session_id", "VARCHAR"),
        ("spawned_at", "TIMESTAMP"),
        ("step_id", "BIGINT"),
        ("tool_use_id", "VARCHAR"),
        ("spawn_tool", "VARCHAR"),
        ("subagent_type", "VARCHAR"),
        ("description", "VARCHAR"),
        ("prompt", "VARCHAR"),
        ("run_in_background", "VARCHAR"),
    ),
    "task_creations": (
        ("session_id", "VARCHAR"),
        ("created_at", "TIMESTAMP"),
        ("step_id", "BIGINT"),
        ("tool_use_id", "VARCHAR"),
        ("create_tool", "VARCHAR"),
        ("subject", "VARCHAR"),
        ("description", "VARCHAR"),
        ("active_form", "VARCHAR"),
        ("metadata", "JSON"),
    ),
    "task_updates": (
        ("session_id", "VARCHAR"),
        ("updated_at", "TIMESTAMP"),
        ("step_id", "BIGINT"),
        ("tool_use_id", "VARCHAR"),
        ("update_tool", "VARCHAR"),
        ("task_id", "VARCHAR"),
        ("status", "VARCHAR"),
        ("add_blocked_by", "JSON"),
        ("owner", "VARCHAR"),
    ),
    "tasks_state_current": (
        ("session_id", "VARCHAR"),
        ("task_id", "VARCHAR"),
        ("subject", "VARCHAR"),
        ("active_form", "VARCHAR"),
        ("status", "VARCHAR"),
        ("created_at", "TIMESTAMP"),
        ("last_updated_at", "TIMESTAMP"),
    ),
    "skill_invocations": (
        ("session_id", "VARCHAR"),
        ("ts", "TIMESTAMP"),
        ("step_id", "BIGINT"),
        ("source", "VARCHAR"),
        ("skill_id", "VARCHAR"),
        ("args", "VARCHAR"),
        ("tool_use_id", "VARCHAR"),
    ),
    "skill_usage": (
        ("session_id", "VARCHAR"),
        ("ts", "TIMESTAMP"),
        ("step_id", "BIGINT"),
        ("source", "VARCHAR"),
        ("skill_id", "VARCHAR"),
        ("args", "VARCHAR"),
        ("tool_use_id", "VARCHAR"),
        ("skill_name", "VARCHAR"),
        ("plugin", "VARCHAR"),
        ("is_builtin", "BOOLEAN"),
    ),
    "subagent_steps": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("source", "VARCHAR"),
        ("model_name", "VARCHAR"),
        ("message", "VARCHAR"),
        ("is_sidechain", "BOOLEAN"),
        ("is_compact_summary", "BOOLEAN"),
        ("prompt_tokens", "BIGINT"),
        ("completion_tokens", "BIGINT"),
        ("cached_tokens", "BIGINT"),
        ("cache_creation", "BIGINT"),
        ("llm_call_count", "BIGINT"),
        ("source_uuids", "JSON"),
        ("agent_id", "VARCHAR"),
        ("images", "JSON"),
        ("origin", "VARCHAR"),
        ("is_meta", "BOOLEAN"),
    ),
    "subagents": (
        ("session_id", "VARCHAR"),
        ("agent_id", "VARCHAR"),
        ("agent_type", "VARCHAR"),
        ("description", "VARCHAR"),
        ("parent_tool_call_id", "VARCHAR"),
        ("parent_step_id", "BIGINT"),
        ("link_source", "VARCHAR"),
        ("spawn_depth", "BIGINT"),
        ("parent_agent_id", "VARCHAR"),
        ("first_ts", "TIMESTAMP"),
        ("last_ts", "TIMESTAMP"),
        ("step_count", "BIGINT"),
    ),
    "images": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("origin", "VARCHAR"),
        ("tool_use_id", "VARCHAR"),
        ("sha256", "VARCHAR"),
        ("media_type", "VARCHAR"),
        ("size_bytes", "BIGINT"),
        ("width", "BIGINT"),
        ("height", "BIGINT"),
        ("blob_path", "VARCHAR"),
    ),
    "loss_reports": (
        ("session_id", "VARCHAR"),
        ("records_total", "BIGINT"),
        ("records_converted", "BIGINT"),
        ("records_captured", "BIGINT"),
        ("records_dropped", "BIGINT"),
        ("gaps_observed", "JSON"),
        ("record_counts", "JSON"),
        ("subagent_files_found", "BIGINT"),
        ("subagent_files_convertible", "BIGINT"),
        ("workflow_subagent_files_found", "BIGINT"),
        ("report_path", "VARCHAR"),
    ),
    "session_events": (
        ("session_id", "VARCHAR"),
        ("seq", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("event_type", "VARCHAR"),
        ("subtype", "VARCHAR"),
        ("uuid", "VARCHAR"),
        ("parent_uuid", "VARCHAR"),
        ("tool_use_id", "VARCHAR"),
        ("is_sidechain", "BOOLEAN"),
        ("source_file", "VARCHAR"),
        ("payload", "JSON"),
        ("payload_bytes", "BIGINT"),
        ("payload_truncated", "BOOLEAN"),
    ),
    # VSS surface bound by ``register_vss``: a view over the Lance-attached
    # embeddings table, or an empty fallback table with the same shape when
    # no store exists yet. ``embedding`` is FLOAT[dim] — the catalog pins
    # the 1024 default; a store stamped at another Matryoshka width binds at
    # that width instead (the drift test runs against the default).
    "message_embeddings": (
        ("uuid", "VARCHAR"),
        ("model", "VARCHAR"),
        ("dim", "INTEGER"),
        ("embedding", "FLOAT[1024]"),
        ("embedded_at", "TIMESTAMP WITH TIME ZONE"),
    ),
    # Authorship surface bound by ``register_authorship`` over ``steps``: no
    # analytics run needed. ``author`` values and rules live in
    # :mod:`atif_duck.domain.authorship`.
    "user_steps": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("uuid", "VARCHAR"),
        ("is_sidechain", "BOOLEAN"),
        ("is_compact_summary", "BOOLEAN"),
        ("author", "VARCHAR"),
        ("message", "VARCHAR"),
        ("origin", "VARCHAR"),
        ("is_meta", "BOOLEAN"),
    ),
    "human_turns": (
        ("session_id", "VARCHAR"),
        ("step_id", "BIGINT"),
        ("ts", "TIMESTAMP"),
        ("uuid", "VARCHAR"),
        ("message", "VARCHAR"),
    ),
    "session_outcomes": (
        ("session_id", "VARCHAR"),
        ("kind", "VARCHAR"),
        ("outcome", "VARCHAR"),
        ("human_turns", "BIGINT"),
        ("interrupts", "BIGINT"),
        ("reviewer_blocks", "BIGINT"),
    ),
    **{
        SPINE_TABLES[name].view: (
            *SPINE_TABLES[name].document_columns,
            *SPINE_VIEW_TRAILING_COLUMNS,
        )
        for name in SPINE_TABLE_NAMES
    },
}

# The core macros: the ones ``register_macros`` creates over the
# always-present transcript-derived views, ``semantic_search``, which needs the
# embedding store and is skipped when ``skip_vss=True``, ``step_author``
# and ``session_briefs``, which ``register_authorship`` creates beside its
# views, ``find_text``, which ``register_find_text`` creates after them,
# ``search_text``, which ``register_search_text`` creates over the text index
# (or as a macro that refuses with the reason when there is none to read), and
# ``hybrid_search``, which ``register_hybrid_search`` creates after both of
# its arms and which, like ``semantic_search``, is skipped with ``skip_vss``.
# The analytics macros are NOT here: they live in
# :data:`ANALYTICS_MACRO_SIGNATURES` and register separately, because their
# backing views exist only once the pipelines run.
MACRO_NAMES: tuple[str, ...] = (
    "ago",
    "model_used",
    "cost_estimate",
    "tool_rank",
    "todo_velocity",
    "subagent_fanout",
    "semantic_search",
    "skill_rank",
    "skill_source_mix",
    "step_author",
    "transcript",
    "find_text",
    "session_briefs",
    "search_text",
    "hybrid_search",
)

# Hand-maintained signatures for every macro in :data:`MACRO_NAMES`. They are
# hand-maintained because DuckDB's ``duckdb_functions()`` returns NULL
# ``parameters`` for a table macro, so runtime introspection cannot recover
# them; the regex drift test over the registry's DDL text guards this dict
# instead. Parameter NAMES are part of the surface: they are what
# ``atif-sql schema`` prints and what ARG_EXEMPLARS keys the examples on.
MACRO_SIGNATURES: dict[str, tuple[str, ...]] = {
    "ago": ("interval_text",),
    "model_used": ("sid",),
    "cost_estimate": ("sid",),
    "tool_rank": ("last_n_days",),
    "todo_velocity": ("sid",),
    "subagent_fanout": ("sid",),
    "semantic_search": ("query_vec", "k"),
    "skill_rank": ("last_n_days",),
    "skill_source_mix": ("last_n_days",),
    "step_author": ("src", "msg"),
    "transcript": ("sid", "from_step", "to_step"),
    "find_text": (
        "terms",
        "match_any",
        "as_regex",
        "surfaces",
        "since_ts",
        "until_ts",
        "only_session",
    ),
    "session_briefs": ("sids",),
    "search_text": ("query_text", "top_k"),
    "hybrid_search": ("query_text", "query_vec", "top_k"),
}

# Parameters a macro declares with a default (``name := NULL`` in its DDL),
# after the ones in :data:`MACRO_SIGNATURES`. A call may leave them out, and
# passes one by name: ``search_text('lake rebuild', 10, since_ts := ago('7
# days'))``. The derived examples call a macro with its required parameters
# only; ``atif-sql schema`` prints both, and the DDL drift test holds both.
MACRO_OPTIONAL_PARAMS: dict[str, tuple[str, ...]] = {
    "search_text": (
        "surfaces",
        "since_ts",
        "until_ts",
        "only_session",
        "excluded_kinds",
        "pool",
    ),
    "hybrid_search": (
        "surfaces",
        "since_ts",
        "until_ts",
        "only_session",
        "excluded_kinds",
        "pool",
        "min_sim",
    ),
}

# ---------------------------------------------------------------------------
# v2 analytics surface (views + macros over the atif-analytics parquets).
# These bind ONLY when the backing parquet exists (a fresh corpus has none),
# so they live in their own catalogs rather than VIEW_NAMES/VIEW_SCHEMA —
# the DESCRIBE drift test binds them over a fixture with parquets present.
# ---------------------------------------------------------------------------

# Views registered by ``atif_duck.infrastructure.analytics.register_analytics``
# (parquet-gated; ``session_goals`` / ``conflicts_summary`` /
# ``perceived_summary`` derive from their upstream view). ``session_narration``
# ``session_stories`` and ``subagent_stories`` are the narrate stage's, written
# only by ``atif-sql analyze --narrate``; ``session_findings`` and
# ``session_reviews`` are the review stage's, written only by
# ``atif-sql analyze --review``.
#
# Removed 2026-09-27 with the trajectory and structural pipelines:
# ``message_trajectory``, ``message_clusters``, ``cluster_terms``,
# ``session_communities``, ``community_profile``.
ANALYTICS_VIEW_NAMES: tuple[str, ...] = (
    "session_classifications",
    "session_goals",
    "session_conflicts",
    "conflicts_summary",
    "user_friction",
    "perceived_errors",
    "perceived_summary",
    "session_narration",
    "session_stories",
    "subagent_stories",
    "session_findings",
    "session_reviews",
)

# Column schema for every analytics view, in DESCRIBE order. Drift-tested by
# ``test_analytics_view_schema_matches_describe`` over a fixture corpus with
# every parquet present, and printed by ``atif-sql schema`` under
# ``requires: analytics``.
ANALYTICS_VIEW_SCHEMA: dict[str, tuple[tuple[str, str], ...]] = {
    "session_classifications": (
        ("session_id", "VARCHAR"),
        ("work_category", "VARCHAR"),
        ("goal", "VARCHAR"),
        ("confidence", "FLOAT"),
        ("classified_at", "TIMESTAMP WITH TIME ZONE"),
        ("autonomy_tier", "VARCHAR"),
        ("success", "VARCHAR"),
        ("category", "VARCHAR"),
    ),
    "session_goals": (
        ("session_id", "VARCHAR"),
        ("goal", "VARCHAR"),
        ("confidence", "FLOAT"),
        ("classified_at", "TIMESTAMP WITH TIME ZONE"),
    ),
    "session_conflicts": (
        ("session_id", "VARCHAR"),
        ("turn_a_uuid", "VARCHAR"),
        ("turn_b_uuid", "VARCHAR"),
        ("conflict_kind", "VARCHAR"),
        ("severity", "VARCHAR"),
        ("agent_position", "VARCHAR"),
        ("user_position", "VARCHAR"),
        ("confidence", "DOUBLE"),
        ("detected_at", "TIMESTAMP WITH TIME ZONE"),
    ),
    "conflicts_summary": (
        ("session_id", "VARCHAR"),
        ("conflict_count", "BIGINT"),
    ),
    "user_friction": (
        ("uuid", "VARCHAR"),
        ("session_id", "VARCHAR"),
        ("ts", "TIMESTAMP WITH TIME ZONE"),
        ("text_snippet", "VARCHAR"),
        ("label", "VARCHAR"),
        ("rationale", "VARCHAR"),
        ("source", "VARCHAR"),
        ("confidence", "FLOAT"),
        ("classified_at", "TIMESTAMP WITH TIME ZONE"),
    ),
    "perceived_errors": (
        ("session_id", "VARCHAR"),
        ("turn_uuid", "VARCHAR"),
        ("signal", "VARCHAR"),
        ("severity", "VARCHAR"),
        ("evidence", "VARCHAR"),
        ("agent_error_summary", "VARCHAR"),
        ("confidence", "DOUBLE"),
        ("detected_at", "TIMESTAMP WITH TIME ZONE"),
    ),
    "perceived_summary": (
        ("session_id", "VARCHAR"),
        ("n_errors", "BIGINT"),
        ("max_severity", "VARCHAR"),
        ("signals", "VARCHAR[]"),
    ),
    "session_narration": (
        ("session_id", "VARCHAR"),
        ("agent_id", "VARCHAR"),
        ("window_index", "INTEGER"),
        ("first_step_uuid", "VARCHAR"),
        ("last_step_uuid", "VARCHAR"),
        ("started_at", "TIMESTAMP WITH TIME ZONE"),
        ("ended_at", "TIMESTAMP WITH TIME ZONE"),
        ("step_count", "INTEGER"),
        ("boundary", "VARCHAR"),
        ("intent", "VARCHAR"),
        ("actions", "VARCHAR"),
        ("outcome", "VARCHAR"),
        ("model_id", "VARCHAR"),
        ("prompt_digest", "VARCHAR"),
        ("narrated_at", "TIMESTAMP WITH TIME ZONE"),
        ("first_step_id", "BIGINT"),
        ("last_step_id", "BIGINT"),
    ),
    "session_stories": (
        ("session_id", "VARCHAR"),
        ("story", "VARCHAR"),
        ("window_count", "INTEGER"),
        ("step_count", "INTEGER"),
        ("subagent_count", "INTEGER"),
        ("subagent_window_count", "INTEGER"),
        ("first_step_uuid", "VARCHAR"),
        ("last_step_uuid", "VARCHAR"),
        ("started_at", "TIMESTAMP WITH TIME ZONE"),
        ("ended_at", "TIMESTAMP WITH TIME ZONE"),
        ("model_id", "VARCHAR"),
        ("prompt_digest", "VARCHAR"),
        ("narrated_at", "TIMESTAMP WITH TIME ZONE"),
        ("first_step_id", "BIGINT"),
        ("last_step_id", "BIGINT"),
    ),
    "subagent_stories": (
        ("session_id", "VARCHAR"),
        ("agent_id", "VARCHAR"),
        ("story", "VARCHAR"),
        ("digest", "VARCHAR"),
        ("returned", "BOOLEAN"),
        ("window_count", "INTEGER"),
        ("step_count", "INTEGER"),
        ("first_step_uuid", "VARCHAR"),
        ("last_step_uuid", "VARCHAR"),
        ("started_at", "TIMESTAMP WITH TIME ZONE"),
        ("ended_at", "TIMESTAMP WITH TIME ZONE"),
        ("model_id", "VARCHAR"),
        ("prompt_digest", "VARCHAR"),
        ("narrated_at", "TIMESTAMP WITH TIME ZONE"),
        ("first_step_id", "BIGINT"),
        ("last_step_id", "BIGINT"),
    ),
    "session_findings": (
        ("session_id", "VARCHAR"),
        ("agent_id", "VARCHAR"),
        ("window_index", "INTEGER"),
        ("first_step_uuid", "VARCHAR"),
        ("last_step_uuid", "VARCHAR"),
        ("heading", "VARCHAR"),
        ("expected", "VARCHAR"),
        ("actual", "VARCHAR"),
        ("evidence_step_uuids", "VARCHAR[]"),
        ("evidence_quotes", "VARCHAR[]"),
        ("finding_key", "VARCHAR"),
        ("route", "VARCHAR"),
        ("model_id", "VARCHAR"),
        ("prompt_digest", "VARCHAR"),
        ("rubric_digest", "VARCHAR"),
        ("reviewed_at", "TIMESTAMP WITH TIME ZONE"),
    ),
    "session_reviews": (
        ("session_id", "VARCHAR"),
        ("route", "VARCHAR"),
        ("status", "VARCHAR"),
        ("windows_offered", "INTEGER"),
        ("windows_opened", "INTEGER"),
        ("steps_read", "INTEGER"),
        ("calls", "INTEGER"),
        ("findings", "INTEGER"),
        ("dropped", "INTEGER"),
        ("dropped_reasons", "VARCHAR"),
        ("first_step_uuid", "VARCHAR"),
        ("last_step_uuid", "VARCHAR"),
        ("model_id", "VARCHAR"),
        ("prompt_digest", "VARCHAR"),
        ("rubric_digest", "VARCHAR"),
        ("reviewed_at", "TIMESTAMP WITH TIME ZONE"),
    ),
}

# The macros ``register_analytics_macros`` creates. Each one registers only
# when every view it binds against exists, so a corpus with no analytics run
# has these names in the catalog and not on the connection — which is what
# ``requires: analytics`` on an example means. The regex drift test parses the
# signatures out of the DDL source.
#
# Removed 2026-09-27: ``autonomy_trend``, ``success_rate_by_work``,
# ``sentiment_arc``, ``cluster_top_terms``, ``community_top_topics``.
ANALYTICS_MACRO_SIGNATURES: dict[str, tuple[str, ...]] = {
    "work_mix": ("since_days",),
    "friction_counts": ("since_days",),
    "friction_rate": ("since_days",),
    "friction_examples": ("label_name", "n"),
    "conflicts_over_time": ("since_days",),
    "perceived_counts": ("since_days",),
    "perceived_rate": ("since_days",),
    "perceived_examples": ("signal_name", "n"),
}

# Macros whose DDL is ``CREATE OR REPLACE MACRO ... AS TABLE`` — callers
# write ``SELECT * FROM name(args)``; every other macro is scalar and is
# called as ``SELECT name(args)``. The examples generator derives its SQL
# shape from this set; drift against the actual DDL is caught by the
# ``AS TABLE`` regex test in ``tests/test_examples.py``.
TABLE_MACRO_NAMES: frozenset[str] = frozenset(
    {
        "cost_estimate",
        "tool_rank",
        "semantic_search",
        "skill_rank",
        "skill_source_mix",
        "transcript",
        "find_text",
        "session_briefs",
        "search_text",
        "hybrid_search",
        *ANALYTICS_MACRO_SIGNATURES,
    }
)

# ---------------------------------------------------------------------------
# Agent-facing descriptions — the ONLY hand-maintained text on the examples
# surface. One entry per view and macro across every catalog above; the
# coverage drift test in ``tests/test_examples.py`` fails when a catalog
# object is added without a description (or a description goes stale-keyed).
# ---------------------------------------------------------------------------

DESCRIPTIONS: dict[str, str] = {
    # -- the ATIF v2 spine --------------------------------------------------
    "atif_sessions": (
        "ATIF v2 spine: one row per session record a document carried (a standalone "
        "run has none). The lake's base table, in the columns of ATIF's warehouse "
        "projection; rows only when the query reads the lake."
    ),
    "atif_trajectories": (
        "ATIF v2 spine: one row per trajectory: a root run, a subagent, a fork, a "
        "retry. parent_trajectory_id, parent_reason and trajectory_depth are the "
        "lineage; agent and environments are structs. Rows only when the query reads "
        "the lake."
    ),
    "atif_steps": (
        "ATIF v2 spine: one row per step, keyed (trajectory_id, step_id). step_id "
        "restarts in every trajectory; the steps view numbers a session's steps as "
        "one sequence. content is the list of typed parts and content_text their "
        "text joined. Rows only when the query reads the lake."
    ),
    "atif_actions": (
        "ATIF v2 spine: one row per action (a tool call with its output), keyed "
        "(trajectory_id, action_id), action_index its place in the step. "
        "canonical.type names the kind of call across agents (shell_command, "
        "file_read, subagent, ...), and action_id is tool_calls.tool_use_id. Rows "
        "only when the query reads the lake."
    ),
    "atif_extensions": (
        "One row per top-level extension record of an ATIF v2 document, keyed by "
        "namespace, plus one per value the typed spine tables have no column for "
        "(namespace io.github.laithalsaadoon.atif-sql.unmapped). Rows only when the "
        "query reads the lake."
    ),
    # -- core views ---------------------------------------------------------
    "sessions": (
        "One row per materialized session: which agent wrote it, timing, step "
        "counts, model, cost. total_cost_usd is our estimate from token counts "
        "(NULL when any step's model has no price); reported_cost_usd is what "
        "Claude Code itself recorded (its last cost-state record), NULL for Codex "
        "and for sessions without one. corpus names the corpus the session belongs "
        "to; `query --all-corpora` spans every corpus in the lake."
    ),
    "steps": (
        "One row per ATIF step (turn): flattened message text plus token metrics. "
        "origin and is_meta are what Claude Code recorded about a user step's author; "
        "user_steps.author turns them, with the text, into who wrote the step."
    ),
    "messages": "Raw-record identity from edges.jsonl: uuid, parent_uuid, type, timestamp.",
    "tool_calls": "One row per tool call: tool_name plus JSON tool_input.",
    "tool_results": (
        "One row per tool result; join tool_calls USING (session_id, tool_use_id): a "
        "call id names one call of its session, not of the corpus. is_error is "
        "the flag the agent recorded, exit_code the process exit code where the "
        "transcript states one (Claude Code states it only for a failed Bash call), "
        "interrupted is Bash's interrupted flag; NULL means not stated. Inline images "
        "are replaced in content by [image sha256:<hash> <media> <n> bytes] and "
        "listed in images."
    ),
    "todo_events": "Every TodoWrite snapshot item with status and snapshot index.",
    "todo_state_current": "Latest todo status per (session_id, subject).",
    "subagent_spawns": "Task/Agent launches: subagent_type, description, prompt.",
    "task_creations": "TaskCreate calls: subject, description, metadata.",
    "task_updates": "TaskUpdate calls: task_id, status, owner.",
    "tasks_state_current": "Latest status per persistent task, recovered from tool results.",
    "skill_invocations": "Skill tool calls and /slash-command invocations, unioned.",
    "skill_usage": "skill_invocations plus derived skill_name, plugin, is_builtin.",
    "subagent_steps": "Only the inlined subagent (sidechain) steps; agent_id says whose.",
    "subagents": (
        "One row per subagent a session spawned: its type, description, and the "
        "Task/Agent call that spawned it (parent_tool_call_id joins tool_calls."
        "tool_use_id within the session; link_source says whether the agent-*.meta.json sidecar or the "
        "call's own result supplied it), plus the span and count of its steps. A "
        "Codex sub-agent is a session of its own: its row has the session that "
        "spawned it in session_id (the direct parent, which for a nested sub-agent "
        "is itself a sub-agent's session), its own session id in agent_id (its "
        "steps are that session's), link_source 'session_meta', the spawn_depth "
        "its rollout states, and NULL for the type and spawning call."
    ),
    "images": (
        "One row per image lifted out of a tool result or a user message into the "
        "corpus blob store: sha256, media type, size, pixel dimensions, and "
        "blob_path relative to the corpus root."
    ),
    "loss_reports": (
        "Per-session conversion loss accounting from atif-converter: records "
        "converted to steps, captured as session_events rows, or dropped."
    ),
    "session_events": (
        "Non-message transcript records, one row each: hooks (event_type "
        "'attachment', subtype 'hook_success' / 'hook_blocking_error' / ...; "
        "'system' / 'stop_hook_summary'), injected context ('queued_command', "
        "'hook_additional_context'), 'api_error', 'compact_boundary', "
        "'model_refusal_fallback', 'turn_duration' (how long a turn ran, in "
        "payload.durationMs), 'cost-state', 'mode', 'permission-mode'; for "
        "Codex 'compacted' and event_msg 'turn_aborted' / 'error' / "
        "'thread_settings_applied' (the model, approval policy and sandbox a thread "
        "ran with), plus completed items 'SubAgentActivity' and 'ContextCompaction' "
        "(subtype is the item type; payload.item holds the item). payload is the "
        "record body, cut to 8 KB (payload_bytes = original size, "
        "payload_truncated says whether it was cut). ts is NULL for cost-state and "
        "mode rows; order by seq. parent_uuid joins steps.source_uuids, or "
        "atif_actions.event_ids when its record is a tool result's."
    ),
    "message_embeddings": "Step embeddings from the Lance store: uuid, model, dim, vector.",
    "user_steps": (
        "Every user-role step with its author: human, stop_hook, task_notification, "
        "harness, or audit_prompt. Machine-written text arrives in the user role too. "
        "The author comes from the text's opening, then from origin and is_meta: what "
        "Claude Code recorded about who wrote the step (NULL and false when it said nothing)."
    ),
    "human_turns": "Main-chain user steps a human wrote; the rate macros count these.",
    "session_outcomes": (
        "Deterministic per-session outcome: kind (interactive | one_shot_job | "
        "turn_audit), outcome (pass | block | reviewer_blocked | interrupted | "
        "clean_end), and the human_turns / interrupts / reviewer_blocks counts behind them."
    ),
    # -- core macros --------------------------------------------------------
    "ago": "Timestamp N ago; use in filters like WHERE ts >= ago('7 days').",
    "model_used": "Model name one session used.",
    "cost_estimate": (
        "Estimated USD cost of one session from token counts and pricing, as "
        "(est_cost_usd, priced_steps, unpriced_steps). est_cost_usd covers the "
        "PRICED steps only — trust it only when unpriced_steps = 0. Both counts "
        "cover agent steps; user turns carry no model and are excluded, and so "
        "is a step from the model <synthetic> (an API error or an interruption "
        "notice Claude Code wrote itself). Cache reads are charged at zero, so "
        "the estimate is a lower bound."
    ),
    "tool_rank": "Tool call counts over the last N days, most used first.",
    "todo_velocity": "Completed-to-distinct-subject todo ratio for one session.",
    "subagent_fanout": "Number of Task/Agent subagent launches in one session.",
    "semantic_search": (
        "Top-k nearest steps by cosine over message_embeddings; sim and distance are "
        "the two halves of one metric (distance = 1 - sim). Two-step for text queries: "
        "embed the query text first (atif-sql search --mode dense does both steps, and its "
        "embedding call is free under the gemma provider and paid under each of the others), "
        "then pass the dim-wide vector. Probes must be UNIT-NORM — stored vectors are un-normalized, "
        "so a raw-magnitude probe ranks by length instead of meaning."
    ),
    "skill_rank": "Skill/slash-command leaderboard over the last N days.",
    "skill_source_mix": "Per skill: tool vs slash-command invocation counts (non-builtin).",
    "step_author": (
        "Who wrote a step: NULL for non-user sources, else human, stop_hook, "
        "task_notification, harness, or audit_prompt (prefix rules)."
    ),
    "transcript": (
        "One session's steps in order, each with its tool calls and tool results "
        "joined: the window of a transcript a reader needs, since most steps are a "
        "tool call with no message text. from_step and to_step are inclusive step "
        "ids; NULL leaves that end open. tool_calls (tool_use_id, tool_name, "
        "tool_input) and tool_results (tool_use_id, content, is_error) are lists, in "
        "source order when read from the lake; content is the result's text when "
        "it's a string and its JSON otherwise. Pass a literal session id so the "
        "filter reaches the stored rows before the join. atif-sql read prints the "
        "same rows with output caps."
    ),
    "find_text": (
        "Keyword search over step messages, tool call arguments, and tool result "
        "content, one row per matching text: session_id, step_id, ts, source, "
        "matched_in (message | arguments | results), tool_name (arguments hits), "
        "terms_matched, snippet (the first match between >>> and <<<, about 90 "
        "characters of context each side), and kind (session_outcomes.kind). terms "
        "is a list; a term matches case-insensitively as written, and whitespace "
        "inside it matches any whitespace, so a multi-word term is a phrase. A text "
        "must hold every term unless match_any is true; with as_regex true each term "
        "is an RE2 regular expression. surfaces lists what to search. since_ts, "
        "until_ts (half-open) and only_session bound the scan, and NULL means no "
        "bound: pass them here, because a WHERE on the result runs after the scan. "
        "It is a scan with no index, so give it a window. Rank with ORDER BY "
        "terms_matched DESC, ts DESC, and filter kind <> 'turn_audit' to drop "
        "automated audits, which quote the sessions they review; atif-sql find does "
        "both and prints a step reference per hit."
    ),
    "session_briefs": (
        "One line per session id in the list, newest first: start time, kind "
        "(session_outcomes), step count, estimated cost (NULL when a step's model "
        "has no price), cwd, and first_ask, the first thing a human typed, on one "
        "line and cut to 160 characters (NULL when no human turn). Pass a list "
        "literal such as ['<session id>', ...]. `atif-sql sessions` pages through "
        "every session with these columns and filters by date, kind and cwd."
    ),
    "search_text": (
        "Ranked full-text search over step messages, tool call arguments, and tool "
        "results: the top_k steps whose text scores highest for query_text, best "
        "first, one row per step: session_id, step_id, ts, source, matched_in "
        "(message | arguments | results: where the step's best passage is), "
        "tool_name (arguments hits only), score, kind (the session's kind), snippet "
        "(about 200 characters of that passage, placed by the query's longest word "
        "that is in it), corpus, and candidates. It reads the text index that "
        "materialize keeps under the lake, calls no model, and scans nothing. "
        "query_text is plain words: a passage that holds any of them can match, and "
        "more of them, or rarer ones, score higher (BM25 over passages of at most "
        "2,000 characters). Words are stemmed, so migrate finds migrations; a word is "
        "a run of letters and digits of at most 255 characters, so text written "
        "without spaces matches only as a whole run; there is no phrase, boolean, or "
        "fuzzy matching, and a tool result is indexed by its opening and ending only, "
        "so use find_text for an exact string and for every occurrence. Six optional "
        "arguments, passed by name: surfaces := ['message'], since_ts := ago('7 "
        "days'), until_ts (half-open), only_session := '<id>' and excluded_kinds := "
        "['turn_audit'] narrow the text before it is ranked, and a WHERE on the "
        "result filters after the ranking. Every kind is ranked unless "
        "excluded_kinds names one, and automated audits repeat the text of real "
        "work, so pass excluded_kinds := ['turn_audit'] as the search command does. "
        "pool := N is how many passages the index is asked for (10 per step wanted, "
        "100 at least): candidates equal to the pool on fewer than top_k rows means "
        "one long step filled it, and a larger pool finds the rest. A score compares "
        "hits of one call only. The search command runs this and prints a step "
        "reference per hit. Without a text index the call fails and names the "
        "command that builds it."
    ),
    "hybrid_search": (
        "The lexical ranking and the dense ranking of one search, fused by rank: "
        "the top_k steps, best first, one row per step whichever arm found it. The "
        "lexical arm is search_text over query_text (BM25 over the text index, any "
        "surface); the dense arm ranks step messages by the cosine similarity of "
        "their stored embedding to query_vec, the query's embedding, as "
        "semantic_search does. Columns: session_id, step_id, ts, source, arms (a "
        "list: lexical, dense, or both: which arms found the step), rrf (the fused "
        "value the rows are ordered by), matched_in, tool_name and score (the "
        "lexical arm's; NULL when it did not find the step), sim (the dense arm's "
        "cosine similarity; NULL when it did not), kind, snippet, corpus, "
        "candidates, and lexical_steps. The lexical arm leads. Each arm ranks its "
        "first 20 steps (2 per step wanted when that is more), ties share a rank, "
        "and a step the lexical arm ranks r scores 2 / (20 + r) plus 1 / (20 + e), "
        "where e is its dense rank when that is better than r, r when the dense arm "
        "ranks it lower, and r + 1 when the dense arm did not find it. So the dense "
        "arm raises a lexical hit and never lowers it: it reads messages of embedded "
        "steps only, and a missing dense rank mostly means it could not look (no "
        "vector, or the words are in a tool call or result). The lexical arm's first "
        "step stays first. A step only the dense arm found scores 1 / (20 + its "
        "dense rank) and never outranks the lexical arm's first 42 steps, so it "
        "shows where the lexical arm found fewer than top_k: a paraphrase that "
        "shares few words with its passage. For a question whose words many other "
        "steps hold, rank by semantic_search alone. A dense arm has a hit for any "
        "query, however far: min_sim := 0.76 keeps only steps at that similarity or "
        "more (the floor depends on the embedding model; atif-sql search --mode "
        "hybrid passes its provider's, and with none every neighbor counts). score "
        "and sim are not comparable with each other, and rrf compares hits of one "
        "call only. Two-step for text queries: embed the query text first (atif-sql "
        "search --mode hybrid does both steps, and its embedding call is free under the "
        "gemma provider and paid under each of the others), then pass the vector, which "
        "must be UNIT-NORM as for "
        "semantic_search; a NULL vector gives the lexical ranking. The optional "
        "arguments are search_text's, passed by name: since_ts, until_ts, "
        "only_session and excluded_kinds narrow both arms before they are ranked, "
        "surfaces narrows the lexical arm and leaves the dense arm out unless it "
        "names message, and pool is the lexical arm's candidate pool. It needs the "
        "text index and the embeddings store: without the index the call fails and "
        "names the command that builds it, and without embeddings the dense arm "
        "finds nothing and every hit says arms = [lexical]."
    ),
    # -- analytics views ----------------------------------------------------
    "session_classifications": (
        "LLM session labels: work category and goal. autonomy_tier and success are "
        "always-NULL compatibility columns; use session_outcomes instead."
    ),
    "session_goals": "Session goal text plus confidence (session_classifications projection).",
    "session_conflicts": "LLM-detected agent/user conflicts per session.",
    "conflicts_summary": "Conflict counts per session.",
    "user_friction": "Labeled user friction moments (correction, confusion, ...).",
    "session_narration": (
        "Plain-language narration of a session, one row per window of steps: "
        "intent, actions, outcome. agent_id is NULL for a main-chain window and "
        "the subagent's id for a window of a subagent's own steps (join subagents "
        "on session_id, agent_id); window_index counts within that stream. "
        "first_step_uuid and last_step_uuid are the step uuids "
        "(steps.source_uuids[0]) the window covers, and first_step_id and "
        "last_step_id are those steps' step_id, so the window reads from steps "
        "WHERE step_id BETWEEN first_step_id AND last_step_id (its own steps "
        "are the ones in that range with its agent_id; an id is NULL when no "
        "step carries the uuid); boundary says what closed it "
        "(human_turn, compaction, subagent_start, subagent_end, parent_message, "
        "size_cap, session_end), and model_id and prompt_digest say what wrote "
        "it. Order by session_id, agent_id, window_index. Covers every session kind."
    ),
    "session_stories": (
        "One short story per narrated session, folded from its main-chain window "
        "narrations and its subagents' digests; window_count and step_count say how "
        "much of the main chain it covers, subagent_count how many subagents. "
        "first_step_id and last_step_id are the step_id of first_step_uuid and "
        "last_step_uuid: read what the story covers from steps WHERE session_id "
        "matches AND step_id BETWEEN them, where subagent steps sit inline with "
        "an agent_id (NULL when no step carries the uuid)."
    ),
    "subagent_stories": (
        "One short story per narrated subagent, folded from the windows of its own "
        "steps, plus digest (two to four sentences: what it was asked, did and "
        "returned) and returned (whether the launching transcript shows it coming "
        "back). Join subagents on session_id, agent_id for its type and launch. "
        "first_step_id and last_step_id are the step_id of its first and last "
        "step (NULL when no step carries the uuid); its own steps are the ones "
        "in that range with the same agent_id."
    ),
    "session_findings": (
        "Where the agent fell short in a session, one row per finding from the review "
        "stage: expected (what it should have done) and actual (what it did), under "
        "a checklist heading (procedure, output_requirements, tool_selection, "
        "tool_arguments, tool_results, progress_completion, grounding, answer_quality, "
        "configuration). evidence_quotes holds text found verbatim in the steps "
        "evidence_step_uuids names (steps.source_uuids->>0); a finding whose quotes "
        "aren't in its steps is never stored. first_step_uuid is the anchor, the "
        "earliest step quoted; agent_id is NULL when that step is on the main chain. "
        "There's no severity or confidence column. finding_key (session, heading, "
        "anchor) is the same for the same finding found again; the view keeps the "
        "newest row per key. model_id, prompt_digest and rubric_digest say what "
        "wrote the row."
    ),
    "session_reviews": (
        "One row each time the review stage read a session: route (narration or "
        "steps), status (reviewed or refused), how many windows it had and how many "
        "were opened, model calls, findings stored, and findings dropped by the "
        "citation check with the reasons as a JSON object. A session with a row "
        "here and none in session_findings was read and nothing was found."
    ),
    # -- analytics macros ---------------------------------------------------
    "work_mix": "Work-category counts over the last N days.",
    "friction_counts": "Counts per friction label over the last N days (NULL = full corpus).",
    "friction_rate": "Per-session friction hits vs human turn count.",
    "friction_examples": "Top-N example user messages for one friction label.",
    "perceived_errors": "User-perceived agent errors (7 signals), uuid-anchored with evidence.",
    "perceived_summary": "Per-session perceived-error rollup: count, max severity, signals.",
    "perceived_counts": "Counts per perceived-error signal over the last N days.",
    "perceived_rate": "Per-session perceived-error pressure vs human turn count.",
    "perceived_examples": "Top-N evidence quotes for one perceived-error signal.",
    "conflicts_over_time": "Conflicts on the conversation-time axis over the last N days.",
}

# Model pricing per 1M tokens (in_rate, out_rate) at public list rates from
# Anthropic's published pricing page. The ``cost_estimate`` macro LEFT JOINs
# step models against this table with a dated-suffix-stripping prefix match; a
# model absent here is counted in that macro's ``unpriced_steps`` rather than
# silently dropped (but for ``<synthetic>``, which names no model call), so
# omitting an unpriceable model understates nothing: it just declares itself.
#
# Base input/output rates only: prompt-cache write and read multipliers (1.25x
# / 2x / 0.1x of base input) are NOT modeled, matching the macro's formula,
# which charges uncached input at the base rate and leaves cache reads free.
#
# The table holds every bare Claude id the converter's vendored price table
# holds but ``claude-mythos-preview``, at that table's base rates, and
# packages/atif-cli/tests/test_price_tables_agree.py fails when the two
# differ, so a bare Claude id the converter learns to price gets its row here
# in the same change. Claude Haiku 5.5 is priced by prompt length; its row is
# the rate for a prompt of up to 100,000 tokens, so a longer one is under-charged.
DEFAULT_PRICING: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-mythos-5-2": (8.0, 40.0),
    "claude-fable-5": (10.0, 50.0),
    "claude-mythos-5": (10.0, 50.0),
    "claude-mythos-5-1": (10.0, 50.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-haiku-5-5": (0.1, 0.5),
    "claude-haiku-4-5": (1.0, 5.0),
}
