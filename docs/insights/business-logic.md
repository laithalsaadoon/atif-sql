# atif-sql · Business logic

This file indexes the domain rules `atif-sql` enforces: input validations, invariants the
code holds across a boundary, derived-value calculations, and the policy gates that decide
whether work runs at all.

**Scope.** Application-layer and domain-layer rules across the workspace members,
plus the SQL surface `atif-duck` registers into DuckDB. There is no database server, no
migration directory, and no HTTP surface in this repo, so there are no DDL constraints or
request-validation middlewares to survey; the DuckDB views and macros are the closest
thing to a "schema", and the rules encoded in their DDL are in scope and captured under
Calculations and Invariants. LLM-output schemas count as validations here, because each
provider adapter re-validates every response with pydantic before it reaches a parquet
row. The rules of the two stages that run only on request, narrate and review, have a
section of their own, as do the lake and the retrieval commands. Ruff/pyright/import-linter rules are toolchain policy, not domain logic, and are out
of scope.

**Test provenance.** Where a rule is pinned by a test, the test is cited beside the
implementation. A row with no test citation is a rule read out of the implementation and
not covered by a named test, and that difference is stated, never smoothed over.

**Units.** Every `*_ns` value is epoch nanoseconds from `os.stat().st_mtime_ns`; every
`*_chars` value counts Python string characters, not bytes or tokens; pricing is USD per
1,000,000 tokens; backoff is minutes and tenacity waits are seconds. Scope (per session,
per run, per pipeline) is stated per row.

## Validations

| Rule | Domain | Citation | Failure mode |
| --- | --- | --- | --- |
| A session path must end in `.jsonl` (or `.jsonl.zst` for a Codex rollout) AND be an existing file | Conversion | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:78-81` | raise `InvalidSessionInput`; CLI exits 64 |
| Production code imports nothing from harbor or litellm (the ATIF data classes and the validator are vendored in `packages/atif-converter/src/atif_converter/domain/atif/`) | Conversion | `packages/atif-converter/tests/test_dev_only_imports_guard.py`; the conversion itself is ours at `packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:1015` and `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:1020` | the `ast` guard fails the suite on any `harbor` or `litellm` import in any member's `src/` |
| The converter must return a trajectory for the session | Conversion | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:125-127` | raise `EmptySessionError`; CLI exits 2 |
| The trajectory must pass the vendored ATIF `TrajectoryValidator` AFTER enrichment mutates `extra` | Conversion | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:84`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:291` | `validation_errors` is non-empty; the materialize adapter raises `TrajectoryValidationError` |
| No source file may change, vanish, or appear between the one read that parses and fingerprints it and the end of the audit; the converter and the audit consume that one read's records, so each file is opened twice (read, then re-hash), parsed once, hashed twice | Conversion | `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:11-24`, checked once after enrichment at `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:287`; the read is `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py` (`load_session`); tests `packages/atif-converter/tests/test_snapshot_and_drift.py` (`TestConvertRefusesOnMidConversionWrite`, `TestSinglePass`) | raise `SourceMutatedDuringConversion`; the materialize pass records the session as failed and continues |
| A JSONL line that is not valid JSON is not a record; a line that parses to a non-object is kept for the converter, as harbor keeps it, and only the audit's record pairs drop it | Conversion | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:555-558`, `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:670` | invalid JSON: silent drop, DEBUG log (same policy as harbor) |
| An agent step and an assistant-record group pair up only when their tool ids intersect, or when BOTH sides carry no tool ids | Conversion | `packages/atif-converter/src/atif_converter/domain/enrichment.py:347-361`; test `packages/atif-converter/tests/test_enrichment.py:331` | refuse: attribution stops at that step, `enrichment_truncated_at_step` recorded, WARNING logged |
| A user step and a user text record pair up only while the record's harbor-derived text equals the step's message | Conversion | `packages/atif-converter/src/atif_converter/domain/enrichment.py:390-403`; test `packages/atif-converter/tests/test_enrichment.py:372` | refuse: same truncation marker, WARNING logged |
| A session materializes only once its newest source mtime is at least `quiesce_seconds` old (default 300 seconds of source silence, per session) | Corpus | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:85` and `packages/atif-corpus/src/atif_corpus/domain/sessions.py:268-269`; tests `packages/atif-corpus/tests/test_domain.py:45` (inclusive boundary) and `packages/atif-corpus/tests/test_domain.py:103` | deferred into `skipped_live`; revisited next pass |
| A source mtime in the FUTURE never satisfies the quiescence threshold | Corpus | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:107-115`; test `packages/atif-corpus/tests/test_domain.py:50` | stays skipped, plus a WARNING every pass once the mtime is more than `future_warn_seconds` (1 second) ahead, so the starvation is visible |
| `watermark.json` must parse as a mapping of path to int | Corpus | `packages/atif-corpus/src/atif_corpus/application/materialize.py:425-453` | degrade to empty (one full re-materialization pass), WARNING logged, never a refusal to sync |
| A scan finding zero sessions while the corpus holds materialized ones (with every source directory listed) is not a deletion | Corpus | `packages/atif-corpus/src/atif_corpus/application/materialize.py:180` and `packages/atif-corpus/src/atif_corpus/application/materialize.py:1665-1671`; test `packages/atif-corpus/tests/test_materialize.py:384` | raise `SuspiciousEmptyScanError`; nothing is marked source-removed |
| Only a genuine `FileNotFoundError` proves a source vanished; any other `OSError` means unreadable | Corpus | `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:120-132` and `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:269-278`; test `packages/atif-corpus/tests/test_materialize.py:1052` | session lands in `SourceScan.unreadable`, is never ghosted, and its watermark entries are retained |
| A `pipeline` added to the retry queue must be one of the contract names in `PIPELINE_NAMES` (the tuple the checkpoint module defines) | Analytics | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:96-98`, `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:37-44`; tests `packages/atif-analytics/tests/test_state.py:145` and `packages/atif-analytics/tests/test_state.py:150` | raise `ValueError` |
| Every LLM-output `confidence` is bounded to the closed interval 0.0 to 1.0 (dimensionless, per emitted row) | Analytics | `packages/atif-analytics/src/atif_analytics/domain/models.py:68-71`, `packages/atif-analytics/src/atif_analytics/domain/models.py:148-151`, `packages/atif-analytics/src/atif_analytics/domain/models.py:240-243`, `packages/atif-analytics/src/atif_analytics/domain/models.py:344-347` | pydantic `ValidationError` at `model_validate`, translated to `ProviderUnavailable` by either adapter (`packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:242-246`, `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:284-288`); the unit goes to the retry queue |
| Every categorical LLM-output field is a closed `Literal` union, and free text is length-capped (goal 280 chars, rationale 200 chars, evidence 280 chars, summary 280 chars, a turn uuid 64 chars) | Analytics | `packages/atif-analytics/src/atif_analytics/domain/models.py:37`, `packages/atif-analytics/src/atif_analytics/domain/models.py:58-61`, `packages/atif-analytics/src/atif_analytics/domain/models.py:84-87`, `packages/atif-analytics/src/atif_analytics/domain/models.py:230-233`, `packages/atif-analytics/src/atif_analytics/domain/models.py:322-325`, `packages/atif-analytics/src/atif_analytics/domain/models.py:333-336` | same pydantic rejection path |
| A returned `turn_uuid` must be in the session's human-turn header uuid set (main-chain user steps a human wrote) | Analytics | `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:131-139` and `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:301-318`; tests `packages/atif-analytics/tests/test_perceived.py:167`, `packages/atif-analytics/tests/test_resource_guards.py:498` | row dropped with a WARNING; an EMPTY universe drops every row (fails closed) |
| A returned conflict pair's two uuids must BOTH be real `edges.jsonl` uuids for that session | Analytics | `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:285-312`; test `packages/atif-analytics/tests/test_resource_guards.py:471` | pair dropped; an unreadable universe drops every pair (fails closed) |
| An untrusted step body may not present itself as a turn header | Analytics | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:70-91`; tests `packages/atif-analytics/tests/test_resource_guards.py:442` and `packages/atif-analytics/tests/test_resource_guards.py:457` | coerce: `[uuid=` is rewritten to `(uuid=` case-insensitively, length preserved, before any header is built |
| A friction candidate is a human turn (a main-chain user step whose author is `human`) with a uuid, 1 to `friction_max_chars` characters (default 300, per message); hook feedback, task notifications, retry nudges and image metadata never qualify | Analytics | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:126-144`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:290-292`; test `packages/atif-analytics/tests/test_friction_tiers.py:98` | filtered out at the candidate boundary; no LLM call is ever made for it |
| `ATIF_SQL_LLM_FAMILY` must name a family with a wired provider adapter; both registry families (`openai`, `anthropic`) have one, so the validator guards a family that reaches the registry before its adapter does | Models | `packages/atif-models/src/atif_models/infrastructure/settings.py:34` and `packages/atif-models/src/atif_models/infrastructure/settings.py:50-63`; test `packages/atif-models/tests/test_settings.py:71` (narrows `RUNNABLE_FAMILIES` to prove the refusal) | raise `ValueError` at settings load: a startup refusal instead of a Bedrock 400 on every call |
| `size_for` accepts only a pipeline with an `llm_size_<pipeline>` field | Models | `packages/atif-models/src/atif_models/infrastructure/settings.py:176-186`; test `packages/atif-models/tests/test_settings.py:237` | raise `KeyError` |
| A schema with a schema-valued `additionalProperties` (a `dict[str, X]` field) cannot be expressed in OpenAI strict mode | Models | `packages/atif-models/src/atif_models/domain/schema.py:63-69`; test `packages/atif-models/tests/test_schema.py:71` | raise `ValueError` at body-build time |
| `finish_reason` of `content_filter` or `refusal`, or a non-empty `message.refusal`, is a decline (openai adapter) | Models | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:60`, `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:219-225`; tests `packages/atif-models/tests/test_openai_provider.py:196` and `packages/atif-models/tests/test_openai_provider.py:204` | raise `RefusalError` (terminal, never retried) |
| `stop_reason` of `refusal` is a decline (anthropic adapter) | Models | `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:252-257`; test `packages/atif-models/tests/test_anthropic_provider.py:163` | raise `RefusalError` naming the `stop_details.category` (terminal, never retried) |
| `finish_reason` of `length` gets exactly ONE retry, at `reasoning_effort` degraded one step (openai adapter) | Models | `packages/atif-models/src/atif_models/infrastructure/bedrock_common.py:50-55`, `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:149-181`, `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:226-232`; tests `packages/atif-models/tests/test_openai_provider.py:143`, `packages/atif-models/tests/test_openai_provider.py:158`, `packages/atif-models/tests/test_openai_provider.py:177` | raise `ProviderUnavailable` when still truncated or already at the floor; the unit goes to the retry queue |
| `stop_reason` of `max_tokens` gets exactly ONE retry, at `output_config.effort` degraded one step on the same ladder (anthropic adapter) | Models | `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:185-219`, `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:258-264`; tests `packages/atif-models/tests/test_anthropic_provider.py:171` and `packages/atif-models/tests/test_anthropic_provider.py:184` | raise `ProviderUnavailable` when still truncated or already at the floor; the unit goes to the retry queue |
| A response must carry a choice, and its content must be a non-empty string that parses as JSON and validates against the schema (openai adapter) | Models | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:213-216`, `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:233-246`; tests `packages/atif-models/tests/test_openai_provider.py:212`, `packages/atif-models/tests/test_openai_provider.py:220`, `packages/atif-models/tests/test_openai_provider.py:226` | raise `ProviderUnavailable` |
| An anthropic response must stop at `end_turn`, and its `text` blocks (any `thinking` block is skipped) must join into JSON that validates against the schema | Models | `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:265-288`; tests `packages/atif-models/tests/test_anthropic_provider.py:152`, `packages/atif-models/tests/test_anthropic_provider.py:198`, `packages/atif-models/tests/test_anthropic_provider.py:204`, `packages/atif-models/tests/test_anthropic_provider.py:212` | raise `ProviderUnavailable` |
| An anthropic string enum value that differs from one declared member only in letter case is that member | Models | `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:102-127`, `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:282-283`; tests `packages/atif-models/tests/test_anthropic_provider.py:231`, `packages/atif-models/tests/test_anthropic_provider.py:238`, `packages/atif-models/tests/test_anthropic_provider.py:245`, `packages/atif-models/tests/test_anthropic_provider.py:250` | coerce: folded onto the declared spelling before `model_validate`; a value matching no member, or more than one, passes through for pydantic to reject |
| A store's stamped `(model, dim)` must match the active embedder before any vector is read or appended | Embeddings | `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:41-83`, `packages/atif-embed/src/atif_embed/application/embed.py:194-204`; tests `packages/atif-embed/tests/test_embed_use_case.py:159`, `packages/atif-embed/tests/test_lance_store.py:724` and `packages/atif-embed/tests/test_lance_store.py:733` | raise `EmbeddingProviderMismatch` (`terminal = True`); `query`/`search` exit 65, `embed` exits 78 |
| A text over 50,000 characters (per embeddable text) cannot be embedded whole | Embeddings | `packages/atif-embed/src/atif_embed/domain/text_stamp.py:39`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:43-47`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:65-68`; tests `packages/atif-embed/tests/test_embed_use_case.py:415` and `packages/atif-embed/tests/test_embed_use_case.py:432` | coerce: sent head-only, and the row stamps `truncated = true` so the search miss is attributable |
| Every macro parameter name must have an `ARG_EXEMPLARS` entry | SQL surface | `packages/atif-duck/src/atif_duck/domain/examples.py:67-93`, `packages/atif-duck/src/atif_duck/domain/examples.py:280-290`; test `packages/atif-duck/tests/test_examples.py:353` | `build_examples()` raises; the drift test fails with it |
| Every catalog object must yield a runnable example or carry a documented `EXCLUSIONS` entry | SQL surface | `packages/atif-duck/src/atif_duck/domain/examples.py:127-132`; test `packages/atif-duck/tests/test_examples.py:325` | drift test fails |
| A materialized session dir with no `meta.json` is incomplete | SQL surface | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:679-684`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:743-749`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:567-572`; test `packages/atif-duck/tests/test_duck_views.py:711` | excluded from every view, plus one WARNING per skipped dir so the exclusion is observable |
| A real `embed` run needs an explicit scope: `--limit N` or `--all` | CLI | `packages/atif-cli/src/atif_cli/app.py:2869-2880` | exit 64 with the hint naming both flags and `--dry-run` |
| `search --mode dense` against an empty embeddings store is not a zero-result query | CLI | `packages/atif-cli/src/atif_cli/app.py:3395-3423` | exit 2 with a hint that names the free preview, `atif-sql embed --all --dry-run`, and says the run is paid |
| `query` runs a statement only when its kind is on an allowlist (`SELECT`, `EXPLAIN`, `SET`, and in-memory DDL and DML). `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE`, `EXECUTE`, any `PRAGMA`, a `PIVOT` with no `IN` list, and a kind the list does not name are refused before anything in the batch executes | CLI | `packages/atif-cli/src/atif_cli/app.py:543-584`, `packages/atif-cli/src/atif_cli/app.py:592-613`, `packages/atif-cli/src/atif_cli/app.py:2151-2155`; tests `packages/atif-cli/tests/test_app.py:663`, `packages/atif-cli/tests/test_app.py:677`, `packages/atif-cli/tests/test_app.py:698` | exit 70, kind `sandbox_refused`, naming the kinds |
| `query`, `search`, `analyze`, `read`, `find`, `sessions`, and `describe` do not run as uid 0 unless `ATIF_SQL_ALLOW_ROOT=1`, because root ignores the 0444 file modes that protect the corpus from caller SQL | CLI | `packages/atif-cli/src/atif_cli/app.py:512-540`, called at `packages/atif-cli/src/atif_cli/app.py:2070`, `packages/atif-cli/src/atif_cli/app.py:2424`, `packages/atif-cli/src/atif_cli/app.py:2613`, and `packages/atif-cli/src/atif_cli/app.py:3284`; test `packages/atif-cli/tests/test_app.py:769` | exit 77, kind `root_refused`; with the override a WARNING is logged |
| `--since` and `--until` take a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or timestamp (UTC unless it carries an offset), or `all`; `--until` must be after `--since`; the instant must fall in the years 1 to 9999. `sessions`, `find`, and `search` parse them with one function | CLI | `packages/atif-cli/src/atif_cli/scope.py:58-105`; tests `packages/atif-cli/tests/test_scope.py` | exit 64, kind `invalid_input`, naming the flag |
| `--kind` takes `interactive`, `one_shot_job`, `turn_audit`, several separated by commas, or `all`; the names are the values of `session_outcomes.kind`, declared once | CLI | `packages/atif-cli/src/atif_cli/scope.py:127-148`, `packages/atif-duck/src/atif_duck/domain/authorship.py:69` | exit 64, naming the accepted values |
| A session argument is a full id or a prefix that exactly one session id starts with; a full id wins over longer ids that start with it | CLI | `packages/atif-cli/src/atif_cli/read.py:650-676` | exit 65 `session_not_found` when nothing matches; exit 64 `ambiguous_session`, listing up to five candidates, when more than one does |
| `read --around N` and `read --uuid U` must name a step of the session | CLI | `packages/atif-cli/src/atif_cli/read.py:892-908` | exit 65, kind `step_not_found` |
| `sessions --limit` is between 1 and 500 | CLI | `packages/atif-cli/src/atif_cli/sessions.py:50-54`, `packages/atif-cli/src/atif_cli/sessions.py:385-388` | exit 64 |

Notes on two rows above. The strict-JSON transform in
`packages/atif-models/src/atif_models/domain/schema.py:6-11` is a *rewriting* validation
rather than a rejecting one: it forces `additionalProperties: false` on every object level
and moves every property into `required`, expressing optionality by making the field's
type nullable. Only the open-mapping shape has no representation and raises. Second: the
provider's structured-output contract and pydantic are two gates in series: the wire
schema constrains shape, and `model_validate` re-applies the `ge`/`le` bounds the model
may have ignored (`packages/atif-models/src/atif_models/domain/schema.py:18-21`). The
anthropic adapter sends the schema through `transform_schema` from the Anthropic SDK
instead, which moves `minimum`, `maximum`, `minLength`, and `maxLength` into the field
descriptions because the Claude 5.5 models reject them, so for that family pydantic is the
only gate that enforces those bounds (`packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:17-22`,
pinned by `packages/atif-models/tests/test_anthropic_provider.py:112` and
`packages/atif-models/tests/test_anthropic_provider.py:220`).

## Invariants

### Conversion

| Invariant | Citation |
| --- | --- |
| The `FidelityGap` members are the typed list of what the Claude Code conversion loses. Six are inherited from harbor's converter, which this one ports and is held to parity with; `model_call_records_unread` isn't, and names a `*.jsonl.record` file beside the session that neither converter reads. `parent_chain_flattened` is structural and observed on every session, the rest are session-conditional | `packages/atif-converter/src/atif_converter/domain/fidelity.py:83-145`; `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:79` (structural set) and `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:151-157` (conditional set); test `packages/atif-converter/tests/test_convert_and_audit.py:157` |
| The `CodexFidelityGap` members are the same list for Codex, every value prefixed `codex_` so one `gaps_observed` array carries both agents' gaps. A forked sub-agent's rollout opens with a copy of its parent's turns; those records become no step, stay in `edges.jsonl` and `record_counts`, and are reported as `codex_inherited_history_dropped` | `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:91-173`, `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:221-242` |
| Only `RecordType.USER` and `RecordType.ASSISTANT` are convertible; of the other record types, the ones `session_events` keeps are captured and the rest are dropped | `packages/atif-converter/src/atif_converter/domain/fidelity.py:80`; test `packages/atif-converter/tests/test_convert_and_audit.py:123` |
| `LossReport.records_total` equals the `edges.jsonl` line count for any session, because the census and the edges emitter read one snapshot | `packages/atif-converter/src/atif_converter/domain/fidelity.py:169-173`, `packages/atif-converter/src/atif_converter/infrastructure/census.py:61-71`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:268-270`; test `packages/atif-converter/tests/test_snapshot_and_drift.py:134` |
| `records_converted` counts raw user/assistant RECORDS, not ATIF steps; harbor bundles several assistant events sharing one `message.id` into one agent step, so the two numbers differ by design | `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:240-243`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:143-147` |
| `subagent_files_convertible` equals `subagent_files_found`: our converter discovers every side file itself, workflow-nested ones included, so nothing found is unconvertible; the retired `workflow_subagents_missed` value is never emitted | `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:169-172`; test `packages/atif-converter/tests/test_convert_and_audit.py:129` |
| A truncation marker or a non-zero leftover count means enrichment attribution was REFUSED, never guessed | `packages/atif-converter/src/atif_converter/domain/enrichment.py:58-74`, `packages/atif-converter/src/atif_converter/domain/enrichment.py:423-443`; tests `packages/atif-converter/tests/test_enrichment.py:272`, `packages/atif-converter/tests/test_enrichment.py:287`, `packages/atif-converter/tests/test_enrichment.py:302` |
| Side-files are read in place, each keyed by its path under the side directory joined with `__` (a leading `subagents` part dropped), the flat name harbor's staging gave it; when two flatten to one name, the first in sorted `rglob` order wins | `packages/atif-converter/src/atif_converter/infrastructure/claude_code_converter.py:46-69` |
| `edges.jsonl` line order is `(ts, uuid)` with missing values sorting first as empty strings, and the key order is contract-fixed | `packages/atif-converter/src/atif_converter/domain/edges.py:22-32`, `packages/atif-converter/src/atif_converter/domain/edges.py:82-97`; tests `packages/atif-converter/tests/test_edges.py:47` and `packages/atif-converter/tests/test_edges.py:81` |

### Corpus

| Invariant | Citation |
| --- | --- |
| A reader never observes a torn artifact SET: all the artifacts are written into `<corpus_root>/.staging/` and the whole directory is swapped in by rename | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:165-204`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:628-633`; tests `packages/atif-corpus/tests/test_atomic.py:85`, `packages/atif-corpus/tests/test_materialize.py:439` |
| `meta.json` is written LAST inside the staging directory, and it is the marker `atif-duck` gates every reader on | `packages/atif-corpus/src/atif_corpus/application/materialize.py:707-732`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:743-749`; test `packages/atif-duck/tests/test_duck_views.py:711` |
| Persistence order matches write order: each artifact is fsynced before the rename that publishes it, and the parent directory after | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:72-103`, `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:51-69`; tests `packages/atif-corpus/tests/test_atomic.py:131`, `packages/atif-corpus/tests/test_atomic.py:149`, `packages/atif-corpus/tests/test_atomic.py:194` |
| A kill inside the swap window leaves the session dir MISSING rather than torn, and the next pass force-replans it | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:180-189`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1018-1056`; tests `packages/atif-corpus/tests/test_materialize.py:1024`, `packages/atif-corpus/tests/test_domain.py:388` |
| Only sessions that materialized successfully (or converted to nothing) advance their watermark entries, so a failed session stays stale and is retried | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1314-1361`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1780-1783`; test `packages/atif-corpus/tests/test_materialize.py:426` |
| A VANISHED source path keeps its watermark entry unless the owning session succeeded this pass or left the scan entirely; the retained entry IS the staleness signal | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1345-1356`; tests `packages/atif-corpus/tests/test_materialize.py:222` and `packages/atif-corpus/tests/test_materialize.py:258` |
| `owns_path` is the single definition of a session's watermark scope, so staleness and retention can never disagree about which entries belong to a session | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:140`; tests `packages/atif-corpus/tests/test_domain.py:196`, `packages/atif-corpus/tests/test_domain.py:207`, `packages/atif-corpus/tests/test_domain.py:212` |
| Only an exactly equal `mtime_ns` counts as unchanged; an mtime that moved BACKWARDS is `modified` | `packages/atif-corpus/src/atif_corpus/domain/watermark.py:61-76`; test `packages/atif-corpus/tests/test_domain.py:91` |
| A staging entry is removed only when EVERY pid its name carries is proven gone; only `ProcessLookupError` proves that | `packages/atif-corpus/src/atif_corpus/application/materialize.py:945-1015`; tests `packages/atif-corpus/tests/test_materialize.py:522`, `packages/atif-corpus/tests/test_materialize.py:550`, `packages/atif-corpus/tests/test_materialize.py:574` |
| One broken transcript never aborts a corpus sync: the port may raise anything, and the pass records the failure and continues | `packages/atif-corpus/src/atif_corpus/domain/ports.py:101-107`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:794-799`; test `packages/atif-corpus/tests/test_materialize.py:409` |
| The domain reads no clock: `now_ns` is always passed in, so identical inputs always yield an identical plan | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:18-21`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:104-110`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1629`; test `packages/atif-corpus/tests/test_domain.py:150` |
| Every plan partition is sorted by session id, so the same scan yields the same work order, log output, and failure ordering | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:122-124`, `packages/atif-corpus/src/atif_corpus/domain/sessions.py:261`; test `packages/atif-corpus/tests/test_domain.py:150` |
| The corpus root `~/.claude` maps to the reserved slug `default` and `~/.codex/sessions` to `codex`; every other root is `<sanitized-dirname>-<8 hex of sha256 of the resolved path>` | `packages/atif-corpus/src/atif_corpus/domain/slug.py:32`, `packages/atif-corpus/src/atif_corpus/domain/slug.py:40`, `packages/atif-corpus/src/atif_corpus/domain/slug.py:65-72`; tests `packages/atif-corpus/tests/test_slug.py:25`, `packages/atif-corpus/tests/test_slug.py:30`, `packages/atif-corpus/tests/test_slug.py:44`, `packages/atif-corpus/tests/test_slug.py:52` |
| The per-session artifact filenames and the watermark filename are fixed by the contract | `packages/atif-corpus/src/atif_corpus/domain/layout.py:18-25`; test `packages/atif-corpus/tests/test_domain.py:417` |

### Analytics

| Invariant | Citation |
| --- | --- |
| The retry queue is the SINGLE re-admission gate for a failed unit: a live entry blocks dispatch until `drain` says it is due, because a failed unit is never checkpointed and would otherwise be re-admitted fresh every run forever | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:176-193`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:170-178`; tests `packages/atif-analytics/tests/test_state.py:124`, `packages/atif-analytics/tests/test_perceived.py:237` |
| A FAILED unit is not checkpointed; a REFUSED unit is (terminal), and its refusal is durable: an in-band sentinel row for session-keyed `classify`, a `analytics/refusals` sidecar row for the uuid-keyed pipelines | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:251-274`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:250-288`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:283-294`; test `packages/atif-analytics/tests/test_perceived.py:258` |
| Nothing is stamped (no checkpoint, no cache row, no retry entry) for a unit that was never dispatched | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:167-202`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:251-271`; test `packages/atif-analytics/tests/test_perceived.py:286` |
| Budget overshoot is bounded by `BUDGET_CHECK_BATCH` units (8, per dispatch batch) on the priciest watched model, and does not scale with the session ceiling or the write chunk size | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:118-125`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:158-164`; test `packages/atif-analytics/tests/test_resource_guards.py:265` (parametrized over classify and conflicts) |
| A checkpoint skip requires BOTH `last_ts` and `last_mtime` to be non-advancing; either bound moving forward re-admits the session | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:139-179`; tests `packages/atif-analytics/tests/test_state.py:48` and `packages/atif-analytics/tests/test_state.py:57` |
| `state.db` is corpus-scoped at `<corpus_root>/analytics/state.db`, so one corpus's completions can never skip another's re-scoring | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:23-24` |
| Sidechain steps are excluded from the session transcript that classify, conflicts, and perceived read, and friction takes candidates from the main chain only, because those prompts are calibrated on transcripts with no subagent content. Narrate and review read subagents, each as a stream of its own (see Narration and review) | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:31-33`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:304-306`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:360`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:290-292`; test `packages/atif-analytics/tests/test_transcript.py:91` |
| A compact-summary step is synthetic text: its author is `harness`, so it never counts toward a human-AI pair and renders under the `harness` label | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:187-195`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:340-342`; test `packages/atif-analytics/tests/test_transcript.py:137` |
| Only `render_session_text` writes a real `[uuid=` header; every body is escaped first | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:43-48`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:342-344`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:379-383`; test `packages/atif-analytics/tests/test_resource_guards.py:442` |
| Every LLM prompt fences its transcript or message in a `<transcript id="...">` or `<message id="...">` tag pair whose id is the first 8 hex digits of the content's sha256, with the one-line request after the fence, so a body cannot close its own fence and a rerun sends the same bytes | `packages/atif-analytics/src/atif_analytics/application/prompts.py:1076-1100`; tests `packages/atif-analytics/tests/test_prompts.py:125`, `packages/atif-analytics/tests/test_prompts.py:132`, `packages/atif-analytics/tests/test_prompts.py:137`, `packages/atif-analytics/tests/test_prompts.py:146` |
| Who wrote a user step is a prefix match over `AUTHOR_PREFIX_RULES` after stripping leading space, tab, CR and LF, first rule wins, with a compaction summary always `harness`. A step whose text reads as `human` is still machine-written when its Claude Code record said so: an `origin` of `task-notification` is `task_notification`, any other origin but `human` is `harness`, and so is an `is_meta` record unless it opens with the line Claude Code starts a person's mid-turn message with (`HUMAN_META_PREFIXES`), which stays `human`. A step with neither mark (every Codex step, and a session converted before converter schema 14) is decided by its text alone. The SQL (`step_author`, `user_steps.author`) and the Python twin in atif-analytics must agree | `packages/atif-duck/src/atif_duck/domain/authorship.py:83`, `packages/atif-duck/src/atif_duck/domain/authorship.py:226-255`, `packages/atif-analytics/src/atif_analytics/domain/authorship.py:146-189`; tests `packages/atif-duck/tests/test_authorship_twin_pin.py:77`, `packages/atif-cli/tests/test_authorship_parity.py:66`, `packages/atif-cli/tests/test_authorship_parity.py:101`, `packages/atif-duck/tests/test_authorship.py:348` |
| Only `author = 'human'` is a person speaking, and every reader holds to it: `human_turns` is the `user_steps` rows with that author, the judgment stages take a turn as the user's only when `is_human_turn` says so, `session_briefs.first_ask` is the first human turn, and a narration window labels every other user-role line with its machine source | `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:165-168`, `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:194-206`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:290-292`, `packages/atif-analytics/src/atif_analytics/domain/narration.py:343-363` |
| classify and conflicts admit only `interactive` sessions: a `turn_audit` (opens on an audit prompt) or `one_shot_job` (at most one human turn) is checkpointed as skipped without a call | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:163-187`, `packages/atif-analytics/src/atif_analytics/domain/authorship.py:197` |
| The `source` column vocabulary `regex` / `sql` / `llm` / `refused` names the row's PROVENANCE TIER, not the engine that computed it, and downstream views bind to those literals | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:34-38`, `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:92-95` |
| Two friction stamp rules matching one uuid resolve by higher confidence, ties keeping the first stamp, with rules applied in the fixed order 1 to 3 | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:151-164` |

### Narration and review

Both stages run only when `analyze` is given `--narrate` or `--review`
(`packages/atif-analytics/src/atif_analytics/application/analyze.py:118-125`), and review runs after narrate.

| Invariant | Citation |
| --- | --- |
| Narrate reads a session as streams: the main chain, and one per subagent, keyed by the `agent_id` its sidechain steps carry. The steps of a subagent become a chain of their own, and a line its launching agent wrote is labeled `parent_agent`, not `human` | `packages/atif-analytics/src/atif_analytics/domain/narration.py:366-385`; tests `packages/atif-analytics/tests/test_narration_streams.py:70`, `packages/atif-analytics/tests/test_narration_streams.py:88` |
| Each stream is cut into windows where the transcript marks a change (a human turn, a compaction, a subagent starting or returning, a message from the launching agent), or at 30,000 rendered characters when no mark comes; a window under 2,000 runs on into the next. The windows partition the steps, and a cut depends only on the steps up to the one after it, so a session that grows keeps the windows it has | `packages/atif-analytics/src/atif_analytics/domain/narration.py:713-779`, `packages/atif-analytics/src/atif_analytics/domain/narration.py:225-228`; tests `packages/atif-analytics/tests/test_narration_windows.py:275`, `packages/atif-analytics/tests/test_narration_windows.py:328` |
| Subagents are narrated first, deepest first, and each is folded into a story with a short digest. The window of the launching stream where that work ends is shown the digest; a window that only launched it is told it is still running | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:26-38` |
| A narration call is shown its window's steps, the previous window's narration, and that window's last 6 raw steps (at most 4,000 characters); it reads no older step again | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:40-42`, `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:115-116` |
| Every session kind is narrated, one-shot jobs and turn audits included | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:46-48` |
| The narration caches are append-only, and a stream's read position is its last window row; the checkpoint holds no position of its own. A call that fails writes no row, and a refused window writes one whose three fields read `[refused]`, so the chain of windows stays whole | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:85-95`, `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:103-106` |
| A review finding is an `expected` and an `actual` under one of nine checklist headings: `procedure`, `output_requirements`, `tool_selection`, `tool_arguments`, `tool_results`, `progress_completion`, `grounding`, `answer_quality`, `configuration`. It has no severity and no confidence | `packages/atif-analytics/src/atif_analytics/domain/review.py:46-58`, `packages/atif-analytics/src/atif_analytics/domain/review.py:62-115`, `packages/atif-analytics/src/atif_analytics/domain/models.py:571-576`; test `packages/atif-analytics/tests/test_review_citations.py:214` |
| A finding is stored only when it has at least one quote and every quote is found, verbatim after whitespace is collapsed, in the step it names; the step must have been shown to the call and carry a uuid, and the quote must be at least 12 characters. One bad quote drops the finding, and the drop is counted on the session's `session_reviews` row with its reason | `packages/atif-analytics/src/atif_analytics/domain/review.py:187`, `packages/atif-analytics/src/atif_analytics/domain/review.py:277-325`; tests `packages/atif-analytics/tests/test_review_citations.py:93`, `packages/atif-analytics/tests/test_review_citations.py:100`, `packages/atif-analytics/tests/test_review_citations.py:105`, `packages/atif-analytics/tests/test_review.py:159` |
| Narration is review's index and never its evidence: a triage call reads the story and the window narrations and names at most 8 windows to open, the session's last main-chain window is opened as well, and only the steps of opened windows can be quoted. The `steps` route skips narration and triage and reads every step | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:14-39`, `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:140-148` |
| On the narration route a session with no narration, or one that grew past its last narrated step, waits for a later run and is counted as `unnarrated`. Review leaves out the kinds in `review_skip_kinds`, turn audits by default | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:49-58`, `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:175`; tests `packages/atif-analytics/tests/test_review.py:291`, `packages/atif-analytics/tests/test_review.py:380` |
| Two rows are the same finding when they share `finding_key`: the session, the heading, and the earliest step the finding quotes. The wording is left out, and the view keeps the newest | `packages/atif-analytics/src/atif_analytics/domain/review.py:333-354`; test `packages/atif-analytics/tests/test_review_citations.py:193` |

### Lake

| Invariant | Citation |
| --- | --- |
| One corpus holds one agent. Materialize reads `meta.agent` before it marks or writes anything, and a pass aimed at the other agent's corpus is refused with nothing touched | `packages/atif-corpus/src/atif_corpus/application/materialize.py:193-199`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1656-1659`; the CLI exits 78 at `packages/atif-cli/src/atif_cli/app.py:1181-1193` |
| Sessions owed to the lake are recorded in `<corpus>/sink_pending.json` before anything publishes them. A lake write that fails, or a pass that is killed, leaves them there, and the next pass hands them over again whether or not their source changed; a failed lake write never fails the pass | `packages/atif-corpus/src/atif_corpus/application/materialize.py:367-383`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:385-393` |
| `lake verify` compares, table by table, each session's row count and content hash in the lake with those of its artifacts. A difference exits 65 (`lake_mismatch`), and no usable lake exits 78 (`lake_unavailable`) | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1204-1217`, `packages/atif-cli/src/atif_cli/lake.py:278-286`, `packages/atif-cli/src/atif_cli/lake.py:268-269` |
| `corpus slim` deletes a corpus's per-session parquet only after `lake verify`, reading every session from its trajectory and ignoring the parquet, comes back clean; otherwise the parquet stays | `packages/atif-cli/src/atif_cli/corpus.py:278-299`, `packages/atif-cli/src/atif_cli/corpus.py:421-427` |
| `analyze` reads a session from the lake only when its `session_meta` row carries the `materialized_at` and `source_mtime_ns` its `meta.json` carries; any other session is read from its files, so a lagging lake never hands a stage an older transcript | `packages/atif-cli/src/atif_cli/lake_sessions.py:79-92` |

### Models and embeddings

| Invariant | Citation |
| --- | --- |
| The registry is the ONLY place in the workspace where a Bedrock model id is written down, and it is total over family times size. A setting that names a model (`llm_model_review`) holds a name the registry resolves | `packages/atif-models/src/atif_models/domain/registry.py:5-8`, `packages/atif-models/src/atif_models/domain/registry.py:113-183`; test `packages/atif-models/tests/test_registry.py:67` |
| `estimate_cost` returns `None`, never `0.0`, when either rate is unknown; callers must render "pricing unavailable" | `packages/atif-models/src/atif_models/domain/registry.py:545-552`; tests `packages/atif-models/tests/test_registry.py:434` and `packages/atif-models/tests/test_registry.py:437` |
| Usage is accumulated BEFORE any `finish_reason` or `stop_reason` gate, because a truncated or refused call still billed tokens | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:209-212`, `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:248-251`; tests `packages/atif-models/tests/test_openai_provider.py:265` and `packages/atif-models/tests/test_anthropic_provider.py:184` |
| `RETRY_CODES` (the retryable Bedrock codes) is a deliberate TWIN of atif-embed's set, pinned against the same literal in each package's own suite because the two may not import each other | `packages/atif-models/src/atif_models/infrastructure/bedrock_common.py:27-42` (shared by both adapters); tests `packages/atif-models/tests/test_openai_provider.py:356` and `packages/atif-models/tests/test_openai_provider.py:360` |
| Every embeddings row stamps `model`, `dim`, `text_hash`, and `truncated`, so a re-conversion that changes a step's text is detectable under the same uuid | `packages/atif-embed/src/atif_embed/domain/text_stamp.py:7-18`, `packages/atif-embed/src/atif_embed/application/embed.py:239-248`; test `packages/atif-embed/tests/test_embed_use_case.py:95` |
| A uuid never fans out to two vectors: a stale row under the same uuid is DELETED before the new vector is appended | `packages/atif-embed/src/atif_embed/application/embed.py:234-240`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:54-67`; tests `packages/atif-embed/tests/test_embed_use_case.py:267`, `packages/atif-embed/tests/test_lance_store.py:335` |
| `_PRE_STAMP_SENTINEL` (`<pre-stamp>`) can never equal a real blake2b hex digest, so every pre-stamp row mismatches its corpus hash and re-embeds through the ordinary staleness path | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:126-130`; test `packages/atif-embed/tests/test_lance_store.py:392` |
| ADDITIVE schema drift migrates ONLINE (`ALTER TABLE ... ADD COLUMN ... DEFAULT`, no re-embedding, search stays up); a BREAKING change (provider or dimension switch) stays fail-loud | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:23-35`, `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:366-402`; tests `packages/atif-embed/tests/test_embed_use_case.py:339` and `packages/atif-embed/tests/test_embed_use_case.py:360` |
| The write chunk, `max(batch_size * 4, 256)`, is a multiple of `batch_size` at both default batch sizes (96 for Cohere, 32 for Gemma) and at any batch size of 64 or more, so at those sizes a checkpoint boundary never splits a provider batch | `packages/atif-embed/src/atif_embed/application/embed.py:170-172` |
| The provider/dimension guard exists as two copies (atif-embed and atif-duck) because the independence contract forbids the import; a behavioral change in either must be ported | `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:15-18`, `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:5-11`; tests `packages/atif-embed/tests/test_guard_twin_pin.py:83`, `packages/atif-embed/tests/test_guard_twin_pin.py:86`, `packages/atif-embed/tests/test_guard_twin_pin.py:92` |
| The recovery hint names the store that was bound (`ATIF_SQL_LANCE_URI`, or the directory `atif-sql status` prints as `embeddings_store`), never a fixed home-directory path and never one provider's directory. The directory is per provider and, for Gemma, per variant: Cohere's store is `embeddings_lance` and the Gemma stores are `embeddings_lance_gemma_q4` and `embeddings_lance_gemma`, so a switch opens another store instead of tripping the guard | `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:25-35`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:55-62`; tests `packages/atif-embed/tests/test_guard_twin_pin.py:104` and `packages/atif-embed/tests/test_guard_twin_pin.py:130` |
| With no provider named, the corpus's own stores decide who embeds: a corpus that holds a Cohere store keeps the paid provider, and every other corpus gets the local one, so upgrading never starts a charge and never strands a store. The local variant follows the same rule: `fp32` where a full precision store exists, else `q4`. A store counts once vectors have been written to it; an empty dataset decides nothing, and a named store that can't be read is never guessed at | `packages/atif-embed/src/atif_embed/domain/provider_default.py:41-60`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:184-212`; tests `packages/atif-embed/tests/test_provider_default.py:305` and `packages/atif-embed/tests/test_provider_default.py:311` |
| The local provider's two variants write different vector spaces, so each stamps its own model name and keeps its own store; `fp32` stamps the name a store written through PyTorch carries, which is what lets it extend one | `packages/atif-embed/src/atif_embed/infrastructure/settings.py:76-93`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:235-244`; test `packages/atif-embed/tests/test_gemma_parity.py:114` |

### SQL surface and CLI

| Invariant | Citation |
| --- | --- |
| Registration order is the raw relations (views over the lake's tables when a lake reader is given, TEMP tables over the session files otherwise), then views, then VSS, then macros, then the authorship macro and views, then `find_text`, then the analytics views and macros; each layer binds against the previous at CREATE time | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2409-2437`; test `packages/atif-duck/tests/test_duck_views.py:696` |
| `DESCRIPTIONS` covers the catalog exactly | `packages/atif-duck/src/atif_duck/domain/catalog.py:646`; test `packages/atif-duck/tests/test_examples.py:343` |
| `cost_estimate`'s `est_cost_usd` covers PRICED steps only and is meaningful only when `unpriced_steps = 0`; an inner join would return a partial number indistinguishable from a complete one | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2070-2075`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2083-2099`; tests `packages/atif-duck/tests/test_duck_views.py:485` and `packages/atif-duck/tests/test_duck_views.py:563` |
| Both `cost_estimate` counters filter on `model_name IS NOT NULL`, because user steps carry no model and would otherwise make every session look like a pricing gap | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2089-2094`; test `packages/atif-duck/tests/test_duck_views.py:446` |
| An absent or unattachable Lance store degrades to an empty `message_embeddings` TABLE with the right schema, so `semantic_search` always binds | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1784-1817`; tests `packages/atif-duck/tests/test_vss.py:209` and `packages/atif-duck/tests/test_vss.py:345` |
| Exit codes are a stable wire contract: `EXIT_CODES` is the workspace's one table, atif-converter carries no codes of its own (`convert` translates its typed errors), and no number is ever reassigned, so the retired `harbor_missing` keeps 127 | `packages/atif-cli/src/atif_cli/errors.py:5-17`, `packages/atif-cli/src/atif_cli/errors.py:29-73` |
| `terminal` versus transient decides the `embed` exit code, so an unattended lane can stop retrying instead of burning identical ticks | `packages/atif-embed/src/atif_embed/domain/errors.py:17-26`, `packages/atif-cli/src/atif_cli/app.py:1324-1339`, `packages/atif-cli/src/atif_cli/app.py:2915-2922` |

## Calculations

| Calculation | Inputs | Output | Citation |
| --- | --- | --- | --- |
| Dry-run dollar projection for a planned batch | measured `input_tokens`, `output_tokens`, and a `(in_rate, out_rate)` pair in USD per 1M tokens | USD for the batch, flat linear at the standard rates, with no minimums, tiers, or long-context rates | `packages/atif-analytics/src/atif_analytics/domain/costs.py:35-49` |
| Characters to tokens | character count and the resolved spec's `chars_per_token` (3.3 for GPT-6, 2.2 for Claude 5.5, a 4.0 fallback) | token estimate `max(1, int(chars / chars_per_token))`, floor 1 when non-empty | `packages/atif-analytics/src/atif_analytics/domain/costs.py:19-32`, `packages/atif-models/src/atif_models/domain/registry.py:109-111`; test `packages/atif-models/tests/test_registry.py:130` |
| Input tokens for one call | the provider's usage block | openai: `prompt_tokens`; anthropic: `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`, because Anthropic reports `input_tokens` without the cache; either way `cached_tokens` is the cache-read subset | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:63-78`, `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:81-99`; test `packages/atif-models/tests/test_anthropic_provider.py:256` |
| Long-context marking for one call | the call's input tokens and the spec's `long_context_threshold` (272,000 for every GPT-6 size, 100,000 for Haiku 5.5, none for Sonnet and Opus 5.5) | `long_context = True` when input tokens exceed the threshold; the accumulator then adds the call's input and output to `long_input_tokens` and `long_output_tokens`, per pipeline | `packages/atif-models/src/atif_models/domain/registry.py:265-267`, `packages/atif-models/src/atif_models/domain/ports.py:120-130`; tests `packages/atif-models/tests/test_registry.py:409`, `packages/atif-models/tests/test_openai_provider.py:296`, `packages/atif-models/tests/test_openai_provider.py:307`, `packages/atif-models/tests/test_anthropic_provider.py:264`, `packages/atif-models/tests/test_anthropic_provider.py:277` |
| Accumulated-usage dollar estimate for one `ModelSpec` | `pricing_in`, `pricing_out`, `long_pricing_in`, `long_pricing_out` (USD per 1M tokens), accumulated `input_tokens` and `output_tokens`, and their `long_input_tokens` and `long_output_tokens` shares | USD: the long share at the long rates (the standard rates when the spec has none) plus the rest at the standard rates, or `None` when a standard rate is unknown | `packages/atif-models/src/atif_models/domain/registry.py:270-300`; tests `packages/atif-models/tests/test_registry.py:363`, `packages/atif-models/tests/test_registry.py:369`, `packages/atif-models/tests/test_registry.py:383` |
| Running actual spend for a run | every watched provider's `UsageAccumulator` summary, long-context shares included, plus its `ModelSpec` | total USD spent this run, across all LLM pipelines | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:136-154` |
| `cost_estimate(sid)` SQL macro | a session's `steps` rows (`prompt_tokens`, `cached_tokens`, `completion_tokens`, `model_name`) LEFT JOINed against `DEFAULT_PRICING` | `(est_cost_usd, priced_steps, unpriced_steps)` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2083-2099`; test `packages/atif-duck/tests/test_duck_views.py:446` |
| Retry backoff delay | attempt counter | `min(2 ** attempts, 60)` MINUTES, per `(pipeline, unit_id)`: 2, 4, 8, 16, 32, capped at 60 | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:78-81`; test `packages/atif-analytics/tests/test_state.py:102` |
| Bedrock call retry schedule | the raised exception | up to 10 attempts, exponential wait with multiplier 2, minimum 2 SECONDS and maximum 60 SECONDS, only for `RETRY_CODES` and network errors | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:183-189`, `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:221-227`, `packages/atif-models/src/atif_models/infrastructure/bedrock_common.py:66-73`; tests `packages/atif-models/tests/test_openai_provider.py:324` and `packages/atif-models/tests/test_anthropic_provider.py:288` |
| Parquet write chunk size | `batch_size` (default 96 units) | `max(batch_size * 4, 256)` ROWS per part (bounds crash loss, not spend) | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:301-309` |
| Quiescence age test | newest source `mtime_ns`, `now_ns`, `quiesce_seconds` | boolean: `now_ns - newest_mtime_ns >= quiesce_seconds * 1_000_000_000` | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:107-115`; test `packages/atif-corpus/tests/test_domain.py:45` |
| Source delta between two scans | two `path` to `mtime_ns` maps | added / modified / removed sorted tuples; `touched` is added then modified | `packages/atif-corpus/src/atif_corpus/domain/watermark.py:57-76`; test `packages/atif-corpus/tests/test_domain.py:81` |
| Corpus slug | a corpus root path | `default` for `~/.claude`, `codex` for `~/.codex/sessions`, else `<sanitized-dirname (<= 32 chars)>-<8 hex of sha256>` | `packages/atif-corpus/src/atif_corpus/domain/slug.py:65-72`; test `packages/atif-corpus/tests/test_slug.py:44` |
| Loss accounting for one session | raw record counts by `RecordType`, side-file classification, and the count of records kept as `session_events` rows | `records_converted` (user plus assistant records), `records_captured`, `records_dropped` (total minus converted minus captured), `gaps_observed` | `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:137-174`, `packages/atif-converter/src/atif_converter/domain/fidelity.py:188-191` |
| Completed human-to-AI exchange count | a session's `StepEvent` list | integer pair count, the perceived-error eligibility input | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:413-437`; test `packages/atif-analytics/tests/test_perceived.py:63` |
| Content stamp for an embeddable text | the exact text sent to the embedder | blake2b digest, 16 bytes hex-encoded (128 bits) | `packages/atif-embed/src/atif_embed/domain/text_stamp.py:26-40` |
| `friction_rate(since_days)` | `user_friction` label counts per session; `human_turns` rows as denominator | per-session `rate` plus one counter per friction label | `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:372-405` |
| `session_outcomes` | a session's main-chain `steps`, each labeled as `user_steps.author` labels it | `kind` from the opening user step's author and the human-turn count (`turn_audit`, `one_shot_job` at one human turn or fewer, else `interactive`); `outcome` is the first that holds of an audit verdict `pass` or `block` as the last agent message, any Stop hook block (`reviewer_blocked`), any interrupt (`interrupted`), else `clean_end` | `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:60-115` |
| `semantic_search(query_vec, k)` | a unit-norm query vector and `k` | top-`k` `(uuid, sim, distance)` ordered by cosine distance | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2161-2168`; test `packages/atif-duck/tests/test_vss.py:292` |
| `todo_velocity(sid)` | `todo_state_current` rows for one session | completed count divided by distinct subject count, `NULL` when there are no subjects | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2118-2123`; test `packages/atif-duck/tests/test_duck_views.py:647` |
| `subagent_fanout(sid)` | `subagent_spawns` rows for one session | count of Task/Agent launch INTENTS, not side-transcript files | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2127-2139`; test `packages/atif-duck/tests/test_duck_views.py:653` |

Some of these need the formula spelled out.

**`cost_estimate(sid)`.** Per step, uncharged-cache base input is
`prompt_tokens - cached_tokens`, because ATIF's `prompt_tokens` is the TOTAL (input plus
cache-read plus cache-creation); the charge is
`(prompt_tokens - cached_tokens) * in_rate + completion_tokens * out_rate`, summed over
the session's steps and divided by `1e6`. Cache reads are uncharged, and the pricing join
strips a dated model suffix (`claude-haiku-4-5-20251001` matches `claude-haiku-4-5`) via
`regexp_replace(model_name, '-\d{8}$', '')`. The pricing table itself is
`DEFAULT_PRICING`, entries of `(in_rate, out_rate)` in **USD per 1,000,000 tokens**,
base rates only: the prompt-cache write and read multipliers (1.25x, 2x, 0.1x of base
input) are deliberately not modeled, matching the macro
(`packages/atif-duck/src/atif_duck/domain/catalog.py:936-960`, pinned by
`packages/atif-duck/tests/test_duck_views.py:540` against published list rates and by
`packages/atif-duck/tests/test_duck_views.py:551` for sanity bounds).

**`human_ai_pair_count`.** Walk the step list in materialized order. Skip any step that
is sidechain, compact-summary, or has empty text. A human turn arms a pending pair; a
user-role step a human didn't write (hook feedback, notifications, harness text) is
skipped outright. An assistant-role step completes the pending pair and disarms it.
Consecutive human turns therefore collapse into one pending pair, because judging a
perceived error requires the human RESPONDING to AI output
(`packages/atif-analytics/src/atif_analytics/domain/transcript.py:425-437`). The
perceived pipeline admits a session only at 2 or more pairs
(`packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:111`,
`packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:126-128`).

## Policy and gates

### Cost and spend

- **Dry-run by default:** every LLM analytics stage treats `dry_run=True` as the default,
  returning a plan dict instead of spending, and `analyze` spends only under `--no-dry-run`.
  The embed backfill is the exception: `run_backfill` defaults to `dry_run=False`, so the
  explicit-scope gate under Embeddings and the SQL surface is what keeps a mistyped `embed`
  from spending. `packages/atif-analytics/src/atif_analytics/application/analyze.py:125`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:372`,
  `packages/atif-cli/src/atif_cli/app.py:2515`,
  `packages/atif-embed/src/atif_embed/application/embed.py:71`.
- **Session ceiling:** each LLM pipeline admits at most `llm_max_sessions_per_run`
  sessions per run (default 50, newest-first so fresh sessions win), enforced DURING the
  admission walk so a deferred session is never rendered or eligibility-probed.
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:84-88`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:180-200`;
  tests `packages/atif-analytics/tests/test_resource_guards.py:79` and `packages/atif-analytics/tests/test_resource_guards.py:108`.
- **Cost ceiling:** one `RunBudget` of `llm_max_cost_usd_per_run` (default 25.0 USD per
  `analyze` run, shared across every LLM pipeline) is priced from running actuals and
  checked at every dispatch batch boundary; when crossed, remaining LLM work stops and
  nothing is stamped for unstarted units.
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:89-93`,
  `packages/atif-analytics/src/atif_analytics/application/analyze.py:174-192`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:107-158`;
  test `packages/atif-analytics/tests/test_analyze.py:81`.
- **Budget-skip starvation escalation:** a stage skipped for budget records a durable
  `budget_skips` row, and the log escalates from WARNING to ERROR once the SAME stage has
  been starved 3 consecutive runs; only a stage that runs and finishes inside the budget
  clears its rows, so the row count IS the streak. `packages/atif-analytics/src/atif_analytics/application/analyze.py:125-162`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:57-65`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:220-249`; tests `packages/atif-analytics/tests/test_analyze.py:103` and `packages/atif-analytics/tests/test_analyze.py:145`.
- **Retry attempt cap:** a `(pipeline, unit_id)` stops being drained at 5 attempts, which
  is what closes the uncapped-retry money leak.
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:42`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:176-193`; test `packages/atif-analytics/tests/test_state.py:118`.
- **LLM-free tiers run first:** the friction pipeline pays no LLM call for a regex
  fast-path hit (flat 0.9 confidence over the first 512 characters of a message) or for a
  deterministic stamp-rule hit, and ambiguous phrasings deliberately fall through so one
  mis-tuned pattern cannot poison the corpus.
  `packages/atif-analytics/src/atif_analytics/domain/friction.py:100-114`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:147-203`;
  tests `packages/atif-analytics/tests/test_friction_tiers.py:47`, `packages/atif-analytics/tests/test_friction_tiers.py:79`, `packages/atif-analytics/tests/test_friction_tiers.py:87`, `packages/atif-analytics/tests/test_friction_tiers.py:92`.
- **What leaves the machine depends on the stage.** Every stage that runs sends session
  text to the model provider. What differs is which text and how much of it:

  | Stage | Message text | Tool call arguments | Tool result |
  | --- | --- | --- | --- |
  | classify, conflicts, perceived | every main-chain message of the session, the user's and the agent's, up to 800,000 rendered characters a session; a user-role step a person did not write is cut to 300 characters | the first 400 characters of each call | its size only: `[tool_result <id> <ts>] (N chars omitted)`, with `, the step has a failed result` added when the step carries an error |
  | friction | one human message of at most 300 characters per call, and only for a message the two model-free tiers did not settle | none | none |
  | narrate | every step of the window, subagent streams included; a user-role step a machine wrote is cut to 1,200 characters, and a step longer than a window to its opening | the first 1,200 characters of each call | the first 300 and the last 200 characters, or the last 300 of a failed result; a result the harness saved to a file is read from the session's source archive and cut the same way |
  | review | the session's story and window narrations, and every step of the windows it opens (every step of the session on the `steps` route) | the first 2,000 characters of each call | the first 1,500 and the last 1,500 characters |

  So what a tool returned (the files it read, the output of the commands it ran) stays off
  the wire for the four default stages. What the user and the agent wrote does not, and
  neither does the start of each tool call's arguments, which for a file write is the start
  of the file and for a shell command is the command. An agent message can also quote any
  output the agent read. Under `--narrate` and `--review` the opening and ending of every
  tool result leave the machine as well. `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true`
  sends whole results, each clipped at 50,000 characters, to classify, conflicts, and
  perceived; it does not apply to narrate, whose bounds are its own settings, and setting
  `ATIF_SQL_NARRATE_TOOL_RESULT_HEAD_CHARS=0` returns narrate to the size stub.
  `packages/atif-analytics/src/atif_analytics/domain/transcript.py:50-51`,
  `packages/atif-analytics/src/atif_analytics/domain/transcript.py:68`,
  `packages/atif-analytics/src/atif_analytics/domain/transcript.py:97`,
  `packages/atif-analytics/src/atif_analytics/domain/transcript.py:370-397`,
  `packages/atif-analytics/src/atif_analytics/domain/config.py:21-34`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:96-102`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:117-132`,
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:156-165`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:126-144`,
  `packages/atif-analytics/src/atif_analytics/domain/narration.py:166`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:50-55`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:9-11`;
  tests `packages/atif-analytics/tests/test_transcript.py:57`, `packages/atif-analytics/tests/test_transcript.py:68`, `packages/atif-analytics/tests/test_transcript.py:214`.
- **The scheduled run has no ceiling and runs four stages:** the refresh script's `llm`
  lane passes `--max-sessions 1000000 --max-cost-usd 1000000`, values the corpus cannot
  reach, so the session and cost ceilings bind only a run someone starts by hand with the
  defaults. The same line passes neither `--narrate` nor `--review`, so the cron never
  pays for those two stages. `scripts/atif-sql-refresh.sh:667-680`.
- **Narrate and review are opt-in:** each runs only when `analyze` is given its flag,
  because narrate makes one model call per window of every session and review reads what
  narrate wrote. `packages/atif-analytics/src/atif_analytics/application/analyze.py:118-125`,
  `packages/atif-cli/src/atif_cli/app.py:2613`.

### Model selection

- **No package hardcodes a Bedrock model id:** every stage names a `(family, size)` pair
  and the registry resolves it. Narrate and review can also name one model, by a name
  the registry knows (`ATIF_SQL_LLM_MODEL_NARRATE`, `ATIF_SQL_LLM_MODEL_REVIEW`), with a
  reasoning effort of their own (`ATIF_SQL_LLM_EFFORT_NARRATE`,
  `ATIF_SQL_LLM_EFFORT_REVIEW`); the name wins over the size and brings its own family.
  `packages/atif-models/src/atif_models/domain/registry.py:5-8`,
  `packages/atif-models/src/atif_models/domain/registry.py:199`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:122-134`.
- **Runnable-family gate:** only families with a wired provider adapter may be selected.
  `RUNNABLE_FAMILIES` holds `openai` and `anthropic`, and
  `build_structured_provider` picks the adapter for the resolved spec's family, importing
  only that adapter's module.
  `packages/atif-models/src/atif_models/infrastructure/settings.py:29-34`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:50-63`,
  `packages/atif-models/src/atif_models/infrastructure/providers.py:20-34`; tests `packages/atif-models/tests/test_settings.py:62`, `packages/atif-models/tests/test_settings.py:65`, and `packages/atif-models/tests/test_anthropic_provider.py:311`.
- **Per-pipeline size assignment:** classify, friction, and narrate take `small`,
  perceived and review take `medium`, conflicts takes `large` (the hardest judgment
  task), each overridable via `ATIF_SQL_LLM_SIZE_<PIPELINE>`. On the default `openai`
  family the three sizes are `gpt-6-luna`, `gpt-6.1-sol`, and `gpt-6-astra`; on
  `anthropic` they're `claude-haiku-5-5`, `claude-sonnet-5-5`, and `claude-opus-5-5`.
  Review is the exception to the family: it defaults to the named model
  `claude-sonnet-5-5` whatever the family, so that the reviewer comes from another
  vendor than the default narrator.
  `packages/atif-models/src/atif_models/infrastructure/settings.py:65-96`,
  `packages/atif-models/src/atif_models/domain/registry.py:113-183`; test `packages/atif-models/tests/test_settings.py:26`.

### Freshness and data safety

- **Force overrides staleness only, never quiescence:** a live session is not converted
  even under `--force`, because converting a half-written transcript produces a WRONG
  artifact rather than a stale one.
  `packages/atif-corpus/src/atif_corpus/domain/sessions.py:232-234`, `packages/atif-corpus/src/atif_corpus/domain/sessions.py:268-270`; tests
  `packages/atif-corpus/tests/test_domain.py:122`,
  `packages/atif-corpus/tests/test_materialize.py:164`.
- **Nothing is deleted, and marking is all-or-nothing per pass:** a session whose source
  vanished keeps its artifacts and is marked `source_present: false`; when ANY source
  directory could not be listed, marking is skipped entirely for the pass, because absence
  is not evidence of deletion without a complete picture of what exists.
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:1672-1694`; tests
  `packages/atif-corpus/tests/test_materialize.py:841` and `packages/atif-corpus/tests/test_materialize.py:879`.
- **A `--sessions` filter never widens marking:** source-removal marking keys off the FULL
  scan, so an unplanned session is never marked just because it was not planned.
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:1567-1575`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1683-1694`; test `packages/atif-corpus/tests/test_materialize.py:372`.
- **Staging sweep errs toward keeping:** a signal delivered, a `PermissionError`, or any
  unexpected `OSError` all answer "do not delete", and a recycled pid only means the sweep
  skips debris a later pass collects. `packages/atif-corpus/src/atif_corpus/application/materialize.py:954-969`; test
  `packages/atif-corpus/tests/test_materialize.py:574`.
- **Corrupt state degrades, never refuses:** an unreadable or wrong-shaped
  `watermark.json` is treated as unmaterialized, costing one full pass, which is always
  safe. `packages/atif-corpus/src/atif_corpus/application/materialize.py:425-453`.

### Embeddings and the SQL surface

- **A provider switch is fail-loud, not silent:** the guard runs before any read or
  append and raises rather than mixing incompatible vector spaces; the error is `terminal`
  so an unattended lane exits 78 and suppresses retries instead of burning identical
  ticks. `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:3-18`,
  `packages/atif-embed/src/atif_embed/domain/errors.py:35-47`,
  `packages/atif-cli/src/atif_cli/app.py:2915-2922`.
- **Embed requires an explicit scope:** a bare `atif-sql embed` is a real run and exits 64,
  so a full backfill cannot happen from a mistyped command; `--dry-run` needs no scope
  because it spends nothing. `packages/atif-cli/src/atif_cli/app.py:2674-2678`, `packages/atif-cli/src/atif_cli/app.py:2868-2878`.
- **`skip_vss` escape hatch:** registration can skip both the `message_embeddings` view
  and the `semantic_search` macro, because the backfill writes the store the view reads
  and binding it first would be circular. `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2360-2366`;
  test `packages/atif-duck/tests/test_vss.py:355`.
- **Register-or-fail-loud:** any DuckDB error during view or macro registration is logged
  with `logger.exception` and re-raised: an empty or absent corpus fails registration
  rather than yielding empty views. `packages/atif-duck/src/atif_duck/infrastructure/registry.py:995-998`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1620-1623`; test
  `packages/atif-duck/tests/test_duck_views.py:704`.
- **A new view or macro cannot land silently:** the drift tests require a `DESCRIPTIONS`
  entry, an `ARG_EXEMPLARS` entry for any new parameter name, `TABLE_MACRO_NAMES`
  membership when the DDL is `AS TABLE`, and an example that EXECUTES, or a documented
  `EXCLUSIONS` entry. `packages/atif-duck/src/atif_duck/domain/examples.py:127-132`; tests
  `packages/atif-duck/tests/test_examples.py:325`, `packages/atif-duck/tests/test_examples.py:343`, `packages/atif-duck/tests/test_examples.py:353`, `packages/atif-duck/tests/test_examples.py:362`.

### Retrieval

- **Every retrieval command caps what it prints and says what it cut.** `read` returns
  at most 60 steps and 32,000 characters and reports `truncated`, `more_before`, and
  `more_after`; `--max-steps`, `--max-chars`, and `--full` lift the budget. `find`
  returns 20 hits (`-k`, at most 100) and says `more` when it cut some off. `sessions`
  pages 50 lines, at most 500, with a `next_cursor`. `describe` shows two sample rows
  with each cell clipped to 200 characters.
  `packages/atif-cli/src/atif_cli/read.py:77-82`, `packages/atif-cli/src/atif_cli/find.py:37-39`,
  `packages/atif-cli/src/atif_cli/sessions.py:49-54`, `packages/atif-cli/src/atif_cli/describe.py:32-37`.
- **`query` is the exception, and its caps are opt-in.** `--max-rows` and
  `--max-cell-chars`, or `ATIF_SQL_QUERY_MAX_ROWS` and `ATIF_SQL_QUERY_MAX_CELL_CHARS`,
  stop the read after N rows and clip the middle of a longer cell around
  `...[N chars clipped]...`; `0` lifts one for a call, and a cell cap is at least 40.
  Output that was cut never has the shape of complete output. JSON becomes an object
  with `truncated` in place of the array, and the table and CSV end with a `truncated:`
  line. The exit code stays 0.
  `packages/atif-cli/src/atif_cli/app.py:435-473`, `packages/atif-cli/src/atif_cli/output.py:36-43`,
  `packages/atif-cli/src/atif_cli/output.py:186-195`, `packages/atif-cli/src/atif_cli/output.py:503-509`; tests
  `packages/atif-cli/tests/test_output_caps.py`.
- **A search that did not choose its sessions leaves automated audits out.** `find`,
  `search` and `sessions` exclude `turn_audit` sessions unless `--kind` says otherwise, and
  `find --session <id>` and `search --session-id <id>` search the named session whatever
  its kind. `search` leaves them out before it ranks: a passage of the text index carries
  its session's kind. `find` looks back 30 days unless `--since` is given.
  `packages/atif-cli/src/atif_cli/find.py:206-212`, `packages/atif-cli/src/atif_cli/sessions.py:378-382`,
  `packages/atif-cli/src/atif_cli/scope.py:17-20`.
- **Windows meet without overlap, and ties have one order.** `--since` is inclusive and
  `--until` exclusive, so two calls whose windows meet never return the same row twice.
  `find` orders hits by terms matched, then time, then session, step, surface, tool name,
  and snippet; `search` orders equal distances by session and step; `sessions` breaks
  ties by session id and corpus, so a cursor names one position.
  `packages/atif-cli/src/atif_cli/scope.py:9-13`, `packages/atif-cli/src/atif_cli/find.py:61-67`,
  `packages/atif-cli/src/atif_cli/app.py:3510-3512`, `packages/atif-cli/src/atif_cli/sessions.py:63-65`.
- **A step reference is one string everywhere:** `atif://<corpus>/<session>#<from>-<to>`.
  `sessions`, `find`, `search`, and `read` print it, and `read` takes it in place of a
  session id. `packages/atif-cli/src/atif_cli/read.py:144-149`, `packages/atif-cli/src/atif_cli/read.py:157-172`.

### Scheduling

- **Three cron lanes, two of which spend:** `materialize` every 10 minutes (an incremental
  pass, then `embed --limit 500` for each corpus, which bills under the Cohere
  provider and is free under the local one), `llm` once daily at 10:20 (`analyze --no-dry-run`), and `compact` nightly at
  03:40 (lake maintenance, then one timed vector scan per corpus, no model call).
  [The CLI reference](../reference/cli.md#cron) has the table of what each lane runs and
  how to keep the free lanes alone.
  `packages/atif-cli/src/atif_cli/cron.py:49-57`, `scripts/atif-sql-refresh.sh:626`.
- **`cron install` never writes a crontab:** it prints the block for a human to paste,
  after checking `crontab -l`. `packages/atif-cli/src/atif_cli/cron.py:445-477`.

## See also

- [module map](../architecture/module-map.md)
- [processes](../behavior/processes.md)
- [impact analysis](impact-analysis.md)
- [contract map](contract-map.md)
- [debugging guide](debugging-guide.md)
