# Security policy

## Supported version

The latest release, and only that one (`atif-sql --version` prints yours).
Every workspace member carries the same version and the project is pre-1.0.
Fixes land on `main` and ship in the next release; there are no backports
and no patch branches.

## Reporting a vulnerability

Report privately through GitHub, not in a public issue:
**<https://github.com/laithalsaadoon/atif-sql/security/advisories/new>**
(the repository's Security tab → "Report a vulnerability").

Include the version or commit, the platform, and the smallest reproduction you
have. This is a personal open-source project with no on-call rotation, so no
response time is promised. Expect an acknowledgement and a fix or an explicit
"won't fix" when someone gets to it, and please keep the report private until
a fix ships or you hear that one is not coming.

## Verifying a release

Each GitHub release carries the wheel and sdist uploaded to PyPI, CycloneDX and SPDX SBOMs,
`SHA256SUMS`, and `atif_sql-<version>.intoto.jsonl`: SLSA build provenance and an SBOM
attestation, signed through Sigstore by the `publish.yml` workflow itself. `gh attestation
verify <file> -R laithalsaadoon/atif-sql --signer-workflow
laithalsaadoon/atif-sql/.github/workflows/publish.yml` checks any of them;
[RELEASING.md](RELEASING.md#what-a-github-release-carries-and-how-to-verify-it) has the
full procedure.

## What the security-relevant surface actually is

atif-sql is a local analytics tool. It reads the operator's own Claude Code
transcripts and Codex rollouts, writes derived artifacts to the operator's own
disk, and exposes DuckDB over them. It listens on no port, has no users other
than the person running it, and grants no privilege that person did not
already have. Three properties are still worth stating plainly: what it
copies, what it sends and spends, and what the query sandbox is not.

**1. Transcripts are sensitive, and so is everything derived from them.**
Sources default to `${CLAUDE_CONFIG_DIR:-~/.claude}/projects` for Claude Code
and `${CODEX_HOME:-~/.codex}/sessions` for Codex, materialized artifacts to
`~/.atif-sql/corpus/<slug>`, and the lake every corpus is queried through to
`~/.atif-sql/lake`. Agent transcripts routinely contain
whatever passed through a session: pasted credentials, tokens in command output,
environment dumps, private source, customer data. atif-sql copies that content
into the corpus, the lake, the DuckDB views, and (with `embed`) the vector
store. It does not scan for or redact secrets. Treat the corpus root, the lake,
the Lance store, and any output you export as exactly as sensitive as the raw
transcripts: same disk encryption, same backup policy, same care before
pasting a result into a chat or an issue. `query`, `read`, `find`, `sessions`,
`describe` and `search` all print transcript text, and so does `convert`,
which writes the whole trajectory to stdout unless `--trajectory-out` names a
file.

**2. `analyze`, `embed` and `search` send text to Amazon Bedrock and bill your AWS account.**
What leaves the machine depends on the command and the stage:

| Command | What it sends | When it spends |
| --- | --- | --- |
| `analyze --no-dry-run` | Four stages. `classify`, `conflicts` and `perceived` send a session's main-chain transcript: each step's text (a machine-written line in the user role is cut to 300 characters), the first 400 characters of each tool call's arguments, and each tool result as its size only. `friction` sends a person's short messages (300 characters or fewer) that its rules could not label, one per call. | On every run with `--no-dry-run`. A bare `analyze` is a dry run that prints a plan and a cost estimate and calls nothing. |
| `analyze --no-dry-run --narrate` | The same, plus every step of every session, subagent steps included: the first 1,200 characters of each tool call's arguments, and the first 300 and last 200 characters of each tool result (the last 300 of a failed one, or of one the harness saved to a file). | One call per window of each session, plus one story call per subagent and per session, so it's the costly stage and it's off unless asked for. |
| `analyze --no-dry-run --review` | The narrations, the opening of the session's first message (up to 4,000 characters), then the steps of the windows it opens: the first 2,000 characters of each tool call's arguments, and the first 1,500 and last 1,500 characters of each tool result. With `ATIF_SQL_REVIEW_ROUTE=steps` it sends every step and no narration. The goal file goes too, up to 8,000 characters, if `ATIF_SQL_REVIEW_GOAL_FILE` names one. | Off unless asked for. |
| `embed` | The message text of every step of at least 32 characters that the store doesn't hold yet, each cut at 50,000 characters, to Cohere Embed v4, under the `cohere` provider. A step whose text changed is sent again. Under the local provider the same text is embedded on this machine and nothing is sent. | On every embedding run under `cohere` that isn't `--dry-run` (`--install-extension` and `--prune-orphans` never call Bedrock). A real run needs a scope: with no `--limit` and no `--all` it exits 64. |
| `search` | The query string you type, and nothing from a transcript: it embeds that one string, then ranks the stored vectors locally. Under the local provider the string is embedded on this machine and nothing is sent. | One embedding call per search under the `cohere` provider. |

Those bounds are the defaults. `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=1` makes `classify`,
`conflicts` and `perceived` send each tool result's text too, up to 50,000 characters of it, and the
`ATIF_SQL_NARRATE_*` and `ATIF_SQL_REVIEW_*` settings move the narrate and review bounds.
A tool result is where file contents and command output sit, so the stage decides how much of
that a model provider sees.

Each `ATIF_SQL_*` setting is read from the environment and, when the environment doesn't set
it, from a `.env` file in the directory the command runs in (the home directory for a cron
job). Check that file before a real run in a directory you did not write: a setting in it
moves a bound or a ceiling with nothing on the command line to show it.

A run of `analyze` has two ceilings: `--max-sessions` (by default the 50 newest sessions a
stage) and `--max-cost-usd` (by default 25 dollars across the stages). The dollar ceiling
stops new calls once what the run has spent crosses it, so a run ends above it by the calls
already in flight: up to eight in a default stage, and under `--narrate` as many as a session
has subagents running side by side. `ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN` and
`ATIF_SQL_LLM_MAX_COST_USD_PER_RUN` change the two defaults.

**The refresh schedule spends without anyone at the keyboard.** `atif-sql cron install` prints
three crontab lines and writes nothing, so each paid call stays a deliberate act until you
paste those lines. Once they are in a crontab, `scripts/atif-sql-refresh.sh` runs two paid
calls unattended:

- Every 10 minutes, after each Claude Code corpus materializes, it runs
  `atif-sql embed --limit 500`: under the `cohere` provider, up to 500 steps of new transcript
  text go to Cohere Embed v4 on each pass. The Codex corpus is materialized on the same schedule and is not embedded.
- Once a day (10:20 by the crontab's clock) it runs
  `atif-sql analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000`
  for each Claude Code corpus. That is the four default stages over every session whose last
  step is within 30 days and that a stage has not analyzed since it last changed, with both ceilings set past
  anything a corpus reaches, so they don't bound what a day spends. It passes neither
  `--narrate` nor `--review`.

The third line, the nightly `lake compact`, calls no model. The script has no switch that
turns the embed pass off: the `materialize` line embeds through the provider
`ATIF_SQL_EMBED_PROVIDER` names in the crontab's environment or in `~/.env`. With the variable
unset, a corpus that already holds a Cohere store embeds through `cohere`, and every other
corpus embeds through the local provider, `gemma`. The line sends nothing under `gemma`.

Both paid calls take a Bedrock bearer token from a file when one exists: the file
`ATIF_SQL_BEDROCK_TOKEN_FILE` names, or the script's default,
`~/.cache/bedrock-keys/current.token`, when that variable is unset. The script exports a
non-empty file's contents as `AWS_BEARER_TOKEN_BEDROCK`. With no token file the calls fall back
to the default AWS credential chain. The script unsets `AWS_PROFILE` and `AWS_DEFAULT_PROFILE`,
so a named profile is never what pays.

Under the `gemma` provider, `embed` and `search` run EmbeddingGemma 2 on
this machine instead and send no step text or query anywhere; the only network
call that provider makes is the one-time model download from Hugging Face, at
a pinned revision. It needs the `local` extra (`uv tool install 'atif-sql[local]'`), and
without the extra it stops with the install command and never falls back to Bedrock.

Two commands download a DuckDB extension from DuckDB's extension repository
the first time they need it, and send nothing from a transcript when they do:
`lake rebuild` fetches `ducklake`, and a real `embed` run (or
`embed --install-extension`) fetches `lance`, under either provider. No other
command installs an extension.

Every other command is local-only: `convert`, `materialize`, `status`,
`query`, `read`, `find`, `sessions`, `describe`, `examples`, `schema`,
`corpus`, the rest of `lake`, and `cron` itself, which prints a schedule and
reads a log.

If your transcripts may not be sent to a third-party model provider, do not run
`analyze` or `embed`, and do not install the `llm` line of the refresh schedule
or let its `materialize` line embed through Bedrock. The rest of the tool
stays usable without them.

**3. `query` is not a privilege boundary.** `atif-sql query` executes the SQL you hand it, and
DuckDB can read and write local files. The tool assumes the caller already owns
the shell and the data; do not treat it as a sandbox, and do not wire it behind
an interface that lets an untrusted party choose the SQL, the corpus root, or
the environment. What the hardened connection does do is keep an injected
statement from writing the transcript artifacts or reaching the network: only
an allowlist of statement kinds runs, so the file-facing ones (`COPY`,
`EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE`, `EXECUTE`, and
the two that can hold one: `PRAGMA`, and `MULTI`, which is what a `PIVOT`
without an `IN` list parses to) are refused before execution, the only granted
directory is a private per-process spill dir, no extension is ever installed
at query time, and `query`, `read`, `find`, `sessions`, `describe`, `search`
and `analyze` refuse to run as root (file modes don't bind uid 0) unless
`ATIF_SQL_ALLOW_ROOT=1` is set. One write does get through: `DELETE` and
`INSERT` reach the embeddings store, which is derived data that a paid
`atif-sql embed` run rebuilds (`atif-sql embed --all --dry-run` previews it). Caller SQL can still read
`duckdb_settings()`, which lists the granted paths and so every session id;
that's the local user's own corpus listing, not a leak across a boundary.
