# atif-sql · State machines

Seven lifecycles in this system keep their state on disk, where the next run picks it up: a
corpus session through materialization, the lake write of a published session, the lake itself,
the embed store's schema version, a narrated session, a reviewed session, and a retry-queue row.
Each section has a diagram, the functions that move the entity, and the lines that hold its state.

A lifecycle is listed here only when its state lives in a row, a sidecar file, or the presence of
a directory, and named functions move an entity between named states. State names and transition
labels are source names from each machine's `Defined at:` file.

No entity in this workspace carries a `status` enum with declared transitions, and the enums the
workspace declares aren't lifecycles either. `RecordType` (`packages/atif-converter/src/atif_converter/domain/fidelity.py:26`)
and `FidelityGap` (`:92`) are closed classification vocabularies whose members never move into one
another. `OutputFormat` (`packages/atif-cli/src/atif_cli/output.py:89`) has one resolution:
`resolve_format` maps `AUTO` to `TABLE` on a TTY and `JSON` otherwise (`:115`), but that is an
idempotent function evaluated per emit, a no-op for every explicit format (`:113-114`), whose result
is never stored and never advances again. One irreversible resolution with no persisted state is not a
lifecycle. The four judgment stages of `analyze` have none of their own either: a session there is
pending or checkpointed, and a failure is a retry-queue row, the last machine on this page.

## Corpus session materialization

Every pass over the raw transcript corpus reclassifies each discovered session from scratch, so the
state is not a stored field; it is what the watermark records, whether the session's artifact
directory exists, and what its `meta.json` (or the empty-session record) says about the generation
and the source. The classification is the `if / elif / else` at
`packages/atif-corpus/src/atif_corpus/domain/sessions.py:268-273`, and the outcome states are the
counters and id tuples of `MaterializationReport`
(`packages/atif-corpus/src/atif_corpus/application/materialize.py:223-295`).

```mermaid Corpus session materialization: a scanned session is skipped while it is still being written, converted once it is quiet, and then current until its source or the converter changes; a failed session is retried, an unreadable or rejected one is parked, and a session whose source disappears is kept and marked.
stateDiagram-v2
    [*] --> skipped_live: scan_sources
    [*] --> to_materialize: scan_sources
    [*] --> unreadable_session_ids: unreadable
    [*] --> rejected_session_ids: session_id_rejection
    skipped_live --> to_materialize: QuiescencePolicy
    to_materialize --> up_to_date: _write_session
    to_materialize --> empty_session_ids: EmptySourceError
    to_materialize --> failures: MaterializationFailure
    failures --> to_materialize: _advance_watermark
    empty_session_ids --> up_to_date: _advance_watermark
    up_to_date --> skipped_live: newest_mtime_ns
    up_to_date --> to_materialize: _is_stale
    up_to_date --> to_materialize: _unmaterialized_session_ids
    up_to_date --> to_materialize: _generation_stale_session_ids
    up_to_date --> removed_session_ids: _retain_sourceless_sessions (kept, marked)
    unreadable_session_ids --> skipped_live: scan_sources
    removed_session_ids --> retained_count: _retain_sourceless_sessions
    retained_count --> archive_session_ids: _archive_jobs
    archive_session_ids --> retained_count: _write_session
    retained_count --> to_materialize: _is_stale
```

- `skipped_live` is the entry state for a session still being written, not an error state; a session
  first scanned after it went quiet enters `to_materialize` directly. A transcript is appended to many times per
  turn, and a session qualifies to convert only once its newest source mtime is at least
  `quiesce_seconds` old, 300 by default (`packages/atif-corpus/src/atif_corpus/domain/sessions.py:85`).
  `force` overrides staleness but never quiescence, because converting a half-written transcript
  produces a wrong artifact rather than a stale one (`:232-234`).
- `failures --> to_materialize` is the retry, and it works only because `_advance_watermark` retains
  the failed session's entries. Staleness is "recorded set differs from scanned set", so the retained
  entry *is* the retry signal; dropping it would classify the session `up_to_date` forever
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1376-1383`).
- `up_to_date --> to_materialize: _unmaterialized_session_ids` is the crash-recovery edge. It is
  reachable exactly one way: a pass killed inside the directory swap, after the previous generation
  was renamed aside and before the new one landed. The watermark records source mtimes only and cannot
  express a missing artifact directory, so the directory check is what force-replans it (`:1074-1080`).
- `failures` also holds a session whose converted document the ATIF validator refuses: the adapter
  raises, nothing of that conversion is stored, and the copy an earlier pass stored stays. A
  document stored with a validator warning is `up_to_date`; the pass lists it in
  `finding_session_ids` and its `meta.json` records the rules under `atif_findings`
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:282-286`,
  `packages/atif-cli/src/atif_cli/converter_adapter.py:150-152`).
- `empty_session_ids` isn't a failure state. A converter that raises `EmptySourceError` found a
  well-formed transcript with nothing to convert, so its watermark entries advance and
  `empty_sessions.json` records the generation it was checked under
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1795-1798`, `:1412-1436`). The
  next pass counts it `up_to_date` until its source or the converter schema moves.
- `unreadable_session_ids` is a parking state, and a session can starve in it. A transient
  stat failure clears next pass; a permanent one (a side-file left at mode 000) leaves the session
  never materialized, never `up_to_date`, never `skipped_live`, and deliberately never marked source-removed, which
  is why the report carries the ids at all (`:256-264`).
- `rejected_session_ids` is the other parking state, and nothing leaves it. The scan declines a
  transcript whose session id fails the boundary a corpus path must pass
  (`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:335-347`), so the session is never
  materialized, never counted current, and never marked source-removed, and a corpus directory an
  older version wrote under that name is left for the operator
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1247-1253`). The report carries
  the ids so the skip is visible (`:265-270`).
- No state here deletes a session. `removed_session_ids` lists the sessions whose source vanished this
  pass: `_retain_sourceless_sessions` keeps the corpus session directory and rewrites its `meta.json`
  once with `source_present: false` and `source_removed_at`
  (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1307-1312`), because the agent expires
  old transcripts and the corpus holds the only copy left (`:46-49`). Later passes count the session in
  `retained_count`. `_advance_watermark` drops its entries, so a source that comes back reads as stale
  and converts again from the live file (`:1385-1388`). A retained session whose recorded generation
  is stale re-converts from its raw source archive, when it has one, and stays marked (`:1322-1359`).
  A session whose sources merely could not be read is never marked source-removed (`:1254-1260`), and
  a scan that found zero sessions over a non-empty corpus raises `SuspiciousEmptyScanError` instead of
  marking every session (`:1713-1719`).
- Transition sites: `scan_sources` at `:1674`; `QuiescencePolicy` at `:1751`; `_write_session` at `:825`;
  `MaterializationFailure` at `:1793`; `_retain_sourceless_sessions` (it keeps and marks, never deletes); `_advance_watermark` at
  `:1835`.

A session that reaches `up_to_date` through `_write_session`, or `removed_session_ids`, has been
published to the corpus. Whether the lake holds its rows yet is the next machine.

Defined at: `packages/atif-corpus/src/atif_corpus/application/materialize.py:1549`

## Lake write of a published session

Materialize hands every session it publishes to the lake through the `SessionSink` port, and keeps
a ledger of what the sink still owes in `<corpus>/sink_pending.json`. The state of a session is
whether its id is in that file. The outcome names are the report's fields
(`packages/atif-corpus/src/atif_corpus/application/materialize.py:287-291`).

```mermaid The lake write of a published session: recorded as pending before it is published, synced when the sink takes its batch, still pending when the sink raises, and pending again the next time a pass publishes it.
stateDiagram-v2
    [*] --> sink_pending_session_ids: intend
    sink_pending_session_ids --> sink_synced_count: sync_sessions
    sink_pending_session_ids --> sink_pending_session_ids: sink_error
    sink_synced_count --> sink_pending_session_ids: intend
```

- A session enters the file before anything publishes it. `intend` runs before the first
  source-removed mark and before the first swap (`:1741`, `:1764`), so a pass stopped between a
  swap and the sink still leaves the session recorded.
- `sync` hands the sink the sessions this pass published plus the ones an earlier pass left, in
  plan order and in batches, after the swaps and in the parent process (`:400-413`, `:1826`). A
  batch the sink takes leaves the file.
- `sink_error` is the retry state. The first batch that raises stays pending with every batch
  after it, the file is rewritten to hold exactly those, and the pass itself does not fail
  (`:418-437`). The next pass reads the file and hands them over again even when their sources
  did not change (`:382-384`, `:411`).
- With `--no-lake` no sink is injected and the ledger does nothing (`:389`, `:409`). With a sink
  and no lake on disk, the sink returns normally, so the session leaves the file; `lake rebuild`
  loads every session when it creates the lake
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1355-1357`).
- Readers see the state. `query` warns how many sessions of the corpus are pending and reads the
  lake's older rows for them (`packages/atif-cli/src/atif_cli/app.py:2656-2664`), `status` counts
  them (`:1683`), and a real `embed --prune-orphans` refuses while any are pending, because their
  vectors would look orphaned (`:3551-3563`).

Defined at: `packages/atif-corpus/src/atif_corpus/application/materialize.py:376`

## The lake

The lake is one directory for every corpus. Its state is whether the directory exists, whether
the three values recorded in its `lake_info` table match the running code, and whether it holds
the corpus a command asks for. The state names are the ones `status` prints
(`packages/atif-cli/src/atif_cli/app.py:1664-1673`).

```mermaid The lake as one corpus sees it: absent until lake rebuild creates it, ready while its recorded schema matches the code, stale after a code change until the next write rebuilds it, and missing a corpus it does not hold until the first sync loads that corpus.
stateDiagram-v2
    [*] --> absent: LakeLayout
    absent --> ready: rebuild_lake
    ready --> stale: lake_info_mismatches
    stale --> ready: _rebuild_locked
    corpus_missing --> ready: _load_corpus
    ready --> ready: _load_batch
    ready --> ready: compact_lake
```

- `absent` is the state before `lake rebuild` has ever run, and only that command leaves it
  (`packages/atif-cli/src/atif_cli/lake.py:167`). While the lake is absent the materialize sink
  returns without writing (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1355-1357`) and
  every reader stages each session from its stored document (`:1540-1541`).
- `ready --> stale` takes no write. The lake records its schema version, a digest of its table
  definitions, and the columnar schema version it was loaded under, and any of the three differing
  from the running code makes it stale (`packages/atif-duck/src/atif_duck/domain/lake.py:403-415`).
  A code upgrade is what moves them.
- `stale --> ready` is the writer's job. The first sink call that finds the lake stale rebuilds it
  from every corpus it held plus the one being synced
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1361-1381`, `:1439-1447`). A reader stages
  each session from its stored document in the meantime and says why (`:1552-1553`).
- `corpus_missing` has no incoming edge. It is the state of a corpus materialized after the lake
  was built from others. Its first sink call loads the whole corpus (`:1228-1229`, `:1448-1450`), and
  until then a reader of that corpus falls back (`:1555-1557`). `status` prints the same name
  when the lake holds a corpus of that name from another root. That case does not leave by
  `_load_corpus`: the sink raises `LakeCorpusConflictError`, the sessions stay pending, and
  `lake rebuild` with the intended roots is the way out (`:1451-1456`,
  `packages/atif-cli/src/atif_cli/app.py:1670-1671`).
- `ready --> ready` is every ordinary write: one sync batch is one transaction followed by a fresh
  published catalog copy (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1399-1409`), and `lake compact` merges, expires, and publishes under the
  same lock (`:1873-1898`).
- A rebuild builds the new lake beside the old one and renames it into place, so a reader sees
  the whole old lake or the whole new one, or for the instant between the two renames none, and
  then stages each session from its stored document
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1205-1218`, `:1266-1269`).
- `status` also prints `extension_missing`. That describes the host, not the lake: the `ducklake`
  extension is not installed, so nothing can attach it
  (`packages/atif-cli/src/atif_cli/app.py:1666-1667`).

Defined at: `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1439`

## Embed store schema version

The vector store's state is a schema generation recorded in a `schema_version.json` sidecar next to
the Lance table, written on create and checked on open. A sidecar rather than a table column, because
the version describes the schema and reading it must not require the schema to be readable
(`packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:85-89`). `SCHEMA_VERSION` is `2`
(`:83`).

```mermaid The embed store's schema version: a store this code creates is version 2, and a store found on disk at version 1, or with no recorded version, is brought to version 2 in place.
stateDiagram-v2
    [*] --> v2: _create_table
    v1 --> v2: migrate_pre_stamp_table
    unrecorded --> v2: write_schema_version
    v2 --> v2: has_table
```

- `v1` and `unrecorded` have no incoming edge on purpose. This code never writes either state; it
  discriminates a store it finds on disk. `v1` is the five-column shape lacking `text_hash` and
  `truncated`; `unrecorded` is a store whose columns are already current but whose sidecar is absent,
  which `read_schema_version` reports as `None` (`:343-356`).
- `v1 --> v2` is online and leaves the vectors alone. `migrate_pre_stamp_table` adds the two
  columns with `ALTER TABLE ... ADD COLUMN ... DEFAULT` and a literal default, then marks each NOT
  NULL: no rows dropped, no vectors re-embedded, and readers keep working throughout (`:366-402`). `text_hash` backfills to `_PRE_STAMP_SENTINEL`, the
  literal `<pre-stamp>` (`:130`), whose angle brackets make it impossible to equal a real blake2b
  digest; every migrated row therefore mismatches its corpus hash in the discovery anti-join and
  re-embeds incrementally through the ordinary staleness path (`:126-129`).
- `v2 --> v2: has_table` is idempotent reopening. `migrate_pre_stamp_table` returns early when
  nothing is missing (`:393-394`) and the sidecar stamp is left alone.
- The machine has no terminal state in source. `v2` is absorbing; the store is never dropped here.
  A breaking change (a provider or dimension switch) is refused rather than migrated, and stays
  fail-loud through `embedding_guard` (`:33-35`).

Defined at: `packages/atif-embed/src/atif_embed/infrastructure/lance_store.py:422`

## Narrated session

`analyze --narrate` keeps two kinds of state for a session: the rows it has written, and one
checkpoint row. The rows are the read position. Each stream's last `session_narration` row names
the last narrated step, so the caches are append-only and a session is never narrated from the
start twice (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:85-95`).
`complete` and `error` are fields of the session's result (`:359-370`), and `pending` is what
admission returns (`:948`).

```mermaid A narrated session: pending until every stream is narrated and its stories are told, then complete; a cost ceiling leaves it pending with its windows kept, a failed call sends it to the retry queue, a call that fails with ProviderMisconfigured leaves it pending and ends the run, and a session that grows becomes pending again and continues from its last window.
stateDiagram-v2
    [*] --> pending: filter_unchanged
    pending --> complete: mark_completed
    pending --> pending: _out_of_budget
    pending --> pending: hold_back_misconfigured
    pending --> error: enqueue
    error --> pending: drain
    complete --> pending: filter_unchanged
```

- `pending --> complete` needs every window of every stream narrated and the stories covering
  them (`:720-722`). Only then is the session checkpointed (`:1063-1067`).
- `pending --> pending` is a run that stopped at the dollar ceiling. The ceiling is checked before
  every call, the windows already written stay, nothing is stamped, and the next run plans each
  stream from the step after its last row with the next `window_index` (`:770-771`, `:645-668`,
  `packages/atif-analytics/src/atif_analytics/domain/narration.py:787`).
- `pending --> error` is a failed call or an unreadable session. The session goes on the retry
  queue and keeps its windows, so the retry continues from them
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1040-1052`).
- `pending --> pending: hold_back_misconfigured` is a call the model host rejected for a reason
  no retry can change, which the adapter raises as `ProviderMisconfigured`. The session is taken
  out of the batch's results before any is routed, so it is neither queued nor checkpointed, and
  the windows it wrote before the rejection stay. Once the batch's other sessions are stamped the
  error is raised and ends the run. The session was not checkpointed, so the next run admits it
  again and continues from those windows (`:1033`, `:1069-1072`).
- `complete --> pending` is a session that grew: a resume hours later, or a background subagent
  that finished late. Its checkpoint bounds move, it is admitted again, and every stream continues
  from its own last row. A story is told again when the windows under it grew, and the views keep
  the newest (`:966-970`, `:89-93`).
- A refused window is not a session state. It is written as a row whose three fields read
  `[refused]`, and the session goes on to the next window (`:792-801`).

Defined at: `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:998`

## Reviewed session

`analyze --review` writes one `session_reviews` row each time it reviews a session, and that
row's `status` is `reviewed` or `refused`
(`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:218-219`). Before a
row exists the session is pending, and on the default route it can wait on narrate.

```mermaid A reviewed session: pending until a review row is written as reviewed or refused; unnarrated while it has no narration or its narration is behind its steps; a failed call sends it to the retry queue; a call that fails with ProviderMisconfigured leaves it pending and ends the run; a session that grows becomes pending again.
stateDiagram-v2
    [*] --> pending: filter_unchanged
    pending --> unnarrated: narrated_windows
    unnarrated --> pending: narrate_sessions
    pending --> reviewed: _record
    pending --> refused: _record
    pending --> pending: hold_back_misconfigured
    pending --> error: enqueue
    error --> pending: drain
    reviewed --> pending: filter_unchanged
    refused --> pending: filter_unchanged
```

- `unnarrated` is a waiting state with nothing written. A session with no narration row is left
  out at admission (`:826-834`), and one whose main chain has steps past its last narrated window
  is left out when its windows are located (`:451-456`, `:534-537`). Neither is checkpointed or
  queued, so the first run after narrate catches up reviews it. The `steps` route reads no
  narration and never enters this state.
- `reviewed` and `refused` both checkpoint the session: `_record` writes the review row and marks
  the session complete (`:732-765`, `:918-922`). A refusal from the model is terminal for the
  session as it stands.
- A run that stops at the dollar ceiling writes nothing for the session in flight, and the next
  run reviews it whole (`:913-916`). Review keeps no partial position the way narrate does.
- `pending --> error` puts the session on the retry queue (`:902-906`).
- `pending --> pending: hold_back_misconfigured` is a call that failed with
  `ProviderMisconfigured`. The session gets no review row, no retry entry, and no checkpoint, and
  the error is raised once the batch's other sessions are stamped, which ends the run
  (`:897`, `:924-927`).
- A session whose kind `review_skip_kinds` names never enters the machine. It is checkpointed at
  admission without a review row, so later runs don't load it again to learn its kind
  (`:1098-1108`).
- A `reviewed` row with no finding rows says the session was read and nothing was found.

Defined at: `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:862`

## Retry-queue row

One row per `(pipeline, unit_id)` in the `retry_queue` table of the analytics `state.db`. The state is
three facts about the row: whether `completed_at` is NULL, how `attempts` compares with
`max_attempts`, and how `next_attempt_at` compares with now. The transition table is written as source at
`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:12-16`, and the
columns holding the state are declared at `:45-56`.

```mermaid A retry-queue row: a failed unit waits in backoff, becomes due, and then completes or fails again; past the attempt cap it is exhausted and is never dispatched; a unit whose call failed with ProviderMisconfigured gets no row.
stateDiagram-v2
    [*] --> backoff: enqueue
    backoff --> due: next_attempt_at <= ?
    backoff --> exhausted: attempts >= max_attempts
    due --> backoff: enqueue
    due --> completed: mark_done
    completed --> backoff: enqueue
```

- The first `enqueue` lands in `backoff`, never `due`: it stamps `next_attempt_at` at now plus
  `_backoff_delta(1)`, which is two minutes (`:78-81`, `:123`). Backoff is exponential in minutes
  (2, 4, 8, 16, 32), and `_BACKOFF_CAP_MIN` clamps it at 60 (`:43`, `:80`). That clamp is defensive
  rather than reachable at the shipped default: `drain` admits a unit only while
  `attempts < max_attempts` (`:162`), so with `MAX_ATTEMPTS_DEFAULT` of 5 (`:42`) the largest value
  `_backoff_delta` receives is 5 and the longest real wait is 32 minutes.
- `backoff` and `exhausted` together are exactly what `blocked_units` returns, and `due` is what
  `drain` returns; the two are complementary partitions of the live rows (`:176-207`, `:145-173`).
  Together they make the queue the single re-admission gate for a unit whose failure was queued:
  such a unit is not
  checkpointed, so without the `blocked_units` subtraction the checkpoint path would re-admit and
  re-bill it on every run (`:188-192`).
- A unit whose call failed with `ProviderMisconfigured` gets no row. The error says the host
  rejects the request for a reason no unit and no retry can change (a missing or refused
  credential, a model the host does not serve, a used-up quota), so `hold_back_misconfigured`
  drops the unit from the dispatch result before the loop that calls `enqueue`
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:342-375`). The
  unit is not checkpointed either, so the next run admits it through the checkpoint path. A unit
  that was already `due` when it was rejected keeps its row as it was, `attempts` included,
  because `drain` only reads
  (`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:145-173`),
  and is `due` again on the next run.
- One `ProviderMisconfigured` leaves rows behind. A stage's `RejectionWatch` raises it when
  three or more units were rejected with no named cause, no unit of the stage was answered,
  and none failed another way. Those units were not held back: each took the ordinary route
  through `enqueue`, so its row exists and its attempt is counted, and five such runs retire it
  (`packages/atif-analytics/src/atif_analytics/application/use_cases/_shared.py:188-279`).
- `exhausted` is terminal in effect and has no outgoing edge. `drain` never returns it, so the
  pipeline never dispatches it, so it never fails again and is never marked done. The guard is
  `keep -= blocked` at
  `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:143`, spelled
  `already |= blocked` in
  `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:300`, whose unit is a
  message uuid rather than a session id. `exhausted` is a parking state rather than a deleted row:
  the module issues no `DELETE`, and raising `max_attempts` on a `drain` call re-admits it.
- `completed --> backoff` is real, and the attempt counter survives it. `enqueue` clears
  `completed_at` back to NULL on conflict
  (`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:128-133`)
  while reading the prior `attempts` with no filter on `completed_at` (`:115-118`), so a unit that
  failed four times, succeeded, then failed again re-enters at `attempts = 5` and is `exhausted`
  immediately under the default `MAX_ATTEMPTS_DEFAULT` of 5 (`:42`). Every state name here is a row
  predicate, not a stored string; the table has no status column (`:45-56`).

All six pipelines named by `PIPELINE_NAMES`
(`packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/checkpointer.py:37-44`) fire
the identical call sequence (`drain`, then `blocked_units`, then `enqueue` on a queued failure
and `mark_done` on success). The unit is a session id everywhere except friction, where it is a
message uuid:

| pipeline | `drain` | `blocked_units` | `enqueue` | `mark_done` |
| --- | --- | --- | --- | --- |
| `classify` | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:128` | `:137` | `:276` | `:301` |
| `conflicts` | `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:141` | `:148` | `:273` | `:340` |
| `user_friction` | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:286` | `:294` | `:476` | `:496` |
| `perceived` | `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:166` | `:173` | `:296` | `:345` |
| `narrate` | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:973` | `:977` | `:1040`, `:1052` | `:1067` |
| `review` | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:809` | `:813` | `:902`, `:906` | `:922` |

Each pipeline takes the units that failed with `ProviderMisconfigured` out of a dispatch before
that routing, and raises the error after it has stamped the rest:

| pipeline | `hold_back_misconfigured` | raise |
| --- | --- | --- |
| `classify` | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:244` | `:317` |
| `conflicts` | `packages/atif-analytics/src/atif_analytics/application/use_cases/conflicts.py:251` | `:355` |
| `user_friction` | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:436` | `:528` |
| `perceived` | `packages/atif-analytics/src/atif_analytics/application/use_cases/perceived.py:275` | `:360` |
| `narrate` | `packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:1033` | `:1072` |
| `review` | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:897` | `:927` |

Defined at: `packages/atif-analytics/src/atif_analytics/infrastructure/sqlite_state/retry_queue.py:12`

## See also

- [processes](processes.md)
- [module map](../architecture/module-map.md)
- [business logic](../insights/business-logic.md)
- [contract map](../insights/contract-map.md)
- [debugging guide](../insights/debugging-guide.md)
