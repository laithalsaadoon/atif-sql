---
title: How it works
description: How a session file becomes an answer, where the corpus, the lake, the text index and the embeddings live on disk, and which commands call a model.
sidebar:
  order: -2
---

GENERATED-README-SECTION how-it-works

## From session file to answer

```mermaid From session file to answer: materialize converts session files into the corpus, the lake holds every corpus, the text index is cut from the lake, embed and analyze add embeddings and analysis tables, and the commands read views over all of them.
flowchart LR
    files["Session files"] -->|"materialize"| corpus["Corpus"]
    corpus -->|"materialize, lake rebuild"| lake[("Lake")]
    lake -->|"materialize, lake rebuild"| text[("Text index")]
    lake -->|"embed"| vec[("Embeddings")]
    lake -->|"analyze"| out[("Analysis tables")]
    lake --> views["Views and macros"]
    text --> views
    vec --> views
    out --> views
    views --> ask["sessions, search, find, read, query"]
    vec --> sem["search --mode hybrid, --mode dense"]
```

`materialize` converts each changed session with the converter for its agent, and the copy of
the source files it keeps beside the trajectory is compressed. The lake is a DuckLake: a DuckDB
catalog over Parquet files that holds every corpus. `sessions`,
`find`, `read`, and `query` answer from views over the lake, or over the corpus files when no
lake exists. The text index is cut from the lake's rows: passages of each step's message, tool
arguments, and tool results, with a full-text index that `search` ranks by. `embed` adds a
vector per step message for `search --mode hybrid` and `--mode dense`, and `analyze` adds
tables of labels, narrations, and findings that a model writes.

`~/.atif-sql/corpus/` holds one corpus per agent. A corpus holds its own embeddings and analysis
tables. `~/.atif-sql/lake/` holds the lake and the text index, and `lake rebuild` builds both
again from the corpus.

## The pipeline in full

This diagram adds what the first one leaves out: the converter for each agent, the files in a
session's directory, the text index, the six pipelines that `analyze` runs, and the two stores
they and `embed` write.

```mermaid The pipeline in full: the converter for each agent writes one directory per session into the corpus, the lake holds every corpus, the text index is cut from the lake, embed and analyze add the embeddings and the analysis tables, and the views that the commands read sit over all of them.
flowchart TD
    cc["Claude Code sessions<br/>~/.claude/projects"]
    cx["Codex CLI rollouts<br/>~/.codex/sessions"]
    conv["Converter<br/>one per agent, with a fidelity policy"]

    subgraph corpus["Corpus: one directory per session"]
        traj["ATIF trajectory"]
        arch["Raw source archive"]
        loss["Loss report"]
        side["Edges and session events"]
    end

    lake[("Lake<br/>DuckDB tables over Parquet")]
    views["Views and macros<br/>sessions, steps, tool_calls, human_turns, and more"]
    text[("Text index<br/>passages in a Lance dataset, with a full-text index")]
    vec[("Embeddings<br/>Lance store, through DuckDB's lance extension")]
    ana["Analysis pipelines<br/>classify, conflicts, friction, perceived, narrate, review"]
    out[("Analysis tables<br/>Parquet")]
    ask["sessions, search, find, read, query, describe"]
    sem["search --mode hybrid, --mode dense"]

    cc --> conv
    cx --> conv
    conv -->|"materialize, convert"| corpus
    corpus -->|"materialize, lake rebuild"| lake
    lake --> views
    lake -->|"materialize, lake rebuild"| text
    text --> views
    lake -->|embed| vec
    lake -->|analyze| ana
    ana --> out
    vec --> views
    out --> views
    views --> ask
    vec --> sem
```

## Where data lives

`<corpus>` is one agent's corpus directory: `~/.atif-sql/corpus/codex` for Codex, and
`~/.atif-sql/corpus/projects-<suffix>` for Claude Code, where the suffix is eight hex digits of
a hash of the source directory's path. `~/.atif-sql/corpus/ingest` holds the sessions
`atif-sql ingest` stored from ATIF files another tool wrote.

| Layer | Path | Holds | Written by | Read by |
| --- | --- | --- | --- | --- |
| Session files | `~/.claude/projects` (`$CLAUDE_CONFIG_DIR/projects` when that variable is set), and `~/.codex/sessions` (`$CODEX_HOME/sessions`) | What the agents wrote | Claude Code, Codex | `materialize`, `convert`, `status` |
| Corpus | `<corpus>/sessions/<id>/` | `trajectory.atif.jsonl.zst` (the ATIF document), `loss_report.json`, `meta.json`, the edges between source records, the session events, and the source archive under `source/` | `materialize` | `lake rebuild`, `lake verify`, `status`, and the query commands when no lake exists |
| Lake | `~/.atif-sql/lake/` | One table per kind of row. Five follow ATIF v2's warehouse projection: sessions, trajectories, steps, actions (one row per tool call, with its result), and extensions. Four hold what sits beside a trajectory: session events, edges, loss reports, and session metadata | `materialize`, `ingest`, `lake rebuild`, `lake compact` | `query`, `sessions`, `find`, `read`, `describe`, `search`, `analyze`, `embed` |
| Text index | `~/.atif-sql/lake/text/` | Passages of at most 2,000 characters cut from every corpus's step messages, tool arguments, and the start and end of each tool result, in one Lance dataset with a full-text index, and a state file that says which lake snapshot it reflects | `lake rebuild`, `materialize`, `lake compact` | `search`, and `query` for its `search_text` and `hybrid_search` macros |
| Embeddings | One directory per embedding provider under `<corpus>`: `embeddings_lance_gemma_q4` for the local one (`embeddings_lance_gemma` under its `fp32` variant), `embeddings_lance` for `cohere`, and `embeddings_lance_openai`, `embeddings_lance_google`, and `embeddings_lance_cohere_api` for `openai`, `google`, and `cohere-api` | One vector per step message | `embed` | `search --mode hybrid` and `--mode dense`, and `query` for its `semantic_search` and `hybrid_search` macros |
| Analysis | `<corpus>/analytics/` | Classifications, conflicts, friction, perceived errors, narrations, stories, and findings | `analyze` | `query`, and `sessions` for the story column |

The corpus never deletes a session. When a source file disappears, the session stays and its
`meta.json` records that the source is gone. The `removed` counter of a `materialize` report
counts sessions newly marked that way, never sessions deleted.

The ATIF document is one ATIF v2 trajectories document: JSON Lines, a `meta` record first that
names the version of ATIF it follows (`ATIF-v2.0` at this release), then the session, its
trajectories, and their steps, one record per line. `atif-sql export <session>` prints it, and so
does `zstd -dc trajectory.atif.jsonl.zst`. A retry, a rewind, and each subagent are trajectories
of their own inside it, linked to the step they left from. The official `atif` SDK builds the
document from the events the converter maps the source records to, validates it before it is
stored, and reads it back for the lake and for every command. A session that an earlier release
stored holds an ATIF v1 trajectory, `trajectory.json.zst`, in its place. The SDK upgrades that in
memory each time it is read and changes no file, and the next `materialize` after an upgrade
converts the session again from its source.

:::caution
Session files often hold secrets, private source, and command output. atif-sql copies them into
the corpus, the lake, the embeddings store, and the analysis tables without redacting anything.
Treat those directories, and any query result you share, as you treat the session files
themselves.
:::

### What conversion keeps

The trajectory holds less than the source file does. Records of what you and the agent said and
did are converted to steps. Some others, such as the output of hooks, are captured as session
events; an API error is both, a step of the stored document and a session event. The rest are
dropped from the trajectory, though never from the byte-for-byte copy. Besides its three counts,
each session's `loss_report.json` names each known gap, such as records of other kinds that
became neither a step nor a session event. The `loss_reports` view holds the counts for `query`.

### Moving the directories

Three variables move the three roots. On the commands that take them, the flags
`--source-root`, `--corpus-root`, and `--lake-root` do the same for one call.

| Variable | Default | Moves |
| --- | --- | --- |
| `ATIF_SQL_SOURCE_ROOT` | The agent's session directory | Where `materialize` and `status` look for session files |
| `ATIF_SQL_CORPUS_ROOT` | The agent's corpus under `~/.atif-sql/corpus/` | The one corpus a command reads or writes |
| `ATIF_SQL_LAKE_ROOT` | `~/.atif-sql/lake` | The lake |

Leave `ATIF_SQL_CORPUS_ROOT` unset when you keep both agents' history. It names one corpus, and
one corpus holds one agent. With it set, `--agent codex` still resolves to the pinned corpus, so
`atif-sql materialize --agent codex` refuses to run and exits 78, because that corpus holds
Claude Code sessions. Unset, each agent takes its own default. To read another corpus on one
call, pass `--corpus-root`.

`ATIF_SQL_CORPUS_BASE` is a fourth variable, and it does less than its name suggests. It names
the directory that `lake rebuild` and `corpus slim` search for corpora when you pass no
`--corpus-root`, `~/.atif-sql/corpus` by default. It doesn't move where `materialize` writes.

## Packages

The directories under `packages/` are internal structure, and none is a separate install. The
one installable thing is the `atif-sql` CLI, and one wheel carries every package.

| Package | Owns | May import, among these packages |
| --- | --- | --- |
| `atif-converter` | The Claude Code and Codex converters, the ATIF models and validator vendored from Harbor, the fidelity policy behind each loss report, and step pricing from a vendored price table | None |
| `atif-corpus` | Materialization: discovery, watermarks, the five-minute quiet rule, atomic writes, and the source archive | None |
| `atif-duck` | The catalog of DuckDB views and macros, and the lake | None |
| `atif-models` | The model registry, and the structured-output adapter that calls a language model on the selected host, which is Amazon Bedrock or the OpenAI, Anthropic, or Gemini API | None |
| `atif-embed` | The embedding providers, the Lance store written through DuckDB's lance extension, and the embedding backfill | None |
| `atif-analytics` | The pipelines `analyze` runs: classify, conflicts, friction, perceived, narrate, and review | `atif-models` only |
| `atif-cli` | The `atif-sql` command, which wires the others together | All of them |

A gate enforces the layer rule: `import-linter` fails `mise run check` when one of the first
five imports another, or when `atif-analytics` imports anything but `atif-models`.

## What is deterministic and what calls a model

Conversion, the corpus, the lake, and the core views are deterministic. The same session files
give the same rows, and no model is in the path. That includes the facts people ask about most:
which steps a person wrote (`human_turns`), each session's kind, tool use, token counts, and
cost estimates. The views and macros that `query` exposes are declared in one static catalog,
which is what `schema` prints and what the tested `examples` are derived from.

The cost estimates come from two price tables shipped in the package, and the two disagree for
the same session. `sessions.total_cost_usd`, the figure the `sessions` command prints as
`cost_usd`, is priced when a session is converted, and it charges cache reads and cache writes
at their own rates. It is empty when a step's model has no price. The `cost_estimate` macro
prices a session when you query it, from a second table. It bills cache writes at the plain
input rate, leaves cache reads uncharged, and counts the steps it could not price. A third
figure, `sessions.reported_cost_usd`, is the cost Claude Code itself recorded. It is empty for
Codex and for a session with no such record.

A model is called in three places, each behind its own command: `analyze` for the analysis
tables, `embed` for the vectors, and `search` in its `hybrid` and `dense` modes for one query
vector. The text index
is built and ranked with no model: `search` in its default mode is a full-text ranking that
DuckDB's `lance` extension computes on your machine.
[What costs money](quickstart.md#what-costs-money) says what each one spends and sends.

## Staying in step with upstream formats

The session formats and ATIF belong to other projects and change without notice. A development
tool in the repository, `mise run conformance`, checks that the chain still holds end to end.
It records fresh sessions by driving the installed `claude` and `codex` against a local stand-in
for the model endpoint, so no model is called and no credential is needed. It then runs them through
conversion, ATIF validation, the lake, and every view, and reports each point that no longer
holds with the file to fix. A daily workflow runs it against each new upstream release.
[CONFORMING.md](https://github.com/laithalsaadoon/atif-sql/blob/main/CONFORMING.md) is the
runbook.

The pages after this one go deeper: the
[system overview](../../docs/architecture/system-overview.md), the
[data flow of each command](../../docs/architecture/data-flow.md), and the
[CLI reference](../../docs/reference/cli.md).
