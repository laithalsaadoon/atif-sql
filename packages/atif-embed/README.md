# atif-embed

Embedding pipeline for the atif-sql workspace: the embedding providers behind
one port (EmbeddingGemma 2 on this machine, Cohere Embed v4 on Amazon Bedrock,
and the OpenAI, Gemini and Cohere APIs), a local Lance vector store written
through DuckDB's lance extension, and the backfill use case that discovers and
embeds corpus steps with no current embedding.

## Providers

`ATIF_SQL_EMBED_PROVIDER` selects one row of `domain/provider_table.py`, and
`providers.build_embedder` is the only place that names a concrete adapter.
With the variable unset, `EmbedSettings.for_corpus` decides from the stores
the corpus holds (`domain/provider_default.py` states the rule): a corpus that
holds a store from one paid provider keeps that provider, a corpus that holds
none gets `gemma`, and a corpus that holds stores from two or more paid
providers is undecided and raises `EmbeddingProviderUndecided`, naming them. An
API key in the environment does not change the answer. A store counts once
vectors have been written to it.

| Provider | Model when `ATIF_SQL_EMBED_MODEL_ID` is unset | Where a call goes | Widths (`ATIF_SQL_OUTPUT_DIMENSION`) | Store under `<corpus_root>` | Model stamp | Credential | Install |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `gemma` | EmbeddingGemma 2, the ONNX export `onnx-community/embeddinggemma-2-ONNX` at a pinned revision | this machine, free, after a download of 207 MB (`q4`) or 1,117 MB (`fp32`) | 768 (default), 512, 256, 128 | `embeddings_lance_gemma_q4` for `q4`, `embeddings_lance_gemma` for `fp32` | `google/embeddinggemma-2:q4@daa72c51` for `q4` (the revision's first eight characters), `google/embeddinggemma-2` for `fp32` at the pinned revision | none | the `local` extra (onnxruntime, tokenizers, numpy, huggingface-hub) |
| `cohere` | `global.cohere.embed-v4:0` | Amazon Bedrock, billed | 1024 (default), 256, 512, 1536 | `embeddings_lance` | the Bedrock model id | the AWS credential chain, or `AWS_BEARER_TOKEN_BEDROCK` | default |
| `openai` | `text-embedding-3-large` | the OpenAI API, billed | 1024 (default), any width from 256 to 3072 | `embeddings_lance_openai` | `openai:` and the model | `OPENAI_API_KEY` | default |
| `google` | `gemini-embedding-2` | the Gemini API, billed | 768 (default), any width from 128 to 3072 | `embeddings_lance_google` | `google:` and the model | `GOOGLE_API_KEY`, else `GEMINI_API_KEY` | default |
| `cohere-api` | `embed-v5.0-pro` | the Cohere API, billed | 1024 (default), 256, 512, 768, 1536, 2048 | `embeddings_lance_cohere_api` | `cohere-api:` and the model | `CO_API_KEY` | the `cohere` extra |

Each provider has a store and a stamp of its own, because each model writes
its own vector space. `cohere` and `cohere-api` are separate rows for that
reason: nothing shows that Cohere's API and Bedrock return the same vectors.

A row also holds the provider's request limits. `ATIF_SQL_BATCH_SIZE` lowers a
paid provider's batch and does not raise it, and `ATIF_SQL_EMBED_CONCURRENCY`
replaces its concurrency.

| Provider | Texts per request | Requests in flight | Characters of one text | Characters per request |
| --- | --- | --- | --- | --- |
| `gemma` | 32 (`ATIF_SQL_GEMMA_BATCH_SIZE`) | 1 | 50,000, then its token cap | no cap |
| `cohere` | 96 | 8 | 50,000 | no cap |
| `openai` | 64 | 4 | 24,000 | 600,000 |
| `google` | 100 | 2 | 24,000 | no cap |
| `cohere-api` | 96 | 2 | 50,000 | no cap |

The `gemma` and `cohere` rows hold the values those adapters have run with.
The `openai`, `google` and `cohere-api` rows were read from each vendor's
documentation on 2026-12-14 (each row's comment in the table names the page),
and none of them was measured against a live endpoint: no call with a real key
has been made to those three APIs. The 24,000-character cap keeps a text under
the 8,192 tokens OpenAI and Gemini document as their limit, at 2.9 characters
a token.

Three adapters sit behind the port, one per kind of row:

- `infrastructure/gemma_local.py` runs the local model.
- `infrastructure/cohere_bedrock.py` calls Cohere Embed v4 through boto3.
- `infrastructure/pydantic_ai_embedder.py` calls the three vendor APIs through
  pydantic-ai's `Embedder`. It cuts the texts into requests of the row's size,
  runs them under a semaphore, and retries a transient failure itself (ten
  attempts, exponential 2 to 60 seconds) with each SDK's own retries off.
  Each client is built with the vendor's own endpoint stated
  (`api.openai.com`, `generativelanguage.googleapis.com`, `api.cohere.com`),
  so `OPENAI_BASE_URL`, `GOOGLE_GEMINI_BASE_URL` or `CO_API_URL` set for
  another tool does not move a request, and no gateway setting exists. The
  OpenAI client sends none of the headers `OPENAI_CUSTOM_HEADERS` names, as
  the chat adapter in atif-models sends none; if the installed SDK keeps
  them anyway, the run ends as misconfigured before any request. A key that
  begins or ends with whitespace (a line break from a file, say) is refused
  before any request, and `missing_provider_key` and `provider_ready` call
  it not ready. A rejected key or an unknown model raises
  `EmbeddingProviderMisconfigured`, which ends the run. A request refused
  for another reason is sent again in halves until the text at fault is
  alone, so one refused text costs one row; a request that raises an error
  pydantic-ai has no class for is narrowed the same way, until nine texts in
  a row have failed alone in one call, after which such a request is not
  narrowed in that call. `MemoryError` and `RecursionError` are raised as
  they are. A text refused as too long is sent again as its first half, up
  to three times. Three texts refused alone, with nothing answered and no
  request that failed transiently, also end the run as misconfigured: a
  width the model does not serve looks like that. A used-up quota keeps the
  vectors already returned and stops further requests. It asserts one vector
  per text: a request answered with another count has each of its texts sent
  once more alone, so a request of N bills 2N texts at worst. Nine such
  answers in a row within one call stop the run as a used-up quota does
  (`EmbeddingProviderUnavailable`, the vectors already returned kept): a
  provider that answers every request short is then billed for one request
  and eight texts, not twice for every text of the run. A lone surrogate in
  a text or a query (half an emoji from a cut transcript) is sent as U+FFFD,
  since the OpenAI and Cohere clients can't encode it. It
  re-normalizes a vector it had to cut to the width, and returns `None` for
  one that is not finite. A log line or an error message repeats an error's
  text only when that text is the provider's answer or the adapter's own; an
  error an SDK raises before a request leaves is named by its class alone,
  because its text can quote the request, the key included.

Adding a provider is a row in the table and, for a vendor's API, a model class
in that last adapter.

The Gemma adapter loads the model lazily, once, through ONNX Runtime.
`ATIF_SQL_GEMMA_VARIANT` picks the file: `q4` holds 4-bit weights, and `fp32`
holds the published weights and writes the vectors the PyTorch model writes,
so it reads and extends a store written that way. The two are different
vector spaces, which is why each has its own stamp and store. Documents embed
under the model's document prompt and queries under its search prompt,
truncated to the width and re-normalized. Batches form shortest first under a
padded-token budget, so a long step never pads a whole batch to its length,
and the tokenizer caps each text at 2,048 tokens under `q4` and at the model's
8,192-token window under `fp32` (`ATIF_SQL_GEMMA_MAX_TOKENS`). The files
download into a plain directory (`ATIF_SQL_GEMMA_MODEL_DIR`, default
`~/.atif-sql/models`), because `onnxruntime-gpu` refuses a graph whose weights
file is a symlink out of its directory, which is how the Hugging Face cache
stores files. The extra's libraries are imported by name inside the adapter,
so the other providers' paths, CI and both type checkers run without it.
`tests/test_gemma_parity.py` is the opt-in check that `fp32` reproduces
vectors recorded from the PyTorch model.

## Layout

```
atif_embed/
  domain/
    ports.py             EmbeddingProvider / VectorStorePort / TextRowsPort /
                         LakeStepsPort (+ LakePosition, LakeStepSnapshot)
    discovery.py         PendingSelection — first-wins, hash skip, stale, limit
    embedding_guard.py   ensure_store_matches — fail-loud (model, dim) guard
    provider_table.py    ProviderSpec + PROVIDERS: one row per provider (model,
                         widths, store, stamp, limits, key variables, extra)
    provider_default.py  choose_provider: the provider and variant when the
                         environment names none
    errors.py            DomainError taxonomy
    sql_literal.py       SqlFragment + sql_literal (quoting for ATTACH and Lance DDL)
    text_stamp.py        text_hash + clip_text (the character cap) + PendingText
  infrastructure/
    cohere_bedrock.py    Cohere Embed v4 adapter (batch 96, semaphore 8,
                         int8 docs / float queries, 50K clip, truncate RIGHT)
    gemma_local.py       EmbeddingGemma 2 adapter (ONNX Runtime, pinned revision,
                         document / search prompts, q4 or fp32)
    pydantic_ai_embedder.py  the OpenAI, Gemini and Cohere APIs through
                         pydantic-ai (own batching and retries, refused
                         requests halved, one vector per text)
    providers.py         build_embedder: the adapter the row's kind selects;
                         ensure_provider_installed: the extra and the key
                         variable, checked first
    lance_extension.py   load (and on a real run, install) DuckDB's lance extension
    lance_store.py       Lance embeddings table, written as DuckDB SQL
    corpus_text_rows.py  DuckDbTextRows — TextRowsPort over the contract corpus
    lake_text_rows.py    LakeTextRows — TextRowsPort over LakeStepsPort, with
                         the lake watermark; falls back to DuckDbTextRows
    settings.py          EmbedSettings (env prefix ATIF_SQL_)
  application/
    embed.py             run_backfill / discover_unembedded / embed_query
    prune.py             prune_orphans — stored rows no lake step names
```

## Independence: why TextRowsPort exists

atif-embed is a workspace-independent package (import-linter independence
contract: converter / corpus / duck / models / embed may never import each other;
only atif-cli composes). But the backfill needs the corpus's embeddable
text rows — a surface atif-duck's `steps` view already computes.

Resolution (the ConverterPort precedent from atif-corpus): the use case
depends on a domain port, `TextRowsPort.iter_unembedded(corpus_root,
embedded, limit)`, and atif-embed ships its OWN DuckDB implementation
(`DuckDbTextRows`) that reads the CONTRACT corpus layout directly —
`read_json` over each session's stored trajectory (`trajectory.json.zst`, or
the plain `trajectory.json` of an older corpus, batched by decompressed size) with the
meta.json torn-set gate — rather than importing `atif_duck.register`. The
two packages are coupled through docs/CONTRACT.md's artifact shapes, not
through code.

## Discovery from the lake

Reading every trajectory on every run costs minutes on a large corpus to find
a handful of new rows, and the lake's `steps` table already holds each step's
flattened `message` and `source_uuids`. `LakeStepsPort` is the seam: atif-cli
implements it over atif-duck's `infrastructure.lake_steps`, and
`LakeTextRows` reads through it:

- Rows come back in the per-session reader's order (session id, then step
  id), keyed the same way, so the row set and every stored vector are
  unchanged. `PendingSelection` applies the same rules to both sources.
- `lake_watermark.json`, inside the store directory, records the lake
  position of the last run that read to the end and embedded every row
  (the corpus's `registered_at` as the lineage, the snapshot id), the text
  floor, and the store's row count. The next run reads only rows whose uuid
  a lake snapshot inserted or deleted after it, every occurrence in corpus
  order, so the first-wins rule lands where a full read would.
- A missing or foreign watermark, a rebuilt lake, expired snapshots, a
  changed floor, or a store row count that moved outside a run each force a
  full lake read. No usable lake means the per-session reader.
- `prune_orphans` counts, and on request deletes, stored rows whose uuid is
  no lake step's primary uuid.

## Selection + keying semantics (CONTRACT-V2 §VSS)

- The embeddable unit is a step's flattened text (`str | ContentPart[]`;
  the ARRAY branch joins part texts with blank lines, mirroring harbor's
  bundling and atif-duck's `steps` view).
- Main chain AND sidechain steps are included.
- Only texts of >= 32 characters qualify.
- **uuid keying:** each row is keyed by the step's PRIMARY raw-record uuid —
  the FIRST `extra.source_uuids` entry. Harbor bundles all events sharing an
  assistant `message.id` into one step, so a step maps to 1..n raw uuids;
  the first entry is the bundle's head record, which joins back to the
  `messages` view (edges.jsonl) for snippets/session filters. Steps without
  `source_uuids` are skipped: they cannot be keyed against the raw-record
  surface. Consequence: non-head uuids of a bundle have no vector of their
  own; queries against their content resolve to the head record's vector.

## Store contract

Lance table `embeddings` at `ATIF_SQL_LANCE_URI` (default: the selected
provider's store directory under `<corpus_root>`, from the table above), every
column non-null:

| column      | type                  |
|-------------|-----------------------|
| uuid        | string (primary key by convention) |
| model       | string                |
| dim         | int32                 |
| embedding   | FixedSizeList<float32, dim> |
| embedded_at | timestamp[us, UTC]    |
| text_hash   | string                |
| truncated   | bool                  |

Every row stamps the writing provider's `(model, dim)`. Both the write path
(`run_backfill`) and the read/bind path (atif-duck's `register_vss`) call
`ensure_store_matches` and raise `EmbeddingProviderMismatch` on drift —
vectors from different models live in incompatible spaces, so the guard
fails loud instead of silently corrupting kNN search. Recovery: `rm -rf`
the Lance directory and re-run `atif-sql embed --all --no-dry-run` (a bare
`atif-sql embed` exits 64; a real run needs an explicit scope).

Schema evolution is versioned (`schema_version.json` sidecar next to the
table; currently v2) and ADDITIVE changes migrate online: opening a store
that predates a column evolves the table in place (`ALTER TABLE ... ADD
COLUMN ... DEFAULT`, which leaves the vectors alone) and backfills a
sentinel, which the staleness anti-join then treats as a mismatch — the
store re-embeds itself incrementally over successive runs while search stays
up. Only a provider/dimension switch is a rebuild, via the fail-loud guard
above.

## Writing the store

The store is written through DuckDB's `lance` core extension, the same one
atif-duck reads it with, so atif-embed doesn't depend on the `lancedb`
package. `lance_store.connect_db` opens one DuckDB connection per run with a
1 GiB `memory_limit`, 2 threads, a private spill directory, extension
autoloading off and `TimeZone` pinned to UTC, then ATTACHes the store
directory as a Lance namespace:

- an append is `INSERT INTO ... SELECT` from the chunk's Arrow table;
- a replace deletes the stale uuids first with `MERGE ... WHEN MATCHED THEN
  DELETE` against an Arrow table of uuids (the extension refuses a `DELETE`
  whose `IN` list DuckDB plans as a join, which happens past four values);
- compaction is `OPTIMIZE`, then `VACUUM LANCE` with a one-hour
  `older_than_seconds`, so old versions don't pile up; VACUUM ages a version
  by when it was created, and runs even when OPTIMIZE fails;
- a new store is created at Lance data storage version 2.2, the version
  lancedb 0.39 and 0.40 create, so atif-sql 0.5.0 can still open it.

A real run installs the extension when it's absent. A dry run never
downloads it: over an existing store without the extension it stops with
`LanceExtensionMissing` (exit 78) and names `atif-sql embed
--install-extension`. A store whose Lance dataset the extension can't
open, such as one with a cut-short newest manifest, stops every run with
`EmbeddingStoreUnreadable` (exit 78) before any text reaches the embedder. Embed builds no vector index: `atif-sql search` ranks
by an exact cosine scan.

`text_hash` is what makes re-conversion safe. A step's uuid survives a
harbor/converter fix but its flattened text may not, so discovery compares
hashes, not just uuids: a changed text is STALE, its old row is deleted, and
the new vector replaces it. Without the stamp the first vector would be
permanent and search would rank against pre-fix text undetectably.

`truncated` marks rows whose source text exceeded the selected provider's
character cap (50,000, or 24,000 under `openai` and `google`) and embedded
head-only, so a search that never matches content past the cap is
attributable rather than mysterious. It also marks a row whose text was
under the cap and that a vendor's API still refused as too long: the adapter
embeds the first half of such a text and reports its slot
(`ReportsShortenedTexts` in `domain/ports.py`), and the backfill sets the
flag.

## Bounded loss

An `embed --all` over a large corpus is a multi-hour, billed run, so nothing
already paid for is thrown away:

- discovery splits the trajectory files into batches of at most 4 MB of total
  decompressed trajectory bytes and runs ONE DuckDB statement per batch.
  DuckDB materializes a result set fully inside `execute()`, so paging a
  single all-paths query off `fetchmany` bounds nothing; the split is what
  bounds it. Bytes, rather than a file count, is the axis because residency tracks the bytes one
  statement reads while wall time tracks the statement COUNT; batching by
  bytes bounds both. Peak resident text is therefore
  `max(4 MB budget, largest single session)`, so a corpus holding one huge
  session cannot be brought below that session.

  Measured against the last committed version of this adapter, which used a
  single all-paths query (peak RSS via `ru_maxrss`, consuming
  `iter_unembedded` in 256-row chunks and dropping them, 3 runs each).
  Numbers are before -> after:

  | shape | memory | wall |
  |---|---|---|
  | real corpus, 5,436 sessions / 225,426 rows | 24,689-25,886 MB -> 2,727-2,748 MB | 72-94 s -> 199-223 s |
  | 32 fat sessions x 100 steps x 50K chars | 1,829-1,961 MB -> 181-183 MB | 2.5-2.8 s -> 4.5-4.6 s |
  | 8,000 sessions x 3 steps x 200 chars | 264-271 MB -> 174-178 MB | 2.2-2.4 s -> 2.3-2.8 s |
  | 2,000 sessions x 3 steps x 200 chars | 126-127 MB -> 128-129 MB | 0.7 s -> 0.6-0.8 s |

  So the memory win is ~9x on the real corpus and ~10x on fat-session shapes,
  and it is roughly nothing on many-small-session shapes — those already fit.
  The wall cost is the honest tradeoff: about 2.6x on the real corpus, 1.7x on
  the fat shape, and none at the small end. Which mode wins by shape: batching
  wins wherever any single session is large (the fat shape and the real corpus,
  where peak drops by an order of magnitude), and is a wash on corpora of
  uniformly small sessions, where it costs nothing and buys little. Note the
  real corpus's peak (2.7 GB) sits far above the 4 MB budget because its
  largest single trajectory.json is 436 MB; the budget cannot bound below one
  session, and that session is the floor.

  The wall cost above is amortized against billed provider calls only on a real
  `embed` run. `--dry-run` calls no provider, so it has nothing to
  amortize against, and it goes through this same discovery. `--dry-run`
  peak RSS / wall against the same single-query baseline, 3 runs each:

  | shape | memory | wall |
  |---|---|---|
  | real corpus, 5,436 sessions | 24,827-28,257 MB -> 2,750-2,766 MB | 61-64 s -> 176-182 s |
  | 32 fat sessions x 100 steps x 50K chars | 1,793-1,884 MB -> 199-200 MB | 2.8-3.2 s -> 3.9-4.0 s |
  | 8,000 sessions x 3 steps x 200 chars | 286-300 MB -> 195-203 MB | 3.6-3.9 s -> 2.2-2.4 s |

  So on the synthetic shapes dry-run is now cheaper on memory everywhere and
  on wall time at the 8,000-session end. On the real corpus it is still about
  2.8-3x slower in wall time while using ~10x less memory, and that is the
  honest state: parsing 7.4 GB of trajectory JSON is the floor, and a dry run
  has to parse it to know what is pending. A count that skipped the
  text egress was measured and REJECTED — it was faster on an empty store
  (2.0 s vs 2.1 s on the 8,000-session shape) but far slower on a populated one
  (17.1 s vs 2.4 s), which is the state an operator actually re-runs against;
- chunk checkpoints commit `max(batch_size * 4, 256)` rows at a time;
- a batch that exhausts its retry budget returns `None` slots instead of
  aborting the chunk — its sibling batches' vectors are written, and the next
  run's staleness comparison re-picks the gap;
- under `cohere`, Bedrock's throttle codes (`ThrottlingException`,
  `TooManyRequestsException`, `ProvisionedThroughputExceededException`,
  `InternalServerException`, `InternalFailure`, …) are retried, not treated as
  terminal, and a test pins the set. Under a vendor's API the adapter retries
  pydantic-ai's transient errors under the same policy;
- a rejected key or an unknown model ends the run
  (`EmbeddingProviderMisconfigured`) instead of filling every slot with
  `None`, since no sibling batch can succeed under it. One or two texts a
  vendor's API refuses do not: each costs its own row.

Every adapter failure surfaces as a `DomainError` subclass
(`EmbeddingProviderUnavailable` / `EmbeddingResponseInvalid` /
`EmbeddingProviderNotInstalled` / `EmbeddingProviderMisconfigured`), which is
what the CLI catches to emit a classified `{kind, message, hint}` envelope and
exit with its code; a raw SDK traceback would escape that.

Under the `cohere` provider, on Bedrock, documents are stored int8-encoded
then float-widened; queries always embed as float. The vendor API adapter
returns floats for both. Cosine ranking is therefore on mixed-magnitude
vectors; cosine similarity/distance is magnitude-invariant, but do NOT swap in L2
(`array_distance`) downstream: raw int8-derived document vectors have
magnitudes in the thousands while query vectors are unit-normalized.
