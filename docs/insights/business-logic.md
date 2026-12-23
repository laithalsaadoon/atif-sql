# atif-sql · Business logic

This file indexes the domain rules `atif-sql` enforces: input validations, invariants the
code holds across a boundary, derived-value calculations, and the policy gates that decide
whether work runs at all.

**Scope.** Application-layer and domain-layer rules across the workspace members,
plus the SQL surface `atif-duck` registers into DuckDB. There is no database server, no
migration directory, and no HTTP surface in this repo, so there are no DDL constraints or
request-validation middlewares to survey; the DuckDB views and macros are the closest
thing to a "schema", and the rules encoded in their DDL are in scope and captured under
Calculations and Invariants. LLM-output schemas count as validations here, because the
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
| Production code imports nothing from harbor, litellm or `sqlglot` (the ATIF data classes and the validator are vendored in `packages/atif-converter/src/atif_converter/domain/atif/`) | Conversion | `packages/atif-converter/tests/test_dev_only_imports_guard.py`; the conversion itself is ours at `packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:1015` and `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:1020` | the `ast` guard fails the suite on any `harbor` or `litellm` import in any member's `src/` |
| A session must hold at least one record that makes a step or an action | Conversion | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:257-259`, `packages/atif-converter/src/atif_converter/application/emit_codex.py:175-177` | raise `EmptySessionError`; CLI exits 2 |
| The document the SDK consolidated must pass the validator of the official `atif` SDK, as `atif validate --strict` runs it: a finding at ERROR severity refuses the document, and a WARNING finding is kept with it | Conversion | `packages/atif-converter/src/atif_converter/application/v2_conversion.py:170-174`, `packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py:218`, `packages/atif-cli/src/atif_cli/converter_adapter.py:150-152` | `convert` prints the findings on stderr and exits 65 on an error; the materialize adapter raises `DocumentFindingsError`, so the session fails and nothing of that conversion is stored; a warning's rule is stored in `meta.json` under `atif_findings` |
| No source file may change, vanish, or appear between the one read that parses and fingerprints it and the end of the audit; the converter and the audit consume that one read's records, so each file is opened twice (read, then re-hash), parsed once, hashed twice | Conversion | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:5-8`, checked once after the documents are built at `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:273` and `packages/atif-converter/src/atif_converter/application/emit_codex.py:203`; the read is `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py` (`load_session`); tests `packages/atif-converter/tests/test_snapshot_and_drift.py` (`TestConvertRefusesOnMidConversionWrite`, `TestSinglePass`, over the ATIF v1 use cases, which read a session the same way) | raise `SourceMutatedDuringConversion`; the materialize pass records the session as failed and continues |
| A JSONL line that is not valid JSON is not a record; a line that parses to a non-object is kept for the converter, as harbor keeps it, and only the audit's record pairs drop it | Conversion | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:555-558`, `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:670` | invalid JSON: silent drop, DEBUG log (same policy as harbor) |
| An agent step and an assistant-record group pair up only when their tool ids intersect, or when BOTH sides carry no tool ids | Conversion | `packages/atif-converter/src/atif_converter/domain/enrichment.py:347-361`; test `packages/atif-converter/tests/test_enrichment.py:331` | refuse: attribution stops at that step, `enrichment_truncated_at_step` recorded, WARNING logged |
| A user step and a user text record pair up only while the record's harbor-derived text equals the step's message | Conversion | `packages/atif-converter/src/atif_converter/domain/enrichment.py:390-403`; test `packages/atif-converter/tests/test_enrichment.py:372` | refuse: same truncation marker, WARNING logged |
| A session materializes only once its newest source mtime is at least `quiesce_seconds` old (default 300 seconds of source silence, per session) | Corpus | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:85` and `packages/atif-corpus/src/atif_corpus/domain/sessions.py:268-269`; tests `packages/atif-corpus/tests/test_domain.py:45` (inclusive boundary) and `packages/atif-corpus/tests/test_domain.py:103` | deferred into `skipped_live`; revisited next pass |
| A source mtime in the FUTURE never satisfies the quiescence threshold | Corpus | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:107-115`; test `packages/atif-corpus/tests/test_domain.py:50` | stays skipped, plus a WARNING every pass once the mtime is more than `future_warn_seconds` (1 second) ahead, so the starvation is visible |
| `watermark.json` must parse as a mapping of path to int | Corpus | `packages/atif-corpus/src/atif_corpus/application/materialize.py:440-468` | degrade to empty (one full re-materialization pass), WARNING logged, never a refusal to sync |
| A scan finding zero sessions while the corpus holds materialized ones (with every source directory listed) is not a deletion | Corpus | `packages/atif-corpus/src/atif_corpus/application/materialize.py:182` and `packages/atif-corpus/src/atif_corpus/application/materialize.py:1713-1719`; test `packages/atif-corpus/tests/test_materialize.py:418` | raise `SuspiciousEmptyScanError`; nothing is marked source-removed |
| Only a genuine `FileNotFoundError` proves a source vanished; any other `OSError` means unreadable | Corpus | `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:120-132` and `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:269-278`; test `packages/atif-corpus/tests/test_materialize.py:1086` | session lands in `SourceScan.unreadable`, is never ghosted, and its watermark entries are retained |
| A `pipeline` added to the retry queue must be one of the contract names in `PIPELINE_NAMES` (the tuple the checkpoint module defines) | Analytics | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:96-98`, `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:37-44`; tests `packages/atif-analytics/tests/test_state.py:145` and `packages/atif-analytics/tests/test_state.py:150` | raise `ValueError` |
| Every LLM-output `confidence` is bounded to the closed interval 0.0 to 1.0 (dimensionless, per emitted row) | Analytics | `packages/atif-analytics/src/atif_analytics/domain/models.py:68-71`, `packages/atif-analytics/src/atif_analytics/domain/models.py:148-151`, `packages/atif-analytics/src/atif_analytics/domain/models.py:240-243`, `packages/atif-analytics/src/atif_analytics/domain/models.py:344-347` | pydantic `ValidationError` at `model_validate`, translated to `ProviderUnavailable` by the adapter (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1467-1475`); the unit goes to the retry queue |
| Every categorical LLM-output field is a closed `Literal` union, and free text is length-capped (goal 280 chars, rationale 200 chars, evidence 280 chars, summary 280 chars, a turn uuid 64 chars) | Analytics | `packages/atif-analytics/src/atif_analytics/domain/models.py:37`, `packages/atif-analytics/src/atif_analytics/domain/models.py:58-61`, `packages/atif-analytics/src/atif_analytics/domain/models.py:84-87`, `packages/atif-analytics/src/atif_analytics/domain/models.py:230-233`, `packages/atif-analytics/src/atif_analytics/domain/models.py:322-325`, `packages/atif-analytics/src/atif_analytics/domain/models.py:333-336` | same pydantic rejection path |
| A returned `turn_uuid` must be in the session's human-turn header uuid set (main-chain user steps a human wrote) | Analytics | `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:132-140` and `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:304-321`; tests `packages/atif-analytics/tests/test_perceived.py:167`, `packages/atif-analytics/tests/test_resource_guards.py:498` | row dropped with a WARNING; an EMPTY universe drops every row (fails closed) |
| A returned conflict pair's two uuids must BOTH be real `edges.jsonl` uuids for that session | Analytics | `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:288-315`; test `packages/atif-analytics/tests/test_resource_guards.py:471` | pair dropped; an unreadable universe drops every pair (fails closed) |
| An untrusted step body may not present itself as a turn header | Analytics | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:70-91`; tests `packages/atif-analytics/tests/test_resource_guards.py:442` and `packages/atif-analytics/tests/test_resource_guards.py:457` | coerce: `[uuid=` is rewritten to `(uuid=` case-insensitively, length preserved, before any header is built |
| A friction candidate is a human turn (a main-chain user step whose author is `human`) with a uuid, 1 to `friction_max_chars` characters (default 300, per message); hook feedback, task notifications, retry nudges and image metadata never qualify | Analytics | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:127-145`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:290-292`; test `packages/atif-analytics/tests/test_friction_tiers.py:98` | filtered out at the candidate boundary; no LLM call is ever made for it |
| `ATIF_SQL_LLM_HOST`, the host that receives `analyze`'s model calls and bills them, must be `bedrock` (the default), `openai`, `anthropic`, or `google` | Models | `packages/atif-models/src/atif_models/domain/registry.py:45`, `packages/atif-models/src/atif_models/infrastructure/settings.py:54-56`; test `packages/atif-models/tests/test_settings.py:161` | pydantic `ValidationError` at settings load, on `llm_host` alone: the family and model validators pass when the host itself failed |
| `ATIF_SQL_LLM_FAMILY`, when set, must name a family the host serves: `bedrock` serves `openai` and `anthropic`, and each vendor's API serves that vendor's family. Unset, the family follows the host (`openai` on `bedrock`) | Models | `packages/atif-models/src/atif_models/infrastructure/settings.py:68-85`, `packages/atif-models/src/atif_models/infrastructure/settings.py:168-169`, `packages/atif-models/src/atif_models/domain/registry.py:73-78`; tests `packages/atif-models/tests/test_settings.py:196` and `packages/atif-models/tests/test_settings.py:121` | raise `ValueError` at settings load, naming the hosts that serve the family: a startup refusal instead of a rejected request on every call |
| A stage's `ATIF_SQL_LLM_MODEL_<STAGE>` value, when set and not empty, must be a model name the registry knows, served by the configured host, or `host:name` with a host that serves it. An empty value is the stage's size alias | Models | `packages/atif-models/src/atif_models/infrastructure/settings.py:133-157`, `packages/atif-models/src/atif_models/domain/registry.py:510-537`; tests `packages/atif-models/tests/test_settings.py:270`, `packages/atif-models/tests/test_settings.py:390`, `packages/atif-models/tests/test_settings.py:282` | raise `ValueError` at settings load, listing the known names, the hosts, or the hosts that serve the model |
| `size_for` accepts only a pipeline with an `llm_size_<pipeline>` field | Models | `packages/atif-models/src/atif_models/infrastructure/settings.py:176-186`; test `packages/atif-models/tests/test_settings.py:237` | raise `KeyError` |
| Each of the nine schemas a pipeline asks for must reach the host in the form that vendor's strict structured output documents: closed objects with every property required for GPT, closed objects with no numeric or length bound for Claude, and the whole schema with its `$defs` for Gemini. The adapter sends pydantic's own JSON schema and pydantic-ai's model class for the host rewrites it | Models | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:409-422`; tests `packages/atif-analytics/tests/test_wire_schemas.py:138`, `packages/atif-analytics/tests/test_wire_schemas.py:153`, `packages/atif-analytics/tests/test_wire_schemas.py:174`, `packages/atif-analytics/tests/test_wire_schemas.py:182` | the suite fails: the tests read the rewritten schema off a mock transport and send nothing, so a schema that grows a shape a host does not take (an open `dict[str, X]` mapping, for one) is caught there |
| A response whose finish reason is `content_filter` is a decline. pydantic-ai gives that reason to a GPT refusal item or content-filter stop, to Claude's `stop_reason` of `refusal`, and to Gemini's `SAFETY`, `PROHIBITED_CONTENT`, or blocked prompt | Models | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1440-1445`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:504`, `packages/atif-models/tests/test_pydantic_ai_provider.py:510`, `packages/atif-models/tests/test_provider_wire.py:875` | raise `RefusalError` carrying the host's own reason and none of the model's words (terminal, never retried) |
| A finish reason of `length` gets exactly ONE retry, at the next lower reasoning effort on the `EFFORT_DEGRADE` ladder (`max`, `xhigh`, `high`, `medium`, `low`) that changes the request the host receives, inside the limiter slot the first attempt took. Two efforts can reach a Gemini model as one thinking level, so the retry steps past an effort that would repeat the request | Models | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:196-201`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1224-1243`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1249-1259`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1446-1452`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:527`, `packages/atif-models/tests/test_pydantic_ai_provider.py:549`, `packages/atif-models/tests/test_pydantic_ai_provider.py:557`, `packages/atif-models/tests/test_pydantic_ai_provider.py:569`, `packages/atif-models/tests/test_pydantic_ai_provider.py:587`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1375`, `packages/atif-models/tests/test_provider_wire.py:902`, `packages/atif-models/tests/test_provider_wire.py:2225` | raise `ProviderUnavailable` when still truncated, when already at the floor (`low` or `none`), or when no lower effort changes the request; the unit goes to the retry queue |
| A response must finish at `stop` or state no finish reason, and its text parts, joined with any thinking part skipped, must be a non-empty string that parses as JSON and validates against the schema | Models | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1453-1475`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:483`, `packages/atif-models/tests/test_pydantic_ai_provider.py:646`, `packages/atif-models/tests/test_pydantic_ai_provider.py:653`, `packages/atif-models/tests/test_pydantic_ai_provider.py:660`, `packages/atif-models/tests/test_pydantic_ai_provider.py:665`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1425` | raise `ProviderUnavailable`; a schema failure names the field and the error type, and the message carries no response text |
| A string enum value that differs from one declared member only in letter case is that member. The fold runs on the parsed answer of whichever host sent it; the case variance it absorbs is the one the structured outputs guide from Anthropic documents for Claude | Models | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:441-468`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1465-1466`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:682`, `packages/atif-models/tests/test_pydantic_ai_provider.py:686`, `packages/atif-models/tests/test_pydantic_ai_provider.py:692`, `packages/atif-models/tests/test_pydantic_ai_provider.py:697` | coerce: folded onto the declared spelling before `model_validate`; a value matching no member, or more than one, passes through for pydantic to reject |
| A named configuration error ends the run: an authentication or permission failure, a model the host does not have, a feature the model lacks, a used-up quota, or AWS credentials or an AWS configuration that do not resolve. So does a client that cannot be built: a missing key or SDK, a key with whitespace at an end, a Region that is not a Region code, an endpoint an SDK refuses, a header from the environment the client would still send. Any other rejected request, such as a prompt over the model's context window, is `ProviderUnavailable`: it belongs to that one unit, which goes to the retry queue with the attempt counted, and the run carries on. A rejection the host gives no category is the subclass `RequestRejected`, which the pipelines count (Invariants, Analytics) | Models | `packages/atif-models/src/atif_models/domain/ports.py:92-111`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1340-1367`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1294-1338`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1038-1049`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:471-537`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1178-1206`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:939-951`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:885`, `packages/atif-models/tests/test_pydantic_ai_provider.py:995`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1054`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1075`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1136`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1048`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1320`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1332` | raise `ProviderMisconfigured` with the host and a hint that says what to change and holds no credential value; what the pipelines do with it is under Invariants, Analytics |
| A store's stamped `(model, dim)` must match the active embedder before any vector is read or appended | Embeddings | `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:43-85`, `packages/atif-embed/src/atif_embed/application/embed.py:198-208`; tests `packages/atif-embed/tests/test_embed_use_case.py:196`, `packages/atif-embed/tests/test_lance_store.py:724` and `packages/atif-embed/tests/test_lance_store.py:733` | raise `EmbeddingProviderMismatch` (`terminal = True`); `query`/`search` exit 65, `embed` exits 78 |
| A text over the selected provider's character cap (its `max_chars` row value, per embeddable text) cannot be embedded whole: 50,000 characters under `gemma`, `cohere`, and `cohere-api`, and 24,000 under `openai` and `google`, whose vendors document a limit of 8,192 tokens a text | Embeddings | `packages/atif-embed/src/atif_embed/domain/text_stamp.py:39`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:47-51`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:74-76`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:107-113`, `packages/atif-embed/src/atif_embed/application/embed.py:194-196`; tests `packages/atif-embed/tests/test_embed_use_case.py:478`, `packages/atif-embed/tests/test_embed_use_case.py:496`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:562`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:585` | coerce: sent head-only, and the row stamps `truncated = true` against the cap of the provider that embedded it, so the search miss is attributable |
| A real `embed` run under a vendor API provider (`openai`, `google`, `cohere-api`) needs that provider's client library installed and one of its key variables set, to a value with no whitespace at either end. All of that is checked, without a call, before the lance extension download, the corpus read, or any store write; a dry run checks neither | Embeddings | `packages/atif-embed/src/atif_embed/infrastructure/providers.py:64-96`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:243-258`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:192-203`, `packages/atif-embed/src/atif_embed/application/embed.py:123-127`; tests `packages/atif-embed/tests/test_pydantic_ai_embedder.py:1660`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:1673`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:1704` | raise `EmbeddingProviderNotInstalled` for the library or `EmbeddingProviderMisconfigured` for the key (both `terminal = True`), with a hint that names the extra or the variables |
| A vendor API that rejects the key or has no model of the configured name ends the run. So does a call that ends with three or more texts refused one at a time, no request answered since the embedder was built, and no request of the call lost to a transient failure or a used-up quota. One or two refused texts cost their own rows. A request refused for another reason is sent again in halves until the text at fault is alone | Embeddings | `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:770-800`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:831-840`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:883-895`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:979-1054`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1181-1197`, `packages/atif-embed/src/atif_embed/domain/errors.py:101-111`; tests `packages/atif-embed/tests/test_pydantic_ai_embedder.py:778`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:820`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:835`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:856`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:871`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:894`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:1090`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:1743` | raise `EmbeddingProviderMisconfigured` (`terminal = True`) instead of filling the slots with `None`; the message keeps the HTTP status of a rejected key and none of the vendor's body |
| Every macro parameter name must have an `ARG_EXEMPLARS` entry | SQL surface | `packages/atif-duck/src/atif_duck/domain/examples.py:68-94`, `packages/atif-duck/src/atif_duck/domain/examples.py:281-291`; test `packages/atif-duck/tests/test_examples.py:363` | `build_examples()` raises; the drift test fails with it |
| Every catalog object must yield a runnable example or carry a documented `EXCLUSIONS` entry | SQL surface | `packages/atif-duck/src/atif_duck/domain/examples.py:128-133`; test `packages/atif-duck/tests/test_examples.py:335` | drift test fails |
| A materialized session dir with no `meta.json` is incomplete | SQL surface | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:538-543`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:617-622`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:375-380`; test `packages/atif-duck/tests/test_duck_views.py:767` | excluded from every view, plus one WARNING per skipped dir so the exclusion is observable |
| A real `embed` run needs an explicit scope: `--limit N` or `--all` | CLI | `packages/atif-cli/src/atif_cli/app.py:3468-3479` | exit 64 with the hint naming both flags and `--dry-run` |
| `search --mode dense` against an empty embeddings store is not a zero-result query | CLI | `packages/atif-cli/src/atif_cli/app.py:4003-4031` | exit 2 with a hint that names the free preview, `atif-sql embed --all --dry-run`, and says the run is paid |
| `query` runs a statement only when its kind is on an allowlist (`SELECT`, `EXPLAIN`, `SET`, and in-memory DDL and DML). `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE`, `EXECUTE`, any `PRAGMA`, a `PIVOT` with no `IN` list, and a kind the list does not name are refused before anything in the batch executes | CLI | `packages/atif-cli/src/atif_cli/app.py:569-610`, `packages/atif-cli/src/atif_cli/app.py:618-639`, `packages/atif-cli/src/atif_cli/app.py:2442-2446`; tests `packages/atif-cli/tests/test_app.py:747`, `packages/atif-cli/tests/test_app.py:761`, `packages/atif-cli/tests/test_app.py:782` | exit 70, kind `sandbox_refused`, naming the kinds |
| `query`, `search`, `analyze`, `read`, `find`, `sessions`, and `describe` do not run as uid 0 unless `ATIF_SQL_ALLOW_ROOT=1`, because root ignores the 0444 file modes that protect the corpus from caller SQL | CLI | `packages/atif-cli/src/atif_cli/app.py:538-566`, called at `packages/atif-cli/src/atif_cli/app.py:2360`, `packages/atif-cli/src/atif_cli/app.py:2824`, `packages/atif-cli/src/atif_cli/app.py:3069`, and `packages/atif-cli/src/atif_cli/app.py:3891`; test `packages/atif-cli/tests/test_app.py:853` | exit 77, kind `root_refused`; with the override a WARNING is logged |
| `--since` and `--until` take a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or timestamp (UTC unless it carries an offset), or `all`; `--until` must be after `--since`; the instant must fall in the years 1 to 9999. `sessions`, `find`, and `search` parse them with one function | CLI | `packages/atif-cli/src/atif_cli/scope.py:58-105`; tests `packages/atif-cli/tests/test_scope.py` | exit 64, kind `invalid_input`, naming the flag |
| `--kind` takes `interactive`, `one_shot_job`, `turn_audit`, several separated by commas, or `all`; the names are the values of `session_outcomes.kind`, declared once | CLI | `packages/atif-cli/src/atif_cli/scope.py:127-148`, `packages/atif-duck/src/atif_duck/domain/authorship.py:69` | exit 64, naming the accepted values |
| A session argument is a full id or a prefix that exactly one session id starts with; a full id wins over longer ids that start with it | CLI | `packages/atif-cli/src/atif_cli/read.py:688-714` | exit 65 `session_not_found` when nothing matches; exit 64 `ambiguous_session`, listing up to five candidates, when more than one does |
| `read --around N` and `read --uuid U` must name a step of the session | CLI | `packages/atif-cli/src/atif_cli/read.py:935-957` | exit 65, kind `step_not_found` |
| `sessions --limit` is between 1 and 500 | CLI | `packages/atif-cli/src/atif_cli/sessions.py:50-54`, `packages/atif-cli/src/atif_cli/sessions.py:385-388` | exit 64 |

Notes on two rows above. The wire schema is a *rewriting* step rather than a rejecting
one: the adapter asks for the host's native structured output in strict mode and hands
pydantic-ai the schema as pydantic emits it
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:409-422`),
and the pydantic-ai model class for the host rewrites it. For GPT every object is closed
with `additionalProperties: false` and every property is listed in `required`. For Claude
every object is closed, and `minimum`, `maximum`, `minLength`, and `maxLength` move into
the field descriptions, because the Claude 5.5 models reject them. Gemini receives the
schema whole as `responseJsonSchema`
(`packages/atif-models/tests/test_provider_wire.py:605`,
`packages/atif-models/tests/test_provider_wire.py:662`,
`packages/atif-models/tests/test_provider_wire.py:672`). Those tests read the request
off a mock transport. A structured-output call in the GPT and the Claude form was
answered on Amazon Bedrock, for the models the comment at
`packages/atif-models/src/atif_models/domain/registry.py:392-403` lists. No call to the
Gemini API has been made from this project, so that Gemini accepts the schema rests on
Google's documentation and pydantic-ai's profile for the model. Second: the host's
structured-output contract and pydantic are two gates in series: the wire schema
constrains shape, and `model_validate` re-applies the `ge`/`le` bounds the host may not
have enforced
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1465-1475`,
pinned by `packages/atif-models/tests/test_pydantic_ai_provider.py:669`). For Claude
those bounds are not on the wire, so pydantic is the gate that enforces them.

## Invariants

### Conversion

| Invariant | Citation |
| --- | --- |
| The `FidelityGap` members are the typed list of what the Claude Code conversion loses. Six are inherited from harbor's converter, which this one ports and is held to parity with; three aren't: `model_call_records_unread` names a `*.jsonl.record` file beside the session that neither converter reads, `call_started_records_unread` the `call-started` records of a session a host started as a named agent, and `wire_tool_inputs_unread` an assistant record whose `wireToolInputs` holds another input than its `tool_use` block. In an ATIF v1 trajectory `parent_chain_flattened` is structural and observed on every session, and the rest are session-conditional. The ATIF v2 use case, whose document the corpus stores, reports only `non_message_records_dropped` and the three that aren't inherited: a v2 document has a place for the parent chain, subagents, record ids, compaction summaries, and the cache split | `packages/atif-converter/src/atif_converter/domain/fidelity.py:92-173`; `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:80` (structural set) and `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:209-215` (conditional set); `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:166-174` (the ATIF v2 set); test `packages/atif-converter/tests/test_convert_and_audit.py:168` |
| The `CodexFidelityGap` members are the same list for Codex, every value prefixed `codex_` so one `gaps_observed` array carries both agents' gaps. A forked sub-agent's rollout opens with a copy of its parent's turns; those records become no step, stay in `edges.jsonl` and `record_counts`, and are reported as `codex_inherited_history_dropped`. A rollout whose images Codex kept in its own image store holds a stand-in picture for each, and the ATIF v2 use case reports it as `codex_images_stored_outside_rollout` | `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:93-192`, `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:260-281` |
| Only `RecordType.USER` and `RecordType.ASSISTANT` are convertible; of the other record types, the ones `session_events` keeps are captured and the rest are dropped. In an ATIF v2 document a `system` record of subtype `compact_boundary` or `api_error` is a step too: it counts as converted, once, and keeps its `session_events` row | `packages/atif-converter/src/atif_converter/domain/fidelity.py:89`, `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:152-163`; test `packages/atif-converter/tests/test_convert_and_audit.py:134` |
| `LossReport.records_total` equals the `edges.jsonl` line count for any session, because the census and the edges emitter read one snapshot | `packages/atif-converter/src/atif_converter/domain/fidelity.py:197-201`, `packages/atif-converter/src/atif_converter/infrastructure/census.py:61-71`, `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:260-263`; test `packages/atif-converter/tests/test_snapshot_and_drift.py:134` |
| `records_converted` counts raw user/assistant RECORDS, not ATIF steps; one step holds every assistant record of one response (`message.id`), so the two numbers differ by design | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:152-161`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:201-205` |
| `subagent_files_convertible` equals `subagent_files_found`: our converter discovers every side file itself, workflow-nested ones included, so nothing found is unconvertible; the retired `workflow_subagents_missed` value is never emitted | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:177-186`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:231-234`; test `packages/atif-converter/tests/test_convert_and_audit.py:140` |
| A truncation marker or a non-zero leftover count means enrichment attribution was REFUSED, never guessed | `packages/atif-converter/src/atif_converter/domain/enrichment.py:58-74`, `packages/atif-converter/src/atif_converter/domain/enrichment.py:423-443`; tests `packages/atif-converter/tests/test_enrichment.py:272`, `packages/atif-converter/tests/test_enrichment.py:287`, `packages/atif-converter/tests/test_enrichment.py:302` |
| Side-files are read in place, each keyed by its path under the side directory joined with `__` (a leading `subagents` part dropped), the flat name harbor's staging gave it; when two flatten to one name, the first in sorted `rglob` order wins | `packages/atif-converter/src/atif_converter/infrastructure/claude_code_converter.py:46-69` |
| `edges.jsonl` line order is `(ts, uuid)` with missing values sorting first as empty strings, and the key order is contract-fixed | `packages/atif-converter/src/atif_converter/domain/edges.py:22-32`, `packages/atif-converter/src/atif_converter/domain/edges.py:82-97`; tests `packages/atif-converter/tests/test_edges.py:47` and `packages/atif-converter/tests/test_edges.py:81` |

### Corpus

| Invariant | Citation |
| --- | --- |
| A reader never observes a torn artifact SET: all the artifacts are written into `<corpus_root>/.staging/` and the whole directory is swapped in by rename | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:145-184`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:662-667`; tests `packages/atif-corpus/tests/test_atomic.py:85`, `packages/atif-corpus/tests/test_materialize.py:473` |
| `meta.json` is written LAST inside the staging directory, and it is the marker `atif-duck` gates every reader on | `packages/atif-corpus/src/atif_corpus/application/materialize.py:748-777`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:617-622`; test `packages/atif-duck/tests/test_duck_views.py:767` |
| Persistence order matches write order: each artifact is fsynced before the rename that publishes it, and the parent directory after | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:72-103`, `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:51-69`; tests `packages/atif-corpus/tests/test_atomic.py:131`, `packages/atif-corpus/tests/test_atomic.py:149`, `packages/atif-corpus/tests/test_atomic.py:194` |
| A kill inside the swap window leaves the session dir MISSING rather than torn, and the next pass force-replans it | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:160-169`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1066-1104`; tests `packages/atif-corpus/tests/test_materialize.py:1058`, `packages/atif-corpus/tests/test_domain.py:388` |
| Only sessions that materialized successfully (or converted to nothing) advance their watermark entries, so a failed session stays stale and is retried | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1362-1409`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1833-1836`; test `packages/atif-corpus/tests/test_materialize.py:460` |
| A VANISHED source path keeps its watermark entry unless the owning session succeeded this pass or left the scan entirely; the retained entry IS the staleness signal | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1393-1404`; tests `packages/atif-corpus/tests/test_materialize.py:256` and `packages/atif-corpus/tests/test_materialize.py:292` |
| `owns_path` is the single definition of a session's watermark scope, so staleness and retention can never disagree about which entries belong to a session | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:140`; tests `packages/atif-corpus/tests/test_domain.py:196`, `packages/atif-corpus/tests/test_domain.py:207`, `packages/atif-corpus/tests/test_domain.py:212` |
| Only an exactly equal `mtime_ns` counts as unchanged; an mtime that moved BACKWARDS is `modified` | `packages/atif-corpus/src/atif_corpus/domain/watermark.py:61-76`; test `packages/atif-corpus/tests/test_domain.py:91` |
| A staging entry is removed only when EVERY pid its name carries is proven gone; only `ProcessLookupError` proves that | `packages/atif-corpus/src/atif_corpus/application/materialize.py:993-1063`; tests `packages/atif-corpus/tests/test_materialize.py:556`, `packages/atif-corpus/tests/test_materialize.py:584`, `packages/atif-corpus/tests/test_materialize.py:608` |
| One broken transcript never aborts a corpus sync: the port may raise anything, and the pass records the failure and continues | `packages/atif-corpus/src/atif_corpus/domain/ports.py:115-121`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:841-846`; test `packages/atif-corpus/tests/test_materialize.py:443` |
| The domain reads no clock: `now_ns` is always passed in, so identical inputs always yield an identical plan | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:18-21`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:106-112`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1677`; test `packages/atif-corpus/tests/test_domain.py:150` |
| Every plan partition is sorted by session id, so the same scan yields the same work order, log output, and failure ordering | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:122-124`, `packages/atif-corpus/src/atif_corpus/domain/sessions.py:261`; test `packages/atif-corpus/tests/test_domain.py:150` |
| The corpus root `~/.claude` maps to the reserved slug `default` and `~/.codex/sessions` to `codex`; every other root is `<sanitized-dirname>-<8 hex of sha256 of the resolved path>` | `packages/atif-corpus/src/atif_corpus/domain/slug.py:32`, `packages/atif-corpus/src/atif_corpus/domain/slug.py:40`, `packages/atif-corpus/src/atif_corpus/domain/slug.py:65-72`; tests `packages/atif-corpus/tests/test_slug.py:25`, `packages/atif-corpus/tests/test_slug.py:30`, `packages/atif-corpus/tests/test_slug.py:44`, `packages/atif-corpus/tests/test_slug.py:52` |
| The per-session artifact filenames and the watermark filename are fixed by the contract | `packages/atif-corpus/src/atif_corpus/domain/layout.py:18-32`; test `packages/atif-corpus/tests/test_domain.py:417` |

### Analytics

| Invariant | Citation |
| --- | --- |
| The retry queue is the SINGLE re-admission gate for a failed unit: a live entry blocks dispatch until `drain` says it is due, because a failed unit is never checkpointed and would otherwise be re-admitted fresh every run forever | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:176-193`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:171-179`; tests `packages/atif-analytics/tests/test_state.py:124`, `packages/atif-analytics/tests/test_perceived.py:237` |
| A FAILED unit is not checkpointed; a REFUSED unit is (terminal), and its refusal is durable: an in-band sentinel row for session-keyed `classify`, a `analytics/refusals` sidecar row for the uuid-keyed pipelines | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:254-277`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:383-421`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:286-297`; test `packages/atif-analytics/tests/test_perceived.py:258` |
| A unit whose call raised `ProviderMisconfigured` (the host rejects the request for a reason no retry can fix) is neither checkpointed nor queued for retry. It is left out of the dispatch result as a unit that was never sent is, dispatch stops after the batch that drew the rejection, the other units of that dispatch are written and stamped, and then the error is raised: `run_analyze` starts no later stage, and the next run sends the rejected units again. Each stage also keeps a `RejectionWatch`. When three or more of its units are rejected with no named cause, no unit of the stage was answered, and none failed another way, the stage ends the run with the same error, and those units, unlike the held-back ones, are queued for retry with the attempt counted. One or two such units are queued and the run carries on | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:321-322`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:328-375`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`, `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:244`, `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:313-317`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:155-166`, `packages/atif-analytics/tests/test_rejected_unit.py:284`, `packages/atif-analytics/tests/test_rejected_unit.py:268`; tests `packages/atif-analytics/tests/test_misconfigured_host.py:121`, `packages/atif-analytics/tests/test_misconfigured_host.py:140`, `packages/atif-analytics/tests/test_misconfigured_host.py:391`, `packages/atif-analytics/tests/test_misconfigured_host.py:397`, `packages/atif-analytics/tests/test_misconfigured_host.py:421`, `packages/atif-analytics/tests/test_misconfigured_host.py:469` |
| Nothing is stamped (no checkpoint, no cache row, no retry entry) for a unit that was never dispatched | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:282-325`, `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:253-274`; test `packages/atif-analytics/tests/test_perceived.py:286` |
| Budget overshoot is bounded by `BUDGET_CHECK_BATCH` units (8, per dispatch batch) on the priciest watched model, and does not scale with the session ceiling or the write chunk size | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:129-136`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:169-175`; test `packages/atif-analytics/tests/test_resource_guards.py:265` (parametrized over classify and conflicts) |
| A checkpoint skip requires BOTH `last_ts` and `last_mtime` to be non-advancing; either bound moving forward re-admits the session | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:139-179`; tests `packages/atif-analytics/tests/test_state.py:48` and `packages/atif-analytics/tests/test_state.py:57` |
| `state.db` is corpus-scoped at `<corpus_root>/analytics/state.db`, so one corpus's completions can never skip another's re-scoring | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:23-24` |
| Sidechain steps are excluded from the session transcript that classify, conflicts, and perceived read, and friction takes candidates from the main chain only, because those prompts are calibrated on transcripts with no subagent content. Narrate and review read subagents, each as a stream of its own (see Narration and review) | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:31-33`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:304-306`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:360`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:290-292`; test `packages/atif-analytics/tests/test_transcript.py:91` |
| A compact-summary step is synthetic text: its author is `harness`, so it never counts toward a human-AI pair and renders under the `harness` label | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:187-195`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:340-342`; test `packages/atif-analytics/tests/test_transcript.py:137` |
| Only `render_session_text` writes a real `[uuid=` header; every body is escaped first | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:43-48`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:342-344`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:379-383`; test `packages/atif-analytics/tests/test_resource_guards.py:442` |
| Every LLM prompt fences its transcript or message in a `<transcript id="...">` or `<message id="...">` tag pair whose id is the first 8 hex digits of the content's sha256, with the one-line request after the fence, so a body cannot close its own fence and a rerun sends the same bytes | `packages/atif-analytics/src/atif_analytics/application/prompts.py:1076-1100`; tests `packages/atif-analytics/tests/test_prompts.py:125`, `packages/atif-analytics/tests/test_prompts.py:132`, `packages/atif-analytics/tests/test_prompts.py:137`, `packages/atif-analytics/tests/test_prompts.py:146` |
| Who wrote a user step is a prefix match over `AUTHOR_PREFIX_RULES` after stripping leading space, tab, CR and LF, first rule wins, with a compaction summary always `harness`. A step whose text reads as `human` is still machine-written when its Claude Code record said so: an `origin` of `task-notification` is `task_notification`, any other origin but `human` is `harness`, and so is an `is_meta` record unless it opens with the line Claude Code starts a person's mid-turn message with (`HUMAN_META_PREFIXES`), which stays `human`. A step with neither mark (every Codex step, and a session converted before converter schema 14) is decided by its text alone. The SQL (`step_author`, `user_steps.author`) and the Python twin in atif-analytics must agree | `packages/atif-duck/src/atif_duck/domain/authorship.py:83`, `packages/atif-duck/src/atif_duck/domain/authorship.py:226-255`, `packages/atif-analytics/src/atif_analytics/domain/authorship.py:146-189`; tests `packages/atif-duck/tests/test_authorship_twin_pin.py:77`, `packages/atif-cli/tests/test_authorship_parity.py:66`, `packages/atif-cli/tests/test_authorship_parity.py:101`, `packages/atif-duck/tests/test_authorship.py:348` |
| Only `author = 'human'` is a person speaking, and every reader holds to it: `human_turns` is the `user_steps` rows with that author, the judgment stages take a turn as the user's only when `is_human_turn` says so, `session_briefs.first_ask` is the first human turn, and a narration window labels every other user-role line with its machine source | `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:165-168`, `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:194-206`, `packages/atif-analytics/src/atif_analytics/domain/transcript.py:290-292`, `packages/atif-analytics/src/atif_analytics/domain/narration.py:343-363` |
| classify and conflicts admit only `interactive` sessions: a `turn_audit` (opens on an audit prompt) or `one_shot_job` (at most one human turn) is checkpointed as skipped without a call | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:164-188`, `packages/atif-analytics/src/atif_analytics/domain/authorship.py:197` |
| The `source` column vocabulary `regex` / `sql` / `llm` / `refused` names the row's PROVENANCE TIER, not the engine that computed it, and downstream views bind to those literals | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:34-38`, `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:93-96` |
| Two friction stamp rules matching one uuid resolve by higher confidence, ties keeping the first stamp, with rules applied in the fixed order 1 to 3 | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:152-165` |

### Narration and review

Both stages run only when `analyze` is given `--narrate` or `--review`
(`packages/atif-analytics/src/atif_analytics/application/analyze.py:62-84`), and review runs after narrate.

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
| One corpus holds one agent. Materialize reads `meta.agent` before it marks or writes anything, and a pass aimed at the other agent's corpus is refused with nothing touched | `packages/atif-corpus/src/atif_corpus/application/materialize.py:195-201`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1704-1707`; the CLI exits 78 at `packages/atif-cli/src/atif_cli/app.py:1245-1257` |
| Sessions owed to the lake are recorded in `<corpus>/sink_pending.json` before anything publishes them. A lake write that fails, or a pass that is killed, leaves them there, and the next pass hands them over again whether or not their source changed; a failed lake write never fails the pass | `packages/atif-corpus/src/atif_corpus/application/materialize.py:374-390`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:400-408` |
| `lake verify` compares, table by table, each session's row count and content hash in the lake with those of its artifacts. A difference exits 65 (`lake_mismatch`), and no usable lake exits 78 (`lake_unavailable`) | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1357-1378`, `packages/atif-cli/src/atif_cli/lake.py:401-409`, `packages/atif-cli/src/atif_cli/lake.py:391-392` |
| `corpus slim` deletes a corpus's per-session parquet only after `lake verify`, staging every session from its stored document and ignoring the parquet, comes back clean; otherwise the parquet stays | `packages/atif-cli/src/atif_cli/corpus.py:301-322`, `packages/atif-cli/src/atif_cli/corpus.py:443-449` |
| `analyze` reads a session from the lake only when its `session_meta` row carries the `materialized_at` and `source_mtime_ns` its `meta.json` carries; any other session is staged from its stored document, so a lagging lake never hands a stage an older transcript | `packages/atif-cli/src/atif_cli/lake_sessions.py:100-113` |

### Models and embeddings

| Invariant | Citation |
| --- | --- |
| The registry is the one module where the id a host takes for a chat model is written down. It holds three tables: `MODELS` (what is true of a model on every host, by the model's own name), `HOST_MODEL_IDS` (the id each of the four hosts takes for each model it serves), and `SIZE_ALIASES`, which is total over family times size (three families, four sizes). A setting that names a model (`llm_model_<pipeline>`) holds a name the registry resolves | `packages/atif-models/src/atif_models/domain/registry.py:5-17`, `packages/atif-models/src/atif_models/domain/registry.py:388`, `packages/atif-models/src/atif_models/domain/registry.py:391-447`, `packages/atif-models/src/atif_models/domain/registry.py:455-468`; tests `packages/atif-models/tests/test_registry.py:186`, `packages/atif-models/tests/test_registry.py:82`, `packages/atif-models/tests/test_registry.py:86` |
| A size is one class of model in every family: `small` is `gpt-6-luna`, `claude-haiku-5-5`, and `gemini-3.5-flash-lite`; `medium` is `gpt-6.1-terra`, `claude-sonnet-5-6`, and `gemini-4-hydrogen`; `large` is `gpt-6.2-sol`, `claude-opus-5-6`, and `gemini-4-neon`; `xlarge` is `gpt-6.3-astra`, `claude-fable-5-2`, and `gemini-4-carbon`. Within a family a larger size costs more. `gpt-6.1-sol`, `gpt-6-astra`, `claude-sonnet-5-5`, and `claude-opus-5-5` sit behind no alias and are reachable by name | `packages/atif-models/src/atif_models/domain/registry.py:449-468`; tests `packages/atif-models/tests/test_registry.py:193`, `packages/atif-models/tests/test_registry.py:222`, `packages/atif-models/tests/test_registry.py:272` |
| The registry records one set of prices and limits per model, whichever host serves it (where two hosts state different output limits, the lower one). `bedrock` serves the twelve `openai` and `anthropic` models under global inference-profile ids, and each vendor's API serves that vendor's models under the model's own name | `packages/atif-models/src/atif_models/domain/registry.py:471-483`, `packages/atif-models/src/atif_models/domain/registry.py:103-104`, `packages/atif-models/src/atif_models/domain/registry.py:404-446`; tests `packages/atif-models/tests/test_registry.py:375`, `packages/atif-models/tests/test_registry.py:118`, `packages/atif-models/tests/test_registry.py:123`, `packages/atif-models/tests/test_registry.py:131`, `packages/atif-models/tests/test_registry.py:90` |
| `usage` is a member of the `LlmStructuredProvider` port: the cost ceiling prices a run from it, and an object without it is not the port | `packages/atif-models/src/atif_models/domain/ports.py:192-199`; tests `packages/atif-models/tests/test_models_ports.py:55` and `packages/atif-models/tests/test_models_ports.py:34` |
| Building a provider builds no client, reads no credential, and reaches no network, so a dry run can hold one. The pydantic-ai model and the client under it are built on the first call, in the event loop that makes the call, and built again when a later call arrives on another loop. The adapter's module and pydantic-ai are imported when a provider is built, and a host's SDK when that host's model is built | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1140-1144`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1178-1206`, `packages/atif-models/src/atif_models/infrastructure/providers.py:20-35`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:305`, `packages/atif-models/tests/test_pydantic_ai_provider.py:1403`, `packages/atif-models/tests/test_lazy_imports.py:64`, `packages/atif-models/tests/test_lazy_imports.py:102`, `packages/atif-models/tests/test_lazy_imports.py:121` |
| `estimate_cost` returns `None`, never `0.0`, when either rate is unknown; callers must render "pricing unavailable" | `packages/atif-models/src/atif_models/domain/registry.py:592-599`; tests `packages/atif-models/tests/test_registry.py:457` and `packages/atif-models/tests/test_registry.py:460` |
| Usage is accumulated BEFORE the finish-reason gate, because a truncated or refused call still billed tokens | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1434-1439`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:734`, `packages/atif-models/tests/test_pydantic_ai_provider.py:741`, `packages/atif-models/tests/test_pydantic_ai_provider.py:748` |
| Retries of a model request have one owner, the adapter's tenacity policy: the set it retries is pydantic-ai's `TRANSIENT_MODEL_ERRORS`, whose five class names a test pins so that a library release that changes the set fails the suite, and on the `bedrock` host also a response that names one of the eight `BEDROCK_RETRY_CODES` (HTTP 424 with no code counts as `ModelErrorException`) and a connection, timeout or throttling error from the AWS SDK while it finds or refreshes credentials. The retries of each host's SDK are off (`max_retries=0` on the clients the adapter builds, and in the request settings for Gemini, whose client pydantic-ai builds), so attempts do not multiply. `BEDROCK_RETRY_CODES` is the twin of `RETRY_CODES` in atif-embed's Cohere on Amazon Bedrock adapter, and each suite pins its set against the same literal | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1276-1282`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1052-1070`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:210-221`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:376-380`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:833-850`, `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:61-72`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:796`, `packages/atif-models/tests/test_pydantic_ai_provider.py:421`, `packages/atif-models/tests/test_pydantic_ai_provider.py:430`, `packages/atif-models/tests/test_provider_wire.py:924`, `packages/atif-embed/tests/test_cohere_bedrock.py:446` |
| Every embeddings row stamps `model`, `dim`, `text_hash`, and `truncated`, so a re-conversion that changes a step's text is detectable under the same uuid | `packages/atif-embed/src/atif_embed/domain/text_stamp.py:7-20`, `packages/atif-embed/src/atif_embed/application/embed.py:257-266`; test `packages/atif-embed/tests/test_embed_use_case.py:97` |
| A uuid never fans out to two vectors: a stale row under the same uuid is DELETED before the new vector is appended | `packages/atif-embed/src/atif_embed/application/embed.py:246-252`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:54-67`; tests `packages/atif-embed/tests/test_embed_use_case.py:311`, `packages/atif-embed/tests/test_lance_store.py:335` |
| `_PRE_STAMP_SENTINEL` (`<pre-stamp>`) can never equal a real blake2b hex digest, so every pre-stamp row mismatches its corpus hash and re-embeds through the ordinary staleness path | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:126-130`; test `packages/atif-embed/tests/test_lance_store.py:392` |
| ADDITIVE schema drift migrates ONLINE (`ALTER TABLE ... ADD COLUMN ... DEFAULT`, no re-embedding, search stays up); a BREAKING change (provider or dimension switch) stays fail-loud | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:23-35`, `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:366-402`; tests `packages/atif-embed/tests/test_embed_use_case.py:396` and `packages/atif-embed/tests/test_embed_use_case.py:419` |
| The write chunk, `max(batch_size * 4, 256)`, is a multiple of `batch_size` at each provider's default batch size (32 for `gemma`, 64 for `openai`, 96 for `cohere` and `cohere-api`, 100 for `google`) and at any batch size of 64 or more, so at those sizes a checkpoint boundary never splits a provider batch | `packages/atif-embed/src/atif_embed/application/embed.py:174-176`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:451-464` |
| The provider/dimension guard exists as two copies (atif-embed and atif-duck) because the independence contract forbids the import; a behavioral change in either must be ported | `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:15-18`, `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:5-11`; tests `packages/atif-embed/tests/test_guard_twin_pin.py:83`, `packages/atif-embed/tests/test_guard_twin_pin.py:86`, `packages/atif-embed/tests/test_guard_twin_pin.py:92` |
| The recovery hint names the store that was bound (`ATIF_SQL_LANCE_URI`, or the directory `atif-sql status` prints as `embeddings_store`), never a fixed home-directory path and never one provider's directory. The directory is per provider and, for Gemma, per variant: `cohere`'s store is `embeddings_lance`, the Gemma stores are `embeddings_lance_gemma_q4` and `embeddings_lance_gemma`, and the three vendor API providers write `embeddings_lance_openai`, `embeddings_lance_google`, and `embeddings_lance_cohere_api`, so a switch opens another store instead of tripping the guard | `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:25-40`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:236-255`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:486-493`; tests `packages/atif-embed/tests/test_guard_twin_pin.py:104`, `packages/atif-embed/tests/test_guard_twin_pin.py:109`, `packages/atif-embed/tests/test_guard_twin_pin.py:130`, and `packages/atif-embed/tests/test_provider_default.py:186` |
| The embedding providers are five rows of one table: `gemma` (EmbeddingGemma 2 on this machine, not paid), `cohere` (Cohere Embed v4 on Amazon Bedrock), and three that call a vendor's own API through one pydantic-ai adapter, `openai`, `google`, and `cohere-api`. A row holds the provider's default model, widths, store directory, stamp prefix, batch size, concurrency, character cap, key variables, and install extra, and the settings and the embedder factory read it. `ATIF_SQL_EMBED_MODEL_ID` is unset by default and each provider then takes its row's model. The three vendor API rows were read from each vendor's documentation and not measured against a live endpoint | `packages/atif-embed/src/atif_embed/domain/provider_table.py:15-18`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:115-231`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:153`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:438-449`, `packages/atif-embed/src/atif_embed/infrastructure/providers.py:42-61`; tests `packages/atif-embed/tests/test_provider_default.py:99`, `packages/atif-embed/tests/test_provider_default.py:104`, `packages/atif-embed/tests/test_provider_default.py:160`, `packages/atif-embed/tests/test_provider_default.py:463` |
| With no provider named, the corpus's own stores decide who embeds. A corpus that holds a store from exactly one paid provider keeps that provider, whether or not a local store sits beside it. A corpus that holds none gets the local one. A corpus that holds stores from two or more paid providers is undecided, and the error names them. An API key in the environment does not change the answer. The local variant follows the same rule: `fp32` where a full precision store exists, else `q4`. A store counts once vectors have been written to it; an empty dataset decides nothing, and a store under `ATIF_SQL_LANCE_URI` that can't be read, or whose stamp no provider writes, is not guessed at | `packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:229-256`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:326-357`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:269-282`; tests `packages/atif-embed/tests/test_provider_default.py:305`, `packages/atif-embed/tests/test_provider_default.py:311`, `packages/atif-embed/tests/test_provider_default.py:364`, `packages/atif-embed/tests/test_provider_default.py:379`, `packages/atif-embed/tests/test_provider_default.py:390`, `packages/atif-embed/tests/test_provider_default.py:559`, `packages/atif-embed/tests/test_provider_default.py:610` |
| The local provider's two variants write different vector spaces, so each stamps its own model name and keeps its own store; `fp32` stamps the name a store written through PyTorch carries, which is what lets it extend one | `packages/atif-embed/src/atif_embed/infrastructure/settings.py:69-86`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:400-421`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:236-245`; test `packages/atif-embed/tests/test_gemma_parity.py:114` |

### SQL surface and CLI

| Invariant | Citation |
| --- | --- |
| Registration order is the raw relations (views over the lake's tables when a lake reader is given, relations over rows staged from each session's stored document otherwise), then views, then VSS, then macros, then the authorship macro and views, then `find_text`, then the analytics views and macros; each layer binds against the previous at CREATE time | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2319-2354`; test `packages/atif-duck/tests/test_duck_views.py:752` |
| `DESCRIPTIONS` covers the catalog exactly | `packages/atif-duck/src/atif_duck/domain/catalog.py:671`; test `packages/atif-duck/tests/test_examples.py:353` |
| `cost_estimate`'s `est_cost_usd` covers PRICED steps only and is meaningful only when `unpriced_steps = 0`; an inner join would return a partial number indistinguishable from a complete one | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1960-1965`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1977-1999`; tests `packages/atif-duck/tests/test_duck_views.py:486` and `packages/atif-duck/tests/test_duck_views.py:619` |
| Both `cost_estimate` counters filter on `model_name IS NOT NULL`, because user steps carry no model and would otherwise make every session look like a pricing gap; `unpriced_steps` also leaves out a `<synthetic>` step, which no model call produced | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1985-1992`; tests `packages/atif-duck/tests/test_duck_views.py:447` and `packages/atif-duck/tests/test_duck_views.py:517` |
| An absent or unattachable Lance store degrades to an empty `message_embeddings` TABLE with the right schema, so `semantic_search` always binds | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1663-1686`; tests `packages/atif-duck/tests/test_vss.py:209` and `packages/atif-duck/tests/test_vss.py:345` |
| Exit codes are a stable wire contract: `EXIT_CODES` is the workspace's one table, atif-converter carries no codes of its own (`convert` translates its typed errors), and no number is ever reassigned, so the retired `harbor_missing` keeps 127 | `packages/atif-cli/src/atif_cli/errors.py:5-17`, `packages/atif-cli/src/atif_cli/errors.py:29-84` |
| `terminal` versus transient decides the `embed` exit code, so an unattended lane can stop retrying instead of burning identical ticks | `packages/atif-embed/src/atif_embed/domain/errors.py:17-26`, `packages/atif-cli/src/atif_cli/app.py:1414-1430`, `packages/atif-cli/src/atif_cli/app.py:3513-3520` |

## Calculations

| Calculation | Inputs | Output | Citation |
| --- | --- | --- | --- |
| Dry-run dollar projection for a planned batch | measured `input_tokens`, `output_tokens`, and a `(in_rate, out_rate)` pair in USD per 1M tokens | USD for the batch, flat linear at the standard rates, with no minimums, tiers, or long-context rates | `packages/atif-analytics/src/atif_analytics/domain/costs.py:35-49` |
| Characters to tokens | character count and the resolved spec's `chars_per_token`: 3.3 for the GPT-6 models and 2.2 for the Claude 5.5 models, both measured on rendered transcripts; 2.2 for Claude Sonnet 5.6, Opus 5.6, and Fable 5.2, the family's figure and not one measured on those models; 3.0 for the Gemini models, an assumption with no measurement behind it; a 4.0 fallback | token estimate `max(1, int(chars / chars_per_token))`, floor 1 when non-empty | `packages/atif-analytics/src/atif_analytics/domain/costs.py:19-32`, `packages/atif-models/src/atif_models/domain/registry.py:106-111`, `packages/atif-models/src/atif_models/domain/registry.py:144-151`, `packages/atif-models/src/atif_models/domain/registry.py:296-297`, `packages/atif-models/src/atif_models/domain/registry.py:332-334`; test `packages/atif-models/tests/test_registry.py:442` |
| Input tokens for one call | the usage pydantic-ai reports for the response, which it normalizes across hosts | `input_tokens` counts cache reads and writes (Anthropic reports the three apart and they are added back), `output_tokens` counts reasoning or thinking tokens (Gemini reports thoughts apart), `cached_tokens` is the cache-read subset, and `reasoning_tokens` the reasoning subset of the output | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:425-438`, `packages/atif-models/src/atif_models/domain/ports.py:114-131`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:711`, `packages/atif-models/tests/test_provider_wire.py:715`, `packages/atif-models/tests/test_provider_wire.py:729`, `packages/atif-models/tests/test_provider_wire.py:738` |
| Long-context marking for one call | the call's input tokens and the spec's `long_context_threshold` (272,000 for each of the six GPT-6 models, 100,000 for Haiku 5.5, none for the Sonnet and Opus models, Fable 5.2, and the four Gemini models) | `long_context = True` when input tokens exceed the threshold; the accumulator then adds the call's input and output to `long_input_tokens` and `long_output_tokens`, per pipeline | `packages/atif-models/src/atif_models/domain/registry.py:571-573`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1434-1439`, `packages/atif-models/src/atif_models/domain/ports.py:153-163`; tests `packages/atif-models/tests/test_registry.py:432`, `packages/atif-models/tests/test_pydantic_ai_provider.py:772`, `packages/atif-models/tests/test_provider_wire.py:834` |
| Accumulated-usage dollar estimate for one `ModelSpec` | `pricing_in`, `pricing_out`, `long_pricing_in`, `long_pricing_out` (USD per 1M tokens), accumulated `input_tokens` and `output_tokens`, and their `long_input_tokens` and `long_output_tokens` shares | USD: the long share at the long rates (the standard rates when the spec has none) plus the rest at the standard rates, or `None` when a standard rate is unknown | `packages/atif-models/src/atif_models/domain/registry.py:576-606`; tests `packages/atif-models/tests/test_registry.py:386`, `packages/atif-models/tests/test_registry.py:392`, `packages/atif-models/tests/test_registry.py:406` |
| Running actual spend for a run | every watched provider's `UsageAccumulator` summary, read from the port's `usage` member, long-context shares included, plus its `ModelSpec` | total USD spent this run, across all LLM pipelines; a spec with an unknown rate adds 0 | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:147-162`, `packages/atif-models/src/atif_models/domain/ports.py:192-199` |
| `cost_estimate(sid)` SQL macro | a session's `steps` rows (`prompt_tokens`, `cached_tokens`, `completion_tokens`, `model_name`) LEFT JOINed against `DEFAULT_PRICING` | `(est_cost_usd, priced_steps, unpriced_steps)` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1977-1999`; test `packages/atif-duck/tests/test_duck_views.py:447` |
| Retry backoff delay | attempt counter | `min(2 ** attempts, 60)` MINUTES, per `(pipeline, unit_id)`: 2, 4, 8, 16, 32, capped at 60 | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:78-81`; test `packages/atif-analytics/tests/test_state.py:102` |
| Model call retry schedule, on whichever host `analyze` calls | the raised exception | up to 10 attempts, exponential wait with multiplier 2, minimum 2 SECONDS and maximum 60 SECONDS (2, 4, 8, 16, 32, then 60), for the errors in pydantic-ai's `TRANSIENT_MODEL_ERRORS` (rate limit, unavailable, server error, connection, and empty response) and, on the `bedrock` host, a response that names one of `BEDROCK_RETRY_CODES`. An AWS credential that does not resolve is not retried; a connection, timeout or throttling error from the AWS SDK on the way to one is. An error that outlasts the attempts is wrapped in `ProviderUnavailable` | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:184-187`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1276-1282`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1052-1070`; tests `packages/atif-models/tests/test_pydantic_ai_provider.py:786`, `packages/atif-models/tests/test_pydantic_ai_provider.py:791`, `packages/atif-models/tests/test_pydantic_ai_provider.py:817`, `packages/atif-models/tests/test_pydantic_ai_provider.py:837`, `packages/atif-models/tests/test_provider_wire.py:924` |
| Parquet write chunk size | `batch_size` (default 96 units) | `max(batch_size * 4, 256)` ROWS per part (bounds crash loss, not spend) | `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:434-442` |
| Quiescence age test | newest source `mtime_ns`, `now_ns`, `quiesce_seconds` | boolean: `now_ns - newest_mtime_ns >= quiesce_seconds * 1_000_000_000` | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:107-115`; test `packages/atif-corpus/tests/test_domain.py:45` |
| Source delta between two scans | two `path` to `mtime_ns` maps | added / modified / removed sorted tuples; `touched` is added then modified | `packages/atif-corpus/src/atif_corpus/domain/watermark.py:57-76`; test `packages/atif-corpus/tests/test_domain.py:81` |
| Corpus slug | a corpus root path | `default` for `~/.claude`, `codex` for `~/.codex/sessions`, else `<sanitized-dirname (<= 32 chars)>-<8 hex of sha256>` | `packages/atif-corpus/src/atif_corpus/domain/slug.py:65-72`; test `packages/atif-corpus/tests/test_slug.py:44` |
| Loss accounting for one session | raw record counts by `RecordType`, side-file classification, and the count of records kept as `session_events` rows | `records_converted` (user and assistant records, and the `system` records that are steps in an ATIF v2 document), `records_captured`, `records_dropped` (total minus converted minus captured), `gaps_observed` | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:146-186`, `packages/atif-converter/src/atif_converter/domain/fidelity.py:216-219` |
| Completed human-to-AI exchange count | a session's `StepEvent` list | integer pair count, the perceived-error eligibility input | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:413-437`; test `packages/atif-analytics/tests/test_perceived.py:63` |
| Content stamp for an embeddable text | the exact text sent to the embedder | blake2b digest, 16 bytes hex-encoded (128 bits) | `packages/atif-embed/src/atif_embed/domain/text_stamp.py:28-31`, `packages/atif-embed/src/atif_embed/domain/text_stamp.py:42-44` |
| `friction_rate(since_days)` | `user_friction` label counts per session; `human_turns` rows as denominator | per-session `rate` plus one counter per friction label | `packages/atif-duck/src/atif_duck/infrastructure/analytics.py:372-405` |
| `session_outcomes` | a session's main-chain `steps`, each labeled as `user_steps.author` labels it | `kind` from the opening user step's author and the human-turn count (`turn_audit`, `one_shot_job` at one human turn or fewer, else `interactive`); `outcome` is the first that holds of an audit verdict `pass` or `block` as the last agent message, any Stop hook block (`reviewer_blocked`), any interrupt (`interrupted`), else `clean_end` | `packages/atif-duck/src/atif_duck/infrastructure/authorship.py:60-115` |
| `semantic_search(query_vec, k)` | a unit-norm query vector and `k` | top-`k` `(uuid, sim, distance)` ordered by cosine distance | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2059-2066`; test `packages/atif-duck/tests/test_vss.py:292` |
| `todo_velocity(sid)` | `todo_state_current` rows for one session | completed count divided by distinct subject count, `NULL` when there are no subjects | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2016-2021`; test `packages/atif-duck/tests/test_duck_views.py:703` |
| `subagent_fanout(sid)` | `subagent_spawns` rows for one session | count of Task/Agent launch INTENTS, not side-transcript files | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2025-2036`; test `packages/atif-duck/tests/test_duck_views.py:709` |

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
(`packages/atif-duck/src/atif_duck/domain/catalog.py:997-1035`, pinned by
`packages/atif-duck/tests/test_duck_views.py:596` against published list rates and by
`packages/atif-duck/tests/test_duck_views.py:607` for sanity bounds).

**`human_ai_pair_count`.** Walk the step list in materialized order. Skip any step that
is sidechain, compact-summary, or has empty text. A human turn arms a pending pair; a
user-role step a human didn't write (hook feedback, notifications, harness text) is
skipped outright. An assistant-role step completes the pending pair and disarms it.
Consecutive human turns therefore collapse into one pending pair, because judging a
perceived error requires the human RESPONDING to AI output
(`packages/atif-analytics/src/atif_analytics/domain/transcript.py:425-437`). The
perceived pipeline admits a session only at 2 or more pairs
(`packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:112`,
`packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:127-129`).

## Policy and gates

### Cost and spend

- **Dry-run by default:** every LLM analytics stage treats `dry_run=True` as the default,
  returning a plan dict instead of spending, and `analyze` spends only under `--no-dry-run`.
  A plan names the host beside the model, and planning builds no client and reads no
  credential, so a dry run on a vendor's API plans with no key set.
  The embed backfill is the exception: `run_backfill` defaults to `dry_run=False`, so the
  explicit-scope gate under Embeddings and the SQL surface is what keeps a mistyped `embed`
  from spending. `packages/atif-analytics/src/atif_analytics/application/analyze.py:136`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:375`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:439`,
  `packages/atif-cli/src/atif_cli/app.py:2934`,
  `packages/atif-embed/src/atif_embed/application/embed.py:72`; tests
  `packages/atif-analytics/tests/test_analyze_hosts.py:238` and
  `packages/atif-analytics/tests/test_analyze_hosts.py:251`.
- **Session ceiling:** each LLM pipeline admits at most `llm_max_sessions_per_run`
  sessions per run (default 50, newest-first so fresh sessions win), enforced DURING the
  admission walk so a deferred session is never rendered or eligibility-probed.
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:84-88`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:181-201`;
  tests `packages/atif-analytics/tests/test_resource_guards.py:79` and `packages/atif-analytics/tests/test_resource_guards.py:108`.
- **Cost ceiling:** one `RunBudget` of `llm_max_cost_usd_per_run` (default 25.0 USD per
  `analyze` run, shared across every LLM pipeline) is priced from running actuals, read
  from each provider's `usage`, and checked at every dispatch batch boundary; when
  crossed, remaining LLM work stops and nothing is stamped for unstarted units. The
  prices are the registry's list prices for the model, the same on every host that
  serves it.
  `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:89-93`,
  `packages/atif-analytics/src/atif_analytics/application/analyze.py:193-211`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:118-166`,
  `packages/atif-models/src/atif_models/domain/registry.py:31-33`;
  tests `packages/atif-analytics/tests/test_analyze.py:81` and
  `packages/atif-models/tests/test_registry.py:375`.
- **Budget-skip starvation escalation:** a stage skipped for budget records a durable
  `budget_skips` row, and the log escalates from WARNING to ERROR once the SAME stage has
  been starved 3 consecutive runs; only a stage that runs and finishes inside the budget
  clears its rows, so the row count IS the streak. `packages/atif-analytics/src/atif_analytics/application/analyze.py:219-269`,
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
  `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:148-204`;
  tests `packages/atif-analytics/tests/test_friction_tiers.py:47`, `packages/atif-analytics/tests/test_friction_tiers.py:79`, `packages/atif-analytics/tests/test_friction_tiers.py:87`, `packages/atif-analytics/tests/test_friction_tiers.py:92`.
- **What leaves the machine depends on the stage.** A stage that makes a model call sends
  session text to the host its model is served by. That host is Amazon Bedrock when no
  setting names another, or the vendor's API that `ATIF_SQL_LLM_HOST` or a `host:name`
  model setting selects
  (`packages/atif-models/src/atif_models/infrastructure/settings.py:188-205`).
  What differs by stage is which text and how much of it:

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
  `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:127-145`,
  `packages/atif-analytics/src/atif_analytics/domain/narration.py:166`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:50-55`,
  `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:9-11`;
  tests `packages/atif-analytics/tests/test_transcript.py:57`, `packages/atif-analytics/tests/test_transcript.py:68`, `packages/atif-analytics/tests/test_transcript.py:214`.
- **The scheduled run has no ceiling and runs four stages:** the refresh script's `llm`
  lane passes `--max-sessions 1000000 --max-cost-usd 1000000`, values the corpus cannot
  reach, so the session and cost ceilings bind only a run someone starts by hand with the
  defaults. The same line passes neither `--narrate` nor `--review`, so the cron never
  pays for those two stages. `scripts/atif-sql-refresh.sh:930-949`.
- **Narrate and review are opt-in:** each runs only when `analyze` is given its flag,
  because narrate makes one model call per window of every session and review reads what
  narrate wrote. `packages/atif-analytics/src/atif_analytics/application/analyze.py:62-84`,
  `packages/atif-cli/src/atif_cli/app.py:3069`.

### Model selection

- **The host is a setting, and Amazon Bedrock is its default:** `ATIF_SQL_LLM_HOST` names
  who receives `analyze`'s model calls and bills them: `bedrock`, or a vendor's own API
  (`openai`, `anthropic`, `google`). With no setting, each of the six stages resolves on
  `bedrock`. One adapter, `PydanticAiStructuredProvider`, serves the four hosts, and the
  spec's host and family pick the route. On `bedrock`, GPT goes through the OpenAI
  Responses API under `/openai/v1` on `bedrock-runtime` and Claude through the Anthropic
  Messages API under `/anthropic` there, and neither uses `InvokeModel`, Converse or the
  `bedrock-mantle` endpoint. On a vendor's API the call
  goes to that vendor's endpoint with the API key from that host's environment variable. The
  requests on the five routes are pinned by tests that read them off a mock transport. The
  two Bedrock routes have also answered live calls; no successful call to the OpenAI,
  Anthropic, or Gemini API has been made from this project.
  `packages/atif-models/src/atif_models/infrastructure/settings.py:54-56`,
  `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:10-30`,
  `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:914-951`,
  `packages/atif-models/src/atif_models/infrastructure/providers.py:20-35`,
  `packages/atif-models/src/atif_models/domain/registry.py:392-403`; tests
  `packages/atif-models/tests/test_settings.py:84`,
  `packages/atif-models/tests/test_provider_wire.py:337`,
  `packages/atif-models/tests/test_provider_wire.py:364`,
  `packages/atif-models/tests/test_provider_wire.py:371`,
  `packages/atif-models/tests/test_provider_wire.py:468`,
  `packages/atif-models/tests/test_provider_wire.py:526`,
  `packages/atif-models/tests/test_provider_wire.py:532`,
  `packages/atif-models/tests/test_provider_wire.py:537`, and
  `packages/atif-models/tests/test_pydantic_ai_provider.py:1466`.
- **A stage's model id comes from the registry:** a stage names a size, and the
  registry resolves it in the configured family on the configured host. Each of the six
  stages can also name one model (`ATIF_SQL_LLM_MODEL_<STAGE>`), by a name the registry
  knows or as `host:name`. The name wins over the size and brings its own family, and
  `host:name` sends that stage's calls to the named host, so two stages of one run can
  call two hosts. Narrate and review also take a reasoning effort of their own
  (`ATIF_SQL_LLM_EFFORT_NARRATE`, `ATIF_SQL_LLM_EFFORT_REVIEW`).
  `packages/atif-models/src/atif_models/domain/registry.py:16-17`,
  `packages/atif-models/src/atif_models/domain/registry.py:510-537`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:100-131`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:188-205`; tests
  `packages/atif-models/tests/test_settings.py:247`,
  `packages/atif-models/tests/test_settings.py:342`, and
  `packages/atif-models/tests/test_settings.py:351`.
- **A host must serve what it is asked for:** a family the host has no model of, and a
  model the host does not serve, are refused when the settings load, with the hosts that
  do serve it. An unset family follows the host: `openai` on `bedrock` and on `openai`,
  `anthropic` on `anthropic`, `google` on `google`.
  `packages/atif-models/src/atif_models/infrastructure/settings.py:68-85`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:133-157`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:159-174`,
  `packages/atif-models/src/atif_models/domain/registry.py:73-78`; tests
  `packages/atif-models/tests/test_settings.py:196`,
  `packages/atif-models/tests/test_settings.py:390`, and
  `packages/atif-models/tests/test_settings.py:121`.
- **A host's credential is checked by presence, without a call:** `check_host` reports a
  vendor's API as ready when one of its key variables is set (`OPENAI_API_KEY`,
  `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY` or `GEMINI_API_KEY`), and `bedrock` as ready when
  `AWS_BEARER_TOKEN_BEDROCK` is set or the default credential chain of the AWS SDK finds
  credentials. A key variable whose value has whitespace at an end is not ready, and a
  chain that raises is not ready, with the class of what it raised in the hint. With
  `static_only`, which `status` passes, the Bedrock check asks no chain: it reads the
  environment and the two AWS files for credentials that are written down, and reports
  not checked where a role, a sign-in session or a helper program would have to answer.
  A report holds variable names and a hint, and no value.
  `check_analyze_hosts` runs the check once for each distinct host the selected stages
  would call, so a caller can refuse a paid run before any work starts. The check reads
  presence only: a credential the host refuses surfaces on the first call, as
  `ProviderMisconfigured`.
  `packages/atif-models/src/atif_models/infrastructure/readiness.py:51-56`,
  `packages/atif-models/src/atif_models/infrastructure/readiness.py:348-393`,
  `packages/atif-models/src/atif_models/infrastructure/readiness.py:284-345`,
  `packages/atif-analytics/src/atif_analytics/application/analyze.py:103-128`; tests
  `packages/atif-models/tests/test_readiness.py:165`,
  `packages/atif-models/tests/test_readiness.py:366`,
  `packages/atif-models/tests/test_readiness.py:67`,
  `packages/atif-models/tests/test_readiness.py:80`,
  `packages/atif-models/tests/test_readiness.py:89`,
  `packages/atif-models/tests/test_readiness.py:113`,
  `packages/atif-analytics/tests/test_analyze_hosts.py:131`, and
  `packages/atif-analytics/tests/test_analyze_hosts.py:142`.
- **Per-pipeline size assignment:** classify, friction, and narrate take `small`, review
  takes `medium`, perceived takes `large`, and conflicts takes `xlarge` (the hardest
  judgment task), each overridable via `ATIF_SQL_LLM_SIZE_<PIPELINE>`. A size is one class
  of model in every family (the table is under Invariants, Models and embeddings). With
  no setting, which is the `openai` family on `bedrock`, the three `small` stages call
  `gpt-6-luna`, perceived calls `gpt-6.2-sol`, and conflicts calls `gpt-6.3-astra`.
  Review is the exception to the family. Unset, `ATIF_SQL_LLM_MODEL_REVIEW` is
  `claude-sonnet-5-6` where the host serves it (`bedrock` and `anthropic`), so that under
  the defaults the reviewer comes from another vendor than the narrator. On `openai` and
  `google` it is the family's `medium` model (`gpt-6.1-terra`, `gemini-4-hydrogen`), and
  a reviewer from another vendor takes a `host:name` value and that host's credential. A
  reviewer the environment names is not swapped for a fallback: one the host does not
  serve is refused at load.
  `packages/atif-models/src/atif_models/infrastructure/settings.py:87-99`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:112-131`,
  `packages/atif-models/src/atif_models/infrastructure/settings.py:159-174`,
  `packages/atif-models/src/atif_models/domain/registry.py:455-468`; tests
  `packages/atif-models/tests/test_settings.py:35`,
  `packages/atif-models/tests/test_settings.py:50`,
  `packages/atif-models/tests/test_settings.py:404`,
  `packages/atif-models/tests/test_settings.py:424`, and
  `packages/atif-models/tests/test_settings.py:462`.

### Freshness and data safety

- **Force overrides staleness only, never quiescence:** a live session is not converted
  even under `--force`, because converting a half-written transcript produces a WRONG
  artifact rather than a stale one.
  `packages/atif-corpus/src/atif_corpus/domain/sessions.py:232-234`, `packages/atif-corpus/src/atif_corpus/domain/sessions.py:268-270`; tests
  `packages/atif-corpus/tests/test_domain.py:122`,
  `packages/atif-corpus/tests/test_materialize.py:198`.
- **Nothing is deleted, and marking is all-or-nothing per pass:** a session whose source
  vanished keeps its artifacts and is marked `source_present: false`; when ANY source
  directory could not be listed, marking is skipped entirely for the pass, because absence
  is not evidence of deletion without a complete picture of what exists.
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:1720-1742`; tests
  `packages/atif-corpus/tests/test_materialize.py:875` and `packages/atif-corpus/tests/test_materialize.py:913`.
- **A `--sessions` filter never widens marking:** source-removal marking keys off the FULL
  scan, so an unplanned session is never marked just because it was not planned.
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:1615-1623`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1731-1742`; test `packages/atif-corpus/tests/test_materialize.py:406`.
- **Staging sweep errs toward keeping:** a signal delivered, a `PermissionError`, or any
  unexpected `OSError` all answer "do not delete", and a recycled pid only means the sweep
  skips debris a later pass collects. `packages/atif-corpus/src/atif_corpus/application/materialize.py:1002-1017`; test
  `packages/atif-corpus/tests/test_materialize.py:608`.
- **Corrupt state degrades, never refuses:** an unreadable or wrong-shaped
  `watermark.json` is treated as unmaterialized, costing one full pass, which is always
  safe. `packages/atif-corpus/src/atif_corpus/application/materialize.py:440-468`.

### Embeddings and the SQL surface

- **A provider switch is fail-loud, not silent:** the guard runs before any read or
  append and raises rather than mixing incompatible vector spaces; the error is `terminal`
  so an unattended lane exits 78 and suppresses retries instead of burning identical
  ticks. `packages/atif-embed/src/atif_embed/domain/embedding_guard.py:3-18`,
  `packages/atif-embed/src/atif_embed/domain/errors.py:35-47`,
  `packages/atif-cli/src/atif_cli/app.py:3513-3520`.
- **Embedding is local unless a hosted provider is named or already in use, and a hosted
  provider that can't be called ends the run:** the provider is `gemma`, which runs on
  this machine, unless `ATIF_SQL_EMBED_PROVIDER` names another or the corpus's stores
  decide one (the rule is under Invariants, Models and embeddings). Under a vendor API
  provider, a key that is not set, a key with whitespace at an end, and a key or a model the
  vendor rejects raise `EmbeddingProviderMisconfigured`, which is `terminal`. So does a call
  that ends with three or more texts refused one at a time, no request answered, and no
  request lost to a transient failure or a used-up quota; one or two refused texts cost
  their own rows. An account that runs out of quota keeps the rows embedded so far, sends no
  further request, and raises `EmbeddingProviderUnavailable`, which is not terminal. Nine
  answers in a row that hold another number of vectors than texts stop a call the same way
  (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:842-864`). The
  three vendor API paths are exercised by tests over a fake model; against the real
  endpoints the rejection of a made-up key has been run, and no successful call.
  `packages/atif-embed/src/atif_embed/infrastructure/settings.py:148`,
  `packages/atif-embed/src/atif_embed/domain/errors.py:77-85`,
  `packages/atif-embed/src/atif_embed/domain/errors.py:101-111`,
  `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:770-829`,
  `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1181-1197`; tests
  `packages/atif-embed/tests/test_pydantic_ai_embedder.py:411`,
  `packages/atif-embed/tests/test_pydantic_ai_embedder.py:778`,
  `packages/atif-embed/tests/test_pydantic_ai_embedder.py:965`, and
  `packages/atif-embed/tests/test_pydantic_ai_embedder.py:986`.
- **Embed requires an explicit scope:** a bare `atif-sql embed` is a real run and exits 64,
  so a full backfill cannot happen from a mistyped command; `--dry-run` needs no scope
  because it spends nothing. `packages/atif-cli/src/atif_cli/app.py:3347-3350`, `packages/atif-cli/src/atif_cli/app.py:3467-3477`.
- **`skip_vss` escape hatch:** registration can skip both the `message_embeddings` view
  and the `semantic_search` macro, because the backfill writes the store the view reads
  and binding it first would be circular. `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2263-2269`;
  test `packages/atif-duck/tests/test_vss.py:355`.
- **Register-or-fail-loud:** any DuckDB error during view or macro registration is logged
  with `logger.exception` and re-raised: an empty or absent corpus fails registration
  rather than yielding empty views. `packages/atif-duck/src/atif_duck/infrastructure/registry.py:795-798`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1499-1502`; test
  `packages/atif-duck/tests/test_duck_views.py:760`.
- **A new view or macro cannot land silently:** the drift tests require a `DESCRIPTIONS`
  entry, an `ARG_EXEMPLARS` entry for any new parameter name, `TABLE_MACRO_NAMES`
  membership when the DDL is `AS TABLE`, and an example that EXECUTES, or a documented
  `EXCLUSIONS` entry. `packages/atif-duck/src/atif_duck/domain/examples.py:128-133`; tests
  `packages/atif-duck/tests/test_examples.py:335`, `packages/atif-duck/tests/test_examples.py:353`, `packages/atif-duck/tests/test_examples.py:363`, `packages/atif-duck/tests/test_examples.py:372`.

### Retrieval

- **Every retrieval command caps what it prints and says what it cut.** `read` returns
  at most 60 steps and 32,000 characters and reports `truncated`, `more_before`, and
  `more_after`; `--max-steps`, `--max-chars`, and `--full` lift the budget. `find`
  returns 20 hits (`-k`, at most 100) and says `more` when it cut some off. `sessions`
  pages 50 lines, at most 500, with a `next_cursor`. `describe` shows two sample rows
  with each cell clipped to 200 characters.
  `packages/atif-cli/src/atif_cli/read.py:79-84`, `packages/atif-cli/src/atif_cli/find.py:37-39`,
  `packages/atif-cli/src/atif_cli/sessions.py:49-54`, `packages/atif-cli/src/atif_cli/describe.py:32-37`.
- **`query` is the exception, and its caps are opt-in.** `--max-rows` and
  `--max-cell-chars`, or `ATIF_SQL_QUERY_MAX_ROWS` and `ATIF_SQL_QUERY_MAX_CELL_CHARS`,
  stop the read after N rows and clip the middle of a longer cell around
  `...[N chars clipped]...`; `0` lifts one for a call, and a cell cap is at least 40.
  Output that was cut never has the shape of complete output. JSON becomes an object
  with `truncated` in place of the array, and the table and CSV end with a `truncated:`
  line. The exit code stays 0.
  `packages/atif-cli/src/atif_cli/app.py:461-499`, `packages/atif-cli/src/atif_cli/output.py:36-43`,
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
  `packages/atif-cli/src/atif_cli/app.py:4119-4121`, `packages/atif-cli/src/atif_cli/sessions.py:63-65`.
- **A step reference is one string everywhere:** `atif://<corpus>/<session>#<from>-<to>`.
  `sessions`, `find`, `search`, and `read` print it, and `read` takes it in place of a
  session id. `packages/atif-cli/src/atif_cli/read.py:146-151`, `packages/atif-cli/src/atif_cli/read.py:159-174`.

### Scheduling

- **Three cron lanes, two of which can call a paid model:** `materialize` every 10 minutes
  (an incremental pass, then `embed --limit 500` for each corpus, which bills under a
  hosted embedding provider, `cohere` on Amazon Bedrock or the `openai`, `google`, or
  `cohere-api` vendor API, and is free under the local one), `llm` once daily at 10:20
  (`analyze --no-dry-run`, billed by the host `ATIF_SQL_LLM_HOST` selects, Amazon Bedrock
  when it is unset), and `compact` nightly at
  03:40 (lake maintenance, then one timed vector scan per corpus, no model call).
  [The CLI reference](../reference/cli.md#cron) has the table of what each lane runs and
  how to keep the free lanes alone.
  `packages/atif-cli/src/atif_cli/cron.py:49-57`, `scripts/atif-sql-refresh.sh:889`.
- **`cron install` never writes a crontab:** it prints the block for a human to paste,
  after checking `crontab -l`. `packages/atif-cli/src/atif_cli/cron.py:495-538`.

## See also

- [module map](../architecture/module-map.md)
- [processes](../behavior/processes.md)
- [impact analysis](impact-analysis.md)
- [contract map](contract-map.md)
- [debugging guide](debugging-guide.md)
