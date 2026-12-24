# atif-sql · Debugging guide

Something is broken. Where do you look first?

atif-sql is a CLI plus its libraries with no server, no job queue, and no
observability platform. That narrows the search surface to a few places, and
this guide is organized around them:

1. **The process exit code.** `EXIT_CODES` is one dict
   (`packages/atif-cli/src/atif_cli/errors.py:30-84`) and it is the primary
   diagnostic. Not every key is reachable.
2. **The classified error envelope on stderr**: one readable line on a TTY,
   one JSON object on a pipe (`packages/atif-cli/src/atif_cli/output.py:571-578`).
3. **The loguru sink.** Exactly one, added in `main()`, stderr, WARNING and up unless
   `ATIF_SQL_LOG_LEVEL` sets another level (`packages/atif-cli/src/atif_cli/app.py:4597-4600`).
4. **The cron refresh log and its marker files**, for anything that failed
   unattended (`scripts/atif-sql-refresh.sh:273-275`).

The exit-code contract, read from source and confirmed by running the CLI:

| code | keys | meaning |
| --- | --- | --- |
| 0 | `ok` | success |
| 2 | `empty_session`, `no_embeddings` | nothing to work on; not a fault |
| 64 | `invalid_input`, `parse_error`, `ambiguous_session` | the caller's input is malformed, or a session prefix starts more than one id; a flag cyclopts refuses exits 64 too |
| 65 | `catalog_error`, `validation_error`, `embedding_mismatch`, `lake_mismatch`, `session_not_found`, `step_not_found` | the named object cannot be bound or does not exist here, or the lake disagrees with the artifacts |
| 70 | `runtime_error`, `sandbox_refused` | everything else the adapter raises, or a statement kind the query sandbox never runs |
| 77 | `root_refused` | `query`, `search`, `analyze`, `read`, `find`, `sessions`, or `describe` running as uid 0 without `ATIF_SQL_ALLOW_ROOT=1` |
| 78 | `terminal_state`, `suspicious_scan`, `extension_missing`, `lake_unavailable`, `host_not_ready` | an operator has to act; retrying cannot succeed |
| 127 | `harbor_missing` | RETIRED: kept so the table never renumbers; no code path raises it |
| 1 | *(none)* | an unhandled exception, outside the taxonomy |

One of these codes exists to be told apart from a crash rather than from another code.
**`suspicious_scan: 78`** is raised only by
`materialize` (`packages/atif-cli/src/atif_cli/app.py:1258-1272`), when the source scan finds
zero sessions over a non-empty corpus and marking sessions source-removed is refused; it shares 78 with
`terminal_state` because both mean an operator has to act, and carries its own `kind` string
because the remedy is a path rather than a store.

**Exit 1 is still a reachable outcome**, and it means an unhandled exception. Apart from a model
host's `ProviderMisconfigured`, which exits 78, `analyze` maps
no analytics error into the taxonomy (`packages/atif-cli/src/atif_cli/app.py:3111-3139` has a
`finally` and that one `except`), and neither does a registration error outside `REGISTRATION_ERRORS`
(`packages/atif-cli/src/atif_cli/duck_errors.py:38-42`). Read a 1 as a bug report, never as a
diagnosis.

On a pipe the envelope is the last line on stderr, in this shape:

```json
{"error": {"kind": "invalid_input", "message": "a real embed run needs an explicit scope", "hint": "preview with --dry-run, then pass --limit N (bounded) or --all (full backfill); embedding calls a paid model on Amazon Bedrock under the cohere provider and is free with ATIF_SQL_EMBED_PROVIDER=gemma"}}
```

## Failure-mode index

| Symptom | Likely surface | First check | Citation |
| --- | --- | --- | --- |
| `query` exits 64, kind `parse_error` | `duckdb.ParserException`, or no SQL argument at all | Run `atif-sql schema --format json` for the real view and column names; a bare `atif-sql query` also exits 64 | `packages/atif-cli/src/atif_cli/duck_errors.py:68-74`, `packages/atif-cli/src/atif_cli/app.py:2347-2358` |
| `query` exits 65, kind `catalog_error` | `duckdb.CatalogException`: the view, macro, or column does not exist | `atif-sql schema` answers from the static catalog with no DuckDB bind, so it works even on an unmaterialized corpus | `packages/atif-cli/src/atif_cli/duck_errors.py:75-81`, `packages/atif-cli/src/atif_cli/app.py:4341` |
| `query` exits 70 with `IO Error: No files found that match the pattern .../sessions/*/meta.json` | The corpus is not materialized; `register_raw`'s glob matches nothing | `atif-sql status`; a `watermark: never materialized` line means run `atif-sql materialize` | `packages/atif-cli/src/atif_cli/duck_errors.py:82-88`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:615` |
| `query` or `search` exits 65, kind `embedding_mismatch` | The Lance store's stamped `(model, dim)` differs from the active embedder | The message names both sides; either point `ATIF_SQL_EMBED_MODEL_ID` at the model that wrote the store, or delete the store | `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:83-90`, `packages/atif-cli/src/atif_cli/duck_errors.py:114-121` |
| `search --mode dense` exits 2, kind `no_embeddings` | The store is empty or absent, so `register_vss` bound an empty fallback table | `atif-sql query 'SELECT count(*) FROM message_embeddings'`; a count of 0 confirms it | `packages/atif-cli/src/atif_cli/app.py:4003-4031`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1667-1690` |
| `embed`, `search` or `status --vector-probe` exits 78 with `holds a Lance dataset the lance extension can't open` | The store directory holds a dataset the extension can't open, most likely a newest manifest cut short; the extension leaves it out of the catalog rather than failing, and `query` binds it as an empty `message_embeddings` | `ls <store>/embeddings.lance/_versions`: the newest manifest has the smallest name, and one far smaller than the others is the likely cause. Restore the store from a backup, or move it aside and re-embed | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:320-328`, `packages/atif-cli/src/atif_cli/app.py:4003-4017`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1754` |
| A bare `atif-sql embed` exits 64 | The scope guard, which runs before the embedding provider is decided or a client is built | Pass `--limit N`, `--all`, or `--dry-run`; this is the accidental-full-backfill guard, not a fault | `packages/atif-cli/src/atif_cli/app.py:3468-3479` |
| `embed` exits 78 and the cron lane stops trying | A `DomainError` with `terminal = True`: the store needs an operator, the selected provider's libraries are not installed (see the Gemma row), a vendor API provider has no key, a key with whitespace at an end, or a key the vendor rejects, or the corpus's stores leave the provider undecided (see the three rows after the Gemma row) | Read the message, then the terminal marker file the refresh lane drops: four lines: store path, mtime, reason, and a cause line that holds the provider in force with whether it is installed and ready to call, the keys file's time and size, and a checksum of the embedding model and width settings | `packages/atif-embed/src/atif_embed/domain/errors.py:14-26`, `scripts/atif-sql-refresh.sh:893-898`, `scripts/atif-sql-refresh.sh:808-826` |
| A session directory exists under `sessions/` but no view returns its rows | Torn artifact set: the dir has no `meta.json`, so the meta gate excludes it from every reader | Grep the WARNING; `meta.json` is written last and completes the set | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:377-381`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:748-749` |
| `atif-sql status` and `SELECT count(*) FROM sessions` disagree | `status` counts directories with no meta check; with no lake the view applies the meta gate and the session id boundary, and leaves out a dir with no stored document and a session the loader refuses | Run the count with `--no-lake`: the difference is the number of excluded dirs, and each one logs a WARNING | `packages/atif-cli/src/atif_cli/app.py:1905-1909`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:621-627` |
| `materialize` prints all zeroes and reads as an idle, complete corpus | Every session was unreadable; an unreadable session lands in no other counter | Read the `unreadable` field, not just `materialized` | `packages/atif-cli/src/atif_cli/app.py:935`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:256-264` |
| `materialize` exits 78, kind `suspicious_scan` | The scan found zero sessions over a non-empty corpus while every source directory listed, almost always a wrong `source_root` | Compare the `source_root` line in `atif-sql status` against where the transcripts actually are; nothing was marked | `packages/atif-cli/src/atif_cli/app.py:1258-1272`, raise at `packages/atif-corpus/src/atif_corpus/application/materialize.py:1713-1719` |
| A changed session never materializes | Quiescence: the newest source mtime is younger than `quiesce_seconds` (default 300) | `atif-sql status` reports it under `live`; `--force` overrides staleness but never quiescence | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:85`, `packages/atif-corpus/src/atif_corpus/domain/sessions.py:268-269`, `packages/atif-corpus/src/atif_corpus/domain/sessions.py:270-271` |
| A session stays `live` forever and warns about a FUTURE mtime | The writing host's clock is ahead, so the age is negative and never meets the threshold | Fix the clock on the host writing the transcript | `packages/atif-corpus/src/atif_corpus/domain/sessions.py:108-114` |
| `materialize` re-converts every quiescent session after `watermark.json` is damaged | An unreadable, wrong-shaped, or non-numeric watermark degrades to empty with a WARNING, so every session reads as stale | Grep `treating corpus as unmaterialized`; the pass writes a fresh watermark, and the cost is one full re-materialization | `packages/atif-corpus/src/atif_corpus/application/materialize.py:440-467` |
| Every session fails conversion at once, on the same `ConversionError` | The converter is a port of harbor's, so a systematic failure is a bug in the port or a transcript shape it never saw | Run `mise run conformance`: it runs sessions through the whole chain and names the point that broke and the file to fix. For a difference from harbor, run the parity oracle: `ATIF_PARITY_LIMIT=0 uv run pytest packages/atif-converter/tests/test_parity_live.py`, and read the diff paths | `mise.toml:876-878`, `mise.toml:898-900`, `packages/atif-converter/tests/harbor_oracle.py:368` |
| One session fails with `N source file(s) changed while converting …` | The session is still being written; the snapshot re-check refused to publish inconsistent artifacts | Retry once the session goes quiet; this is self-clearing | `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:191-205`, `packages/atif-converter/src/atif_converter/application/emit_codex.py:107-122`, `packages/atif-converter/src/atif_converter/domain/errors.py:57` |
| One session fails with `the ATIF validator refuses the converted document: …` | The validator of the official `atif` SDK has a finding at ERROR severity for the document the converter wrote, so nothing of that conversion is stored and the copy an earlier pass stored stays | The message lists up to five findings by rule. `atif-sql convert <transcript>` prints every finding on stderr. A WARNING finding does not fail the session: the pass reports it under `findings` and `meta.json` records it under `atif_findings` | `packages/atif-cli/src/atif_cli/converter_adapter.py:116-124`, `packages/atif-cli/src/atif_cli/converter_adapter.py:150-152`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:282-286` |
| `convert` prints the document and then exits 65 | The validator of the official `atif` SDK reported an error for the converted document | Read the `atif validate:` lines on stderr; with `--trajectory-out`, `validation_errors` in the JSON on stdout lists them too | `packages/atif-cli/src/atif_cli/app.py:915-927`, `packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py:218` |
| `loss_report.json` shows `records_dropped > 0` | Fidelity gap 2: only user and assistant records become steps, and a record `session_events.jsonl` doesn't keep is dropped | Check `gaps_observed` against the named gaps; these are documented losses, not defects. A Codex session's gaps are prefixed `codex_`, and a forked sub-agent's report carries `codex_inherited_history_dropped` for the parent turns its rollout copied | `packages/atif-converter/src/atif_converter/domain/fidelity.py:111-117`, `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:166-175` |
| `analyze` summary carries `budget_exhausted: true` and a stage `{"skipped": "budget_exhausted", "consecutive_skips": N}` | The dollar ceiling was crossed against running actual usage | Read `llm_spent_usd` in the same summary; raise `--max-cost-usd` or wait for the next run | `packages/atif-analytics/src/atif_analytics/application/analyze.py:235-251`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:273-275` |
| An LLM stage skips the same sessions every run, forever | The retry queue is exhausted at 5 attempts; `attempts >= 5` with `completed_at IS NULL` is permanent and nothing resets it | `sqlite3 <corpus_root>/analytics/state.db 'SELECT * FROM retry_queue'` (the pipeline names are `classify`, `conflicts`, `user_friction`, `perceived`, `narrate`, and `review`; friction is never spelled `friction`) | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:199-204`, `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:37-44` |
| An LLM run stalls for minutes with no output | The model host answered with a transient error (a rate limit, an unavailable or overloaded service, a server error, a dropped connection or a timeout, an empty response) or, on the `bedrock` host, with one of the eight `BEDROCK_RETRY_CODES`, and the adapter retries it under tenacity: 10 attempts, exponential 2 s to 60 s. The retries of the host's own SDK are off, so attempts do not multiply | The per-backoff WARNING `model request retry N/10 in S s after <error class>` names the attempt number and the sleep | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:184-187`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1276-1282`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1052-1070`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1119-1128` |
| A classify row reads `[refused]`, or a refusals sidecar row appears | `RefusalError`: the response's finish reason is `content_filter`. Mock-transport tests pin what arrives that way on each route: a refusal item or a `content_filter` incomplete reason from GPT, `stop_reason: refusal` from Claude, and a `SAFETY` or `PROHIBITED_CONTENT` finish reason or a blocked prompt from Gemini. No live refusal was exercised | Nothing to fix here: a refusal is terminal, checkpointed, and never retried | `packages/atif-models/src/atif_models/domain/ports.py:52-57`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1443-1445`, `packages/atif-models/tests/test_provider_wire.py:875` |
| An LLM unit lands in the retry queue with a truncation error | The response's finish reason is `length` twice (the host cut it at the output cap), or once when no lower effort changes the request: at an effort of `low` or `none`, or on a Gemini model whose lower efforts reach it as the same thinking level | Raise `max_completion_tokens` or shrink the prompt; the adapter retries a length stop once, at the next lower effort that changes the request, and no further | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1446-1452`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1224-1243`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1249-1259`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:196-201` |
| An LLM unit lands in the retry queue naming `unexpected finish_reason` or `no text content` | The response's finish reason is something other than `stop`, `length`, or `content_filter`, or the response carried no text part (one that holds only a thinking part, for instance) | Read the reason string; it names the finish reason with the host's own reason, or the part kinds the response held | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1453-1459` |
| `llm_spent_usd` runs well past the dry-run plan's estimate | The plan prices at the standard rates only; a call over the spec's long-context threshold (272,000 input tokens on GPT-6, 100,000 on Haiku 5.5) bills the whole request at the long rates, and running actuals price that | Divide the plan's `estimated_input_tokens` by its `llm_calls`: an average near the threshold means some calls bill at the long rates. The long-context split isn't in the `analyze` summary | `packages/atif-analytics/src/atif_analytics/domain/costs.py:35-49`, `packages/atif-models/src/atif_models/domain/registry.py:571-606` |
| A classify, conflicts, or perceived verdict ignores what a tool returned | The transcript renders each tool result as a size stub, `(N chars omitted)`, so the model never saw the content | Set `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` to send bodies clipped at 50,000 characters, and expect the input tokens to grow with them | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:389-397`, `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:98-102` |
| `analyze` crashes with a raw traceback and exit 1 | The `analyze` command body catches one analytics error, a model host's `ProviderMisconfigured` (the two rows below), and nothing maps another into `EXIT_CODES` | Read the traceback's innermost frame; the exit code carries no information here | `packages/atif-cli/src/atif_cli/app.py:3111-3139` |
| `analyze --no-dry-run` exits 78, kind `host_not_ready`, before any model call, and the message names a host and the variable it lacks | No credential could be confirmed for a model host that one of the run's stages calls. A key variable whose value has whitespace at an end is not ready, and neither is an AWS credential chain that raised an error, whose class the hint names. Otherwise the check reads presence alone: a vendor's API is ready when one of its key variables is set, and `bedrock` when `AWS_BEARER_TOKEN_BEDROCK` is set or the credential chain of the AWS SDK finds credentials | Set the variable the hint names: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GOOGLE_API_KEY` or `GEMINI_API_KEY`; for `bedrock`, AWS credentials or `AWS_BEARER_TOKEN_BEDROCK`. Or point `ATIF_SQL_LLM_HOST`, or one stage's `ATIF_SQL_LLM_MODEL_<STAGE>` written as `host:name`, at a host that has a credential. A dry run builds its plan with no key set | `packages/atif-models/src/atif_models/infrastructure/readiness.py:51-56`, `packages/atif-models/src/atif_models/infrastructure/readiness.py:348-393`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:103-128`, `packages/atif-analytics/tests/test_analyze_hosts.py:251` |
| `analyze --no-dry-run` exits 78, kind `host_not_ready`, after the run started calling a host | The adapter raised `ProviderMisconfigured` for a named configuration error: an authentication or permission failure, a model the host does not have, a feature the model lacks, a used-up quota, or AWS credentials or an AWS configuration that do not resolve. A client that cannot be built ends the run the same way: a key with whitespace at an end, an `ATIF_SQL_LLM_REGION` that is not a Region code, an endpoint an SDK refuses, a header from the environment the client would still send. So does a stage in which three or more units were rejected with no named cause, no unit was answered, and none failed another way: the message says the host `rejected every request the <stage> stage has sent so far`, and those units are queued for retry with the attempt counted. Any other rejected request, such as a prompt over the model's context window, fails its one unit, which goes to the retry queue with the attempt counted, and the run carries on | Read the hint: it names the variable to check, the model id, or the quota. The rows finished before the rejection are written and stamped, no retry is queued for the rejected units, no later stage runs, and the next run sends those units again | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1340-1367`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1294-1338`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1399-1417`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:342-375`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:155-166`, `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1178-1206` |
| `analyze` exits 64 naming `ATIF_SQL_LLM_FAMILY` or an `ATIF_SQL_LLM_MODEL_<STAGE>` variable, with `the <host> host serves no <family> model` or `the <host> host does not serve <name>` | Settings load refuses a family, or a model name, that the selected host does not serve. `ATIF_SQL_LLM_HOST` defaults to `bedrock`, whose table holds `openai` and `anthropic` models and no `google` one | The message lists the hosts that serve it. Set `ATIF_SQL_LLM_HOST` to one of them, write the model as `host:name`, or unset `ATIF_SQL_LLM_FAMILY` so that the family follows the host | `packages/atif-models/src/atif_models/infrastructure/settings.py:68-85`, `packages/atif-models/src/atif_models/infrastructure/settings.py:133-157`, `packages/atif-models/src/atif_models/domain/registry.py:510-555` |
| `atif-sql examples` raises a bare `KeyError` naming `ARG_EXEMPLARS` or `DESCRIPTIONS` | A catalog drift tripwire firing at example-build time, not query time | Add the missing exemplar or description entry named in the message | `packages/atif-duck/src/atif_duck/domain/examples.py:284-291`, `packages/atif-duck/src/atif_duck/domain/examples.py:325-333` |
| A cron lane logs `analytics not yet installed, skipping` and exits 0 | The resolved CLI predates the `analyze` subcommand; `~/.local/bin/atif-sql` wins over the workspace venv | Check which binary the lane resolved, in the CLI-resolution order the script documents | `scripts/atif-sql-refresh.sh:725-730`, `scripts/atif-sql-refresh.sh:543-550` |
| The refresh log shows `[structural] lane removed 2026-09-27 ...` once an hour | A crontab line still calls the `structural` lane, which the script accepts and exits 0 on | Delete the hourly `structural` crontab line; `atif-sql cron install` prints a reminder comment for it | `scripts/atif-sql-refresh.sh:286-289`, `packages/atif-cli/src/atif_cli/cron.py:536-537` |
| The refresh log shows `vector-probe <corpus>: TRIP median_7=...` after a compact run | The median of that corpus's last 7 nightly probe timings is over 2.0 s: `search` ranks every stored vector, and the store has grown past the point an exact scan stays quick | Move `search` onto a vector index for that store; until then each search pays about the logged `scan_s`. `atif-sql status --vector-probe` repeats one timing on demand | `scripts/atif-sql-refresh.sh:667-677`, `scripts/atif-sql-refresh.sh:709`, `packages/atif-cli/src/atif_cli/vector_probe.py:47` |
| `query`, `read`, `find`, `sessions`, `describe`, `search`, or `analyze` logs `...; reading each session from its stored document instead` and runs slowly, or a full scan exits 70 out of memory | No usable lake holds the corpus (none was built, its schema is stale, or it has not loaded this corpus), so the command stages every session it reads from its stored document on each run | `atif-sql lake status` names the state. `atif-sql lake rebuild` builds the lake, and every `materialize` pass after that keeps it current | `packages/atif-cli/src/atif_cli/app.py:2648-2653`, `packages/atif-cli/src/atif_cli/app.py:3246-3248`, `packages/atif-cli/src/atif_cli/app.py:2488-2494` |
| Exit 78, kind `lake_unavailable`, from `--all-corpora`, `lake verify`, `lake compact`, `embed --prune-orphans`, or `corpus slim` | These have no per-session fallback: there is no lake, it is stale, or the ducklake extension is absent. `embed --prune-orphans --no-dry-run` also exits this way while sessions are pending a lake write | `atif-sql lake rebuild`; for pending sessions, let the next `materialize` pass land them | `packages/atif-cli/src/atif_cli/app.py:2639-2647`, `packages/atif-cli/src/atif_cli/lake.py:402-410`, `packages/atif-cli/src/atif_cli/lake.py:609-611`, `packages/atif-cli/src/atif_cli/app.py:3539-3551`, `packages/atif-cli/src/atif_cli/app.py:3567-3578` |
| `lake verify` exits 65, kind `lake_mismatch`, and stderr lists `DIFFERS <corpus>/<session> <table>` | A session's rows in the lake differ from its artifacts: a lake write is pending, or a write landed while verify ran | Run it again. If it still differs, `atif-sql materialize` retries pending lake writes and `atif-sql lake rebuild` reloads every corpus from its artifacts | `packages/atif-cli/src/atif_cli/lake.py:442-468` |
| `materialize` prints `LAKE PENDING N session(s)`, or `query` warns that sessions `are pending a lake write` | The pass published the sessions and the lake write failed or was cut off. The ids sit in `<corpus>/sink_pending.json`, and those rows show the previous materialize until they land | Nothing to repair by hand: the next pass hands them over again. `atif-sql status` counts them in its lake section | `packages/atif-cli/src/atif_cli/app.py:1026-1030`, `packages/atif-cli/src/atif_cli/app.py:2656-2664`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:374-390` |
| `corpus slim --no-dry-run` exits 65 or 78 | A corpus kept its per-session parquet because the lake differs from it (65) or does not hold it (78). Exit 70 means a file could not be compressed | Read `parquet_note` in the report; run `atif-sql materialize` or `atif-sql lake rebuild`, then slim again | `packages/atif-cli/src/atif_cli/corpus.py:301-322`, `packages/atif-cli/src/atif_cli/corpus.py:443-449` |
| `search` or `status --vector-probe` exits 78, kind `extension_missing`, or `query` logs `message_embeddings binds empty` | An embeddings store exists and the lance DuckDB extension is not installed. No reading command downloads it | `atif-sql embed --install-extension` (a one-time download). `atif-sql status` shows `vector search: extension_missing` until then | `packages/atif-cli/src/atif_cli/app.py:3987-4001`, `packages/atif-cli/src/atif_cli/app.py:1698-1707`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1642-1649` |
| `embed` or `search` exits 78 saying `the gemma embedding provider needs <module>, which is not installed` | The local provider is selected, by `ATIF_SQL_EMBED_PROVIDER=gemma` or because the corpus holds no paid provider's store, and the optional `local` extra (`onnxruntime`, `tokenizers`, `numpy`, `huggingface-hub`) is not installed. `embed` stops before it downloads or writes anything | The hint carries the command: `uv tool install 'atif-sql[local]'`, or `uv sync --all-packages --extra local` in a checkout. Or set `ATIF_SQL_EMBED_PROVIDER` to one of the paid providers the hint lists, each of which bills its own account: `cohere` on Amazon Bedrock, `openai`, `google`, or `cohere-api`. The refresh lane resumes by itself on the tick after either | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:97-103`, `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:142-159`, `packages/atif-embed/src/atif_embed/infrastructure/providers.py:64-96`, `packages/atif-embed/src/atif_embed/domain/errors.py:88-98` |
| `embed` or `search` exits 78 saying `the <provider> embedding provider needs an API key for <host>, and <VARIABLE> is not set` | A vendor API provider (`openai`, `google`, or `cohere-api`) is selected, by `ATIF_SQL_EMBED_PROVIDER` or because the corpus holds that provider's store, and none of its key variables is set. The same exit with `API key in <VARIABLE> begins or ends with whitespace, so no request is sent with it` means the key is set and padded, often by a line break from a file. A real `embed` run stops before it downloads the lance extension, reads the corpus, or touches the store | Set the variable the message names (`OPENAI_API_KEY`; `GOOGLE_API_KEY` or `GEMINI_API_KEY`; `CO_API_KEY`), or select another provider with `ATIF_SQL_EMBED_PROVIDER`. Under `cohere-api`, a message that says `needs cohere, which is not installed` means the optional `cohere` extra is absent, and the hint carries `uv tool install 'atif-sql[cohere]'` | `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:206-226`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:243-258`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:229-240`, `packages/atif-embed/src/atif_embed/infrastructure/providers.py:64-96`, `packages/atif-embed/src/atif_embed/application/embed.py:124-127` |
| `embed` or `search` exits 78 saying `<host> rejected the API key of the <provider> embedding provider`, `<host> has no embedding model`, or `<host> refused the <provider> embedding provider's request` | The vendor API answered a request with an authentication error or an unknown model, which ends the run at that request with no retry. Or a call ended with three or more texts refused one at a time, no request answered since the embedder was built, and no request lost to a transient failure or a used-up quota, which the adapter takes to be about the configuration and not about a text. One or two refused texts cost their own rows, and the run goes on | Check the key in the variable the hint names, then `ATIF_SQL_EMBED_MODEL_ID` and `ATIF_SQL_OUTPUT_DIMENSION` against what the provider accepts. The message of a rejected key carries the HTTP status and none of the vendor's body | `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:770-800`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:922-929`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:831-840`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:883-895`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1181-1185` |
| `embed` or `search` exits 78 saying `this corpus holds embedding stores from more than one paid provider`, or that `ATIF_SQL_LANCE_URI` names a store stamped with `a model no embedding provider writes` | `ATIF_SQL_EMBED_PROVIDER` is unset, so the corpus's stores decide the provider, and they do not: stores of two or more paid providers hold vectors, each billing a different account, or the one named store carries a stamp no table row claims. No provider is guessed | Name the provider with `ATIF_SQL_EMBED_PROVIDER`; the hint lists the candidates and who bills under each. An API key in the environment does not change the decision | `packages/atif-embed/src/atif_embed/domain/provider_default.py:65-78`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:345-357`, `packages/atif-embed/src/atif_embed/domain/provider_table.py:269-282`, `packages/atif-embed/src/atif_embed/domain/errors.py:114-141` |
| `embed` exits 70 saying `the account behind the <provider> embedding provider is out of quota` | A vendor API answered with a quota error. The call keeps the vectors it already has and sends no further request; the error is raised when no vector came back, or on the next call | Run again once the quota resets or the account is topped up; the rows embedded so far are stored. The error is not terminal, which is why the exit code is 70 and not 78 | `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:818-829`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1066-1068`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1110-1111`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1198-1199` |
| `embed` exits 70 saying `the <provider> provider answered 9 requests in a row with another number of vectors than texts` | A vendor API answered nine requests in a row, within one call, with a count of vectors that differs from the count of texts. Such an answer can't be matched to rows, so each of its texts is sent once more alone; at the ninth in a row the call stops, keeps the vectors it has, and sends nothing more in the run | The rows embedded so far are stored. The error is not terminal, so the next run picks the rest up; if it stops at the same rows each time, those rows are ones the provider does not embed | `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:842-864`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:946-977`, `packages/atif-embed/tests/test_pydantic_ai_embedder.py:1381` |
| `search --mode dense` exits 2, kind `no_embeddings`, right after `ATIF_SQL_EMBED_PROVIDER` or `ATIF_SQL_GEMMA_VARIANT` changed | Each provider has a store of its own under the corpus, and Gemma one per variant: `embeddings_lance` for `cohere`, `embeddings_lance_gemma_q4` and `embeddings_lance_gemma` for Gemma, and `embeddings_lance_openai`, `embeddings_lance_google`, and `embeddings_lance_cohere_api` for the three vendor API providers. The newly selected store is empty, and the others are untouched | Set the variable back, or embed under the new selection: `atif-sql embed --all --dry-run` previews the run and names the provider and the store, and `atif-sql embed --limit N` or `--all` runs it, which is paid under each provider but `gemma` | `packages/atif-embed/src/atif_embed/domain/provider_table.py:239-255`, `packages/atif-embed/src/atif_embed/infrastructure/settings.py:486-493` |
| `query` exits 70, kind `sandbox_refused` | The statement's kind is not on the sandbox's allowlist: `COPY`, `EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE`, `EXECUTE`, any `PRAGMA`, or a `PIVOT` with no `IN` list. Nothing in the batch ran | Print results on stdout instead of writing a file. For a `PRAGMA`, use `pragma_table_info('t')`, `DESCRIBE`, or `SHOW`; for the pivot, name its columns with `IN (...)` | `packages/atif-cli/src/atif_cli/app.py:569-610`, `packages/atif-cli/src/atif_cli/app.py:2442-2446` |
| `query` prints a JSON object with `"truncated": true` where an array was expected, or a table that ends with a `truncated:` line, and exits 0 | An output cap cut the result: `--max-rows` or `--max-cell-chars`, or `ATIF_SQL_QUERY_MAX_ROWS` or `ATIF_SQL_QUERY_MAX_CELL_CHARS` set in the environment. Rows past the cap were not read, and a clipped cell reads `...[N chars clipped]...` | `env` shows whether the harness set the variables. Narrow the query, or pass `--max-rows 0 --max-cell-chars 0` to lift the caps for one call | `packages/atif-cli/src/atif_cli/app.py:461-499`, `packages/atif-cli/src/atif_cli/output.py:36-43`, `packages/atif-cli/src/atif_cli/output.py:503-509` |
| `read` returns fewer steps than the session has, with `truncated`, `more_before`, or `more_after` set | Its budget: 60 steps and 32,000 characters per call | Call again from `next_from` (or back from `prev_to`), or pass `--max-steps`, `--max-chars`, or `--full` | `packages/atif-cli/src/atif_cli/read.py:79-84` |
| `read`, or `find --session`, exits 64 `ambiguous_session` or 65 `session_not_found`; `read` exits 65 `step_not_found` | The prefix starts more than one session id; no id in this corpus starts with it; `--around` or `--uuid` names no step of the session | Give more of the id. `atif-sql sessions` lists ids with a `ref` that `read` takes as is. An id from the other agent needs `--agent`, and a session shows up only once `materialize` has run | `packages/atif-cli/src/atif_cli/read.py:688-714`, `packages/atif-cli/src/atif_cli/read.py:935-957` |
| `sessions`, `find`, or `search` exits 64 naming `--since`, `--until`, or `--kind`; `find` exits 64 on its pattern | The value is outside the shared grammar: a time is a span (`90m`, `12h`, `30d`, `2w`), an ISO 8601 date or timestamp, or `all`, inside the years 1 to 9999; a kind is `interactive`, `one_shot_job`, `turn_audit`, or `all`. Under `--regex` the pattern must be a valid regular expression that does not match the empty string | The message names the flag and the accepted forms | `packages/atif-cli/src/atif_cli/scope.py:58-105`, `packages/atif-cli/src/atif_cli/scope.py:127-148`, `packages/atif-cli/src/atif_cli/find.py:431-435` |
| `analyze`, `embed`, or `search` exits 64 with `Unknown option: --agent` | Those three take no `--agent`. They read the corpus from `ATIF_SQL_AGENT`, or from `--corpus-root` | `ATIF_SQL_AGENT=codex atif-sql search '<text>'`, or `--corpus-root ~/.atif-sql/corpus/codex` | `packages/atif-cli/src/atif_cli/app.py:3480-3481`, `packages/atif-cli/src/atif_cli/app.py:3472-3473`, `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:97-98` |
| `--agent codex` returns Claude Code sessions or exits 65 `session_not_found`, or `materialize --agent codex` exits 78 saying one corpus holds one agent | `ATIF_SQL_CORPUS_ROOT` is exported, and a root set explicitly wins over the one `--agent` derives. The same holds for `ATIF_SQL_SOURCE_ROOT` | `atif-sql status --agent codex` prints the `corpus root:` it resolved. Unset the variable when working with both agents, or pass `--corpus-root` on each call; `sessions.agent` says which agent a row came from. [Configuration](../reference/configuration.md#which-corpus-a-command-reads) has the rule for all three variables | `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:110-123`, `packages/atif-cli/src/atif_cli/app.py:1245-1257`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1704-1707` |
| `analyze --review` counts sessions as `unnarrated` and stores no finding for them | On the default route a review reads narrations first, so a session with none, or one that grew past its last narrated step, waits | Narrate first, or pass both flags in one run. `atif-sql analyze --narrate --no-dry-run` also runs and bills the four default stages; add `--skip-classify --skip-conflicts --skip-friction --skip-perceived` to pay for narration alone. `ATIF_SQL_REVIEW_ROUTE=steps` reads every step with no narration, at a higher cost | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:49-58`, `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:135-140` |
| `session_reviews.dropped` is above 0, or a review stored fewer findings than expected | The quote check dropped each finding with a quote that is not verbatim in the step it names | `atif-sql query "SELECT session_id, dropped, dropped_reasons FROM session_reviews WHERE dropped > 0"`. Nothing to fix: a dropped finding is counted and never stored | `packages/atif-analytics/src/atif_analytics/domain/review.py:277-325` |
| One Codex session fails conversion on a `rollout-*.jsonl.zst` file while the rest of the pass succeeds | The compressed rollout is not zstd, is empty, ends inside a frame, or decodes past a bound: 1 GiB in all, 128 MiB in one line, 4,194,304 lines, or 16,777,216 JSON values | The failure is that one session's: the pass reports it under `failures` and converts the rest | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:100`, `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:108`, `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:121` |

## Log and error surfaces

There is no structured-logging platform, no log file the application writes,
and no observability bootstrap. The whole surface is loguru on stderr plus the
shell-side refresh log.

| Surface | Where it emits | What to grep for | Citation |
| --- | --- | --- | --- |
| The one loguru sink | stderr, WARNING and above unless `ATIF_SQL_LOG_LEVEL` sets another level; `logger.remove()` deletes loguru's default handler first | `WARNING` / `ERROR`; INFO and DEBUG lines appear only under `ATIF_SQL_LOG_LEVEL=INFO` or `DEBUG` | `packages/atif-cli/src/atif_cli/app.py:4597-4608` |
| Classified error envelope, pipe form | stderr, one JSON object | `"error"`, `"kind"`, `"hint"` | `packages/atif-cli/src/atif_cli/errors.py:120-128` |
| Classified error, TTY form | stderr, one line plus an optional hint line | `[<kind>]` at line start, then `hint:` | `packages/atif-cli/src/atif_cli/output.py:572-575` |
| Process exit code | the shell | the reachable `EXIT_CODES` values | `packages/atif-cli/src/atif_cli/errors.py:30-84` |
| Per-session materialize failures | stderr, table format only | `FAILED <session_id>:`, `UNREADABLE <session_id>`, `REJECTED '<name>'`, and `LAKE PENDING` | `packages/atif-cli/src/atif_cli/app.py:1026-1048` |
| Materialize report | stdout, JSON on a pipe | `unreadable`, `failures`, `removed_session_ids` | `packages/atif-cli/src/atif_cli/app.py:976-1007` |
| Lake state | `atif-sql lake status` stdout; `atif-sql status` folds the same into its lake section | the state, the corpora the lake holds, and this corpus's pending sessions | `packages/atif-cli/src/atif_cli/lake.py:376-415`, `packages/atif-cli/src/atif_cli/app.py:1683` |
| Corpus freshness | `atif-sql status` stdout | `watermark_age_seconds`, `staleness`, `source_root` | `packages/atif-cli/src/atif_cli/app.py:1953-1983` |
| DDL failure narration | stderr via `logger.exception`, with loguru's decorated traceback, then re-raised | `Failed to register raw readers over`, `Failed to register derived views`, `Failed to register macros` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:802`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1506`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:2199` |
| Torn-session exclusion | stderr WARNING, one line per excluded dir | `Skipping incomplete session dir` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:377-381` |
| Unreadable-store fallback | stderr WARNING at VSS bind | `holds a dataset the lance extension can't open` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1668-1680` |
| Empty-store fallback | stderr WARNING at VSS bind | `No Lance embeddings table at` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1682-1688` |
| Unreadable-source warnings | stderr WARNING during the scan | `NOT treated as deleted`, `NOT treating it as deleted` | `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:176`, `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:354` |
| Source-removal marking suppression | stderr WARNING | `not marking any session source-removed`, `keeping session` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1727`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1256` |
| Watermark degradation | stderr WARNING | `treating corpus as unmaterialized` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:451`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:454`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:465` |
| Retry narration | stderr WARNING, one per backoff | `model request retry` (LLM, on each host), `Retrying` … `seconds as it raised` (embeddings on Bedrock), `Embedding request failed on attempt` (embeddings on a vendor API) | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1119-1128`, `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:94-101`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:557-567` |
| Degraded-effort retry | stderr WARNING | `length stop at effort=`, after the provider tag (`openai-bedrock`, `anthropic-bedrock`, `openai`, `anthropic`, or `google`) | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1233-1239`, `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:343-345` |
| Cost-ceiling events | stderr, WARNING or ERROR at 3 consecutive skips | `cost ceiling hit` | `packages/atif-analytics/src/atif_analytics/application/analyze.py:239-249`, `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:236` |
| Terminally failed embed batch | stderr ERROR | `failed terminally` (Bedrock), `failed for good` (a vendor API), `the next run re-picks these rows` (both) | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:378-385`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:810-815` |
| Clipped embedding input | stderr WARNING | `Clipping text at position` (Bedrock and the local model), `are over the` … `provider's cap` (a vendor API), `content past the cap will not match a search` (each of them) | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:333-339`, `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:494-500`, `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:1118-1126` |
| Refresh-script log | a file appended under the script's `.run/` sibling (or `ATIF_SQL_REFRESH_RUN_DIR`), one `date -Is`-stamped line per event; past `ATIF_SQL_REFRESH_LOG_MAX_SIZE` (default `10M`) a lane renames it to `atif-sql-refresh.log.1` and keeps the newest `ATIF_SQL_REFRESH_LOG_KEEP` (default 3) rotated files, so an older event can sit in `.log.1` to `.log.3`; the directory is gitignored, so the path is named in prose only | `refresh complete (mode=`, `skip[`, `TERMINAL:`, `FATAL:` | `scripts/atif-sql-refresh.sh:273-276`, `scripts/atif-sql-refresh.sh:1052`, `scripts/atif-sql-refresh.sh:569-621` |
| Refresh log, machine-read subset | `atif-sql cron status` stdout | only the completion and skip line shapes are parsed, from the rotated files and the live log, oldest first | `packages/atif-cli/src/atif_cli/cron.py:119-120`, `packages/atif-cli/src/atif_cli/cron.py:231-248` |
| Lane lock state | `atif-sql cron status`, from a nonblocking flock probe plus the pidfile | `RUNNING (pid …)` versus `idle` | `packages/atif-cli/src/atif_cli/cron.py:398-413`, `packages/atif-cli/src/atif_cli/cron.py:416-433` |
| Embed terminal marker | one file per corpus beside the refresh log; four lines: store path, store mtime, reason, and the cause state (the provider in force with its install and readiness, the keys file's time and size, a checksum of the embedding model and width settings) | the reason string, parsed out of the exit-78 envelope | `scripts/atif-sql-refresh.sh:893-898` |
| Analytics durable state | `<corpus_root>/analytics/state.db`, sqlite in WAL mode, no read command | `retry_queue`, `budget_skips`, `session_checkpoint` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:117-119`, `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:46-64` |
| Analyze summary | stdout JSON | `budget_exhausted`, `llm_spent_usd`, `consecutive_skips` | `packages/atif-analytics/src/atif_analytics/application/analyze.py:250`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:273-275` |
| Per-session loss accounting | `loss_report.json` inside each corpus session dir | `gaps_observed`, `records_dropped`, `records_total` | `packages/atif-converter/src/atif_converter/domain/fidelity.py:188-211` |

These properties of this surface change how you read it.

**Everything below WARNING is hidden by default.** `main()` takes the level
from `ATIF_SQL_LOG_LEVEL` (default `WARNING`; an unknown level falls back to it
with a warning). There is no `--verbose` and no `--log-level`, and `LOGURU_LEVEL`
has no effect: `logger.remove()` deletes the default handler that would honor
it (`packages/atif-cli/src/atif_cli/app.py:4597-4608`). The INFO lines that
narrate a materialize pass
(`packages/atif-corpus/src/atif_corpus/application/materialize.py:1869-1883`) or
an embed backfill
(`packages/atif-embed/src/atif_embed/application/embed.py:305-311`) appear only
under `ATIF_SQL_LOG_LEVEL=INFO`, and each pool worker, materialize's and the lake
loader's, reads the same variable (`packages/atif-cli/src/atif_cli/app.py:1053`).

**A `logger.exception` traceback on stderr is not a crash.** The registration
path logs and re-raises, so the decorated traceback is followed by the JSON
envelope and a classified exit code
(`packages/atif-duck/src/atif_duck/infrastructure/registry.py:799-802`). Read
the last stderr line, not the first.

## First-checks ladder

Cheapest first. Steps 1 through 6 are free and read-only; step 10 spends money.

1. **Read the exit code.** It partitions the problem before you read any text:
   64 means your input, 65 means the object cannot be bound or found, 70 means the
   adapter or the query sandbox, 77 means the process runs as root, 78 means
   an operator is required, and 1 means the taxonomy did not cover it.
   `packages/atif-cli/src/atif_cli/errors.py:30-84`
2. **Read the last line on stderr.** On a pipe it is the JSON envelope with
   `kind`, `message`, and `hint`; on a TTY it is `[kind] message` plus a
   `hint:` line. The hint names the recovery command in most cases.
   `packages/atif-cli/src/atif_cli/output.py:564-578`
3. **Run `atif-sql status`.** It replays the exact planning decision
   `materialize` would make, without converting anything, so its
   `stale / up-to-date / live` split answers "would a pass do anything right
   now?", and it prints the resolved `source_root` and `corpus_root`, which is
   how a wrong-root problem becomes visible. Its `lake:` and `vector search:`
   lines say whether `query` reads the lake and whether `search` can reach a
   store.
   `packages/atif-cli/src/atif_cli/app.py:1890-1897`,
   `packages/atif-cli/src/atif_cli/app.py:1928-1929`,
   `packages/atif-cli/src/atif_cli/app.py:1947-1948`
4. **Run `atif-sql schema` or `atif-sql examples`.** Both answer from the
   static catalog with no DuckDB connection, so they work on an unmaterialized
   corpus and separate "my SQL is wrong" from "the corpus is not there". Every
   example is executed by the test suite against a fixture corpus, so a
   verbatim copy is known to parse. `atif-sql describe <view>` then opens the
   corpus for one view: its columns as bound, its row count, the span of its
   first timestamp column, and two sample rows, which tells an empty view from
   a filter that excludes every row.
   `packages/atif-cli/src/atif_cli/app.py:4348-4349`,
   `packages/atif-cli/src/atif_cli/app.py:4230-4232`,
   `packages/atif-cli/src/atif_cli/app.py:4242-4244`,
   `packages/atif-cli/src/atif_cli/describe.py:77-116`
5. **Cross-check `status`'s session count against the view.** `atif-sql query
   --no-lake 'SELECT count(*) FROM sessions'` applies the meta gate; `status`
   counts directories. A gap is the number of dirs the gates excluded (a torn
   dir, a rejected name, no stored document), and each one also emits a
   WARNING naming itself.
   `packages/atif-duck/src/atif_duck/infrastructure/registry.py:377-381`
6. **Run `atif-sql cron status`.** For anything that failed unattended: per
   lane it reports whether the flock is held and by which pid, the last
   completion with its exit code, the last skip, and a log tail. The lock probe
   acquires and releases nonblocking, so it perturbs no running lane. It finds
   the refresh script from your crontab's lane lines, so it needs `--script`
   only when the lanes aren't in your crontab and the CLI isn't installed from
   a checkout.
   `packages/atif-cli/src/atif_cli/cron.py:542`,
   `packages/atif-cli/src/atif_cli/cron.py:576-609`
7. **Look for a terminal marker file** beside the refresh log. Its presence is
   why an embed stopped being attempted; it holds the store path, the mtime it
   was keyed on, the reason, and a cause line: the provider in force with
   whether it was installed and ready to call, the keys file's time and size,
   and a checksum of the embedding model and width settings (a state that
   changes with each, never a value). The mtime is the newest one of anything
   under the store directory, so any change inside the store clears it on the
   next tick, an in-place repair of a manifest under `embeddings.lance/_versions`
   included. A replaced keys file, or a changed `ATIF_SQL_EMBED_MODEL_ID` or
   `ATIF_SQL_OUTPUT_DIMENSION` in the lane's environment, clears it too; the
   same two settings corrected in a `.env` file do not.
   `scripts/atif-sql-refresh.sh:864-885`, `scripts/atif-sql-refresh.sh:498-520`
8. **Query `state.db` directly** at `<corpus_root>/analytics/state.db`. There
   is no CLI or SQL surface over it. `retry_queue` rows with `attempts >= 5`
   and `completed_at IS NULL` are permanently blocked and need manual
   clearing; `budget_skips` rows are the consecutive-skip streak. The friction
   pipeline's name is `user_friction`, and narrate and review appear under
   their own names.
   `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:42-56`
9. **Raise the log level** if the WARNING lines were not enough.
   `ATIF_SQL_LOG_LEVEL=DEBUG` shows the DEBUG narration of the staging sweep,
   the mid-scan races, the atomic-write tmp cleanups, and every view and macro
   registration.
   `packages/atif-cli/src/atif_cli/app.py:4421`
10. **Only now re-run a billable command**, and bound it: `analyze` defaults to
    a dry run and needs `--no-dry-run` to spend, and `embed` refuses to run
    without `--limit N` or `--all`. `atif-sql search` in its `hybrid` and `dense`
    modes embeds the query once per run with the selected embedding provider,
    which is a paid call under each provider but `gemma`;
    in its default mode it ranks text and calls no model, and the default is
    `lexical` unless `ATIF_SQL_SEARCH_MODE` names another.
    `packages/atif-cli/src/atif_cli/app.py:2934`,
    `packages/atif-cli/src/atif_cli/app.py:3468`,
    `packages/atif-cli/src/atif_cli/app.py:4043`

## Known incident patterns

- **`EmbeddingStoreSchemaStale` and the silent retry storm:** a store state no
  retry can clear once retried on every 10-minute tick for days with
  no escalation, because every failure exited alike. Signal: an embed failing
  identically every tick with no operator ever paged. Mitigation: the terminal
  flag on the error, exit 78 as its own code, and a marker keyed on the store
  path, its mtime, the provider in force with whether it is installed and
  ready to call (its API key set where it reads one), the keys file, and the
  embedding model and width set in the lane's environment, that suppresses
  retries until one of them changes. `packages/atif-embed/src/atif_embed/domain/errors.py:14-26`,
  `scripts/atif-sql-refresh.sh:753-774`
- **Destroy-and-rebuild on a missing column:** raising a rebuild-demanding
  error for a store that merely predates the `text_hash` stamp rebuilt both
  production corpora at the cost of a full Cohere re-embed. Signal: a full
  re-embed triggered by a schema read rather than by a provider change.
  Mitigation: additive drift now migrates online via `ALTER TABLE ... ADD
  COLUMN ... DEFAULT` and a sentinel that re-embeds incrementally through the
  ordinary staleness path, so search stays online throughout.
  `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:535-543`,
  `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:366-402`
- **Corpus-slug collapse:** setting only `ATIF_SQL_SOURCE_ROOT` points one
  corpus's source at another root's transcripts while the corpus root still
  slugs from `CLAUDE_CONFIG_DIR`, so two corpora collapse onto one slug
  (verified live 2026-08-23). Signal: two config roots,
  one corpus directory, and sessions from both interleaved. Mitigation: every
  tick exports both `CLAUDE_CONFIG_DIR` and `ATIF_SQL_SOURCE_ROOT` per corpus.
  `scripts/atif-sql-refresh.sh:140-147`, `scripts/atif-sql-refresh.sh:1000-1001`
- **Divergence from harbor's conversion:** the ATIF v1 converters are ports of harbor's private ones,
  held to parity with 0.31.0, and harbor keeps changing those files upstream. Signal:
  `test_harbor_oracle.py` reports a golden diff after a harbor bump, or the live
  parity test names diverging JSON paths. Mitigation: each diff is a decision to
  follow upstream or not, and a decision not to follow is named in the oracle's
  `DELIBERATE_DIVERGENCES`; re-freeze the goldens with `ATIF_FREEZE_GOLDENS=1`
  only after it (`packages/atif-converter/tests/test_harbor_oracle.py:31`). `packages/atif-converter/tests/harbor_oracle.py:63`
- **`SourceMutatedDuringConversion`:** a session that resumes writing
  mid-conversion would yield a census, a document, and an `edges.jsonl` each
  describing different bytes. Signal: one session failing with a
  `N source file(s) changed` message while its siblings succeed. Mitigation: the
  files are read once, fingerprinted in the same pass that parses them, and the
  fingerprints are re-checked (stat and digest) once the artifacts are built,
  refusing rather than publishing; retrying once the session goes quiet succeeds.
  `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:191-205`,
  `packages/atif-converter/src/atif_converter/application/emit_codex.py:107-122`
- **`SuspiciousEmptyScanError`:** a wrong `source_root` (a typo, an unmounted
  disk, a stale env var) makes the scan empty, and the pass would then
  mark the entire corpus source-removed. Signal: exit 78 with kind `suspicious_scan`,
  the scanned root and the materialized session count in the message, and nothing
  marked. Mitigation: the guard runs before any session is marked and refuses the
  pass; an operator who genuinely emptied the source tree deletes the corpus
  directory explicitly.
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:182-192`,
  `packages/atif-corpus/src/atif_corpus/application/materialize.py:1713-1719`
- **Absence mistaken for deletion:** `Path.glob` swallows `PermissionError` and
  yields nothing, which would make every session under an unlistable project
  directory look deleted. Signal: a WARNING naming the directory count, and a pass
  that marked nothing. Mitigation: only `FileNotFoundError` on `stat` counts
  as gone; an unlistable directory disables source-removal marking for the whole
  pass, and the affected session ids are resolved from the watermark so their
  entries are retained.
  `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:120-132`,
  `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:160-180`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1720-1729`
- **Lane-lock inheritance through fd 9:** the refresh lane's flock is held by
  an open descriptor, not by a pid, so a descendant that inherits it keeps the
  lane locked for as long as it lives: a lane that stops doing work while
  every log line still reads like a clean single-flight. Signal: `cron status`
  reporting a held lock with no corresponding work in the log. Mitigation:
  every `atif-sql` invocation in the script closes fd 9 with `9>&-`, while the
  parent keeps its own.
  `scripts/atif-sql-refresh.sh:633-637`
- **`AWS_PROFILE` reaching a Bedrock call:** an inherited profile name with no
  matching `~/.aws/config` entry makes botocore raise `FileNotFoundError` at
  credential resolution, killing the lane before it reaches Bedrock at all.
  Signal: an llm lane failing instantly with a credential-resolution error
  rather than a Bedrock one. Mitigation: the script unsets `AWS_PROFILE` and
  `AWS_DEFAULT_PROFILE`, and authenticates from a run-time-read bearer token or
  the default credential chain.
  `scripts/atif-sql-refresh.sh:264-269`, `scripts/atif-sql-refresh.sh:354-372`
- **The `FidelityGap` members:** these are documented, verified upstream
  losses, not defects: non-message records dropped, the parent chain flattened
  by timestamp sort, subagents inlined rather than embedded, compaction
  summaries unhandled, the cache split only partially preserved, and the event
  uuid not preserved. Gap 1 (workflow-nested subagents missed by harbor's own
  discovery) is retired, because the converter discovers every side file itself.
  Three members aren't upstream's: `model_call_records_unread` says the session has a
  `*.jsonl.record` file, Claude Code's record of model calls made outside the
  main thread, which no converter reads; `call_started_records_unread` says it
  holds `call-started` records, which are counted and dropped; and
  `wire_tool_inputs_unread` says an assistant record carries a second copy of a
  tool call's input that differs from the stored one, or has no stored one in the
  same record to compare with. Codex has
  its own list, `CodexFidelityGap`, with every value prefixed `codex_`. Signal: `records_dropped > 0` or a non-empty `gaps_observed` in a
  `loss_report.json`. Mitigation: none is intended; the converter's job is
  honest loss accounting, and unit tests pin each gap so a harbor bump that
  changes behavior trips the suite.
  `packages/atif-converter/src/atif_converter/domain/fidelity.py:92-173`,
  `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:93-192`
- **Budget overshoot and the starved stage:** the cost ceiling stops dispatch
  at an 8-unit batch boundary rather than capping spend exactly, and a stage
  the ceiling keeps cutting off starves run after run. Signal:
  `cost ceiling hit` WARNINGs naming the same stage on consecutive runs, which
  become the ERROR line at 3 consecutive budget skips. Mitigation: read `llm_spent_usd` in
  the summary rather than treating the ceiling as a hard cap. The streak is
  cleared only when a stage finishes inside its budget, so a stage that aborts
  mid-chunk on the ceiling holds its streak, and a mid-stage abort leaves
  nothing durable behind: no checkpoint, no cache row, no retry entry for the
  unstarted units.
  `packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:164-175`,
  `packages/atif-analytics/src/atif_analytics/application/analyze.py:235-269`
- **Deterministic truncation and the one-rung ladder:** resending a truncated
  request (a response the host cut at the output cap, which reaches the adapter
  as the finish reason `length` on each route) with identical parameters
  truncates identically and doubles the bill, so the single retry degrades the
  effort instead, in the field the model's family takes it in. Signal: a
  `length stop at effort=high` WARNING followed by a retry queue entry.
  Mitigation: the adapter's degrade ladder, which a call walks down until the
  request the host receives changes. The
  registry gives each model the effort `high`, so `high` to `medium` is the step
  a stage takes unless `ATIF_SQL_LLM_EFFORT_NARRATE` or
  `ATIF_SQL_LLM_EFFORT_REVIEW` set another level for those two stages, and a
  second truncation raises `ProviderUnavailable` for the retry queue. Usage is
  accumulated before the finish reason is read, so a truncated call still counts
  against the budget.
  `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:189-201`,
  `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1224-1243`,
  `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1434-1439`
- **The `EmbeddingProviderMismatch` twin:** the class exists independently in
  two packages with different bases (a `DomainError` in atif-embed, a bare
  `Exception` in atif-duck) because the independence contract forbids the
  import. Signal: an unhandled traceback with exit 1 instead of the classified
  exit 65. Mitigation: `REGISTRATION_ERRORS` widens the caught tuple to cover
  both, and a test reads both twin modules as source text to require the shared
  recovery hint appear after the `raise` keyword in each.
  `packages/atif-cli/src/atif_cli/duck_errors.py:16-42`,
  `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:5-16`

## See also

- [processes](../behavior/processes.md)
- [module map](../architecture/module-map.md)
- [business logic](business-logic.md)
- [impact analysis](impact-analysis.md)
- [contract map](contract-map.md)
