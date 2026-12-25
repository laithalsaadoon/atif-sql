# atif-sql · Internal modules

**Nothing on this page is a supported Python API.** The one thing `atif-sql` supports is its
command, which the [CLI reference](cli.md) documents. The Python modules that ship inside the wheel
are how that command is built. They can be imported, as any module in a wheel can, and every symbol
on this page can change or disappear in any release with no notice. This page is a map for someone
changing the code.

This repository ships exactly
one installable distribution, `atif-sql`, whose only console script is
`atif-sql = "atif_cli.app:main"` (`pyproject.toml:75`). Every workspace member ships inside that
one wheel rather than as install targets, and the published name is deliberately split from the
`atif_cli` module that provides the entry point (`pyproject.toml:16-18`). Install with `uvx atif-sql` or
`uv tool install atif-sql`.

What follows documents the **internal seam**: the symbols that one workspace member imports from
another. That seam is enforced rather than conventional: the root `pyproject.toml`
declares `[tool.importlinter]` over every root package at `pyproject.toml:585-586`, with an
`independence` contract at `pyproject.toml:637-640` forbidding atif-converter, atif-corpus, atif-duck,
atif-models, and atif-embed from importing each other at all, and a `forbidden` contract at
`pyproject.toml:642-646` limiting atif-analytics to atif-models alone. Every symbol below is a real
declaration read at the cited line. Every symbol with three or more import sites across a member
boundary has an entry. The lake seam comes first by that measure: `LakeLayout` and `LakeSettings` have the
most import sites of any symbol. Below that count the entries are a selection: the settings
classes, the conversion and materialization entry points, the registry, the names atif-duck exports
from its package root, and the atif-analytics prompt builders that every LLM stage shares inside
that member.

Two things a reader may look for here are on pages of their own. Every view and macro, with its
columns or its signature, is in [Views and macros](views-and-macros.md). Every environment variable
the settings classes read is in [Configuration](configuration.md).

These facts about the seam shape are worth carrying into every entry below. First, the boundary
abstractions are `typing.Protocol` classes, and all of them sit under a `domain/` package:
`ConverterPort` at `packages/atif-corpus/src/atif_corpus/domain/ports.py:115`, `EmbeddingProvider`,
`VectorStorePort`, and `TextRowsPort` at
`packages/atif-embed/src/atif_embed/domain/ports.py:38`, `:88`, and `:112`, and
`LlmStructuredProvider` at `packages/atif-models/src/atif_models/domain/ports.py:185`. No
`abstractmethod` exists anywhere in the workspace, so adapters satisfy a port structurally. Second,
the name `DomainError` is declared independently more than once (one base class per erroring package, at
`packages/atif-converter/src/atif_converter/domain/errors.py:14`,
`packages/atif-embed/src/atif_embed/domain/errors.py:14`, and
`packages/atif-models/src/atif_models/domain/ports.py:48`), and they are unrelated types that
share only a spelling.

There is no HTTP or RPC surface: a grep for route decorators, `FastAPI(`, `APIRouter`, `add_route`,
and `uvicorn` across every source file under `packages/*/src` returns no hits, and no module
imports fastapi, starlette, flask, or uvicorn.

### `AnalyticsSettings`

```py
class AnalyticsSettings(BaseSettings):
```

Env-driven configuration for the analytics pipelines, read under the `ATIF_SQL_` prefix with `.env`
support. It carries the corpus root, the run ceilings, the transcript caps, and the settings of two
stages: eight `narrate_*` fields and nine `review_*` fields. `transcript_caps()` projects the
transcript caps into the frozen `TranscriptCaps` at
`packages/atif-analytics/src/atif_analytics/domain/config.py:17-34`. Those caps govern classify,
conflicts, and perceived: with `session_text_tool_result_bodies` off, the default, each tool result
renders for them as a one-line size stub and its content doesn't reach the model, and
`ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` sends the bodies, each clipped to
`session_text_tool_result_max_chars`. Narrate and review have bounds of their own and always send
the opening and the ending of each tool result. [Configuration](configuration.md#analysis-stages)
lists every variable.

`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:68-197`

### `build_examples`

```py
def build_examples() -> tuple[ExampleQuery, ...]:
```

Derives the full example inventory from the static catalogs in a fixed order (core views, the VSS
view, analytics views, then core macros, the VSS macro, analytics macros, then the hops, each a row
of one object read as steps through `transcript`), so the CLI listing and the JSON array are
deterministic across runs.

`packages/atif-duck/src/atif_duck/domain/examples.py:336-408`

### `build_plan`

```py
def build_plan(
    sessions: Sequence[SessionSource],
    *,
    watermark: Mapping[str, int],
    policy: QuiescencePolicy,
    now_ns: int,
    force: bool = False,
    unmaterialized_session_ids: Collection[str] = (),
    generation_stale_session_ids: Collection[str] = (),
) -> MaterializationPlan:
```

Partitions scanned sessions into the plan buckets: the pure decision at the center of
materialization, taking the watermark and the quiescence policy as data. A session named in
`generation_stale_session_ids` (its recorded converter schema or version differs from this pass's)
is stale even though no source byte moved.

`packages/atif-corpus/src/atif_corpus/domain/sessions.py:218-278`

### `build_structured_provider`

```py
def build_structured_provider(
    spec: ModelSpec,
    *,
    region: str | None = None,
    concurrency: int = 16,
    usage: UsageAccumulator | None = None,
) -> LlmStructuredProvider:
```

Returns the one adapter, `PydanticAiStructuredProvider`, bound to `spec` at construction, whichever
host `spec` names. `region` is the AWS Region of the `bedrock-runtime` endpoint: the `bedrock` host
needs it and no other host reads it. The adapter's module, and pydantic-ai with it, is imported when
a provider is built, so importing atif-models or loading its settings loads neither.

`packages/atif-models/src/atif_models/infrastructure/providers.py:20-35`

### `compact_lake`

```py
def compact_lake(
    layout: LakeLayout,
    *,
    expire_older_than_days: int = 30,
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
    text_index: TextIndexConfig | None = None,
) -> CompactReport:
```

Merges small files, rewrites delete-heavy ones, expires snapshots older than
`expire_older_than_days`, and removes the files nothing references. A file is removed only once it
is an hour old, so a reader holding the previous published catalog keeps every file it names.
With `text_index`, the text index is caught up first and compacted after. `atif-sql lake compact`
calls it.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1845-1916`

### `ConversionOutput`

```py
@dataclass(frozen=True, slots=True)
class ConversionOutput:
```

Everything one conversion yields that the corpus writes to disk: the session as one ATIF v2
trajectories document, in bytes the writer stores as they are (`trajectory_document`), the
loss-report dict, one already-serialized `edges.jsonl` line per raw record without trailing
newlines (the writer owns line termination), the same for each kept non-message record of
`session_events.jsonl`, the raw source files the converter archived, the inline attachments
it replaced with placeholders, and the rule of each ATIF validator warning the document is stored
with (`findings`).

`packages/atif-corpus/src/atif_corpus/domain/ports.py:65-113`

### `convert_and_audit`

```py
def convert_and_audit(
    session_jsonl: Path,
    *,
    include_subagents: bool = True,
    archive: SourceArchiveWriter | None = None,
) -> tuple[ConversionResult, LossReport]:
```

The ATIF v1 use case, which no command runs: `materialize` and `convert` run `emit_claude_code_v2`.
Converts one Claude Code session JSONL to one ATIF v1 trajectory and produces its loss accounting
in the same call,
returning the enriched trajectory and a `LossReport` whose `records_dropped` is an upper bound on what
the trajectory is missing. With `archive`, the same verifying re-read also streams
every source file into that writer.

`packages/atif-converter/src/atif_converter/application/convert_and_audit.py:284-359`

### `convert_codex_and_audit`

```py
def convert_codex_and_audit(
    rollout_jsonl: Path,
    *,
    archive: SourceArchiveWriter | None = None,
) -> tuple[ConversionResult, LossReport]:
```

The Codex twin of `convert_and_audit`, an ATIF v1 use case too: converts one Codex rollout, plain
or `.jsonl.zst`, to one ATIF v1 trajectory
and produces its loss accounting in the same call. It returns the enriched trajectory with the
`edges.jsonl` lines derived from the raw records. With `archive`, the verifying re-read also
streams every source file into that writer.

`packages/atif-converter/src/atif_converter/application/convert_codex.py:153-233`

### `corpus_slug`

```py
def corpus_slug(corpus_root: Path | str) -> str:
```

Maps one corpus root to a stable, human-legible directory key.

`packages/atif-corpus/src/atif_corpus/domain/slug.py:49-72`

### `CorpusLayout`

```py
@dataclass(frozen=True, slots=True)
class CorpusLayout:
```

Computes every contract path under one `corpus_root` as pure path arithmetic that never touches the
filesystem, so the layout can be asserted against the contract without a tmpdir.

`packages/atif-corpus/src/atif_corpus/domain/layout.py:75-190`

### `CorpusSettings`

```py
class CorpusSettings(BaseSettings):
```

Env-driven settings for corpus materialization, read under the `ATIF_SQL_` prefix: the agent, the
source root, the corpus root, the quiescence threshold, and the worker count. A root the caller left
unset is derived from the agent, and an explicit root wins.
[Configuration](configuration.md#corpus-and-sources) lists each variable.

`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:88-130`

### `DEFAULT_PRICING`

```py
DEFAULT_PRICING: dict[str, tuple[float, float]] = {
```

The price table the `cost_estimate` macro joins against. It holds dollars per million input and
output tokens for each Claude model it knows, at base rates, with cache reads charged at zero. A model absent from
it is counted in the macro's `unpriced_steps`, except `<synthetic>`, the name Claude Code gives a
notice it wrote itself, which is in neither count. Claude Haiku 5.5 is priced by prompt length, and
its row is the rate for a prompt of up to 100,000 tokens, so a longer prompt is under-charged.
`sessions.total_cost_usd` doesn't read this table; it comes from the converter's vendored prices.

`packages/atif-duck/src/atif_duck/domain/catalog.py:1014-1035`

### `DomainError`

```py
class DomainError(Exception):
```

Base class for atif-embed domain errors, subclassed by the embed-specific failures declared beneath
it in the same module.

`packages/atif-embed/src/atif_embed/domain/errors.py:14-26`

### `DuckLakeSessionSink`

```py
@dataclass(slots=True)
class DuckLakeSessionSink:
    layout: LakeLayout
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS
    load_batch_size: int = DEFAULT_LOAD_BATCH_SIZE
    memory_limit_bytes: int | None = None
    stage_workers: int = 1
    stage_worker_setup: Callable[[], None] | None = None
    text_index: TextIndexConfig | None = None
```

The atif-duck implementation of the atif-corpus `SessionSink` port, satisfied structurally because
the two members may not import each other. `sync_sessions` makes the lake's rows for a batch of
session ids equal their published artifacts under the writer lock. It returns without writing when
no lake exists, and raises on anything else, which makes materialize record the sessions as
pending. A session whose stored document can't be staged has no rows afterwards and is listed in
`refused`; the call still returns, because handing the session over again would refuse it again. A
stored document the operating system won't let the loader read is never taken for a refusal of a
session handed over: where the lake holds the corpus the batch stops before a row is deleted, and
where the call rebuilds a stale lake or loads the corpus for the first time it publishes the lake
without the session and then raises, so the session stays pending. `stage_worker_setup` runs once in each staging worker when `stage_workers` is more than one:
a spawned worker never ran the caller's process setup, and atif-cli passes the function that
installs its stderr log sink. With `text_index`, each batch that lands also brings the text index
up to the lake. That step never raises: `text_outcome` records what it came to, and an index it
could not write stays behind until the next sync.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1295-1457`

### `EmbeddingProviderMismatch`

```py
class EmbeddingProviderMismatch(Exception):  # noqa: N818 — names a store state, not an "*Error"
```

Raised on a stamped-versus-active `(model, dim)` mismatch, and terminal by design: vectors from two
embedding models occupy incompatible spaces, so the store must be dropped and re-embedded rather than
queried across the switch.

`packages/atif-duck/src/atif_duck/domain/embedding_guard.py:38-53`

### `EmbedSettings`

```py
class EmbedSettings(BaseSettings):
```

Env-driven settings for the embedding pipeline: the provider (`gemma`, `cohere`, `openai`,
`google`, or `cohere-api`), a paid provider's model when it is not its row's default, the local
model's variant, the output width, batch size, concurrency, the AWS Region, and the Lance store
directory. What the selected provider embeds with, which widths it emits, and where its store
lives come from its row of the provider table (`provider_spec`). `for_corpus` decides a provider
or variant the environment left unset from the stores a corpus holds vectors in, and
`for_corpora` does the same for a read across several corpora.
[Configuration](configuration.md#embeddings) lists each variable.

`packages/atif-embed/src/atif_embed/infrastructure/settings.py:135-502` (`EmbedSettings`)

### `emit_claude_code_v2`

```py
def emit_claude_code_v2(
    session_jsonl: Path,
    *,
    include_subagents: bool = True,
    archive: SourceArchiveWriter | None = None,
) -> tuple[V2Conversion, LossReport]:
```

Converts one Claude Code session, the main transcript with its subagent transcripts, to ATIF v2.
A pure map turns the raw records into the events of one events document, the official `atif` SDK
consolidates them into the trajectories document and validates it, and the loss report is added as
an `extension` record. The returned `V2Conversion` holds both documents, the validator's
findings, the `edges.jsonl` and `session_events.jsonl` lines, and the blobs. This is the use case
`materialize` runs behind `ConverterPort` and `convert` runs directly. With `archive`, the
verifying re-read also streams every source file into that writer.

`packages/atif-converter/src/atif_converter/application/emit_claude_code.py:221-298`

### `emit_codex_v2`

```py
def emit_codex_v2(
    rollout_jsonl: Path, *, archive: SourceArchiveWriter | None = None
) -> tuple[V2Conversion, LossReport]:
```

The Codex twin of `emit_claude_code_v2`: converts one Codex rollout, plain or `.jsonl.zst`, to
ATIF v2 and returns the same `V2Conversion` with its loss report. A sub-agent rollout's copy of
its parent's turns is not read as content; the edges and the record counts still cover it.

`packages/atif-converter/src/atif_converter/application/emit_codex.py:128-240`

### `EmptySessionError`

```py
class EmptySessionError(DomainError):
```

The conversion produced nothing because the session held no convertible events.

`packages/atif-converter/src/atif_converter/domain/errors.py:27-28`

### `estimate_cost`

```py
def estimate_cost(
    spec: ModelCard,
    *,
    input_tokens: int,
    output_tokens: int,
    long_input_tokens: int = 0,
    long_output_tokens: int = 0,
) -> float | None:
```

USD estimate for one call or an accumulated pipeline against the prices carried on `spec`, returning
`None` when either price is unknown, which a caller must render as pricing unavailable, never as
zero. `long_input_tokens` and `long_output_tokens` are the part of the totals from calls over the
spec's long-context threshold; they bill at the long rates, the rest at the standard rates, and a
spec without long rates bills them at the standard rates.

`packages/atif-models/src/atif_models/domain/registry.py:576-606`

### `fence_id`

```py
def fence_id(text: str) -> str:
```

The id a prompt fence around `text` carries: the first 8 hex digits of its SHA-256. It's derived
from the text, so a prompt is a pure function of its input and a body can't close its own fence.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1076-1083`

### `InvalidSessionInput`

```py
class InvalidSessionInput(DomainError):  # noqa: N818 — named as a terminal input verdict, not "*Error"
```

The supplied path is not a session file the converter reads: a Claude Code session JSONL, or a
Codex rollout, plain or `.jsonl.zst`. `require_transcript_file` raises it at
`packages/atif-converter/src/atif_converter/infrastructure/harbor_adapter.py:62-81`. The class's own
docstring names Claude Code only.

`packages/atif-converter/src/atif_converter/domain/errors.py:23-24`

### `lake_status`

```py
def lake_status(layout: LakeLayout) -> LakeStatus:
```

Reads the published reader catalog and reports the schema identity, the corpora, the snapshot and
file counts, and the last write. It takes no lock, so it never waits on a writer.
`atif-sql lake status` and `atif-sql status` call it.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1766-1817`

### `LakeCorpus`

```py
@dataclass(frozen=True, slots=True)
class LakeCorpus:
    root: Path
    agent: str
```

One corpus the lake holds: its root directory and the agent whose sessions it holds. `name` is
the directory's name, which is the key the lake files a corpus under and the value `sessions.corpus`
carries.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:285-295`

### `LakeLayout`

```py
@dataclass(frozen=True, slots=True)
class LakeLayout:
    root: Path
```

Every path under one lake root, as pure path arithmetic: the writer's `catalog.duckdb`, the
`catalog.reader.duckdb` copy that readers attach read-only, the `data` directory, and a lock file
that sits beside the root because a rebuild swaps the root. `exists()` is true when both catalogs
are present.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:254-282`

### `LakeReader`

```py
@dataclass(frozen=True, slots=True)
class LakeReader:
    corpus: str | None
    grants: tuple[Path, ...]
    corpora: tuple[str, ...]
    corpus_roots: tuple[Path, ...] = ()
```

A lake attached to a query connection, and what the sandbox must grant for it: the corpus the
views are scoped to (`None` for every corpus), every data and delete file of the attached snapshot,
the corpora the lake holds, and their roots. `register` takes one as `lake`.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1490-1502`

### `LakeSettings`

```py
class LakeSettings(BaseSettings):
```

Env-driven settings for the lake, read under the `ATIF_SQL_` prefix: its root, the directory
searched for corpora, the two batch sizes, the staging workers, the writer lock timeout, the
snapshot expiry, and how much of a tool result the text index reads.
[Configuration](configuration.md#the-lake) lists each variable.

`packages/atif-duck/src/atif_duck/infrastructure/lake_settings.py:39-69`

### `LlmSettings`

```py
class LlmSettings(BaseSettings):
```

Env-driven model selection for the LLM analytics pipelines, and where a stage's host and model id
are resolved from configuration. `llm_host` is who receives the calls and bills them: `bedrock`,
the default, or `openai`, `anthropic`, or `google`. Each of the six stages has a size field,
`llm_size_classify` through `llm_size_review`, and a model field, `llm_model_classify` through
`llm_model_review`, that takes a model's `name` or `host:name`. Narrate and review also have an
`llm_effort_*` field. Settings load refuses an `llm_family` the host serves no model of and a
model the registry or the host can't resolve, each with the choices. A family the environment
left unset follows the host, and an unset review model is `claude-sonnet-5-6` where the host
serves it and the stage's size elsewhere.
`spec_for(pipeline)` resolves a stage to its `ModelSpec`: the named model when one is set, else the
stage's size in the configured family on the configured host, with the stage's effort applied.
[Configuration](configuration.md#models-for-analysis) lists each variable.

`packages/atif-models/src/atif_models/infrastructure/settings.py:45-205`

### `LlmStructuredProvider`

```py
@runtime_checkable
class LlmStructuredProvider(Protocol):
```

The port for one structured-output call, deliberately narrow. Its `classify_structured` method
takes system text, a prompt, and a schema type, and raises `RefusalError` (terminal for the unit),
`ProviderUnavailable` (retryable), or `ProviderMisconfigured` (terminal for the run). Its read-only
`usage` member holds the running token totals of the provider's calls, which the cost ceiling
prices a run from.

`packages/atif-models/src/atif_models/domain/ports.py:184-211`

### `MACRO_NAMES`

```py
MACRO_NAMES: tuple[str, ...] = (
```

The core macro names, in registration order. The analytics macros are the keys of
`ANALYTICS_MACRO_SIGNATURES`.

`packages/atif-duck/src/atif_duck/domain/catalog.py:361-377`

### `MACRO_SIGNATURES`

```py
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
```

Hand-maintained parameter names for every core macro, kept static because DuckDB's
`duckdb_functions()` returns NULL `parameters` for table macros and cannot recover them at runtime.
A parameter a macro declares with a default is listed in `MACRO_OPTIONAL_PARAMS`, beside it.
The eight analytics macros are in `ANALYTICS_MACRO_SIGNATURES` at
`packages/atif-duck/src/atif_duck/domain/catalog.py:632-641`.
[Views and macros](views-and-macros.md) lists every signature with a tested call.

`packages/atif-duck/src/atif_duck/domain/catalog.py:385-409`

### `main`

```py
def main() -> None:
```

The console-script entry point behind the `atif-sql` command; it replaces loguru's default DEBUG sink
with WARNING-and-up (`ATIF_SQL_LOG_LEVEL` widens it) so routine reads keep stderr quiet, then hands
off to the cyclopts app and turns a cyclopts usage error into exit `64`.

`packages/atif-cli/src/atif_cli/app.py:4584-4634`

### `MaterializationReport`

```py
@dataclass(frozen=True, slots=True)
class MaterializationReport:
```

What one materialization pass did, for logs and the CLI status line. `convert_seconds` is the
per-session sum and `workers` the pool size the pass used, so with several workers
`convert_seconds` can exceed `total_seconds`, the wall clock. `finding_session_ids` names the
sessions stored this pass with an ATIF validator warning; a document the validator refuses is a
failure instead.

`packages/atif-corpus/src/atif_corpus/application/materialize.py:222-325`

### `materialize`

```py
def materialize(
    *,
    source_root: Path,
    corpus_root: Path,
    converter: ConverterPort,
    materialized_at: str,
    harbor_version: str,
    converter_version: str,
    quiesce_seconds: int = 300,
    force: bool = False,
    now_ns: int | None = None,
    session_ids: Collection[str] | None = None,
    source_layout: SourceLayout = CLAUDE_CODE_LAYOUT,
    workers: int = 1,
    worker_setup: Callable[[], None] | None = None,
    artifact_producer: ArtifactProducer | None = None,
    expected_meta: Mapping[str, object] | None = None,
    converter_schema: int | None = None,
    session_sink: SessionSink | None = None,
    sink_batch_size: int = DEFAULT_SINK_BATCH_SIZE,
    convert_clock: Callable[[], float] = time.perf_counter,
) -> MaterializationReport:
```

Runs one materialization pass over the raw transcript corpus, taking conversion as an injected
`ConverterPort` so tests substitute a fake and atif-cli injects `RealConverter`, its adapter over
atif-converter.
`workers` above `1` runs the convert+write stage on a spawn-context process pool that pickles
`converter` into each worker; `worker_setup` is the composition root's per-process hook (atif-cli
uses it to install its stderr log sink). The default `1` is the inline path.

`packages/atif-corpus/src/atif_corpus/application/materialize.py:1549-1884`

### `message_prompt`

```py
def message_prompt(message: str) -> str:
```

The friction stage's user message: the one human message inside a `<message id="...">` fence whose
id is `fence_id(message)`, then the `FRICTION_REQUEST` line.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1097-1100`

### `ModelSpec`

```py
@dataclass(frozen=True, slots=True)
class ModelCard:
    family: Family
    size: Size
    name: str
    pricing_in: float | None
    pricing_out: float | None
    max_completion_tokens: int = DEFAULT_MAX_COMPLETION_TOKENS
    reasoning_effort: ReasoningEffort = DEFAULT_REASONING_EFFORT
    long_context_threshold: int | None = None
    long_pricing_in: float | None = None
    long_pricing_out: float | None = None
    chars_per_token: float = 4.0
    max_output_tokens: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelSpec(ModelCard):
    host: Host
    model_id: str
```

`max_output_tokens` is the model's own output limit (reasoning tokens included), where
`max_completion_tokens` is the cap a call sends; `with_full_output(spec)` returns the spec with the
cap raised to the limit, which is what the narrate stage sends. `MODELS` holds each model under its
own name, the two behind no size alias included (`gpt-6.1-sol` and `gpt-6-astra`).
`resolve_model(name, host)` returns a model by its `name` on `host`, or by `host:name` on the host
that text names, and `LlmSettings.spec_for` uses it when a pipeline has a `llm_model_<pipeline>`
setting.

One model on one host. A `ModelCard` holds what is true of the model on each host that serves it:
its family, its size class, its name, USD-per-1M-token prices that may be `None`, and its limits.
`ModelSpec` adds the `host` that receives the call and the `model_id` that host takes, a Bedrock
inference-profile id or the vendor's own id.
Past `long_context_threshold` input tokens the vendor bills the whole request at `long_pricing_in`
and `long_pricing_out`, and `None` means one rate across the window. `chars_per_token` is the
family's characters per token on rendered transcripts, set per family for GPT-6 and Claude 5.5 and an
assumption for Gemini, which the dry-run plans use to turn a prompt length into tokens.

`packages/atif-models/src/atif_models/domain/registry.py:81-138`

### `narration_prompt`

```py
def narration_prompt(
    window: str,
    *,
    window_index: int,
    previous_narration: str | None = None,
    previous_steps: str = "",
    subagents: str = "",
    subagent_stream: bool = False,
    closes: str = "",
    boundary: str = "",
) -> str:
```

The user message for one narrate call: the narration of the previous window and the rendered end
of that window, the new window, the accounts of any subagents the window launched or got back, then
the request. Each section is fenced like a transcript, because each was written from transcript
text and can repeat it.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1114-1170`

### `prompt_digest`

```py
def prompt_digest(system: str, schema_json: str, *samples: str) -> str:
```

A 16-hex digest of everything fixed about one pipeline's prompt: the system prompt, the response
schema as JSON, and the user-message builder run over fixed inputs. It is the `prompt_digest`
column of the narration, story, finding and review rows, so two rows with different digests weren't
written by the same instructions.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1593-1607`

### `ProviderMisconfigured`

```py
class ProviderMisconfigured(DomainError):
    def __init__(self, message: str, *, host: str, hint: str = "") -> None:
```

Terminal error for the run: a named configuration error that no retry can fix. The adapter
raises it for an authentication or permission failure, a model the host does not have, a
feature the model lacks, an exhausted quota, AWS credentials that do not resolve, or a client
that cannot be built (a missing key or SDK, a key with whitespace at an end, a Region that is
not a Region code, an endpoint an SDK refuses). Any other rejected request raises
`ProviderUnavailable` for its one unit. A pipeline queues nothing for a unit that failed this
way and ends the run. A pipeline also raises it when three or more units of a stage drew
`RequestRejected`, none was answered, and none failed another way; those units are queued with
the attempt counted. `host` is the host that was called, and `hint`
says what to change and holds no credential value. `atif_analytics.application.analyze` re-exports
the class for atif-cli.

`packages/atif-models/src/atif_models/domain/ports.py:92-111`

### `PydanticAiStructuredProvider`

```py
class PydanticAiStructuredProvider:
```

The `LlmStructuredProvider` adapter for every host, satisfying the port structurally rather than by
inheritance. Each call is one `pydantic_ai.direct.model_request` that asks for the host's native
structured output with the schema in strict mode, at the spec's output cap and reasoning effort.
The spec's host and family pick one of five routes: the OpenAI Responses API or Anthropic Messages
on `bedrock-runtime`, the same two protocols on the vendor's own API, or the Gemini Developer API.
It records usage first, raises `RefusalError` on a `content_filter` finish, retries a `length`
finish once at the next lower effort that changes the request, joins the text parts past any thinking part, and folds a
string enum value that differs from the schema only in letter case onto the declared member before
pydantic validation. A transient error is retried under tenacity, ten attempts at most, and then
raised as `ProviderUnavailable`. Constructing it builds no client and reads no credential.

`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1131-1518`

### `QuiescencePolicy`

```py
@dataclass(frozen=True, slots=True)
class QuiescencePolicy:
```

The rule for when a session is settled enough to convert: quiescent once its newest source mtime is
at least `quiesce_seconds` in the past, an observed rather than announced signal that the writer
finished.

`packages/atif-corpus/src/atif_corpus/domain/sessions.py:71-115`

### `RawSources`

```py
@dataclass(frozen=True, slots=True)
class RawSources:
```

What a registration bound and what it left out: the sessions staged from their stored document
(`staged_session_ids`), the sessions the loader did not stage (`unstaged_session_ids`), the
session directories the id boundary rejected (`rejected_session_ids`), the files the views
open lazily (`lazy_read_paths`: the lake's data files, or the files a caller's own staging callback
wrote), and whether the raw relations are views over the lake (`from_lake`, `lake_corpus`).
`register` and `register_raw` return it, and atif-cli grants the query sandbox exactly the
files it names.

`packages/atif-duck/src/atif_duck/infrastructure/registry.py:166-193`

### `read_sink_pending`

```py
def read_sink_pending(path: Path) -> tuple[str, ...]:
```

The session ids waiting for a lake write: the sessions a failed sink call left for the next
materialize pass. An absent or unreadable file reads as empty. atif-cli calls it for `status` and
before `embed --prune-orphans` deletes anything.

`packages/atif-corpus/src/atif_corpus/application/materialize.py:332-349`

### `rebuild_lake`

```py
def rebuild_lake(
    layout: LakeLayout,
    corpora: Sequence[LakeCorpus],
    *,
    batch_size: int = DEFAULT_LOAD_BATCH_SIZE,
    lock_timeout_seconds: float = DEFAULT_LOCK_TIMEOUT_SECONDS,
    memory_limit_bytes: int | None = None,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
    text_index: TextIndexConfig | None = None,
) -> RebuildReport:
```

Loads every corpus's per-session artifacts into a fresh lake built beside the old one, then
renames it into place. The writer lock is held throughout, so no materialize pass writes to the
lake being replaced, and a reader sees the whole old lake or the whole new one.
`stage_worker_setup` is the hook `DuckLakeSessionSink` takes. With `text_index`, the text index
is built inside the fresh lake before the rename, and the report's `text_index` says what the
build came to. A session whose stored document can't be staged is left out of the lake and listed
in the report's `refused`, each a `RefusedSession` with its corpus, session id and reason, and
`unread` set when the operating system wouldn't let the loader read the document. The
report's `session_ids` names the sessions each corpus loaded.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1253-1286`

### `RefusalError`

```py
class RefusalError(DomainError):
```

Terminal error for a model refusal (a content filter, or a refusal `finish_reason` or `stop_reason`),
as distinct from a retryable provider fault.

`packages/atif-models/src/atif_models/domain/ports.py:52-57`

### `RequestRejected`

```py
class RequestRejected(ProviderUnavailable):
    def __init__(self, message: str, *, host: str) -> None:
```

A retryable rejection the host gave no category: an HTTP 400, 413 or 422 with no named cause, or
another status no wait repairs. The caller queues the unit as for any `ProviderUnavailable`, with
the attempt counted, and counts these across a stage, since one response does not say whether the
host means the request or the account. `host` is the host that rejected the request.

`packages/atif-models/src/atif_models/domain/ports.py:73-89`

### `register`

```py
def register(
    con: duckdb.DuckDBPyConnection,
    corpus_root: Path,
    pricing: dict[str, tuple[float, float]] | None = None,
    *,
    skip_vss: bool = False,
    lance_uri: Path | None = None,
    expected_model: str | None = None,
    expected_dim: int | None = None,
    lake: LakeReader | None = None,
    lance_uris: Sequence[Path] | None = None,
    text_index: TextIndexLayout | None = None,
    session_ids: Collection[str] | None = None,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
    stage_dir: Path | None = None,
    author_prefix_rules: Sequence[tuple[str, str]] = (),
) -> RawSources:
```

Registers raw readers, views, VSS, core macros (`transcript` among them), the authorship surface
(`step_author`, `user_steps`, `human_turns`, `session_outcomes`, `session_briefs`), the `find_text`
macro, the analytics views and macros, the `search_text` macro and, unless `skip_vss` is set,
the `hybrid_search` macro over `corpus_root` in
dependency order on one DuckDB connection. `search_text` reads the text index `text_index` names;
without one, or without an index there, the macro is still created and a call to it fails with
the command that builds the index. `hybrid_search` fuses `search_text`'s ranking with the cosine
ranking over `message_embeddings`, and refuses the same way without an index. Without `lake`,
every call stages the corpus's sessions from their stored documents, or the ones `session_ids`
names, and loads their rows into TEMP tables (`register_raw` has the parameters): the cost is
O(sessions) per connection, so a caller should reuse one connection per process, name the
sessions a command needs, and read a whole corpus through the lake. With `lake`, a `LakeReader`,
the raw relations are views over the lake's tables and nothing loads eagerly.
`author_prefix_rules` is the installation's own author rules, what
`ATIF_SQL_AUTHOR_PREFIX_RULES` holds: `step_author` tries them before its built-in table, and a
session is a `turn_audit` only where one of them gives `audit_prompt`.

`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2220-2363`

### `register_macros`

```py
def register_macros(
    con: duckdb.DuckDBPyConnection,
    pricing: dict[str, tuple[float, float]] | None = None,
    *,
    skip_vss: bool = False,
) -> None:
```

Creates the macros the static catalog declares. It runs after `register_views`, because DuckDB
binds a macro body when the macro is created. `skip_vss=True` leaves out `semantic_search` for a
connection with no embeddings surface.

`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1895-2200`

### `register_raw`

```py
def register_raw(
    con: duckdb.DuckDBPyConnection,
    corpus_root: Path,
    *,
    session_ids: Collection[str] | None = None,
    stage_columnar: Callable[[Sequence[str]], Mapping[str, Path]] | None = None,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
    stage_dir: Path | None = None,
) -> RawSources:
```

Creates the raw readers over one corpus. `meta.json`, the edges and the loss reports are TEMP
tables over `read_json`, and each glob or file list is one bound parameter and never statement
text. Every session's steps, tool calls and tool results come from one loader: the session is
staged from its stored document as five ATIF v2 spine Parquet files and `session_events.parquet`,
the five `v_raw_atif_*` relations read them, and `v_raw_trajectories`, `v_raw_steps`,
`v_raw_tool_calls` and `v_raw_tool_results` are `SELECT` statements over those. With
`stage_columnar`, which the lake loader passes, the caller does the staging, and the relations read the
staged files lazily. Without it the function stages the sessions itself, under `stage_dir` or a
temporary directory and on a process pool of `stage_workers` from 16 sessions up, loads the rows
into TEMP tables named `<relation>_loaded`, and removes the staged files. `session_ids` names the
sessions to register. A session that was not staged is in no relation and is named in
`RawSources.unstaged_session_ids`. It returns `RawSources`.

`packages/atif-duck/src/atif_duck/infrastructure/registry.py:500-809`

### `register_views`

```py
def register_views(con: duckdb.DuckDBPyConnection) -> None:
```

Creates the core views on top of the raw readers, in dependency order. It runs after
`register_raw`.

`packages/atif-duck/src/atif_duck/infrastructure/registry.py:859-1507`

### `registered_corpora`

```py
def registered_corpora(layout: LakeLayout) -> dict[str, LakeCorpus]:
```

The corpora the published lake holds, by name. It is empty when there is no lake or the lake
can't be read.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1235-1250`

### `review_prompt`

```py
def review_prompt(
    steps: str,
    *,
    story: str = "",
    narrations: str = "",
    opening: str = "",
    goal: str = "",
    whole_session: bool = False,
) -> str:
```

The user message for a review call: the story and the opened windows' narrations as unverified
context, the steps under their `[step N]` labels, the goal, then the request. `whole_session` says
the steps are every step the session has, so a missing check can be reported as missing.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1552-1590`

### `review_triage_prompt`

```py
def review_triage_prompt(
    narrations: str, *, story: str = "", goal: str = "", max_leads: int
) -> str:
```

The user message for the triage call of the review stage: the session story, every window's
narration under its label line, the goal, then the request to name at most `max_leads` windows.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1530-1549`

### `run_analyze`

```py
def run_analyze(
    settings: AnalyticsSettings,
    *,
    since_days: int | None = 30,
    limit: int | None = None,
    dry_run: bool = True,
    skip_classify: bool = False,
    skip_conflicts: bool = False,
    skip_friction: bool = False,
    skip_perceived: bool = False,
    narrate: bool = False,
    review: bool = False,
    source: SessionSource | None = None,
) -> dict[str, Any]:
```

Runs the LLM stages in order (classify, conflicts, friction, perceived, narrate when
`narrate=True`, and review when `review=True`) over one shared corpus
reader and one run budget, returning a per-stage summary dict; the `skip_*` flags subtract individual
stages, and `source` says where session data comes from (atif-cli passes the lake's when the lake
holds the corpus, and the one that stages each session from its stored document otherwise; with
none, the reader raises `MissingSessionSourceError`). It raises `ProviderMisconfigured` when
a model host rejects a stage's calls for a reason no retry can fix: the rows finished before it are
written and stamped, nothing is queued for the rejected units, and no later stage runs. Three
functions beside it read the settings and call no model: `selected_stages` lists the stages a set
of flags runs, `analyze_models` gives the host and model each stage calls, and
`check_analyze_hosts` says whether each of those hosts has a credential.

`packages/atif-analytics/src/atif_analytics/application/analyze.py:131-278`

### `run_backfill`

```py
async def run_backfill(
    *,
    corpus_root: Path,
    settings: EmbedSettings,
    embedder: EmbeddingProvider | None = None,
    text_rows: TextRowsPort | None = None,
    store: VectorStorePort | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> int | dict[str, Any]:
```

Discovers unembedded steps, embeds them, and appends to the Lance store. The embedder and the
store default to
None and are constructed lazily, so a dry run loads none of boto3, ONNX Runtime, and pydantic-ai.
`text_rows` is required, and the function raises `ValueError` without one: atif-embed parses no
stored document, so atif-cli passes the lake's reader or `CorpusTextRows` over the step texts it
stages from each session's stored document. A
real run that was given no embedder first checks that the selected provider's libraries are
installed and, for a vendor API, that one of its key variables is set.

`packages/atif-embed/src/atif_embed/application/embed.py:64-312`

### `scan_source_root`

```py
def scan_source_root(
    source_root: Path,
    layout: SourceLayout = CLAUDE_CODE_LAYOUT,
) -> tuple[SessionSource, ...]:
```

The sessions found under `source_root`, discarding the per-scan diagnostics that the fuller
`scan_sources` returns.

`packages/atif-corpus/src/atif_corpus/infrastructure/scanner.py:387-401`

### `SessionSink`

```py
class SessionSink(Protocol):
    def sync_sessions(self, *, corpus_root: Path, agent: str, session_ids: Sequence[str]) -> None:
```

The atif-corpus port for a store kept beside the corpus. Materialize calls `sync_sessions` in the
parent process, one batch at a time, after each batch's sessions are swapped into place. A normal
return means the copy matches those sessions. A raise makes materialize record the batch and every
later one as pending and hand them to the sink again on the next pass.

`packages/atif-corpus/src/atif_corpus/domain/ports.py:173-193`

### `story_prompt`

```py
def story_prompt(narrations: str, *, subagents: str = "", request: str = STORY_REQUEST) -> str:
```

The user message for a story: the fenced window narrations, any subagent accounts, then the
request. The session story and the story of a subagent share it, and `request` tells them apart.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1286-1295`

### `TrajectoryValidationError`

```py
class TrajectoryValidationError(DomainError):
```

The converted trajectory failed the vendored ATIF `TrajectoryValidator`, and the exception carries the
validator's error list so a caller can report the exact schema violations. Only the ATIF v1 use
cases validate with that validator, and no command runs them: for a document the official `atif`
SDK validator calls invalid, atif-cli's adapter raises its own `DocumentFindingsError`
(`packages/atif-cli/src/atif_cli/converter_adapter.py:116`).

`packages/atif-converter/src/atif_converter/domain/errors.py:31-40`

### `transcript_prompt`

```py
def transcript_prompt(transcript: str, *, request: str) -> str:
```

The user message for the classify, conflicts, and perceived stages: the transcript inside a
`<transcript id="...">` fence whose id is `fence_id(transcript)`, then the one-line `request`. Each
stage passes its own request constant, `CLASSIFY_REQUEST`, `CONFLICTS_REQUEST`, or
`PERCEIVED_REQUEST`, declared at
`packages/atif-analytics/src/atif_analytics/application/prompts.py:1068-1070`.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1086-1094`

### `verify_lake`

```py
def verify_lake(
    layout: LakeLayout,
    corpora: Sequence[LakeCorpus] | None = None,
    *,
    memory_limit_bytes: int | None = None,
    batch_size: int = DEFAULT_LOAD_BATCH_SIZE,
    stage_workers: int = 1,
    stage_worker_setup: Callable[[], None] | None = None,
) -> VerifyReport:
```

Compares every session's rows, table by table, between the lake and its artifacts: the row count
and an order-free content hash. It reads the published catalog, so it needs no lock and can run
beside a writer. Every session is staged from its stored document, as a load stages it, so a
session's own old-layout parquet is never read, which is what lets `corpus slim` check a corpus
before it deletes those files. A session whose document can't be staged is in the report's
`refused`, and such a report is not clean. `stage_worker_setup` is the hook `DuckLakeSessionSink`
takes.

`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1641-1719`

### `VIEW_NAMES`

```py
VIEW_NAMES: tuple[str, ...] = (
```

The core view names. The raw readers (`v_raw_*`) are left out on purpose: they describe corpus
files, and a name listed here appears in `atif-sql schema`. The analytics view names are
`ANALYTICS_VIEW_NAMES` at `packages/atif-duck/src/atif_duck/domain/catalog.py:454-467`.

`packages/atif-duck/src/atif_duck/domain/catalog.py:32-71`

### `VIEW_SCHEMA`

```py
VIEW_SCHEMA: dict[str, tuple[tuple[str, str], ...]] = {
```

The hand-maintained column schema for every core view, where column order is load-bearing: a drift
test asserts tuple equality against DuckDB `DESCRIBE` output, so editing view DDL without updating
this dict fails CI instead of surfacing as a runtime mystery. The analytics views are in
`ANALYTICS_VIEW_SCHEMA` at `packages/atif-duck/src/atif_duck/domain/catalog.py:473-622`.
[Views and macros](views-and-macros.md) lists every column.

`packages/atif-duck/src/atif_duck/domain/catalog.py:74-347`

### `window_frame`

```py
def window_frame(
    window_index: int, boundary: str, *, subagent_stream: bool = False
) -> tuple[str, str]:
```

The two lines that open and close a window's transcript in a narrate call: where the window
sits, and what follows it. They put what the request says closed the window at both ends of the
steps themselves.

`packages/atif-analytics/src/atif_analytics/application/prompts.py:1248-1269`

## See also

- [CLI](cli.md)
- [configuration](configuration.md)
- [views and macros](views-and-macros.md)
- [module map](../architecture/module-map.md)
- [processes](../behavior/processes.md)
- [business logic](../insights/business-logic.md)
- [contract map](../insights/contract-map.md)
- [impact analysis](../insights/impact-analysis.md)
