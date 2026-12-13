# atif-sql · Dependency graph

Which package imports which, which third-party distributions each one declares, and what reaches
the network at run time. Internal nodes are
the uv workspace members declared by `[tool.uv.workspace] members = ["packages/*"]`
(`pyproject.toml:107-108`); external nodes are first-order distributions taken from a member's own
`[project.dependencies]`, never from the installed transitive closure. The last section lists the
four things that reach the network: the calls to Amazon Bedrock, which carry session text, and
three downloads, which carry none.

The internal direction is enforced rather than conventional. `pyproject.toml:557` declares
`[tool.importlinter]` over every root package (`:558`), and `mise run lint:imports`
(`mise.toml:172`) is one of the gates `mise run check` depends on (`mise.toml:249-269`). Some of
those contracts fix the shape drawn here: the `independence` contract at `pyproject.toml:609-612`
forbids any import edge among atif_converter, atif_corpus, atif_duck, atif_models, and atif_embed, and
the `forbidden` contract at `:614-618` allows atif_analytics to import atif_models and nothing else
among the members.

```mermaid The dependency graph: atif-cli depends on atif-analytics, atif-converter, atif-corpus, atif-duck, and atif-embed, and atif-analytics depends on atif-models; each third-party distribution is drawn once, from the member whose files import it most.
flowchart LR
    cli[atif-cli]
    analytics[atif-analytics]
    converter[atif-converter]
    corpus[atif-corpus]
    duck[atif-duck]
    embed[atif-embed]
    models[atif-models]

    loguru[(loguru)]:::external
    polars[(polars)]:::external
    pydantic[(pydantic)]:::external
    duckdb[(duckdb)]:::external
    pydsettings[(pydantic-settings)]:::external
    tenacity[(tenacity)]:::external
    pyarrow[(pyarrow)]:::external
    anyio[(anyio)]:::external
    cyclopts[(cyclopts)]:::external
    boto3[(boto3)]:::external
    anthropic[(anthropic)]:::external

    cli --> analytics
    cli --> converter
    cli --> corpus
    cli --> duck
    cli --> embed
    analytics --> models

    cli --> cyclopts
    converter --> pydantic
    duck --> duckdb
    converter -->|all members| loguru
    analytics --> polars
    duck --> pyarrow
    analytics --> pydsettings
    embed --> boto3
    models --> anyio
    models --> tenacity
    models --> anthropic

    classDef external stroke-dasharray: 3 3
```

## Legend (overflow)

Some declared external distributions are left off the diagram. Importing modules are found by
grepping every `*.py` under `packages/*/src` for a `from X` or `import X` line at any indentation.

| elided node | importing module | declared at | import site |
| --- | --- | --- | --- |
| pytz | none | `packages/atif-duck/pyproject.toml:33` | no import site; DuckDB's own client imports it to materialize TIMESTAMPTZ, per the comment at `:30-32` |
| `zstandard` | atif-corpus most often; atif-analytics, atif-converter, atif-duck, and atif-embed too | `packages/atif-corpus/pyproject.toml:22` | `packages/atif-corpus/src/atif_corpus/infrastructure/source_archive.py:38` |
| `imagesize` | atif-converter | `packages/atif-converter/pyproject.toml:30` | `packages/atif-converter/src/atif_converter/domain/blobs.py:69` |

Two kinds of dependency are off the diagram by its own rule, because no `[project.dependencies]`
list names them:

- **The `local` extra.** `huggingface-hub`, `numpy`, `onnxruntime`, and
  `tokenizers` are an optional extra, declared for atif-embed and repeated on the published
  distribution (`packages/atif-embed/pyproject.toml:33-44`, `pyproject.toml:62-68`). They run
  EmbeddingGemma 2 on this machine and are imported by name inside the Gemma adapter only
  (`packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:23-27`). An install without
  the extra runs every command but `embed` and `search` under the local provider, which exit 78
  with the install command; under the Cohere provider both work without it.
- **Two DuckDB extensions.** The lake is read and written through DuckDB's `ducklake` extension
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:124`) and the embeddings store through
  its `lance` extension (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:233`,
  `packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py:29`). Neither is a Python
  distribution. DuckDB downloads each one into its own extension directory the first time a
  command installs it, and no member's manifest declares them.

## Internal edges

These ordered pairs of members import each other, and no other pair does. Each edge is an import
from a file under the source member's `src/`.

| edge | contract that permits it |
| --- | --- |
| atif-cli to atif-analytics | atif-cli is the composition root; it is in neither restrictive contract's restricted set (`pyproject.toml:612`, `:617`) |
| atif-cli to atif-converter | the same; declared `packages/atif-cli/pyproject.toml:33` |
| atif-cli to atif-corpus | the same; declared `packages/atif-cli/pyproject.toml:34` |
| atif-cli to atif-duck | the same; declared `packages/atif-cli/pyproject.toml:35` |
| atif-cli to atif-embed | the same; declared `packages/atif-cli/pyproject.toml:36` |
| atif-analytics to atif-models | the `forbidden` contract's single permitted edge (`pyproject.toml:614-618`); declared `packages/atif-analytics/pyproject.toml:23` |

Absences carry meaning too. atif-cli imports atif_models in no source file even though it composes
everything else; it reaches the model registry through atif-analytics, and its
`[project.dependencies]` list omits atif-models accordingly (`packages/atif-cli/pyproject.toml:32-43`).
And no edge exists in either direction between atif-converter, atif-corpus, atif-duck, atif-embed, or
atif-models. They hand work to each other in two ways that need no import. One is files: the
corpus, the analytics Parquet, and the Lance store are each written by one member and read by
another. The other is a port that one member declares and atif-cli fills with an adapter over a
sibling, as an in-process call. atif-corpus hands published sessions to atif-duck's lake writer
through `SessionSink` (`packages/atif-cli/src/atif_cli/app.py:1136-1145`), atif-embed reads the
lake's steps through `LakeStepsPort` (`packages/atif-cli/src/atif_cli/embed_lake.py:70`), and
atif-analytics reads the lake's sessions through `SessionSource`
(`packages/atif-cli/src/atif_cli/lake_sessions.py:95`). Adding an import edge between any two of
them fails the `lint:imports` gate of `mise run check`.

The inter-member dependencies are pinned with `==` to the one version the whole workspace
carries, rather than bare (`packages/atif-cli/pyproject.toml:32-36`), and the release tooling
rewrites every pin on each version bump (`pyproject.toml:541-546`). The reason is that
`[tool.uv.sources]` at `packages/atif-cli/pyproject.toml:60-65` is a local source an
external installer never sees; a bare name would ship as a `Requires-Dist` resolved from the public
PyPI namespace.

## External edges and where each is sourced

One edge per external distribution, drawn from the member whose files import it most often. Ties break
on import-site count, then on the member's own src line count, descending.

| external node | edge drawn from | declared at | import site |
| --- | --- | --- | --- |
| loguru | atif-converter | `packages/atif-converter/pyproject.toml:24` | `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:85` |
| polars | atif-analytics | `packages/atif-analytics/pyproject.toml:25` | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:41` |
| pydantic | atif-converter | `packages/atif-converter/pyproject.toml:23` | `packages/atif-converter/src/atif_converter/domain/atif/trajectory.py:10` |
| duckdb | atif-duck | `packages/atif-duck/pyproject.toml:20` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:132` |
| pydantic-settings | atif-analytics | `packages/atif-analytics/pyproject.toml:28` | `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:22` |
| tenacity | atif-models | `packages/atif-models/pyproject.toml:32` | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:34` |
| pyarrow | atif-duck | `packages/atif-duck/pyproject.toml:29` | `packages/atif-duck/src/atif_duck/infrastructure/columnar.py:287` |
| anyio | atif-models | `packages/atif-models/pyproject.toml:23` | `packages/atif-models/src/atif_models/infrastructure/openai_bedrock.py:30` |
| cyclopts | atif-cli | `packages/atif-cli/pyproject.toml:37` | `packages/atif-cli/src/atif_cli/app.py:75` |
| boto3 | atif-embed | `packages/atif-embed/pyproject.toml:20` | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:136` |
| anthropic | atif-models | `packages/atif-models/pyproject.toml:22` | `packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:51` |

What the drawn edge deliberately compresses:

- **loguru is universal.** Every member declares it (`packages/atif-analytics/pyproject.toml:24`,
  `packages/atif-cli/pyproject.toml:43`, `packages/atif-converter/pyproject.toml:24`,
  `packages/atif-corpus/pyproject.toml:19`, `packages/atif-duck/pyproject.toml:21`,
  `packages/atif-embed/pyproject.toml:22`, `packages/atif-models/pyproject.toml:29`), and the edge is
  drawn from atif-converter only because more of the importing files are its than any other
  member's. The edge label states
  the real fan-out.
- **atif-corpus has no drawn external edge.** It declares its externals: loguru
  (`packages/atif-corpus/pyproject.toml:19`), pydantic (`:20`), pydantic-settings (`:21`), and
  `zstandard` (`:22`). Another member imports loguru and pydantic in more files, and atif-analytics wins the
  pydantic-settings tie on src line count, so the attribution rule sources those three elsewhere. atif-corpus
  imports `zstandard` in more files than any other member, and `zstandard` is one of the nodes the legend
  leaves off the diagram. Its own import sites are real: `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:26`
  and `packages/atif-corpus/src/atif_corpus/domain/sessions.py:30`.
- **harbor is a dev dependency.** Production code builds on harbor 0.28.0's ATIF data classes
  and validator, vendored in `packages/atif-converter/src/atif_converter/domain/atif/`, and imports nothing from harbor itself.
  The conversions live in this repository: the Claude Code one is ported from harbor 0.24.0, brought to 0.28.0
  (`packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:2`), and the Codex one
  from 0.22.0, brought to 0.28.0
  (`packages/atif-converter/src/atif_converter/domain/codex_conversion.py:2-3`). An `ast` guard keeps
  `harbor` and `litellm` out of every `src/` tree (`packages/atif-converter/tests/test_dev_only_imports_guard.py`), and
  harbor's private converters are reachable from the parity oracle in the tests only
  (`packages/atif-converter/tests/harbor_oracle.py:43`).

## Declared dependencies are not the installed closure

The diagram's external nodes are what a member asks for, and that is a strictly smaller set than what
`uv sync` installs. The gap includes a web stack this system never runs: harbor, a dev-group
dependency (`pyproject.toml:141`), lists `fastapi`, `supabase`, and `uvicorn` in its own dependency
block, and `uv sync` installs the dev group by default. No member declares any of them, and
`grep -rnE "^[[:space:]]*(from|import) +(fastapi|uvicorn|starlette|supabase)(\.| |$)" --include='*.py' packages/`
returns no matches across every source and test file. atif-sql exposes no HTTP surface; it is one
console script, `atif-sql = "atif_cli.app:main"` (`pyproject.toml:71`), over a set of
libraries.

Every storage engine in the graph is embedded, so no server node belongs here either: duckdb runs
in-process (`packages/atif-duck/pyproject.toml:20`), the lake is a DuckLake whose catalog is a
DuckDB file beside its Parquet files
(`packages/atif-duck/src/atif_duck/infrastructure/lake.py:13-15`), the vector store is local Lance
files that atif-embed writes through DuckDB's lance extension
(`packages/atif-embed/pyproject.toml:21`), and the analysis state is one SQLite file.

## What reaches the network

Four things reach the network. Only the first sends anything from a session; the other three are
downloads.

| What | From | When |
| --- | --- | --- |
| Calls to Amazon Bedrock through boto3 | `packages/atif-models/src/atif_models/infrastructure/bedrock_common.py:14`, where both atif-models adapters build their client, and `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:136` | `analyze --no-dry-run`, and `embed` and `search` under the Cohere provider |
| The `ducklake` extension, from DuckDB's extension repository | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:310-318` | `lake rebuild`, when the extension is missing (`packages/atif-cli/src/atif_cli/lake.py:165`) |
| The `lance` extension, from the same repository, 93 MB to download and 317 MB on disk on Linux x86_64 | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1680-1688` (the size is stated at `:1671`) and `packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py:66` | A real `embed` run, a real `embed --prune-orphans`, or `embed --install-extension` (`packages/atif-cli/src/atif_cli/app.py:2854-2856`, `:2893`, `:2959`) |
| The EmbeddingGemma 2 model, 207 MB or 1,117 MB by variant, from Hugging Face | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:239-244`, at a pinned revision | The first `embed` or `search` under the `gemma` provider (`:29-35`) |

No reading command asks for an install. `query` and the retrieval commands switch DuckDB's
extension auto-install and auto-load off before anything registers
(`packages/atif-cli/src/atif_cli/app.py:490-491`, called at `:2123` and `:2466`). `search` opens
its own connection and does not apply those settings (`:3354`). All of them, `search` included,
load `ducklake` and `lance` only after checking that the extension is already installed
(`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1111-1112`,
`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1665-1676`). The anthropic
distribution adds no edge of its own: atif-models imports
only its `transform_schema`, a local schema mapping
(`packages/atif-models/src/atif_models/infrastructure/anthropic_bedrock.py:51`), and sends the Claude
calls through the same boto3 client.

## See also

- [system overview](../../architecture/system-overview.md)
- [module map](../../architecture/module-map.md)
- [processes](../../behavior/processes.md)
- [contract map](../../insights/contract-map.md)
- [impact analysis](../../insights/impact-analysis.md)
- [tech debt](../../insights/tech-debt.md)
