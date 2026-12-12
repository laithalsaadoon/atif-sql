# atif-sql · Dead code

Measured 2026-12-12 on release 0.10.0 (commit `3181bb2`). The method is in
[How this was measured](#how-this-was-measured), written so the next reader can repeat it.

**Five definitions can be deleted, and 118 names are exported to no one.** Under
`packages/*/src`, six public top-level definitions are used by nothing: no tracked file outside the
docs imports, calls, or reads them, and their own module does not either. Five are first-party code
and can go, with their `__all__` entry where they have one. The sixth sits in the vendored harbor
tree, which stays byte for byte upstream, so it stays. No file is dead, and no import is dead outside
one package's three `__init__.py` files.

The longer tables record a narrower defect: a name in a module's `__all__` that only its own module
uses. That code runs. What nothing consumes is the export declaration, so the fix is a shorter
`__all__`, and the table exists so that a reader about to import one of these names knows that no
other module has needed it yet.

## Unreferenced definitions

Each row's only occurrences outside `docs/` and `site/` are its definition and, where the last
column says so, a string in its module's `__all__`.

| Symbol | Defined at | In `__all__` |
| --- | --- | --- |
| `is_interrupt` | `packages/atif-analytics/src/atif_analytics/domain/authorship.py:192` | yes |
| `DROP_REASONS` | `packages/atif-analytics/src/atif_analytics/domain/review.py:193` | yes |
| `validate_trajectory` | `packages/atif-converter/src/atif_converter/domain/atif/trajectory_validator.py:225` | no (the module declares none) |
| `codex_edge_ids` | `packages/atif-converter/src/atif_converter/domain/codex_edges.py:175` | yes |
| `COMPRESSED_TRANSCRIPT_SUFFIX` | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:79` | no (the module declares none) |
| `LAKE_TABLE_NAMES` | `packages/atif-duck/src/atif_duck/domain/lake.py:254` | yes |

What does each one's job instead:

- `is_interrupt` is the Python twin of a test that only SQL runs: `session_outcomes` counts
  interrupts with atif-duck's own predicate
  (`packages/atif-duck/src/atif_duck/infrastructure/authorship.py:94`). The `INTERRUPT_PREFIXES`
  table it reads stays when the function goes: the twin-pin test requires the literal
  (`packages/atif-duck/tests/test_authorship_twin_pin.py:36-45`).
- `DROP_REASONS` lists the values of the `DropReason` literal, and the citation check is typed with
  the literal itself (`packages/atif-analytics/src/atif_analytics/domain/review.py:268`).
- `codex_edge_ids` was written for the enrichment pass, which calls `build_codex_edges` and reads
  the ids off the edges
  (`packages/atif-converter/src/atif_converter/domain/codex_enrichment.py:243`).
- `LAKE_TABLE_NAMES` is the names of `LAKE_TABLES`, and every lake statement iterates the tables
  (`packages/atif-duck/src/atif_duck/domain/lake.py:258-259`).
- `COMPRESSED_TRANSCRIPT_SUFFIX` is the two suffixes joined, and the one function that needs both
  tests them separately
  (`packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:143-144`).
- `validate_trajectory` is harbor's wrapper around its `TrajectoryValidator`. The converter's own
  function of that name calls the class
  (`packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:84-91`). The vendored
  file is compared with upstream by
  `packages/atif-converter/tests/test_vendored_atif.py:98-106`, so deleting the wrapper fails that
  test.

The wheel ships every member as an importable package (`pyproject.toml:93-101`), and
[the public API page](../reference/public-api.md) says no symbol in them carries a compatibility
promise. So "can be deleted" means: nothing in this repository changes behavior, and code outside
it that imported one of these names was never promised it.

## Unreferenced exports

The 118 names below appear in their module's `__all__` and are referenced by no other tracked file
outside `docs/` and `site/`. Each one is used inside its own module, and the last column cites the
first such use. By member: atif-analytics 44, atif-duck 26, atif-cli 23, atif-embed 12,
atif-converter 11, atif-corpus 1, atif-models 1.

| Symbol | Defined at | First use in its module |
| --- | --- | --- |
| `PIPELINE` | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:231` | `:966` |
| `read_goal` | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:231` | `:349` |
| `session_kind` | `packages/atif-analytics/src/atif_analytics/domain/authorship.py:197` | `:220` |
| `CHARS_PER_TOKEN` | `packages/atif-analytics/src/atif_analytics/domain/costs.py:25` | `:28` |
| `CLASSIFICATIONS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:25` | `:69` |
| `CONFLICTS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:26` | `:74` |
| `USER_FRICTION_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:27` | `:79` |
| `PERCEIVED_ERRORS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:28` | `:84` |
| `NARRATION_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:31` | `:89` |
| `STORIES_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:32` | `:94` |
| `SUBAGENT_STORIES_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:35` | `:99` |
| `FINDINGS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:38` | `:104` |
| `REVIEWS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:39` | `:109` |
| `REFUSALS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:50` | `:114` |
| `STATE_DB_FILENAME` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:52` | `:119` |
| `NARRATION_FIELD_MAX_CHARS` | `packages/atif-analytics/src/atif_analytics/domain/models.py:383` | `:403` |
| `STORY_MAX_CHARS` | `packages/atif-analytics/src/atif_analytics/domain/models.py:386` | `:452` |
| `DIGEST_MAX_CHARS` | `packages/atif-analytics/src/atif_analytics/domain/models.py:436` | `:462` |
| `FINDING_SIDE_MAX_CHARS` | `packages/atif-analytics/src/atif_analytics/domain/models.py:490` | `:585` |
| `QUOTE_MAX_CHARS` | `packages/atif-analytics/src/atif_analytics/domain/models.py:493` | `:561` |
| `BoundaryKind` | `packages/atif-analytics/src/atif_analytics/domain/narration.py:102` | `:113` |
| `SUBAGENT_TOOL_NAMES` | `packages/atif-analytics/src/atif_analytics/domain/narration.py:117` | `:668` |
| `PersistedOutput` | `packages/atif-analytics/src/atif_analytics/domain/narration.py:272` | `:548` |
| `escape_step_headers` | `packages/atif-analytics/src/atif_analytics/domain/review.py:158` | `:176` |
| `DropReason` | `packages/atif-analytics/src/atif_analytics/domain/review.py:190` | `:193` |
| `step_haystacks` | `packages/atif-analytics/src/atif_analytics/domain/review.py:219` | `:245` |
| `quote_in_step` | `packages/atif-analytics/src/atif_analytics/domain/review.py:237` | `:288` |
| `Citation` | `packages/atif-analytics/src/atif_analytics/domain/review.py:250` | `:269` |
| `CitationResult` | `packages/atif-analytics/src/atif_analytics/domain/review.py:260` | `:296` |
| `UUID_HEADER_ESCAPE` | `packages/atif-analytics/src/atif_analytics/domain/transcript.py:79` | `:91` |
| `parse_trajectory_step` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:118` | `:283` |
| `read_trajectory` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:272` | `:444` |
| `SOURCE_DIRNAME` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:290` | `:317` |
| `TOOL_RESULTS_DIRNAME` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:291` | `:318` |
| `MAX_TOOL_RESULT_FILE_BYTES` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:300` | `:324` |
| `read_tool_result_file` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:303` | `:464` |
| `QUEUED_EVENT_TYPE` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:338` | `:367` |
| `QUEUED_EVENT_SUBTYPE` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:339` | `:359` |
| `read_task_notices` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:342` | `:460` |
| `read_edges_uuids` | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:384` | `:468` |
| `is_sharded_dir` | `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:35` | `:97` |
| `write_part` | `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:90` | `:162` |
| `read_all` | `packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:114` | `:166` |
| `MAX_ATTEMPTS_DEFAULT` | `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:42` | `:150` |
| `RegisteredConnection` | `packages/atif-cli/src/atif_cli/app.py:1861` | `:1881` |
| `StorageLayout` | `packages/atif-cli/src/atif_cli/corpus.py:85` | `:127` |
| `REFRESH_SCRIPT_NAME` | `packages/atif-cli/src/atif_cli/cron.py:82` | `:260` |
| `REFRESH_LOG_NAME` | `packages/atif-cli/src/atif_cli/cron.py:90` | `:188` |
| `LaneStatus` | `packages/atif-cli/src/atif_cli/cron.py:114` | `:504` |
| `SAMPLE_ROWS` | `packages/atif-cli/src/atif_cli/describe.py:32` | `:92` |
| `describe_view` | `packages/atif-cli/src/atif_cli/describe.py:71` | `:237` |
| `DuckLakeSteps` | `packages/atif-cli/src/atif_cli/embed_lake.py:70` | `:89` |
| `DEFAULT_SINCE` | `packages/atif-cli/src/atif_cli/find.py:41` | `:210` |
| `FindInputError` | `packages/atif-cli/src/atif_cli/find.py:95` | `:155` |
| `FindRequest` | `packages/atif-cli/src/atif_cli/find.py:100` | `:172` |
| `check_pattern` | `packages/atif-cli/src/atif_cli/find.py:227` | `:493` |
| `find_rows` | `packages/atif-cli/src/atif_cli/find.py:246` | `:494` |
| `TURNS_BATCH_SIZE` | `packages/atif-cli/src/atif_cli/lake_sessions.py:68` | `:99` |
| `STEPS_BATCH_SIZE` | `packages/atif-cli/src/atif_cli/lake_sessions.py:72` | `:100` |
| `NO_CAPS` | `packages/atif-cli/src/atif_cli/output.py:156` | `:348` |
| `emit_row_batches` | `packages/atif-cli/src/atif_cli/output.py:409` | `:371` |
| `DEFAULT_CONTEXT` | `packages/atif-cli/src/atif_cli/read.py:88` | `:688` |
| `is_ref` | `packages/atif-cli/src/atif_cli/read.py:152` | `:804` |
| `DEFAULT_LIMIT` | `packages/atif-cli/src/atif_cli/sessions.py:50` | `:191` |
| `list_sessions` | `packages/atif-cli/src/atif_cli/sessions.py:184` | `:392` |
| `PROBE_SQL` | `packages/atif-cli/src/atif_cli/vector_probe.py:47` | `:84` |
| `VectorProbe` | `packages/atif-cli/src/atif_cli/vector_probe.py:58` | `:87` |
| `CODEX_TOOL_IMAGE_MEDIA_TYPES` | `packages/atif-converter/src/atif_converter/domain/blobs.py:96` | `:344` |
| `codex_tool_image_media_type` | `packages/atif-converter/src/atif_converter/domain/blobs.py:339` | `:363` |
| `codex_edge_from_record` | `packages/atif-converter/src/atif_converter/domain/codex_edges.py:116` | `:155` |
| `COMMAND_TOOL_NAME` | `packages/atif-converter/src/atif_converter/domain/codex_nested_calls.py:48` | `:105` |
| `VIA_EXEC` | `packages/atif-converter/src/atif_converter/domain/codex_nested_calls.py:51` | `:110` |
| `PAYLOAD_LIST_MAX_ITEMS` | `packages/atif-converter/src/atif_converter/domain/session_events.py:84` | `:167` |
| `REPORTED_COST_SOURCE_KEY` | `packages/atif-converter/src/atif_converter/domain/session_events.py:380` | `:408` |
| `REPORTED_UNKNOWN_MODEL_COST_KEY` | `packages/atif-converter/src/atif_converter/domain/session_events.py:381` | `:412` |
| `REPORTED_COST_SOURCE_COST_STATE` | `packages/atif-converter/src/atif_converter/domain/session_events.py:383` | `:408` |
| `ARCHIVE_ZSTD_LEVEL` | `packages/atif-converter/src/atif_converter/infrastructure/source_archive.py:51` | `:119` |
| `ArchivedSourceFile` | `packages/atif-converter/src/atif_converter/infrastructure/source_archive.py:65` | `:93` |
| `Compressed` | `packages/atif-corpus/src/atif_corpus/infrastructure/compress_artifacts.py:57` | `:114` |
| `Requires` | `packages/atif-duck/src/atif_duck/domain/examples.py:54` | `:62` |
| `Category` | `packages/atif-duck/src/atif_duck/domain/examples.py:60` | `:63` |
| `Hop` | `packages/atif-duck/src/atif_duck/domain/examples.py:129` | `:162` |
| `IDENTITY_COLUMNS` | `packages/atif-duck/src/atif_duck/domain/lake.py:102` | `:175` |
| `COLLISION_PREFIX` | `packages/atif-duck/src/atif_duck/domain/lake.py:110` | `:187` |
| `INFO_SCHEMA_VERSION` | `packages/atif-duck/src/atif_duck/domain/lake.py:113` | `:382` |
| `INFO_SCHEMA_DIGEST` | `packages/atif-duck/src/atif_duck/domain/lake.py:114` | `:383` |
| `INFO_COLUMNAR_SCHEMA` | `packages/atif-duck/src/atif_duck/domain/lake.py:115` | `:384` |
| `LAKE_INFO_COLUMNS` | `packages/atif-duck/src/atif_duck/domain/lake.py:121` | `:268` |
| `CORPORA_COLUMNS` | `packages/atif-duck/src/atif_duck/domain/lake.py:122` | `:272` |
| `FIND_TEXT_DDL` | `packages/atif-duck/src/atif_duck/infrastructure/find_text.py:134` | `:217` |
| `DUCKLAKE_EXTENSION` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:113` | `:294` |
| `CLEANUP_GRACE_HOURS` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:142` | `:1370` |
| `LakeExtensionMissingError` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:169` | `:319` |
| `RebuildReport` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:729` | `:786` |
| `LakeStatus` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1224` | `:1262` |
| `CompactReport` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1322` | `:1345` |
| `DEFAULT_READER_MEMORY_BYTES` | `packages/atif-duck/src/atif_duck/infrastructure/lake_sessions.py:59` | `:105` |
| `STEPS_TABLE` | `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:52` | `:60` |
| `STEP_TEXTS_SQL` | `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:67` | `:128` |
| `CHANGED_STEP_TEXTS_SQL` | `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:75` | `:133` |
| `STEP_KEYS_SQL` | `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:84` | `:149` |
| `REGISTERED_AT_SQL` | `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:90` | `:200` |
| `SNAPSHOT_RANGE_SQL` | `packages/atif-duck/src/atif_duck/infrastructure/lake_steps.py:95` | `:201` |
| `StepMemberAccess` | `packages/atif-duck/src/atif_duck/infrastructure/projections.py:35` | `:69` |
| `is_compressed` | `packages/atif-duck/src/atif_duck/infrastructure/stored_artifacts.py:41` | `:58` |
| `SqlFragment` | `packages/atif-embed/src/atif_embed/domain/sql_literal.py:30` | `:33` |
| `TEXT_ONLY_CONFIG` | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:60` | `:167` |
| `INSTALL_HINT` | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:68` | `:117` |
| `pick_device` | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:121` | `:153` |
| `pick_dtype` | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:133` | `:154` |
| `watermark_position` | `packages/atif-embed/src/atif_embed/infrastructure/lake_text_rows.py:79` | `:149` |
| `write_schema_version` | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:358` | `:394` |
| `migrate_pre_stamp_table` | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:365` | `:430` |
| `add_chunk` | `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:468` | `:665` |
| `PROVIDER_DIMENSIONS` | `packages/atif-embed/src/atif_embed/infrastructure/settings.py:30` | `:99` |
| `DEFAULT_DIMENSION` | `packages/atif-embed/src/atif_embed/infrastructure/settings.py:36` | `:104` |
| `STORE_DIRNAME` | `packages/atif-embed/src/atif_embed/infrastructure/settings.py:40` | `:137` |
| `DomainError` | `packages/atif-models/src/atif_models/domain/ports.py:39` | `:43` |

Eleven of these rows have matches elsewhere that name a different object, which is why they stay
on the table. `write_part`, `read_all` and `add_chunk` are module functions that a method of the
same name wraps, and callers go through the method. `session_kind`, `Citation`, `is_compressed`,
`SqlFragment` and `DomainError` share their name with an independent definition in another module
or member. `PIPELINE` in the narrate module is matched by the review module's own constant.
`Compressed` and `Requires` are matched by the English word: `Compressed` in two comments, `Requires`
in Markdown and TOML.

## Public names with no export claim

The 34 names below also have no import or read outside their module, and they make no claim to be
exported: 24 live in a module that declares no `__all__`, and 10 in a module whose `__all__` leaves
them out. They are module-internal helpers with a public-looking name, so there is nothing to
narrow. They are listed so that a later measurement can tell a new one from an old one.

| Symbol | Defined at | First use in its module | Module's `__all__` |
| --- | --- | --- | --- |
| `QUERY_MAX_ROWS_ENV` | `packages/atif-cli/src/atif_cli/app.py:171` | `:438` | leaves it out |
| `QUERY_MAX_CELL_CHARS_ENV` | `packages/atif-cli/src/atif_cli/app.py:175` | `:440` | leaves it out |
| `search_rows` | `packages/atif-cli/src/atif_cli/app.py:2686` | `:2606` | leaves it out |
| `SessionLayout` | `packages/atif-cli/src/atif_cli/corpus.py:73` | `:88` | leaves it out |
| `CorpusSlimReport` | `packages/atif-cli/src/atif_cli/corpus.py:160` | `:232` | leaves it out |
| `REF_SCHEME` | `packages/atif-cli/src/atif_cli/read.py:93` | `:146` | leaves it out |
| `STEP_BY_UUID_SQL` | `packages/atif-cli/src/atif_cli/read.py:601` | `:863` | leaves it out |
| `WINDOW_SQL` | `packages/atif-cli/src/atif_cli/read.py:611` | `:894` | leaves it out |
| `STORY_CHARS` | `packages/atif-cli/src/atif_cli/sessions.py:58` | `:145` | leaves it out |
| `AudioMediaType` | `packages/atif-converter/src/atif_converter/domain/atif/content.py:21` | `:79` | none |
| `main` | `packages/atif-converter/src/atif_converter/domain/atif/trajectory_validator.py:238` | `:301` | none |
| `INHERITED_RECORD_COUNT_KEY` | `packages/atif-converter/src/atif_converter/domain/codex_enrichment.py:164` | `:494` | none |
| `HISTORY_START_KEY` | `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:188` | `:216` | none |
| `ORDINAL_KEY` | `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:190` | `:239` | none |
| `edge_from_record` | `packages/atif-converter/src/atif_converter/domain/edges.py:60` | `:88` | none |
| `AnyFidelityGap` | `packages/atif-converter/src/atif_converter/domain/fidelity.py:138` | `:165` | none |
| `staged_side_name` | `packages/atif-converter/src/atif_converter/infrastructure/claude_code_converter.py:46` | `:68` | none |
| `require_transcript_file` | `packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:62` | `:115` | none |
| `TRANSCRIPT_SUFFIX` | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:77` | `:79` | none |
| `COMPRESSED_SUFFIX` | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:78` | `:79` | none |
| `MAX_ZSTD_WINDOW_BYTES` | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:127` | `:192` | none |
| `is_compressed_transcript` | `packages/atif-converter/src/atif_converter/infrastructure/raw_records.py:135` | `:151` | none |
| `MaterializationFailure` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:211` | `:232` | none |
| `DEFAULT_SINK_BATCH_SIZE` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:322` | `:1520` | none |
| `PassPreview` | `packages/atif-corpus/src/atif_corpus/application/materialize.py:1418` | `:1447` | none |
| `WATERMARK_FILENAME` | `packages/atif-corpus/src/atif_corpus/domain/layout.py:25` | `:83` | none |
| `EMPTY_SESSIONS_FILENAME` | `packages/atif-corpus/src/atif_corpus/domain/layout.py:27` | `:105` | none |
| `SINK_PENDING_FILENAME` | `packages/atif-corpus/src/atif_corpus/domain/layout.py:30` | `:116` | none |
| `SourceDelta` | `packages/atif-corpus/src/atif_corpus/domain/watermark.py:26` | `:60` | none |
| `COMPACT_SEPARATORS` | `packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:36` | `:92` | none |
| `WATCHED_SIDE_FILE_GLOBS` | `packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:62` | `:147` | none |
| `ARCHIVE_CODEC` | `packages/atif-corpus/src/atif_corpus/infrastructure/source_archive.py:51` | `:109` | none |
| `read_manifest` | `packages/atif-corpus/src/atif_corpus/infrastructure/source_archive.py:122` | `:172` | none |
| `DEFAULT_AGENT` | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:117` | `:240` | leaves it out |

`main` and `AudioMediaType` are in the vendored harbor tree and stay as upstream wrote them.

## Unreferenced files

None. Twelve source modules have no inbound first-party import, and all of them are reached
another way:

- **Eleven package `__init__.py` files.** The interpreter runs a package's `__init__.py` on any
  submodule import, so `import atif_analytics.domain.costs` runs
  `packages/atif-analytics/src/atif_analytics/__init__.py`. An import-statement graph cannot see that
  edge, and deleting the file breaks every import of the package.
- **The module entry point.** `packages/atif-cli/src/atif_cli/__main__.py:3` names itself the
  `python -m atif_cli` entry and `packages/atif-cli/src/atif_cli/__main__.py:5-8` calls
  `atif_cli.app.main`. A subprocess test runs it at
  `packages/atif-cli/tests/test_integration.py:169`.

One module is imported by tests alone:
`packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py`, a test double that ships
in the wheel. [Tech debt](../insights/tech-debt.md) has its row.

## Dead imports

`__init__.py` files are the only linted files where `F401` is off (`pyproject.toml:288`), so they
are the only place an import with no consumer survives lint. Two members' `__init__.py` files
re-export names. atif-converter's vendored `domain/atif/__init__.py` re-exports harbor's model
classes; the converter imports them through it
(`packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:66`), and
`packages/atif-converter/tests/test_vendored_atif.py:112` pins every name against upstream.
atif-duck's three `__init__.py` files hold the rest, and **nothing in the repository consumes any
of those 28 re-exports**:

| File | Names it re-exports |
| --- | --- |
| `packages/atif-duck/src/atif_duck/__init__.py:17-30` | `DEFAULT_PRICING`, `MACRO_NAMES`, `MACRO_SIGNATURES`, `VIEW_NAMES`, `VIEW_SCHEMA`, `RawSources`, `register`, `register_macros`, `register_raw`, `register_views` |
| `packages/atif-duck/src/atif_duck/domain/__init__.py:11-20` | `DEFAULT_PRICING`, `DESCRIPTIONS`, `MACRO_NAMES`, `MACRO_SIGNATURES`, `TABLE_MACRO_NAMES`, `VIEW_NAMES`, `VIEW_SCHEMA`, `ExampleQuery`, `build_examples` |
| `packages/atif-duck/src/atif_duck/infrastructure/__init__.py:10-22` | `ColumnarArtifactProducer`, `ColumnarCoverage`, `columnar_coverage`, `session_has_columnar`, `RawSources`, `register`, `register_macros`, `register_raw`, `register_views` |

The absence was checked against the import forms a consumer would have to write, over every tracked
Python file:

- `from atif_duck import ...` and a bare `import atif_duck`: no site.
- `from atif_duck.domain import ...`: five sites, each importing a submodule (`artifacts`,
  `authorship`, `find_text`, `lake`) and never a re-exported name, for example
  `packages/atif-duck/src/atif_duck/domain/columnar.py:38` and
  `packages/atif-cli/tests/test_scope.py:15`.
- `from atif_duck.infrastructure import ...`: sixteen sites, each importing a submodule
  (`analytics`, `authorship`, `find_text`, `lake`, `registry`), for example
  `packages/atif-duck/tests/test_examples.py:44-49` and
  `conformance/tests/test_conformance_leg_engine.py:53`.

Every consumer imports from the module that defines the name, as
`packages/atif-cli/src/atif_cli/app.py:1654` does for `register`. The package docstring presents
the facade as the entry point (`packages/atif-duck/src/atif_duck/__init__.py:6`), so its one
possible consumer is code outside the repository that imports the installed wheel.

## How this was measured

No code index covers this repository and no dead-code analyzer is wired into `pyproject.toml` or
`mise.toml`, so the tables are derived in four passes. The first three are a few dozen lines of
Python over `git ls-files`; the fourth is reading.

1. **Enumerate.** `ast.parse` each of the 167 tracked files under `packages/*/src` and collect
   every top-level function, class, `type` alias, and assignment whose name does not start with
   `_`, with its module's `__all__`. That is 975 names in 141 modules; 728 of the names are in an
   `__all__`, and 97 of the modules declare one.
2. **Search.** For each name, `git grep -nwF NAME -- ':!docs' ':!site'`, less the defining file.
   That is a whole-word search of every other tracked file: source, tests, `conformance/`, `fuzz/`,
   `scripts/`, the workflows, and the Markdown at the root. `docs/` and `site/` are left out because
   their pages name the symbols they describe.
3. **Resolve.** A match is a reference when a Python file imports the name from its defining module
   (`from M import NAME`, relative imports included), reads it through that module under any alias
   (`M.NAME`), or spells the dotted path in a string. `ast.walk` descends into function bodies, so
   an import deferred into a command body counts; that matters here because atif-cli defers its
   heavy imports for the lean-import test (`packages/atif-cli/tests/test_lean_import.py:40`).
4. **Read.** 31 names had matches that resolved to none of those forms, and each match was read.
   Seventeen name another object (a method, a same-named definition in another member, an English
   word) or name this one in prose only, as `CONFORMING.md` names `require_transcript_file`, and are
   not references. Fourteen are references made by name: a `monkeypatch.setattr(module, "NAME", ...)`
   target, or a twin-pin test that reads the other member's file as source and asserts on the
   constant, as `packages/atif-duck/tests/test_authorship_twin_pin.py:36-45` does.

A name with no reference is an "unreferenced definition" when its module holds no `ast.Name` load of
it outside its own defining statement, and an unreferenced export or an unclaimed public name
otherwise.

What the method cannot see:

- **It is textual until pass 3.** Same-named symbols in different members share matches on purpose
  here (`DomainError` is declared three times), which can hide a dead symbol and cannot invent one.
  Pass 4 is what separates them.
- **Dynamic dispatch was swept by hand.** No module under `packages/*/src` is imported by a
  computed string: the two `importlib` uses are
  `packages/atif-cli/src/atif_cli/app.py:151`, which reads an installed distribution's version, and
  `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:115`, which imports `torch` and
  `sentence_transformers` by name. None of the 13 `getattr` calls takes a first-party module; each
  takes an instance, `os`, or a third-party object, for example
  `packages/atif-models/src/atif_models/infrastructure/settings.py:116`.
- **Consumers outside the repository are invisible.** The wheel's modules are importable, so this
  page speaks for the repository only.

`vulture` 2.16 was run as a cross-check (`uvx vulture@2.16 packages --min-confidence 80`, exit 3)
and adds no row. Ten of its twelve findings are the `exc_type` and `tb` parameters that an
`__exit__` signature has to declare, and the other two are keyword parameters on test stubs that
match a signature they replace. It analyzes one file at a time, so it cannot answer whether another
module imports a name.

The lint gates are why the first table is short. ruff runs `select = ["ALL"]`
(`pyproject.toml:210`) at zero findings, so no unused import, redefinition, unused local, or
commented-out code survives outside the `__init__.py` files and the vendored harbor tree,
which ruff skips (`pyproject.toml:190`). pyright runs `typeCheckingMode = "strict"`
(`pyproject.toml:705`) at zero errors, which reports any `_`-prefixed definition unused in its own
file. Neither gate looks at a public name that no other module imports, and that is the gap this
page fills.

## See also

- [module map](../architecture/module-map.md)
- [public API](../reference/public-api.md)
- [impact analysis](../insights/impact-analysis.md)
- [tech debt](../insights/tech-debt.md)
- [contract map](../insights/contract-map.md)
