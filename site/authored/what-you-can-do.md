---
title: What you can do
description: Every task atif-sql handles, grouped by job, with the command for it, what you get, what it costs, and what it needs.
sidebar:
  order: -3
---

Start from what you want to know or keep. Each row gives the command, what you get, what it
costs, and what it needs. Your agent runs these commands once it has the guide, and each one
does the same at your terminal. Two defaults keep the rows short:

- **A row that says nothing about cost is free.** The command calls no model, and atif-sql sends
  nothing off your machine. What your agent reads from a command's output goes to its model
  provider as part of its conversation, like any file it opens. A row marked **costs money**
  calls a paid model on the host or provider you selected, and
  [What costs money](quickstart.md#what-costs-money) says what each paid command spends and
  sends, and to whom.
- **A row that names no prerequisite needs only a corpus.** That is the directory of converted
  sessions that `atif-sql materialize` builds. The reading commands answer faster once
  `atif-sql lake rebuild` has run.

Each command links to its flags and exit codes in the
[CLI reference](../../docs/reference/cli.md). If you haven't installed atif-sql yet, start with
the [quick start](quickstart.md).

## Hand it to your agent

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| Teach your agent to answer from past sessions | [`atif-sql guide`](../../docs/reference/cli.md#guide) | The guide as Markdown on standard output: the commands an agent runs and the rules for answering from the log. `atif-sql guide >> CLAUDE.md` appends it to the instructions file Claude Code reads, and `atif-sql guide >> AGENTS.md` to the one Codex reads. A second run appends a second copy. Needs no corpus. The command is in releases after 0.10.0, and [Use it with your agent](with-your-agent.md) has the text to copy on an earlier one. |

## Keep a history

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| Keep a history of your Claude Code work | [`atif-sql materialize`](../../docs/reference/cli.md#materialize) | Every session that has been quiet for five minutes, converted to ATIF and kept after Claude Code deletes its file. A later run converts what changed, and converts again any session an older version of the converter wrote. Free, and it uses disk only. Needs Python 3.13 or newer, uv, and at least one session. Claude Code deletes transcripts after 30 days by default, so run it before then. |
| Bring in your Codex work | [`atif-sql materialize --agent codex`](../../docs/reference/cli.md#materialize) | Your Codex rollouts in a corpus of their own, which the lake holds beside the Claude Code one. `--agent codex` then points `sessions`, `find`, `read`, `query`, `describe`, and `status` at it. Needs rollouts under `$CODEX_HOME/sessions`, and atif-sql 0.10.0 or later for compressed rollouts. |
| Bring in sessions another tool wrote as ATIF | [`atif-sql ingest <file-or-directory>`](../../docs/reference/cli.md#ingest) | ATIF v2 trajectories documents (`*.atif.jsonl`), ATIF v2 events documents, and ATIF v1 trajectories, stored in a corpus of their own and loaded into the lake, where every reading command finds them. A directory is searched for `*.atif.jsonl`, so a harness's job directory can be given whole. Ingesting a file again changes nothing. Free, and nothing leaves the machine. Needs the lake from `atif-sql lake rebuild` to read what it stored. |
| Know whether your recent work is included | [`atif-sql status`](../../docs/reference/cli.md#status) | Session counts, the age of the last run, and what another `materialize` run would convert. It changes nothing. |
| Make every later command faster on a large history, and give `search` its index | [`atif-sql lake rebuild`](../../docs/reference/cli.md#lake-rebuild) | The lake: DuckDB tables that hold every corpus, so the reading commands stop parsing each session file on every run. With it comes the text index that `search` ranks. You run it once, and later `materialize` runs keep both current. The first run downloads two DuckDB extensions: `ducklake`, and `lance` for the text index. The `lance` extension is 93 MB to download and 317 MB on disk on Linux x86_64, and it varies by platform. Where it can't be installed, the lake is built without the index and the command says so. |
| Keep the history refreshed without running it yourself | [`atif-sql cron install --script <refresh-script>`](../../docs/reference/cli.md#cron-install) | Crontab lines to review and install by hand. The command writes nothing. **The schedule costs money**: every ten minutes it converts both agents' sessions and then embeds up to 500 steps of the Claude Code corpus, and once a day it runs `analyze --no-dry-run` on that corpus with its session and dollar ceilings set to 1,000,000. It doesn't embed or analyze the Codex corpus. A third line compacts the lake each night at no cost. Needs a clone of the repository, because `scripts/atif-sql-refresh.sh` isn't in the installed package, and a Claude Code directory (`~/.claude`, or the one `CLAUDE_CONFIG_DIR` names), without which the script stops. |
| Check whether the scheduled refreshes ran | [`atif-sql cron status`](../../docs/reference/cli.md#cron-status) | For each scheduled job: its last completion, its last skip, and whether it is running, read from the refresh script's logs. It finds the script from your crontab. Pass `--script <refresh-script>` when the jobs aren't in your crontab. Needs the schedule from the previous row. |

## Find and read

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| See what you worked on | [`atif-sql sessions --since 7d`](../../docs/reference/cli.md#sessions) | One line per session, newest first: start, kind, steps, estimated cost, the first thing you typed, and the first sentence of the story where `analyze --narrate` has run. Pages of 50 with a cursor, and `--until`, `--kind`, and `--cwd` narrow the list. Automated audit sessions are left out unless you pass `--kind all`. It works out each session's kind first, which takes seconds on a large corpus. |
| Find the passages about a topic | [`atif-sql search '<text>'`](../../docs/reference/cli.md#search) | The ten steps that best match your words, best first, each with where it matched, a snippet, and a reference that `read` opens. It calls no model. It ranks by relevance over an index of messages, tool arguments, and the start and end of each tool result, and it matches word forms, so `migrate` finds `migrations`. It doesn't match a typo or an exact phrase. `--since`, `--until`, `--in`, and `--kind` narrow it. Needs the text index, which `atif-sql lake rebuild` builds. |
| Find a topic in either agent's history | [`atif-sql search --all-corpora '<text>'`](../../docs/reference/cli.md#search) | Ranked hits from every corpus the lake holds, each with the name of its corpus. For the Codex corpus alone, set `ATIF_SQL_AGENT=codex` or pass `--corpus-root`: `search` takes no `--agent`. |
| Find an exact string, and every place it came up | [`atif-sql find '<terms>'`](../../docs/reference/cli.md#find) | Snippets from messages, tool arguments, and whole tool results, each with a reference that `read` opens. A hit holds every term as typed, and newer hits come first. It covers the last 30 days, and `--since all` covers every session. It scans, so the time it takes grows with the window, and it is fastest with the lake. |
| Find a moment when you aren't sure of the words | [`atif-sql find --any '<terms>'`](../../docs/reference/cli.md#find) | Hits that hold at least one of your terms, the ones that hold more first. `--regex` reads the text as one regular expression in place of terms. |
| Search one session's whole history for a word | [`atif-sql find --session <id> '<terms>'`](../../docs/reference/cli.md#find) | Hits from that session only. It searches the session's whole history, whatever its kind. A prefix of the id that no other session shares works. |
| Find a moment in either agent's history | [`atif-sql find --all-corpora '<terms>'`](../../docs/reference/cli.md#find) | Hits from every corpus the lake holds. Each reference names the corpus it came from. Needs the lake. |
| Read a passage word for word | [`atif-sql read '<ref>'`](../../docs/reference/cli.md#read) | The steps the reference names, in order, each with its message, tool calls, and tool results. At most 60 steps and 32,000 characters a call, and the output says what it cut and how to continue. Needs a reference that `sessions`, `find`, or `search` printed. |
| See what happened around a step | [`atif-sql read <session> --around <step>`](../../docs/reference/cli.md#read) | That step with five steps on each side. `--from` and `--to` read a range, and `--full` lifts the character limit. A session id works, and so does a prefix of one that no other session shares. |

## Query the history

Start with the [ready-made questions](ready-made-questions.md#ready-made-questions): the counts and rankings people
ask for most are already written, and each is one `query` command with an argument to change.
The rows here are for the rest. The first three show your agent the tables before it writes a
statement, and the others are statements to run or adapt.

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| Find the views and columns to ask about | [`atif-sql schema`](../../docs/reference/cli.md#schema) | Every view with its columns and every macro with its arguments. Each is tagged with the data it needs: `core` for a corpus, `analytics` for a paid `analyze` run, `vss` for embeddings, and `text` for the text index. Needs no corpus. |
| Start from a query that works | [`atif-sql examples`](../../docs/reference/cli.md#examples) | Queries that the project's tests run, ready to copy. `--category` and `--requires` filter them. Needs no corpus. |
| See what a view holds before you query it | [`atif-sql describe <view>`](../../docs/reference/cli.md#describe) | Its columns and types, row count, time range, and two sample rows with long cells clipped to 200 characters. |
| Answer your own question | [`atif-sql query '<sql>'`](../../docs/reference/cli.md#query) | The rows of one SQL statement, as a table on a terminal and as JSON on a pipe. The statement runs in a sandbox: it reads the registered views, and a statement that names a file is refused. |
| Keep a large result out of an agent's context | [`atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`](../../docs/reference/cli.md#query) | At most 50 rows, with the middle of each long cell clipped. A result that was cut says so: the JSON is an object with `truncated` in place of the array. `ATIF_SQL_QUERY_MAX_ROWS` and `ATIF_SQL_QUERY_MAX_CELL_CHARS` set the caps for every call. |
| See what sessions cost | [`atif-sql query 'SELECT session_id, total_cost_usd, reported_cost_usd FROM sessions ORDER BY started_at DESC LIMIT 20'`](../../docs/reference/cli.md#query) | Two figures per session. `total_cost_usd` is an estimate priced from token counts, the one `sessions` prints as `cost_usd`, and it is empty when a step's model has no price. `reported_cost_usd` is the cost Claude Code itself recorded, and it is empty for Codex. |
| Check how much of a session could be priced | [`atif-sql query "SELECT * FROM cost_estimate('<session-id>')"`](../../docs/reference/cli.md#query) | A second estimate, with the count of steps it priced and the count it could not. It comes from its own price table and leaves cache reads uncharged, so it differs from `total_cost_usd` for the same session. |
| See which tools your agents rely on | [`atif-sql query 'SELECT * FROM tool_rank(30) LIMIT 10'`](../../docs/reference/cli.md#query) | Tools ranked by call count over the last 30 days. `skill_rank(30)` does the same for skills. |
| Compare work across Claude Code and Codex | [`atif-sql query --all-corpora 'SELECT agent, count(*) AS sessions FROM sessions GROUP BY agent'`](../../docs/reference/cli.md#query) | Session counts by agent. Under `--all-corpora` the views span every corpus the lake holds, and `sessions.corpus` names the corpus of each row. Needs the lake. |
| See what conversion kept and what it dropped | [`atif-sql query 'SELECT session_id, records_converted, records_captured, records_dropped FROM loss_reports'`](../../docs/reference/cli.md#query) | For each session, the count of source records converted to steps, captured as session events, and dropped. A dropped record stays in the byte-for-byte copy of the source file that the corpus keeps. |

## Search by meaning

`search` ranks by the words a step shares with your text, and `find` matches words exactly. The
commands in this group find steps by what they mean: `search --mode hybrid` when the question
is worded differently from the passage, and `search --mode dense` when no word is shared. The embedding
model runs on your machine under the local provider, which is free and sends
nothing. Under a hosted provider it runs at Amazon Bedrock or at the OpenAI, Gemini, or Cohere
API, which costs money and needs that provider's credential.
[Pick an embedding provider](quickstart.md#pick-an-embedding-provider) lists the providers, and
[Search by meaning](quickstart.md#search-by-meaning) in the quick start walks through both
routes.

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| See what embedding would cover before you run it | [`atif-sql embed --limit 200 --dry-run`](../../docs/reference/cli.md#embed) | The plan: how many steps, which provider and model, and where the vectors go. It loads no model, and nothing is sent. |
| Prepare your history for search by meaning, on your own machine | [`atif-sql embed --limit 200`](../../docs/reference/cli.md#embed) | **Free under the local provider. Under a hosted provider this command costs money: it calls that provider.** A history uses the local provider unless it already holds embeddings from a hosted provider or `ATIF_SQL_EMBED_PROVIDER` names one, and `atif-sql embed --dry-run` names the one in force. Locally, a vector for each of up to 200 steps that have none, made by Google's EmbeddingGemma 2 on your machine, in a store of its own that `search` then reads, and nothing is sent. Needs the `local` extra (`uv tool install 'atif-sql[local]'`), 164 MB of packages on Linux. The first run needs the network for a model download of 207 MB and for DuckDB's `lance` extension, 93 MB. On a CPU, embedding takes time that grows with the history, so start with a small `--limit`. It refuses to run without `--limit N` or `--all`. |
| Prepare your history with a hosted provider instead | [`atif-sql embed --limit 100`](../../docs/reference/cli.md#embed) | With `ATIF_SQL_EMBED_PROVIDER` set to `cohere`, `openai`, `google`, or `cohere-api`, a vector for each of up to 100 steps that have none, from that provider's model. **Costs money**, and it sends step messages to the provider. Needs the provider's credential, and the `cohere` extra for `cohere-api`. The first run downloads the `lance` extension. |
| Find prior work when your words are not quite the ones used | [`atif-sql search --mode hybrid '<text>'`](../../docs/reference/cli.md#search) | The ranking of `search`, with a step moved up a few places when its message is also close in meaning to your text, and steps found by meaning alone after the ones that hold your words. Each hit says which ranking found it. The best match by words stays first, and a tool result is never ranked by meaning. Free under the local provider, where it can come back empty. Under a hosted provider it **costs money**: one query embedding on each call, and it sends the text you type to that provider. Needs vectors from `embed`, made by the provider in force. |
| Find prior work when you remember the topic and not the words | [`atif-sql search --mode dense '<text>'`](../../docs/reference/cli.md#search) | The ten step messages closest in meaning to your text, each with its session, time, kind, a snippet, and a reference that `read` opens. Free under the local provider. Under a hosted provider it **costs money**: one query embedding on each call, and it sends the text you type to that provider. `--since`, `--until`, and `--kind` narrow it. Needs vectors from `embed`, made by the provider in force. |
| Search your Codex history by meaning | [`atif-sql search --mode dense --corpus-root ~/.atif-sql/corpus/codex '<text>'`](../../docs/reference/cli.md#search) | Hits from the Codex corpus. `search`, `embed`, and `analyze` take no `--agent`, so you name the corpus this way or set `ATIF_SQL_AGENT=codex`. It costs what `search --mode dense` costs, and it needs vectors from an `embed` run pointed at the same corpus. |
| Search both agents' histories by meaning at once | [`atif-sql search --mode dense --all-corpora '<text>'`](../../docs/reference/cli.md#search) | Hits from every corpus the lake holds, each with the name of its corpus. It costs what `search --mode dense` costs. Needs the lake, and vectors in each corpus you want hits from. |

## Analyze with a model

`analyze` reads sessions with language models on the host that `ATIF_SQL_LLM_HOST` names. That
is Amazon Bedrock unless you set it to the OpenAI, Anthropic, or Gemini API. It is a dry run
unless you pass `--no-dry-run`. A real run reads at most 50 sessions per stage and starts no
new call once it has spent 25 USD, unless you raise `--max-sessions` or `--max-cost-usd`. It
needs the host's credential, and [Pick a model host](quickstart.md#pick-a-model-host) says
what each host needs and [Model classes](quickstart.md#model-classes) which models it calls.
On Amazon Bedrock the account needs access to the models in `us-east-1`, or in the Region that
`ATIF_SQL_LLM_REGION` names. For the Codex corpus, set `ATIF_SQL_AGENT=codex`.

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| See what an analysis would cost before you pay | [`atif-sql analyze`](../../docs/reference/cli.md#analyze) | The plan for each stage: the sessions it would read, the host, the model, the number of calls, and an estimated cost. Nothing is sent. |
| Find where you had to correct the agent | [`atif-sql analyze --no-dry-run`](../../docs/reference/cli.md#analyze) | **Costs money.** Labels for each session: its category of work and its goal, where you and the agent were in conflict, where you corrected it or were confused, and where you saw it make an error. It sends your turns and the agent's, with each tool result as its size only. |
| Count those corrections | [`atif-sql query 'SELECT * FROM friction_counts(30) LIMIT 10'`](../../docs/reference/cli.md#query) | The friction labels of the last 30 days, counted. The query is free. Needs a paid `analyze` run. |
| Get a narrated account of each session | [`atif-sql analyze --narrate`](../../docs/reference/cli.md#analyze) | A dry run of five stages: the four default ones and narrate. With `--no-dry-run` it **costs money** and writes an account of each stretch of a session and a short story per session, and `sessions` then shows each story's first sentence. A real run pays for all five stages unless you add `--skip-classify --skip-conflicts --skip-friction --skip-perceived`, which leaves narration alone. It makes one model call per stretch of every session, and it sends tool result text. |
| Review where the agent fell short of what you asked | [`atif-sql analyze --narrate --review`](../../docs/reference/cli.md#analyze) | A dry run by default, of six stages: the four default ones, narrate, and review. With `--no-dry-run` it **costs money** and stores findings: what the agent should have done beside what it did, with each quote checked against the step it cites. The four `--skip-*` flags of the previous row leave out the default stages. On the `bedrock` and `anthropic` hosts the review calls Claude Sonnet 5.6, so on Amazon Bedrock your account needs access to it beside the GPT models. On the `openai` and `google` hosts it calls the host's `medium` model. Needs the session narrated by this run or an earlier one. |
| Read the story of each narrated session | [`atif-sql query --max-rows 50 --max-cell-chars 2000 'SELECT session_id, story FROM session_stories'`](../../docs/reference/cli.md#query) | One paragraph per session: what was asked, the turns the work took, and where it stopped. The query is free. Needs a paid `analyze --narrate` run. A session that no run has covered has no row, and until a run stores a story the query exits 65. |
| Read what a review found | [`atif-sql query --max-rows 50 --max-cell-chars 2000 'SELECT session_id, heading, expected, actual, evidence_quotes, evidence_step_uuids FROM session_findings'`](../../docs/reference/cli.md#query) | One row per finding: its heading, what the agent should have done, what it did, and the quotes that were found in the steps they cite. `atif-sql read <session> --uuid <uuid>` opens one of those steps. The query is free. Needs a paid `analyze --narrate --review` run. A reviewed session with no finding has a row in `session_reviews` and none here, and until a review stores a finding the query exits 65. |

A story and a finding are a model's account of the steps, so read the steps before you repeat
either. The schedule that `cron install` prints never narrates or reviews.

## Look after storage

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| Check that the lake matches your saved sessions | [`atif-sql lake verify`](../../docs/reference/cli.md#lake-verify) | A comparison of the lake's rows with the files in the corpus, session by session, and of the text index with the lake. It exits 65 when they differ. Needs the lake. |
| Find out why query data is missing or stale | [`atif-sql lake status`](../../docs/reference/cli.md#lake-status) | Whether the lake exists, whether its schema is current, which corpora it holds, and when it was last written. Its last line says whether `search` has an index to rank: `ready`, `behind`, `no_index`, or `extension_missing`. |
| Recover disk space from the lake | [`atif-sql lake compact`](../../docs/reference/cli.md#lake-compact) | Small files merged, snapshots older than 30 days expired, and files that nothing references removed. The text index is compacted in the same run. Current rows stay. Needs the lake. |
| Free space in a corpus from an older version | [`atif-sql corpus slim`](../../docs/reference/cli.md#corpus-slim) | A report of the bytes it would free. With `--no-dry-run` it compresses plain JSON files, and removes old Parquet files once `lake verify` is clean. Needs the lake. |
| Remove vectors whose steps are gone | [`atif-sql embed --prune-orphans`](../../docs/reference/cli.md#embed) | A count of the stored vectors that no step in the lake matches. With `--no-dry-run` it deletes them. It calls no model. Needs the lake. |
| Find out whether search by meaning is slowing down | [`atif-sql status --vector-probe`](../../docs/reference/cli.md#status) | The time one search scan takes over the stored vectors, with the number of vectors. It calls no model. Needs vectors from `embed`. |
| Fix a `search --mode dense` that reports a missing extension | [`atif-sql embed --install-extension`](../../docs/reference/cli.md#embed) | DuckDB's `lance` extension, installed without embedding anything. A 93 MB download that takes 317 MB on disk on Linux x86_64. `query` and `search` never install it themselves. A plain `search` that reports no text index names its own fix: this command and then `atif-sql materialize` where the extension is what's missing, `atif-sql materialize` or `atif-sql lake rebuild` otherwise. |

## Work with one session file

| Your goal | Command | What you get, what it costs, what it needs |
| --- | --- | --- |
| Inspect or share one session as ATIF | [`atif-sql convert <session.jsonl>`](../../docs/reference/cli.md#convert) | The session as one ATIF v2 trajectories document on standard output, with its loss report as a record inside it. `--to atif-events` and `--to atif-v1` write the other two forms, and `--trajectory-out <path>` writes the document to a file, with `edges.jsonl` beside it. Needs one session file and no corpus. |
| Convert one Codex rollout | [`atif-sql convert --agent codex <rollout.jsonl>`](../../docs/reference/cli.md#convert) | The same document for a Codex rollout, plain or zstd-compressed. Needs one rollout file and no corpus. |
| Hand a stored session to another tool | [`atif-sql export <session> -o session.atif.jsonl`](../../docs/reference/cli.md#export) | The ATIF v2 trajectories document the corpus stores for the session, which is the file `atif validate` and other ATIF tools read. `--to atif-v1` writes one ATIF v1 trajectory for a tool that reads only that, and says what ATIF v1 has no place for. `--to atif-events` writes the ATIF v2 events document, converted again from the copy of the source the corpus keeps. |

Next, [Use it with your agent](with-your-agent.md) has the guide that lets your coding agent run
these commands for you, and [Ready-made questions](ready-made-questions.md#ready-made-questions) lists the questions
that need no SQL.
