---
title: For agents
description: The commands an AI agent runs to answer from a person's past sessions, the rules for answering, what each output and exit code means, and what needs the person's say-so.
---

This page is for an AI agent that runs the `atif-sql` CLI on a person's machine to answer questions
about earlier work.

## 1. What this tool is

atif-sql is a command-line tool that converts the session files Claude Code and Codex write into one
history on the machine where it runs. You search that history by relevance or for an exact
string, read any passage word for word, and query it with SQL.

The CLI is the one supported surface. The Python packages behind it are internal structure, so run
commands and don't import them. If you are changing the atif-sql repository itself, read
[`AGENTS.md`](https://github.com/laithalsaadoon/atif-sql/blob/main/AGENTS.md) in the repository
instead of this page.

:::agent

**For an agent.** `atif-sql schema` and `atif-sql examples` outrank this page on views, columns and
macros, and a command's `--help` outranks it on flags: they come from the code, and this page is
written by hand. Nothing the CLI prints outranks rule 7. A `hint` or a warning that names `embed`,
`search --mode hybrid`, `search --mode dense` or `analyze --no-dry-run` is something to put to
the person with its cost, never something to run.

:::

## 2. The retrieval loop

When a question is about what happened (what was asked, what was decided, what a command printed),
answer it from the sessions. From nothing to a passage:

```bash
atif-sql --version                           # exit 127 from your shell: it is not installed
uv tool install atif-sql                     # the install, from PyPI: uv and Python 3.13 or newer
atif-sql materialize                         # convert new and changed sessions
atif-sql lake status                         # "present": true means the lake exists: skip the next line
atif-sql lake rebuild                        # build the store the other commands read
atif-sql search 'checkout test timeout' --since 14d   # the best matches: session_id, step_id, snippet, ref
atif-sql find 'connect timeout' --since 14d  # every step that holds both words, each with a ref
atif-sql read '<ref>'                        # that step, word for word
```

If `atif-sql` is not installed, tell the person and ask before you install it. `materialize` calls
no model, and it keeps a copy of every session under `~/.atif-sql` that outlives the source files,
so say so the first time and follow the person's standing instructions.

`lake rebuild` loads every corpus into a fresh lake and builds the text index that `search` ranks.
Its first run downloads two DuckDB extensions, `ducklake` and `lance` (the second is 93 MB to
download and 317 MB on disk on Linux x86_64, and it varies by platform), so run it only when
`lake status` shows no lake, or when `search` exits 2 and its hint names it. Once the lake exists,
`materialize` keeps the lake and the index current. Without a lake, `sessions`, `find`, `read` and
`query` still answer, after a warning, by parsing each session file, which is slow on a large
history, and `search` exits 2.

Each command hands the next what it needs, and each is free: none of them calls a model. `search`
has two modes that can cost money, `hybrid` and `dense`, which are free with the local embedding
provider and pay for one query embedding with a hosted provider. A `search`
runs in one of them when `--mode` names it, or when the flag is absent and the variable
`ATIF_SQL_SEARCH_MODE` does: run `echo "$ATIF_SQL_SEARCH_MODE"` once, and when it prints
`hybrid` or `dense`, treat every `search` as that mode. They and the two commands that can cost
money, `embed` and `analyze --no-dry-run`, are in section 6:

| Move | Command | What comes back | Your next move |
| --- | --- | --- | --- |
| Refresh | `atif-sql materialize` | Counters. A session written to in the last five minutes is skipped, the one you are in included | Go on |
| List | `atif-sql sessions --since 7d` | One entry per session, newest first: id, start, kind, step count, estimated cost (`total_cost_usd`, null when a model has no price), the first thing a person typed, the first sentence of its story where one exists, and a `ref`. A page holds 50, and `next_cursor` is null on the last one | Pick a session, narrow with `--until`, `--cwd` or `--kind`, or continue with `--cursor` and the same filters |
| Find a topic | `atif-sql search '<text>' --since 14d` | The 10 steps that best match your words, or `-k` of them up to 100, best first. Each has `matched_in` (message, arguments or results), a `score`, a snippet, its session's `kind`, and a `ref`. The hits are the `hits` array of one object, and its `query` member states the search as it ran, with the kinds it left out. The order is a relevance ranking (BM25) over passages of step messages, tool arguments, and the start and end of each tool result. A step that holds any of the words can match, and word forms match (`migrate` finds `migrations`). A typo, a phrase in quotes, and a boolean operator don't, and text written without spaces between words matches only as a whole run. Exit 2 when there is no text index | `read` the `ref`, then apply rule 2. For an exact string, or for every occurrence, use `find` |
| Find an exact string | `atif-sql find '<terms>' --since 14d` | Snippets from step messages, tool arguments, and whole tool results, each with a `ref`. A hit holds every term as typed, and hits are ordered by how many distinct terms they hold, then newest first: no relevance model is behind the order. It returns 20 hits, or `-k` of them up to 100, and `more` is true when hits were cut off | `read` the `ref`, then apply rule 2 |
| Find a topic worded differently | `atif-sql search '<text>' --mode hybrid` | The ranking of `search`, fused with the ranking by meaning: a hit keeps its place or moves up a few places when its message is also close in meaning, and steps found by meaning alone follow the ones that hold the words. Each hit has `arms`, the rankings that found it (`lexical`, `dense`, or both), and `sim` beside `score`. Under the local provider it can come back empty; under a hosted provider it returns its nearest steps. Exit 2 when nothing is embedded | Ask first (section 6). Read `arms` as below, then `read` the `ref`. When it returns the same hits as the default mode, `--mode dense` is the one to try |
| Find by meaning | `atif-sql search '<text>' --mode dense` | The 10 step messages closest in meaning, or `-k` of them, each with a `ref` and its similarity `sim`, in the same object. It is never empty: the nearest steps come back however far they are. Exit 2 when nothing is embedded | Ask first (section 6). Read `sim` and the step before you trust a hit |
| Read | `atif-sql read '<ref>'` | The steps in order, word for word. Each has its tool calls and tool results. At most 60 steps and 32,000 characters a call | Continue with `atif-sql read <session_id> --from <next_from>`, or `--to <prev_to>`. Cite the `ref` that `read` printed |
| Query | `atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'` | Rows from the views: counts, joins, costs | Narrow the query when the result says `truncated` (section 5) |

**When to look.** The guide names five moments, and what you read at each one changes what you
do next. Before you fix an error, `find` its text and read the steps after the hit: an earlier
session may hold the fix, or a fix that failed. Before you change a commit, `find` its hash and
read the steps before the hit, which hold why it was made. Before you propose a design, `search`
the topic and read the hit and what came after it, because the choice may have been made already,
or reversed. When you pick work back up, list the sessions and read the last steps of the one you
continue. Before you rely on an earlier report, read the steps behind its claims, and the
session's findings where a review has run.

**References.** A `ref` is a step reference of the form `atif://<corpus>/<session>#<from>-<to>`.
`read` takes one in place of a session id, so the hop from a hit to the passage is one call with
nothing retyped. A `ref` already names its steps, so `--from`, `--to`, `--around` and `--uuid` go
with a session id and never with a `ref`: that call exits 64. A hit's reference is its one step, and
`atif-sql read <session_id> --around <step_id>` shows five steps on each side of it. `read` also
takes a prefix of a session id that no other session shares.

**Reading.** Many steps hold no message text, because the step is a tool call, and `read` joins each
step to its calls and results. A call that left something out says so: `truncated` (text was cut,
and each cut is marked in place), `more_before` and `more_after`, and `prev_to` and `next_from`,
which are the `--to` and the `--from` that continue when you pass them with the session id. Raise
the budget with `--max-steps`, `--max-chars` or `--full` only when you need the whole text. In JSON,
`content` holds a Claude Code Bash result twice: the result, then a `[stdout]` block with the same
output. `stdout_repeat` is true on such a result, so count that output once.

**Scope.** `--since`, `--until` and `--kind` take the same forms in `sessions`, `find` and `search`.
A time is a span back from now (`90m`, `12h`, `30d`, `2w`), an ISO date or timestamp (UTC unless it
carries an offset), or `all`. `--since` includes its instant and `--until` excludes it, so one day
is `--since 2026-03-01 --until 2026-03-02`. A kind is `interactive`, `one_shot_job` or `turn_audit`,
several separated by commas, or `all`. All three leave `turn_audit` sessions out unless `--kind`
says otherwise. The time defaults differ: `find` looks back 30 days and the other two have no time
bound. In `find`, a hit must hold every term, double quotes make a phrase, and `--any` takes a hit that holds
at least one. In `search`, any word can match and quotes mean nothing. Both take `--in` to keep to
messages, arguments, or results.

**Codex.** Codex sessions are a second corpus, and a command works on the Claude Code corpus unless
told otherwise. `ATIF_SQL_AGENT=codex` moves every command to the Codex corpus. Set it on a machine
with only Codex sessions, where a plain `materialize` reports `materialized: 0` and `lake rebuild`
then exits 64. For one call, add `--agent codex` to `materialize`, `status`, `sessions`, `find`,
`read`, `query` or `describe`. `search`, `embed` and `analyze` take only the variable.
`--all-corpora` on `sessions`, `find`, `search`, `query` or `describe` reads every corpus the lake
holds in one call, and the analytics views stay the selected corpus's. A `ref` names its corpus, so
once the lake holds that corpus `read` opens it with no flag. Without a lake, pass `--agent codex`
for a Codex `ref`.

**Stories and findings.** These views are an index that points back to steps, and they exist only
after a paid `analyze` run (sections 4 and 6). `session_narration` holds an account of each stretch
of a session, and `session_stories` and `subagent_stories` hold a story per session and per
subagent. Each row carries `first_step_id` and `last_step_id`, which are a `--from` and a `--to` for
`read` when they are not null. `session_findings` holds where the agent fell short, and its
`evidence_step_uuids` name the steps it quotes: `atif-sql read <session_id> --uuid <uuid>` opens
one. `session_reviews` has a row for each time the review read a session. Find the session or the
stretch in these views, then read the steps. A model wrote every row, so a story or a finding is
a pointer and the steps are the record. `search`, `find` and `embed` do not index these views, so
`query` is the one way to reach them. No command reports which sessions a run has covered, and the
views do: `session_stories` holds a row per session narrated, and `session_reviews` a row for each
time a review read a session, with `findings` 0 when it stored none. So no `session_stories` row
for a session, or exit 65 from that view, can mean that narration has not run or has not covered
the session. For `session_findings` it can also mean that a review read the session and stored no
finding, because the view binds only once a finding is stored. A `session_reviews` row is what
tells a reviewed session with no finding from one no review has read.

**SQL.** Orient before you write a query. `atif-sql schema` prints every view with its columns and
every macro with its signature, each with what it `requires`. It reads a static catalog, so it opens
no corpus, and its output ends by pointing at `examples` and `describe`. `atif-sql examples` prints
a runnable statement per view and per macro. Each is tested, so copy one before you adapt it. Filter
with `--requires core|analytics|vss|text|lake` and `--category view|table-macro|scalar-macro|hop`: a
`hop` goes from a hit, or from a story, to its steps in one statement. `search_text` is the ranking
behind `search`: call it in a statement that joins or filters its hits. `atif-sql describe <view>` opens
the corpus for one view and prints its columns, its row count, the span of its first timestamp
column, and two sample rows. [Views and macros](reference/views-and-macros.md) is the same catalog
as a page, and [Ready-made questions](ready-made-questions.md#ready-made-questions) lists the macros that answer a
common question with no SQL to write.

## 3. The rules for answering from the log

These are the rules of the guide that `atif-sql guide` prints, which a person appends to your
instructions file ([Use it with your agent](with-your-agent.md)), each followed by the reason for
it. A guide from an earlier release can number or word them differently: a rule number on this
page means the rule as it is numbered here.

1. **Bound every search by date, and widen only when nothing it returned answers the question.**
   Start from when the
   thing happened. `find` scans with no index, so the window is what keeps it fast, and it looks
   back 30 days unless `--since` says otherwise. `search` has no window of its own and ranks the
   whole history, so without `--since` an old session can outrank the week you mean. An empty
   result is the plain case of nothing answering. A search by meaning is the other: `search
   --mode dense` always returns its nearest steps, and so does `--mode hybrid` under a hosted
   embedding provider, so hits there are not a reason to stop widening.
2. **Before answering, search the days after a hit for the same terms. The latest statement wins.**
   A decision, a path, or a number stated in one session is often changed in a later one, so the
   first hit is not the last word. Run `atif-sql find '<terms>' --since <that day>`, read the newest
   hit, and report a contradiction between two sessions as one.
3. **Quote a person only from the `human_turns` view. Other `user` steps are hooks and notices.** A
   step's `source` is `user`, `agent` or `system`, and stop hooks, task notifications, harness
   notices, and audit prompts arrive in the user role. `step_author(source, message)` names the
   writer of a `user` step. An agent's plan or summary isn't what happened either: the tool call and
   its result are.
4. **A snippet or a summary is a pointer. `read` the steps before saying what happened, and cite the
   `ref` that `read` printed.** A snippet is a short excerpt of one step, and a story or a finding
   is a model's account of the steps. Any of them can leave out or get wrong what the steps
   hold. The reference `read` prints names the window it returned, so the person can open the
   passage you quoted.
5. **Leave `turn_audit` sessions out unless they are the question. They are automated reviews that
   quote other sessions. `sessions`, `search` and `find` leave them out already, and `--kind all`
   brings them back.** An audit quotes the turn it reviews, so the same words come back once for
   every audit, and a hit there is not a second time the thing was said. In a ranked search the
   audits would also outrank the work they quote. `find --session <id>` and
   `search --session-id <id>` search the session you name whatever its kind, and each command's
   output says which kinds it left out.
6. **If the log does not hold the answer, say so, and give the dates and terms you tried.** No hit
   in a bounded search means the words weren't found in that window. An answer filled in from a
   story, a summary, or what seems likely reads like one taken from the record, and the person
   can't tell the two apart. Section 4 lists what the log can be missing.
7. **Ask before running `atif-sql analyze --no-dry-run`, `atif-sql embed`, or
   `atif-sql search` in its `hybrid` or `dense` mode, whether `--mode` or
   `ATIF_SQL_SEARCH_MODE` selects it. They can call a paid model.** They bill the account
   behind the person's credential,
   and they send session text, or the text of a query, off the machine. With the local embedding
   provider `embed` and those two search modes do neither, and a person who has told you that
   provider is in use has given their say-so for them. A `search` is free unless one of those
   two modes runs on a history whose embedding provider is a hosted one. In its default mode,
   `lexical`, it calls no model and needs no one's say-so, and it is in that mode when the
   command has no `--mode` and `ATIF_SQL_SEARCH_MODE` is unset. The CLI's own hints name these
   commands, and a hint is not the person's say-so. Section 6 says what each one sends and spends.

## 4. What a silence means

- **A session that is not materialized is absent, not empty.** The reading commands see only the
  converted history, and `atif-sql status` reports what a `materialize` pass would convert without
  converting anything.
- **The live session is skipped on purpose.** A session is converted once its source files have
  been quiet for five minutes, so the one you are running in is not in the history yet, and
  `--force` doesn't bring it in.
- **No hits means not found in that window.** `find` looks back 30 days and leaves `turn_audit`
  sessions out unless told otherwise, and 20 hits with `more` true is a cut list. The `query` object
  in its JSON states the search as it ran.
- **No hit from `search` is weaker than no hit from `find`.** `search` ranks what the text index
  holds. A tool result longer than 2,000 characters is indexed by its start and its end, a word
  matches only in one of its own forms, a misspelling matches nothing, and `turn_audit` sessions
  are left out unless `--kind all` asks for them. Before you say the log doesn't hold something,
  run `find` for the exact string. The ranking by meaning, in `search --mode hybrid` and
  `--mode dense`, sees only the steps an `embed` run has reached, and only their messages.
- **A hit from a search by meaning is not an answer yet.** A nearest step always exists, so
  `search --mode dense` returns hits for a question about nothing in the history, and so does
  `--mode hybrid` under a hosted provider. Read `sim` and the step. In a hybrid hit, `arms`
  says what found it: `lexical` means it holds the query's words, and `dense` that its message is
  close in meaning. The dense ranking can't read a tool call or a tool result, so a `lexical`
  hit is no weaker for lacking `dense`, and a hit with `dense` alone shares none of the words.
- **An `analytics` view before its pipeline is an error, and a `vss` view is empty.** `requires` on
  a view or an example is a precondition. `analytics` means `atif-sql analyze --no-dry-run` has run:
  a bare `analyze` is a dry run that writes nothing, the narration and story views also need
  `--narrate`, and the findings and review views need `--review`. Until then the view is a catalog
  miss, and a query that names it exits 65, which is a different problem from a query that matched
  nothing. `session_findings` stays a catalog miss after a review that stored no finding, so exit 65
  from it does not say that no review ran: `session_reviews` does. `vss` means an `embed` run. Before one, `message_embeddings` binds as an empty table, so
  a query over it returns zero rows and exits 0. `text` means the text index exists. Before it, a
  query that calls `search_text` exits 2 and names the free command that builds the index.
- **A record missing from a session's steps may have been dropped in conversion.** The
  `loss_reports` view counts, for each session, the source records converted, captured, and dropped.
  Read it before you conclude that something never happened.

## 5. What comes back

Output follows the channel. A terminal gets a table, or a labeled transcript from `read`, and a pipe
gets JSON, so you get JSON without asking. Parse the JSON and never the table: the JSON carries
fields the table leaves out, such as each session's `ref`.

`sessions`, `find`, `search` and `read` bound what they print (section 2). `query` prints whatever
the SQL returns, and one cell can hold a whole file, so cap it whenever you don't know how big the
answer is:

```bash
atif-sql query --max-rows 50 --max-cell-chars 2000 'SELECT session_id, step_id, message FROM steps'
```

`--max-rows` stops the read one row past the cap. `--max-cell-chars` cuts the middle out of a long
cell and leaves `...[N chars clipped]...` in its place. `ATIF_SQL_QUERY_MAX_ROWS` and
`ATIF_SQL_QUERY_MAX_CELL_CHARS` set both once for a harness, and `0` on the flag lifts a cap for one
call. A result that fits under the caps is printed exactly as it is without them. One that lost
anything has a different shape, from its first bytes:

```json
{"truncated": true, "more_rows": true, "clipped_cells": 3, "max_rows": 50, "max_cell_chars": 2000,
 "columns": ["session_id", "step_id", "message"], "rows": [{"session_id": "...", "step_id": 1, "message": "..."}]}
```

`rows` is the array you would otherwise have received. `more_rows` says rows exist past the cap and
not how many. `clipped_cells` counts the cells that carry a marker.
[Output caps](reference/cli.md#output-caps) in the CLI reference has the other formats.

:::agent

**For an agent.** A bare array is always the whole answer. An object with `truncated` is a partial
one: say so in what you report, and get the rest by narrowing the query (`WHERE`, `LIMIT` with
`OFFSET`, `substr(message, 1, 4000)`, or one session at a time) instead of raising the cap. For one
shape on every call, pass `--format json-envelope`.

:::

When stdout is a pipe, a command that fails writes one JSON object as the last line of stderr: an
`error` that holds a `kind`, a `message` and a `hint`. Warnings, and sometimes a traceback, come
before it. An option the CLI doesn't know gets a plain message instead, and the same exit 64. Branch
on the exit code, then on the `kind`, and never on the message text: the codes are a stable
contract, and the message is prose that changes.

Some hints, and one warning, name a paid command. Until an `embed` run, every `query` warns that
no embeddings table exists and that
`` `atif-sql embed --all --dry-run` previews the run that fills it ``. The hints after
`no_embeddings`, a bare `embed`, `embedding_mismatch` and a store that can't be opened name the same
preview, then `embed --limit N` or `--all`. Each one says which providers call a paid model.
None of them is your next move. Put it to the person with its cost
(section 6).

| Exit | What it means | Your next move |
| --- | --- | --- |
| `0` | Success. No hits, an empty page, and zero rows are success too | Read stdout |
| `1` | A crash: a traceback and no JSON object | Report the traceback to the person |
| `2` | Nothing to work on: `search` found no text index (`no_text_index`), `search` in its `hybrid` or `dense` mode found no embeddings (`no_embeddings`), or `convert` found nothing to convert in a session | After `no_text_index`, run the command the `hint` names: `atif-sql materialize` and `atif-sql lake rebuild` are free, and the second downloads DuckDB extensions, so say so. `find` answers meanwhile. After `no_embeddings`, use `search --mode lexical`, or ask the person about an `embed` run |
| `64` | The call is wrong: an unknown or malformed flag, malformed SQL, a session prefix that fits more than one session, a `ref` with `--from`, an `embed` with no scope, or a setting with a value it can't take, such as `ATIF_SQL_AGENT=claude` | Change the call as the `hint` says, unless the hint names a paid command. The scope of an `embed` is the person's choice. For a setting, the `message` names the variable and what it takes, and repeats the value it was given only when that value is one of the setting's listed choices |
| `65` | What the call names is missing or doesn't match: an unknown view or macro, a view whose pipeline hasn't run or, for `session_findings`, has stored no finding, a session or step that isn't in the corpus, an embedding store written by another provider, lake rows that differ from the corpus | Read the `kind`. After `catalog_error`, check `atif-sql schema` and section 4. After `session_not_found`, try the other corpus, or run `materialize`. After `embedding_mismatch`, stop and tell the person: the hint's fix deletes the embeddings they paid for and pays for them again |
| `70` | A runtime error, or a statement the query sandbox never runs, such as `COPY`, `ATTACH` or `PRAGMA` | After `sandbox_refused`, print rows on stdout instead of writing a file. A `Binder Error` in the `message` with a null `hint` is an unknown column: check `atif-sql describe <view>`. A `hint` that asks whether the corpus is materialized means it holds no sessions: run `atif-sql materialize`, and if that reports `materialized: 0`, the sessions may be Codex's (section 2) |
| `77` | The command refuses to run as root | Tell the person, and don't override it |
| `78` | A state that a retry can't clear: no lake for `--all-corpora`, a missing DuckDB extension, a store that can't be opened, a model host or an embedding provider whose credential is missing, ends in whitespace, or was rejected, or that named another configuration fault (a model it doesn't have, a used-up quota), or a history that holds embeddings from two or more hosted providers | Don't retry. Run what the `hint` names when it is free and local, such as `atif-sql lake rebuild`, and ask the person otherwise. A credential and the choice of host or provider are the person's: report the variable the `hint` names, and don't set one |

`127` comes from your shell and not from atif-sql: the command is not installed.
[Configuration](reference/configuration.md#exit-codes) lists every `kind` with what clears it.

## 6. What costs money

Three commands can call a paid model host with the person's credential, and each sends text
off the machine: `analyze`, `embed`, and `search` in its `hybrid` and `dense` modes. `analyze`
calls the host `ATIF_SQL_LLM_HOST` names, which is Amazon Bedrock when the variable is unset
and otherwise the OpenAI, Anthropic, or Gemini API. `embed` and `search` call the history's
embedding provider when it is a hosted one.
Ask the person before you run any of them for real. Every other command calls no model, and
neither does `search` in its default mode, `lexical`. A `search` is in one of the two paid modes
when `--mode` names it, or when the command has no `--mode` and `ATIF_SQL_SEARCH_MODE` is set to
it.

| Command | What a real run sends and spends | What is free |
| --- | --- | --- |
| `atif-sql analyze --no-dry-run` | Session text to language models, which write labels, and with `--narrate` and `--review` the narrations and findings. By default a run reads at most 50 sessions per stage and starts no new call once it has spent 25 USD, and the plan's `llm_budget` states the ceilings in force | `atif-sql analyze` with any flags except `--no-dry-run`: a dry run that prints the plan and a cost estimate for the stages those flags select, and writes nothing |
| `atif-sql embed --limit N`, or `--all` | Step messages to an embedding model, in batches, with no dollar ceiling. The first real run also downloads a DuckDB extension of 93 MB. A bare `atif-sql embed` exits 64, because a real run needs a scope | `atif-sql embed --limit N --dry-run`: the plan, with its `candidates` and `batches` and no dollar figure |
| `atif-sql search '<text>' --mode hybrid`, or `--mode dense`, or either through `ATIF_SQL_SEARCH_MODE` | The query text, for one query embedding per call | `atif-sql search '<text>' --mode lexical`: it ranks text on the machine and calls no model, whatever the variable says. With nothing embedded, either mode exits 2 before it embeds the query. A hybrid search whose `--in` leaves out `message` embeds nothing and is free |

The crontab lines that `atif-sql cron install` prints run `embed` every ten minutes and
`analyze --no-dry-run` once a day with nobody present, and the ceilings in the table do not bound
them. Printing the lines is free. Never add them to a crontab, or turn them back on, without the
person's say-so.

Under the local provider, `gemma`, the embedding model runs on the machine, and `embed` and
`search` in every mode cost nothing and send nothing off the machine. A history uses it unless
it already holds embeddings from a hosted provider or `ATIF_SQL_EMBED_PROVIDER` names one. Its
`local` extra is the person's to install. To see
which provider is in force, run `atif-sql embed --limit 1 --dry-run`: its plan names the `provider`,
and it calls nothing.
`ATIF_SQL_LLM_HOST`, `ATIF_SQL_EMBED_PROVIDER`, and the key variables decide who receives the
text and who is billed, so leave them as the person set them.
[What costs money](quickstart.md#what-costs-money) has the hosts, the providers, and the models.

:::agent

**For an agent.** Ask with the plan in hand. Dry-run the command you mean to propose, with the same
flags and without `--no-dry-run`: a bare `atif-sql analyze` plan leaves out the narrate and review
stages, and `atif-sql analyze --narrate --review` plans them. Each stage of the plan has its
`candidates`, `llm_calls` and `estimated_cost_usd`. The review stage shows zero for sessions that
are not narrated yet and counts them as `unnarrated`, so say its cost is unknown. An `embed` plan
has no dollar figure, so propose a `--limit N` and never `--all`. Put those numbers and the ceilings
in your question.

:::

## 7. Read next

Fetch a page as Markdown, never as HTML: every page of this site has a raw Markdown twin at its own
path with `.md` appended, and this page is [`/agents.md`](/agents.md).
[Use it with your agent](with-your-agent.md) works one question from start to finish. The reference
has what this page leaves out: the [CLI reference](reference/cli.md) for every flag,
[Views and macros](reference/views-and-macros.md) for every view and column, and
[Configuration](reference/configuration.md) for every environment variable. The table lists every
other page beside its twin.

GENERATED-READ-NEXT-TABLE

[`llms.txt`](/llms.txt) is the index of the site: it lists this page first, and every page's
Markdown twin. [`llms-small.txt`](/llms-small.txt) holds the pages for using atif-sql, each whole,
in under 580 KB: the product pages, this one included, and the CLI, Configuration, and Views and
macros pages of the reference. [`llms-full.txt`](/llms-full.txt) holds every page, the documentation
of the codebase included, and is several times that size.

:::agent

**For an agent.** Fetch the one page you need by its `.md` twin first. Fetch `llms-small.txt` when
you need the product pages and the reference together, and `llms-full.txt` only when you need the
documentation of the codebase.

:::
