# atif-sql · System overview

`atif-sql` is a command-line tool that gives a coding agent a memory of past sessions: the
agent, or the person it works for, lists, searches, reads, and queries them on the same machine.
It reads Claude Code sessions and Codex CLI rollouts, converts each one once to ATIF (the Agent
Trajectory Interchange Format, a JSON format specified by the open source Harbor project), and
keeps the converted sessions on disk as a corpus (`README.md:9-12`, `README.md:435-441`). It loads the corpus into one lake of
DuckDB tables and answers through views over that lake
(`packages/atif-duck/src/atif_duck/infrastructure/lake.py:3-15`). Nothing here is a server. One console script, `atif-sql = "atif_cli.app:main"` (`pyproject.toml:75`), runs every
command in its own process, and every store is a file under the home directory.

The design bet is to convert once, at the boundary, under a fidelity policy that is explicit
and tested, so that no SQL view has to work out again what a session means from raw JSON
(`README.md:435-438`).

## From session file to answer

```mermaid The pipeline: session files from Claude Code and Codex are converted once into a corpus of ATIF trajectories, the corpus is loaded into one lake, and the views over the lake answer sessions, find, read, describe, query, and search; embed and analyze add the embeddings store and the analysis tables that the views also read.
flowchart TD
    cc["Claude Code sessions"]
    cx["Codex rollouts"]
    conv["Converter, one per agent"]
    corpus[("Corpus: one directory per session")]
    lake[("Lake: DuckDB tables over Parquet")]
    views["Views and macros"]
    vec[("Embeddings store")]
    out[("Analysis tables")]
    ask["sessions, find, read, describe, query"]
    sem["search"]

    cc --> conv
    cx --> conv
    conv -->|"materialize"| corpus
    corpus -->|"materialize, lake rebuild"| lake
    lake --> views
    lake -->|"embed"| vec
    lake -->|"analyze"| out
    vec --> views
    out --> views
    views --> ask
    views --> sem
    vec --> sem
```

1. **Session files.** Claude Code writes `<project>/<session>.jsonl` under `~/.claude/projects`.
   Codex writes `<YYYY>/<MM>/<DD>/rollout-*.jsonl` under `~/.codex/sessions`, or the same name
   with `.zst` appended once it has compressed a rollout
   (`packages/atif-corpus/src/atif_corpus/domain/source_layout.py:151-164`). The `--agent` flag,
   or `ATIF_SQL_AGENT` for a command without the flag, picks `claude-code` or `codex` and moves
   the default source and corpus roots with it
   (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:98`, `:111`).
   One corpus holds one agent, and the `sessions` view names it in its `agent` column
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:927`).
2. **Conversion.** `materialize` finds the session files, leaves alone any written in the last
   300 seconds (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:105`),
   converts each changed session once, and swaps the session's whole directory into the corpus,
   so a reader sees a complete session or, for an instant while one is replaced, none
   (`packages/atif-corpus/src/atif_corpus/infrastructure/atomic.py:145`). A
   session that fails to convert is recorded and the pass goes on
   (`packages/atif-corpus/src/atif_corpus/application/materialize.py:841`). The loss report
   beside each session's document counts what conversion dropped, as members of `FidelityGap` and
   `CodexFidelityGap`
   (`packages/atif-converter/src/atif_converter/domain/fidelity.py:92`,
   `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:93`).
3. **Subagents.** A Claude Code subagent is part of its session: its steps sit in the session's
   step list and carry an `agent_id` that names the subagent
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1306`). A Codex sub-agent writes
   a rollout of its own, so it is a session of its own. The conversion leaves out the copy of the
   parent's turns that such a rollout opens with, and the child's root trajectory names its parent
   in `parent_trajectory_id`
   (`packages/atif-converter/src/atif_converter/domain/v2/codex.py:658-669`). The
   `subagents` view lists each such session under the session that spawned it
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1330-1335`).
4. **The lake.** One DuckLake, a DuckDB catalog over Parquet files, holds every corpus.
   `lake rebuild` creates it from the corpora, and from then on `materialize` replaces each
   converted session's rows in it through `SessionSink`, an interface atif-corpus declares and
   atif-duck implements (`packages/atif-corpus/src/atif_corpus/domain/ports.py:173`,
   `packages/atif-duck/src/atif_duck/infrastructure/lake.py:1295`). A reader attaches a published
   read-only copy of the lake's catalog. When the lake is absent, stale, or doesn't hold the
   corpus, the reader prints one warning and stages each session from its stored document
   (`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1525`).
5. **Views and macros.** Every view and macro name is declared in one static catalog
   (`packages/atif-duck/src/atif_duck/domain/catalog.py:32`), which is what `schema` prints and
   what the tested `examples` are derived from. `register` binds them on a connection in a fixed
   order, because each stage binds against the one before it
   (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2328-2357`).
6. **Asking.** `sessions`, `find`, `read`, and `describe` run statements the CLI wrote, with
   every value bound (`describe` has no values and names only a view the static catalog lists),
   on a connection that `registered_connection` prepares
   (`packages/atif-cli/src/atif_cli/app.py:2781`). `query` runs the caller's SQL, so it locks the
   connection first: file access is limited to the files the views read, the configuration is
   frozen, and a statement whose kind is outside an allowlist exits 70 before anything runs
   (`packages/atif-cli/src/atif_cli/app.py:596`, `:666`). `search` ranks stored step embeddings
   against one query vector. All six refuse to run as uid 0, exit 77, as `analyze` does (`:538`).
7. **Enrichment.** `embed` fills the embeddings store that `search` reads, and `analyze` fills
   the analysis tables. Both are optional, and the next section says what each one calls.

## What is deterministic and what calls a model

Conversion, the corpus, the lake, and the core views are deterministic: the same session files
give the same rows, and no model is in the path. That covers which steps a person wrote
(`human_turns`), each session's kind, tool use, token counts, and cost estimates, which come from
a price table shipped in the package (`packages/atif-converter/src/atif_converter/domain/pricing.py`).

A model is called in three places, each behind its own command. A call leaves the machine from
`analyze` on a real run, and from `embed` and from `search` in its `dense` and `hybrid` modes
when the embedding provider is a hosted one. Under the `gemma` provider those two commands run
the model on this machine.

| Command | Calls | Sends | Guard |
| --- | --- | --- | --- |
| `analyze` (classify, conflicts, friction, perceived) | A language model on the host `ATIF_SQL_LLM_HOST` selects, which is Amazon Bedrock by default and can be the OpenAI, Anthropic, or Gemini API (`packages/atif-models/src/atif_models/infrastructure/settings.py:56`) | The person's turns and the agent's, each tool call's name and the first 400 characters of its arguments, and each tool result as its length only (`packages/atif-analytics/src/atif_analytics/domain/transcript.py:68`, `:412`) | A dry run unless `--no-dry-run` (`packages/atif-cli/src/atif_cli/app.py:3126`), then at most 50 sessions per stage, and no new call once spend passes 25 USD per run (`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:88`, `:93`, `packages/atif-analytics/src/atif_analytics/application/analyze.py:202`) |
| `analyze --narrate` | The same | Each window's steps, with tool arguments at 1,200 characters and the first 300 and last 200 characters of each tool result (`packages/atif-analytics/src/atif_analytics/domain/narration.py:205-220`) | Off unless the flag is given (`packages/atif-analytics/src/atif_analytics/application/analyze.py:81`) |
| `analyze --review` | The same host. With no model or family set on the default host, the review model is `claude-sonnet-5-6` and the narrate model is `gpt-6-luna`, so the reviewer comes from another vendor than the narrator. On a host that does not serve that review model, review runs its size in the configured family (`packages/atif-models/src/atif_models/infrastructure/settings.py:130`, `:159-174`) | A session's narrations, then the steps of the windows it opens, with tool arguments at 2,000 characters and the first 1,500 and last 1,500 characters of each tool result (`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:161-165`) | Off unless the flag is given (`packages/atif-analytics/src/atif_analytics/application/analyze.py:82`) |
| `embed` | The selected one of five embedding providers, which are EmbeddingGemma 2 on this machine (`gemma`), Cohere Embed v4 on Amazon Bedrock (`cohere`), and the OpenAI, Gemini, and Cohere API (`openai`, `google`, `cohere-api`) (`packages/atif-embed/src/atif_embed/domain/provider_table.py:115-228`) | Step messages. Under `gemma` they stay on this machine, and under each of the other four they go to that provider's host | Refuses a real run without `--limit` or `--all` (`packages/atif-cli/src/atif_cli/app.py:3480`) |
| `search --mode dense`, `search --mode hybrid` | The same provider | The query text, which stays on this machine under `gemma` | One embedding per call (`packages/atif-embed/src/atif_embed/application/embed.py:315`). The default `lexical` mode embeds nothing |

`ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=true` makes the first row send tool result text too,
each result clipped at 50,000 characters
(`packages/atif-analytics/src/atif_analytics/infrastructure/settings.py:98-102`). That
transcript also carries user-role steps a person did not write, such as hook feedback and skill
bodies, each under an author label and clipped to 300 characters
(`packages/atif-analytics/src/atif_analytics/domain/transcript.py:25-30`, `:97`). Narrate shows a
result that the harness saved to a file as its first 300 and last 300 characters, read from the
session's source archive
(`packages/atif-analytics/src/atif_analytics/domain/narration.py:576-579`). With
the local provider, `embed` and `search` send nothing off the machine. Each provider's
vectors go to a store of its own, so the vectors of two providers don't share one
(`packages/atif-embed/src/atif_embed/domain/provider_table.py:250-255`). A corpus uses the
local provider unless `ATIF_SQL_EMBED_PROVIDER` names another or the corpus already holds a
paid provider's store
(`packages/atif-embed/src/atif_embed/domain/provider_default.py:44-81`).

Not every hosted route has answered a call from this project. The registry's notes record
answered calls for the Bedrock model ids
(`packages/atif-models/src/atif_models/domain/registry.py:392-403`) and none for the OpenAI,
Anthropic, or Gemini API, whose ids were read from each vendor's documentation (`:418-446`).
The `openai`, `google`, and `cohere-api` embedding rows hold values read from each vendor's
documentation, none measured against a live endpoint
(`packages/atif-embed/src/atif_embed/domain/provider_table.py:15-18`).

Three downloads also reach the network, each once, and send no session data. `lake rebuild`
installs DuckDB's `ducklake` extension when it is missing
(`packages/atif-cli/src/atif_cli/lake.py:257`). A real `embed` run, a real
`embed --prune-orphans`, or `embed --install-extension` installs DuckDB's `lance` extension
(`packages/atif-cli/src/atif_cli/app.py:3504`, `:3569`, `:3464-3466`). The first Gemma run
downloads the model, 207 MB or 1,117 MB by variant, from Hugging Face
(`packages/atif-embed/src/atif_embed/infrastructure/gemma_local.py:29-35`). No command that reads
asks for an install: each one loads `ducklake` and `lance` only after checking that the
extension is already installed
(`packages/atif-duck/src/atif_duck/infrastructure/lake.py:1542-1543`,
`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1548-1559`). `query`, `sessions`,
`find`, `read`, and `describe` also switch DuckDB's extension auto-install off
(`packages/atif-cli/src/atif_cli/app.py:516-517`). `search` opens a connection of its own and
does not apply that setting (`:3974`).

The schedule that `cron install` prints has three lanes
(`packages/atif-cli/src/atif_cli/cron.py:53-57`), and two of them can call a paid model. `cron install`
prints the lines and never writes a crontab (`:7-9`).

| Lane | Schedule | Runs | Calls a paid model |
| --- | --- | --- | --- |
| `materialize` | Every 10 minutes | `materialize`, then `embed --limit 500`, for each Claude Code corpus, and one `materialize --agent codex` pass (`scripts/atif-sql-refresh.sh:908`, `:889`, `:993`) | Yes, for the embedding step under a paid provider (`cohere`, `openai`, `google`, or `cohere-api`); no under `gemma` |
| `llm` | Daily at 10:20 | `analyze --no-dry-run` with both caps set out of reach, which runs classify, conflicts, friction, and perceived, and neither narrate nor review (`scripts/atif-sql-refresh.sh:949`) | Yes |
| `compact` | Daily at 03:40 | `lake compact`, then `status --vector-probe` for each corpus (`scripts/atif-sql-refresh.sh:655`, `:695`) | No |

## Where data lives

Everything is a file under the home directory. `<corpus>` is one agent's corpus directory:
`~/.atif-sql/corpus/codex` for Codex and `~/.atif-sql/corpus/projects-<suffix>` for Claude Code
(`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:57`).

| Layer | Path | Holds | Written by |
| --- | --- | --- | --- |
| Session files | `~/.claude/projects`, `~/.codex/sessions` | What the agents wrote | Claude Code, Codex (`packages/atif-corpus/src/atif_corpus/infrastructure/settings.py:37`, `:52`) |
| Corpus | `<corpus>/sessions/<id>/` | The session as one ATIF v2 trajectories document, the loss report, `meta.json`, the edges between source records, the session events, and the source archive | `materialize` (`packages/atif-corpus/src/atif_corpus/domain/layout.py:76`) |
| Lake | `~/.atif-sql/lake/` | One table per kind of row: the five tables of the ATIF v2 spine (sessions, trajectories, steps, actions, and extensions), then session events, edges, loss reports, and session metadata | `materialize`, `lake rebuild`, `lake compact` (`packages/atif-duck/src/atif_duck/infrastructure/lake_settings.py:29`, `packages/atif-duck/src/atif_duck/domain/lake.py:209`) |
| Embeddings | One directory per provider under `<corpus>`: `embeddings_lance` for `cohere`; `embeddings_lance_openai`, `embeddings_lance_google`, and `embeddings_lance_cohere_api` for the three vendor API providers; `embeddings_lance_gemma_q4` or `embeddings_lance_gemma` for the local provider, by variant | One vector per step message | `embed` (`packages/atif-embed/src/atif_embed/domain/provider_table.py:250-255`) |
| Analysis | `<corpus>/analytics/` | Classifications, conflicts, friction, perceived errors, narrations, stories, findings, and the SQLite checkpoint `state.db` | `analyze` (`packages/atif-analytics/src/atif_analytics/domain/layout.py:25-52`) |

The corpus is the source of truth, and the lake is rebuilt from it. The corpus never deletes a
session: when a source file disappears, the session stays and its `meta.json` records that the
source is gone (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1265`).
`ATIF_SQL_SOURCE_ROOT`, `ATIF_SQL_CORPUS_ROOT`, and `ATIF_SQL_LAKE_ROOT` move the three roots.

## How the packages fit

The directories under `packages/` are uv workspace members (`pyproject.toml:120`) and internal
structure, not separate installs: one wheel carries all seven (`site/authored/how-it-works.md:154-155`).

| Package | Owns |
| --- | --- |
| `atif-converter` | The Claude Code and Codex converters, ported from Harbor and held to parity with Harbor 0.31.0; the ATIF models and validator vendored from Harbor; the fidelity policy behind each loss report; and step pricing (`packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:2`, `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:2-3`) |
| `atif-corpus` | Materialization: discovery, watermarks, the quiet rule, atomic writes, and the source archive (`packages/atif-corpus/src/atif_corpus/application/materialize.py:1549`) |
| `atif-duck` | The catalog of views and macros, the registry that binds them, and the lake (`packages/atif-duck/src/atif_duck/infrastructure/registry.py:2220`) |
| `atif-models` | The model registry (the sizes, the models, and the id each host takes for a model), the one structured-output adapter for the model hosts (Amazon Bedrock and the OpenAI, Anthropic, and Gemini API), and the check that a host has a credential; its package docstring states that no other package hardcodes a chat model id (`packages/atif-models/src/atif_models/__init__.py:9-10`) |
| `atif-embed` | The embedding providers, the Lance store written through DuckDB's `lance` extension, and the backfill (`packages/atif-embed/src/atif_embed/application/embed.py:64`) |
| `atif-analytics` | The pipelines `analyze` runs: classify, conflicts, friction, perceived, narrate, and review (`packages/atif-analytics/src/atif_analytics/application/analyze.py:59`) |
| `atif-cli` | The `atif-sql` command, which wires the others together (`packages/atif-cli/src/atif_cli/app.py:145`) |

The direction of the imports is enforced. `[tool.importlinter]` (`pyproject.toml:579`) declares
an independence contract that forbids `atif-converter`, `atif-corpus`, `atif-duck`,
`atif-models`, and `atif-embed` from importing each other (`:632`), and a forbidden contract
that limits `atif-analytics` to `atif-models` alone among the members (`:637`). `atif-cli` is
the one composition root. It registers the commands (`packages/atif-cli/src/atif_cli/app.py:159-171`)
and imports its siblings inside command bodies (`:885`, `:3083-3088`, `:3474`), so `atif-sql schema`
loads none of the analytics or vector stack.

Members that may not import each other still hand work across, in two ways. Some of it goes
through files: `atif-duck` reads the corpus `atif-corpus` wrote, the analytics Parquet files
`atif-analytics` wrote, and the Lance store `atif-embed` wrote, the last through the same DuckDB
extension and never by importing `atif-embed`
(`packages/atif-duck/src/atif_duck/infrastructure/registry.py:1599-1602`). The rest goes through
a port that one member declares and `atif-cli` fills with an adapter over another: the converter
behind `ConverterPort`, the lake writer behind `SessionSink`, the lake's steps behind
`LakeStepsPort` for `embed`, and the lake's sessions behind `SessionSource` for `analyze`. The
[components](../diagrams/architecture/components.md) page lists each one with its lines.

Failures surface as typed exceptions that the CLI maps to stable exit codes
(`packages/atif-cli/src/atif_cli/errors.py:30`).

```mermaid The workspace members and the calls between them: atif-cli calls atif-converter, atif-corpus, atif-duck, atif-analytics, and atif-embed, and atif-analytics calls atif-models; no other member imports another.
flowchart LR
    cli["atif-cli"]
    conv["atif-converter"]
    corpus["atif-corpus"]
    duck["atif-duck"]
    analytics["atif-analytics"]
    embed["atif-embed"]
    models["atif-models"]

    cli -->|"convert, and the converter materialize uses"| conv
    cli -->|"materialize, status, corpus slim"| corpus
    cli -->|"query, sessions, find, read, describe, schema, examples, lake"| duck
    cli -->|"analyze"| analytics
    cli -->|"embed, search"| embed
    analytics -->|"model ids and clients"| models
```

## Stack

| Layer | Technology | Source |
| --- | --- | --- |
| Language | Python, `requires-python = ">=3.13"` | `packages/atif-cli/pyproject.toml:14` |
| Toolchain pin | mise, `python = "3.13"` | `mise.toml:32` |
| Packaging | uv workspace, `members = ["packages/*"]` | `pyproject.toml:120` |
| Build backend | `hatchling>=1.33.0` for the published wheel, `uv_build>=0.11.14,<0.14` for the member manifests | `pyproject.toml:99`, `packages/atif-cli/pyproject.toml:53` |
| CLI framework | `cyclopts>=5.1.1` | `packages/atif-cli/pyproject.toml:37` |
| Query engine | `duckdb>=2.0.0,<3`, in the same process | `packages/atif-duck/pyproject.toml:26` |
| Lake | DuckLake, through DuckDB's `ducklake` extension, with a DuckDB file as its catalog | `packages/atif-duck/src/atif_duck/infrastructure/lake.py:131` |
| ATIF v1 models | Vendored from harbor 0.31.0 (`pydantic>=2.13.2`) | `packages/atif-converter/src/atif_converter/domain/atif/__init__.py` |
| ATIF SDK | `atif[pydantic]==2.0.0`, the official SDK at the release the conformance oracle verified: it consolidates and validates the document the converter writes, and reads every stored document for the loader | `packages/atif-converter/pyproject.toml:28`, `packages/atif-duck/pyproject.toml:25` |
| Vector store | Lance files written and read through DuckDB's `lance` extension | `packages/atif-embed/src/atif_embed/infrastructure/lance_extension.py:30` |
| Model access | `pydantic-ai-slim[anthropic,google,openai]>=2.80.0,<3` for the model hosts and the vendor API embedding providers, and `boto3>=1.42.91` for the calls to Bedrock | `packages/atif-models/pyproject.toml:32`, `:24` |
| Local embeddings | The optional `local` extra: `onnxruntime`, `tokenizers`, `numpy`, `huggingface-hub` | `pyproject.toml:67-72` |
| Cohere API embeddings | The optional `cohere` extra: `pydantic-ai-slim[cohere]>=2.80.0,<3` | `pyproject.toml:64-66` |
| Analysis state | Parquet shards plus one SQLite `state.db` | `packages/atif-analytics/src/atif_analytics/domain/layout.py:52` |
| Dataframes | `polars>=1.40.0` | `packages/atif-embed/pyproject.toml:23` |
| Compression | `zstandard>=0.25.0` | `packages/atif-corpus/pyproject.toml:22` |
| Validation | `pydantic>=2.13.2` | `packages/atif-converter/pyproject.toml:23` |
| Logging | `loguru>=0.7.3` | `packages/atif-corpus/pyproject.toml:19` |
| Lint and format | ruff, `select = ["ALL"]` | `pyproject.toml:218` |
| Architecture gate | import-linter contracts | `pyproject.toml:579` |
| Tests | pytest, `testpaths = ["packages/*/tests", "fuzz", "conformance/tests"]` | `pyproject.toml:503` |
| Conformance | `mise run conformance`, a development tool that runs sessions through the whole chain and reports where an upstream format moved; no wheel carries it | `mise.toml:898`, `CONFORMING.md:1` |
| Definition of done | `mise run check` | `mise.toml:247` |

## Where to read next

- [Data flow](data-flow.md): each command traced end to end, with a sequence diagram.
- [Module map](module-map.md): one section per package, with the files that carry the weight.
- [Processes](../behavior/processes.md): each command as numbered steps.
- [State machines](../behavior/state-machines.md): the lifecycles kept in files and rows.
- [Components](../diagrams/architecture/components.md),
  [sequences](../diagrams/behavioral/sequences.md), and the
  [dependency graph](../diagrams/structural/dependency-graph.md): the pictures.
- [CLI reference](../reference/cli.md): every command, flag, and exit code.
- [Contract map](../insights/contract-map.md) and [impact analysis](../insights/impact-analysis.md):
  what a change touches.
