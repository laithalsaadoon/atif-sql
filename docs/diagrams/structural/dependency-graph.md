# atif-sql · Dependency graph

Which package imports which, which third-party distributions each one declares, and what reaches
the network at run time. Internal nodes are
the uv workspace members declared by `[tool.uv.workspace] members = ["packages/*"]`
(`pyproject.toml:119-120`); external nodes are first-order distributions taken from a member's own
`[project.dependencies]`, never from the installed transitive closure. The last section lists
what reaches the network: the requests to a model host or to a hosted embedding provider, each
with the command that makes it and where it goes, and three downloads, which carry no session
text.

The internal direction is enforced rather than conventional. `pyproject.toml:585` declares
`[tool.importlinter]` over every root package (`:586`), and `mise run lint:imports`
(`mise.toml:172`) is one of the gates `mise run check` depends on (`mise.toml:249-269`). Some of
those contracts fix the shape drawn here: the `independence` contract at `pyproject.toml:637-640`
forbids any import edge among atif_converter, atif_corpus, atif_duck, atif_models, and atif_embed, and
the `forbidden` contract at `:642-646` allows atif_analytics to import atif_models and nothing else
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
    pydanticai[(pydantic-ai-slim)]:::external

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
    embed --> tenacity
    models --> anyio
    models --> pydanticai

    classDef external stroke-dasharray: 3 3
```

## Legend (overflow)

Some declared external distributions are left off the diagram. Importing modules are found by
grepping every `*.py` under `packages/*/src` for a `from X` or `import X` line at any indentation.

| elided node | importing module | declared at | import site |
| --- | --- | --- | --- |
| pytz | none | `packages/atif-duck/pyproject.toml:40` | no import site; DuckDB's own client imports it to materialize TIMESTAMPTZ, per the comment at `:37-39` |
| `zstandard` | atif-corpus most often; atif-analytics, atif-converter, and atif-duck too | `packages/atif-corpus/pyproject.toml:22` | `packages/atif-corpus/src/atif_corpus/infrastructure/source_archive.py:38` |
| `atif` | atif-converter and atif-duck, one module each | `packages/atif-converter/pyproject.toml:28` | `packages/atif-converter/src/atif_converter/infrastructure/atif_sdk.py:83`, `packages/atif-duck/src/atif_duck/infrastructure/atif_documents.py:95` |
| `imagesize` | atif-converter | `packages/atif-converter/pyproject.toml:35` | `packages/atif-converter/src/atif_converter/domain/blobs.py:69` |

Three kinds of dependency are off the diagram by its own rule, because no `[project.dependencies]`
list names them as a requirement of their own:

- **The two extras.** `local` (`huggingface-hub`, `numpy`, `onnxruntime`, and `tokenizers`) and
  `cohere` (`pydantic-ai-slim[cohere]`, which installs the Cohere SDK) are optional, declared for
  atif-embed and repeated on the published distribution
  (`packages/atif-embed/pyproject.toml:33-49`, `pyproject.toml:63-72`). The `local` libraries
  run EmbeddingGemma 2 on this machine and are imported by name inside the Gemma adapter only
  (`packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:23-27`). The Cohere SDK is the
  client of the `cohere-api` embedding provider and is imported where that client is built
  (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:380`). Under a
  provider whose extra is absent, `embed`, and a `search` that embeds its query, exit 78 with the
  install command: the error is `EmbeddingProviderNotInstalled`, which is terminal
  (`packages/atif-embed/src/atif_embed/domain/errors.py:88-98`). The `cohere`, `openai`, and
  `google` providers name no extra
  (`packages/atif-embed/src/atif_embed/domain/provider_table.py:157`, `:180`, `:203`).
- **The vendor client libraries.** `openai`, `anthropic`, and `google-genai` are installed by the three
  extras of the one `pydantic-ai-slim` requirement, which atif-models and atif-embed both declare
  (`packages/atif-models/pyproject.toml:27-32`, `packages/atif-embed/pyproject.toml:26-28`).
  atif-models imports the first two by name where it builds a client
  (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:818-819`, `:873`, `:703`), and
  atif-embed imports `google.genai` the same way
  (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:359`). `botocore`
  arrives with boto3 and is imported at
  `packages/atif-models/src/atif_models/infrastructure/readiness.py:239` and
  `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:26-27`.
- **Two DuckDB extensions.** The lake is read and written through DuckDB's `ducklake` extension
  (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:130`) and the embeddings store through
  its `lance` extension (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:210`,
  `packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py:30`). Neither is a Python
  distribution. DuckDB downloads each one into its own extension directory the first time a
  command installs it, and no member's manifest declares them.

## Internal edges

These ordered pairs of members import each other, and no other pair does. Each edge is an import
from a file under the source member's `src/`.

| edge | contract that permits it |
| --- | --- |
| atif-cli to atif-analytics | atif-cli is the composition root; it is in neither restrictive contract's restricted set (`pyproject.toml:640`, `:645`) |
| atif-cli to atif-converter | the same; declared `packages/atif-cli/pyproject.toml:33` |
| atif-cli to atif-corpus | the same; declared `packages/atif-cli/pyproject.toml:34` |
| atif-cli to atif-duck | the same; declared `packages/atif-cli/pyproject.toml:35` |
| atif-cli to atif-embed | the same; declared `packages/atif-cli/pyproject.toml:36` |
| atif-analytics to atif-models | the `forbidden` contract's single permitted edge (`pyproject.toml:642-646`); declared `packages/atif-analytics/pyproject.toml:23` |

Absences carry meaning too. atif-cli imports atif_models in no source file even though it composes
everything else; it reaches the model registry through atif-analytics, and its
`[project.dependencies]` list omits atif-models accordingly (`packages/atif-cli/pyproject.toml:32-43`).
And no edge exists in either direction between atif-converter, atif-corpus, atif-duck, atif-embed, or
atif-models. They hand work to each other in two ways that need no import. One is files: the
corpus, the analytics Parquet, and the Lance store are each written by one member and read by
another. The other is a port that one member declares and atif-cli fills with an adapter over a
sibling, as an in-process call. atif-corpus hands published sessions to atif-duck's lake writer
through `SessionSink` (`packages/atif-cli/src/atif_cli/app.py:1200-1209`), atif-embed reads the
lake's steps through `LakeStepsPort` (`packages/atif-cli/src/atif_cli/embed_lake.py:73`), and
atif-analytics reads the lake's sessions through `SessionSource`
(`packages/atif-cli/src/atif_cli/lake_sessions.py:286`). Adding an import edge between any two of
them fails the `lint:imports` gate of `mise run check`.

The inter-member dependencies are pinned with `==` to the one version the whole workspace
carries, rather than bare (`packages/atif-cli/pyproject.toml:32-36`), and the release tooling
rewrites every pin on each version bump (`pyproject.toml:569-574`). The reason is that
`[tool.uv.sources]` at `packages/atif-cli/pyproject.toml:60-65` is a local source an
external installer never sees; a bare name would ship as a `Requires-Dist` resolved from the public
PyPI namespace.

## External edges and where each is sourced

One edge per external distribution, drawn from the member whose files import it most often. Ties break
on import-site count, then on the member's own src line count, descending.

| external node | edge drawn from | declared at | import site |
| --- | --- | --- | --- |
| loguru | atif-converter | `packages/atif-converter/pyproject.toml:29` | `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:93` |
| polars | atif-analytics | `packages/atif-analytics/pyproject.toml:25` | `packages/atif-analytics/src/atif_analytics/application/use_cases/classify.py:43` |
| pydantic | atif-converter | `packages/atif-converter/pyproject.toml:23` | `packages/atif-converter/src/atif_converter/domain/atif/trajectory.py:10` |
| duckdb | atif-duck | `packages/atif-duck/pyproject.toml:26` | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:129` |
| pydantic-settings | atif-analytics | `packages/atif-analytics/pyproject.toml:28` | `packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:22` |
| tenacity | atif-embed | `packages/atif-embed/pyproject.toml:30` | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:36` |
| pyarrow | atif-duck | `packages/atif-duck/pyproject.toml:36` | `packages/atif-duck/src/atif_duck/infrastructure/columnar.py:96` |
| anyio | atif-models | `packages/atif-models/pyproject.toml:19` | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:114` |
| cyclopts | atif-cli | `packages/atif-cli/pyproject.toml:37` | `packages/atif-cli/src/atif_cli/app.py:85` |
| boto3 | atif-embed | `packages/atif-embed/pyproject.toml:20` | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:136` |
| pydantic-ai-slim | atif-models | `packages/atif-models/pyproject.toml:32` | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:117` |

What the drawn edge deliberately compresses:

- **loguru is universal.** Every member declares it (`packages/atif-analytics/pyproject.toml:24`,
  `packages/atif-cli/pyproject.toml:43`, `packages/atif-converter/pyproject.toml:29`,
  `packages/atif-corpus/pyproject.toml:19`, `packages/atif-duck/pyproject.toml:27`,
  `packages/atif-embed/pyproject.toml:22`, `packages/atif-models/pyproject.toml:25`), and the edge is
  drawn from atif-converter only because more of the importing files are its than any other
  member's. The edge label states
  the real fan-out.
- **atif-models and atif-embed share tenacity and pydantic-ai-slim.** Both declare each one
  (`packages/atif-models/pyproject.toml:32`, `:34`, `packages/atif-embed/pyproject.toml:28`,
  `:30`). tenacity is imported by two files of atif-embed
  (`packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:36`,
  `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:59`) and by one of
  atif-models (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:132`),
  so its edge is atif-embed's. pydantic-ai is imported by one file of each, the chat adapter and
  the embedding adapter
  (`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:704`), and the tie
  goes to atif-models on import-site count.
- **atif-corpus has no drawn external edge.** It declares its externals: loguru
  (`packages/atif-corpus/pyproject.toml:19`), pydantic (`:20`), pydantic-settings (`:21`), and
  `zstandard` (`:22`). Another member imports loguru and pydantic in more files, and atif-analytics wins the
  pydantic-settings tie on src line count, so the attribution rule sources those three elsewhere. atif-corpus
  imports `zstandard` in more files than any other member, and `zstandard` is one of the nodes the legend
  leaves off the diagram. Its own import sites are real: `packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:26`
  and `packages/atif-corpus/src/atif_corpus/domain/sessions.py:30`.
- **harbor is a dev dependency.** Production code builds on harbor 0.31.0's ATIF data classes
  and validator, vendored in `packages/atif-converter/src/atif_converter/domain/atif/`, and imports nothing from harbor itself.
  The conversions live in this repository: the Claude Code one is ported from harbor 0.24.0, brought to 0.28.0
  (`packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:2`), and the Codex one
  from 0.22.0, brought to 0.28.0
  (`packages/atif-converter/src/atif_converter/domain/codex_conversion.py:2-3`). An `ast` guard keeps
  `harbor`, `litellm` and `sqlglot` out of every `src/` tree (`packages/atif-converter/tests/test_dev_only_imports_guard.py`), and
  harbor's private converters are reachable from the parity oracle in the tests only
  (`packages/atif-converter/tests/harbor_oracle.py:43`).

## Declared dependencies are not the installed closure

The diagram's external nodes are what a member asks for, and that is a strictly smaller set than what
`uv sync` installs. The gap includes a web stack this system never runs: harbor, a dev-group
dependency (`pyproject.toml:159`), lists `fastapi`, `supabase`, and `uvicorn` in its own dependency
block, and `uv sync` installs the dev group by default. No member declares any of them, and
`grep -rnE "^[[:space:]]*(from|import) +(fastapi|uvicorn|starlette|supabase)(\.| |$)" --include='*.py' packages/`
returns no matches across every source and test file. atif-sql exposes no HTTP surface; it is one
console script, `atif-sql = "atif_cli.app:main"` (`pyproject.toml:75`), over a set of
libraries.

Every storage engine in the graph is embedded, so no server node belongs here either: duckdb runs
in-process (`packages/atif-duck/pyproject.toml:26`), the lake is a DuckLake whose catalog is a
DuckDB file beside its Parquet files
(`packages/atif-duck/src/atif_duck/infrastructure/lake.py:13-15`), the vector store is local Lance
files that atif-embed writes through DuckDB's lance extension
(`packages/atif-embed/pyproject.toml:21`), and the analysis state is one SQLite file.

## What reaches the network

Two kinds of request and three downloads reach the network. A request carries text to the host
a setting selects, and the table names the commands that make it. The downloads carry no
session text.

| What | From | When |
| --- | --- | --- |
| Chat requests to a model host | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:1290`, the one place the adapter sends a request, on the client `build_model` builds at `:914` | `analyze --no-dry-run`, for each stage it runs. A prompt holds text rendered from the session |
| Embedding requests to a hosted embedding provider | `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:136` for the `cohere` provider, and `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:746` for `openai`, `google`, and `cohere-api` | A real `embed` run with text to embed, and a `search` in `hybrid` or `dense` mode, when the corpus's provider is one of those four. `embed` sends step text and `search` sends the query. Under `gemma` neither sends a request |
| The `ducklake` extension, from DuckDB's extension repository | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:355-363` | `lake rebuild`, when the extension is missing (`packages/atif-cli/src/atif_cli/lake.py:256`) |
| The `lance` extension, from the same repository, 93 MB to download and 317 MB on disk on Linux x86_64 | `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1559-1567` (the size is stated at `:1550`) and `packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py:67` | A real `embed` run, a real `embed --prune-orphans`, or `embed --install-extension` (`packages/atif-cli/src/atif_cli/app.py:3492`, `:3557`, `:3452-3454`) |
| The EmbeddingGemma 2 model, 207 MB or 1,117 MB by variant, from Hugging Face | `packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:240-245`, at a pinned revision | The first `embed`, or `search` in `hybrid` or `dense` mode, under the `gemma` provider (`:29-35`) |

The host of a chat request is `ATIF_SQL_LLM_HOST`, `bedrock` when unset
(`packages/atif-models/src/atif_models/infrastructure/settings.py:56`), or the host that a stage's
`host:name` model setting names. Each client is built with the vendor's own endpoint, and each
URL below is the one a test reads off a mock transport.

| Model host | Destination | Client built at | Test |
| --- | --- | --- | --- |
| `bedrock` | The `bedrock-runtime` endpoint the AWS SDK resolves for the Region in `ATIF_SQL_LLM_REGION` (`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:561-581`), which is `https://bedrock-runtime.<region>.amazonaws.com` unless the AWS configuration names another: `/openai/v1/responses` for a GPT model, through `AsyncOpenAI` over the Bedrock runtime provider of the OpenAI SDK, and `/anthropic/v1/messages` for a Claude model, through the client the Anthropic SDK has for the Messages API on Bedrock, pointed at `bedrock-runtime` and signed for it | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:833-842`, `:677-735` | `packages/atif-models/tests/test_provider_wire.py:364`, `:371`, `:477`, `:2112` |
| `openai` | `https://api.openai.com/v1/responses` | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:844-850` | `packages/atif-models/tests/test_provider_wire.py:526` |
| `anthropic` | `https://api.anthropic.com/v1/messages` | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:892-898` | `packages/atif-models/tests/test_provider_wire.py:532` |
| `google` | `https://generativelanguage.googleapis.com/v1beta/models/<id>:generateContent` | `packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:908-910` | `packages/atif-models/tests/test_provider_wire.py:537` |

The provider that embeds a corpus is `ATIF_SQL_EMBED_PROVIDER`. With that unset,
`choose_provider` decides from the stores the corpus holds, and a corpus with no store gets
`gemma` (`packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`). The five
providers are the rows of one table
(`packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`), and the row's kind
picks one of three adapters (`packages/atif-embed/src/atif_embed/infrastructure/providers.py:42-61`).

| Embedding provider | Destination | Adapter and client | Credential |
| --- | --- | --- | --- |
| `gemma` | None: the model runs on this machine | `EmbeddingGemmaLocalEmbedder`, `packages/atif-embed/src/atif_embed/infrastructure/providers.py:51-54` | None |
| `cohere` | The `bedrock-runtime` endpoint of the Region in `ATIF_SQL_REGION`, through boto3 | `CohereBedrockEmbedder`, `packages/atif-embed/src/atif_embed/infrastructure/providers.py:55-58`, with the client built at `packages/atif-embed/src/atif_embed/infrastructure/cohere_bedrock.py:143-150` | The AWS credentials boto3 finds |
| `openai` | `https://api.openai.com/v1/embeddings`, asserted at `packages/atif-embed/tests/test_embedder_wire.py:205` | `PydanticAiEmbedder`, `packages/atif-embed/src/atif_embed/infrastructure/providers.py:59-61`, with the client built at `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:338-352` | `OPENAI_API_KEY` |
| `google` | The Gemini Developer API at `https://generativelanguage.googleapis.com/`, asserted by the same test. `packages/atif-embed/tests/test_pydantic_ai_embedder.py:342` asserts the client is not a Vertex AI one | `PydanticAiEmbedder`, with the client built at `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:355-372` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |
| `cohere-api` | The Cohere API at `https://api.cohere.com/v2/embed`, asserted by the same test | `PydanticAiEmbedder`, with the client built at `packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:375-396` | `CO_API_KEY` |

A call goes to the host or provider the plan names. Each vendor API client is built with that
vendor's own endpoint
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:300-304`,
`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:106-110`), so a
base-URL variable set for another tool (`OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`,
`ANTHROPIC_BEDROCK_BASE_URL`, `ANTHROPIC_BEDROCK_MANTLE_BASE_URL`, `AWS_BEDROCK_BASE_URL`,
`GOOGLE_GEMINI_BASE_URL`, `CO_API_URL`)
does not move a call, and no setting names a gateway or another base URL
(`packages/atif-models/tests/test_provider_wire.py:1968`,
`packages/atif-embed/tests/test_embedder_wire.py:234`, `:253`). The chat adapter sends none of
the headers `ANTHROPIC_CUSTOM_HEADERS` and `OPENAI_CUSTOM_HEADERS` name, and gives the
Anthropic client its key, so `ANTHROPIC_AUTH_TOKEN` is not sent
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:775-811`,
`:890-898`). The `openai` embedding provider sends none of the headers `OPENAI_CUSTOM_HEADERS`
names either
(`packages/atif-embed/src/atif_embed/infrastructure/pydantic_ai_embedder.py:294-335`,
`packages/atif-embed/tests/test_embedder_wire.py:532`). Both adapters read a client's headers
back after dropping those, and a client that would still send one is refused before any
request. `OPENAI_ORG_ID` and
`OPENAI_PROJECT_ID` still reach the OpenAI client and choose the organization and project a
key bills, and the HTTP libraries still read the proxy variables. On the `bedrock` host the
endpoint is the one the AWS SDK resolves, so the AWS endpoint configuration is honored as
boto3 honors it (`AWS_ENDPOINT_URL_BEDROCK_RUNTIME`, `AWS_ENDPOINT_URL`, a profile's
`endpoint_url`, the FIPS and dual-stack settings, and `AWS_CA_BUNDLE`), and a VPC interface
endpoint serves the calls
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:561-762`). A
Region that is not a Region code, and an endpoint setting that names another Region's public
`bedrock-runtime` host, end the run before anything is sent (`:521-537`, `:605-626`).

The registry records which Bedrock ids have answered a live call
(`packages/atif-models/src/atif_models/domain/registry.py:392-403`). The ids of the `openai`,
`anthropic`, and `google` hosts are recorded as read from each vendor's documentation
(`:418-419`, `:428-430`, `:439-440`), and so are the three vendor rows of the embedding table
(`packages/atif-embed/src/atif_embed/domain/provider_table.py:15-18`).

Before a call on the `bedrock` host, and in the credential check of `analyze --no-dry-run`,
botocore's default credential chain is asked whether it holds credentials when
`AWS_BEARER_TOKEN_BEDROCK` is unset. The chain can run a profile's helper program and ask AWS's
token and metadata services, and sends nothing to Amazon Bedrock
(`packages/atif-models/src/atif_models/infrastructure/readiness.py:224-246`, called from
`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:510-516`).
`atif-sql status` does not ask the chain: it reads the environment and the two AWS files and
reports `not checked` where the chain would have to answer
(`packages/atif-models/src/atif_models/infrastructure/readiness.py:284-345`). The chat adapter's
module sets `PYDANTIC_AI_NO_BANNER` and `PYDANTIC_AI_NO_VERSION_CHECK` when it is imported, so
that pydantic-ai's first-run banner, and the request for its latest version that the banner can
start, stay off for the process
(`packages/atif-models/src/atif_models/infrastructure/pydantic_ai_provider.py:170-176`).

`lake rebuild` also downloads the `lance` extension when it is missing, for the text index
(`packages/atif-duck/src/atif_duck/infrastructure/text_index.py:266-280`).

No reading command asks for an install. `query` and the retrieval commands switch DuckDB's
extension auto-install and auto-load off before anything registers
(`packages/atif-cli/src/atif_cli/app.py:516-517`, called at `:2411` and `:2866`). `search` opens
its own connection and does not apply those settings (`:3962`). All of them, `search` included,
load `ducklake` and `lance` only after checking that the extension is already installed
(`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1415-1416`,
`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1544-1555`). The anthropic
distribution adds no edge of its own: it is installed by an extra of the `pydantic-ai-slim`
requirement, as `openai` and `google-genai` are, and the legend lists the three.

## See also

- [system overview](../../architecture/system-overview.md)
- [module map](../../architecture/module-map.md)
- [processes](../../behavior/processes.md)
- [contract map](../../insights/contract-map.md)
- [impact analysis](../../insights/impact-analysis.md)
- [tech debt](../../insights/tech-debt.md)
