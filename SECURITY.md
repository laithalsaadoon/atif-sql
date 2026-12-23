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

**2. Three commands can send text to a model host, and the account behind your credential is billed.**
`analyze --no-dry-run` sends to the model host `ATIF_SQL_LLM_HOST` names. `embed`, and `search`
in its `hybrid` and `dense` modes, send to the embedding provider when it is a hosted one, and
send nothing under the local provider. No other command calls a model. Who receives the text:

| Selected by | Value | Who receives the text and bills | Credential |
| --- | --- | --- | --- |
| `ATIF_SQL_LLM_HOST` | `bedrock` (the default) | Amazon Bedrock, at the `bedrock-runtime` endpoint of the Region `ATIF_SQL_LLM_REGION` names (`us-east-1` unless set); your AWS account | The AWS SDK's default credential chain, or a Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK` |
| `ATIF_SQL_LLM_HOST` | `openai` | The OpenAI API; the account behind the key | `OPENAI_API_KEY` |
| `ATIF_SQL_LLM_HOST` | `anthropic` | The Anthropic API; the account behind the key | `ANTHROPIC_API_KEY` |
| `ATIF_SQL_LLM_HOST` | `google` | The Gemini API (Google); the account behind the key | `GOOGLE_API_KEY`, or `GEMINI_API_KEY` when that one is unset |
| `ATIF_SQL_EMBED_PROVIDER` | `gemma` | Nobody: the model runs on this machine | None |
| `ATIF_SQL_EMBED_PROVIDER` | `cohere` | Amazon Bedrock, in the Region `ATIF_SQL_REGION` names (`us-east-1` unless set); your AWS account | The AWS SDK's default credential chain, or `AWS_BEARER_TOKEN_BEDROCK` |
| `ATIF_SQL_EMBED_PROVIDER` | `openai` | The OpenAI API; the account behind the key | `OPENAI_API_KEY` |
| `ATIF_SQL_EMBED_PROVIDER` | `google` | The Gemini API (Google); the account behind the key | `GOOGLE_API_KEY`, or `GEMINI_API_KEY` when that one is unset |
| `ATIF_SQL_EMBED_PROVIDER` | `cohere-api` | The Cohere API; the account behind the key | `CO_API_KEY` |

A model setting of the form `host:name`, such as
`ATIF_SQL_LLM_MODEL_REVIEW=anthropic:claude-sonnet-5-5`, sends that one stage's text to the
host it names, with that host's credential. With `ATIF_SQL_EMBED_PROVIDER` unset, a corpus
that holds a store from one hosted provider keeps that provider, a corpus with no store
embeds locally, and a set API key does not change either answer.

On the Gemini API's free tier, Google's terms as read on 2026-12-14 let Google use submitted
content to improve its products, and the terms of a paid tier do not. What `analyze` and
`embed` send is the text of coding sessions, so that choice of tier decides whether Google may
use it.

What leaves the machine depends on the command and the stage:

| Command | What it sends | When it spends |
| --- | --- | --- |
| `analyze --no-dry-run` | Four stages. `classify`, `conflicts` and `perceived` send a session's main-chain transcript: each step's text (a machine-written line in the user role is cut to 300 characters), the first 400 characters of each tool call's arguments, and each tool result as its size only. `friction` sends a person's short messages (300 characters or fewer) that its rules could not label, one per call. | On every run with `--no-dry-run`. A bare `analyze` is a dry run that prints a plan and a cost estimate and calls nothing. |
| `analyze --no-dry-run --narrate` | The same, plus every step of every session, subagent steps included: the first 1,200 characters of each tool call's arguments, and the first 300 and last 200 characters of each tool result (the last 300 of a failed one, or of one the harness saved to a file). | One call per window of each session, plus one story call per subagent and per session, so it's the costly stage and it's off unless asked for. |
| `analyze --no-dry-run --review` | The narrations, the opening of the session's first message (up to 4,000 characters), then the steps of the windows it opens: the first 2,000 characters of each tool call's arguments, and the first 1,500 and last 1,500 characters of each tool result. With `ATIF_SQL_REVIEW_ROUTE=steps` it sends every step and no narration. The goal file goes too, up to 8,000 characters, if `ATIF_SQL_REVIEW_GOAL_FILE` names one. | Off unless asked for. |
| `embed` | Under a hosted provider, the message text of every step of at least 32 characters that the provider's store doesn't hold yet, each cut at 50,000 characters under `cohere` and `cohere-api` and at 24,000 under `openai` and `google`. A step whose text changed is sent again. Under the local provider the same text is embedded on this machine and nothing is sent. | On every embedding run under a hosted provider that isn't `--dry-run` (`--install-extension` and `--prune-orphans` call no model). A real run needs a scope: with no `--limit` and no `--all` it exits 64. |
| `search --mode hybrid` and `--mode dense` | The query string you type, and nothing from a transcript: it embeds that one string, then ranks the stored vectors locally. Under the local provider the string is embedded on this machine and nothing is sent. In its default mode, `search` ranks a text index on this machine and sends nothing. | One embedding call per search in either mode under a hosted provider. |

Those bounds are the defaults. `ATIF_SQL_SESSION_TEXT_TOOL_RESULT_BODIES=1` makes `classify`,
`conflicts` and `perceived` send each tool result's text too, up to 50,000 characters of it, and the
`ATIF_SQL_NARRATE_*` and `ATIF_SQL_REVIEW_*` settings move the narrate and review bounds.
A tool result is where file contents and command output sit, so the stage decides how much of
that a model provider sees.

Each `ATIF_SQL_*` setting is read from the environment and, when the environment doesn't set
it, from a `.env` file in the directory the command runs in (the home directory for a cron
job). Check that file before a real run in a directory you did not write: a setting in it
moves a bound or a ceiling, or selects another host or provider, with nothing on the command
line to show it.

**Keys.** A credential is read where its host's own SDK looks for it: the variables in the
table above, and for Amazon Bedrock the AWS SDK's default chain. atif-sql has no setting that
holds a key, writes no key to disk, and reads a key variable from the process environment
only: a key written in that `.env` file is not read. The check that runs before
`analyze --no-dry-run`, and before a real `embed` run under a vendor's API, looks at whether
a variable is set and reports variable names. A key with whitespace at an end (a line break
from a paste, for one) is refused by that check and by each adapter before any request, since
no HTTP client will send it as a header; the message names the variable and does not show the
value. `status` reads less than that check: the key variables and the credentials written in
the AWS files. It runs no credential helper and calls no service, and prints `not checked`
for Amazon Bedrock where the rest of the AWS credential chain would have to be asked. In
`analyze`, a credential the host refuses is reported by the error's class and HTTP status,
with none of the host's text. Any other error from a host keeps the host's text as one line:
each credential value of eight characters or more that the environment holds for that host
is replaced first (on Amazon Bedrock that includes the AWS access key, secret key and
session token), and the line is then cut to 500 characters. The adapter logs no
prompt or response text. For a rejected embedding key, the message carries the HTTP status
and none of the vendor's text. Under a vendor embedding API, a log line or an error message
repeats an error's text only when the text is the provider's answer; an error an SDK raised
before a request left is named by its class, and an answer that holds a configured key of
eight characters or more is reduced to its class and status.

**Endpoints.** A call goes to the host the plan names. atif-sql builds each vendor's client
with that vendor's own endpoint passed in (`https://api.openai.com/v1`,
`https://api.anthropic.com`, `https://generativelanguage.googleapis.com/`,
`https://api.cohere.com`), so the session text and the key go where the table above says.
atif-sql has no setting for a gateway or another base URL. What a variable set for another
tool does:

- **Ignored: the base-URL variables.** `OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`,
  `ANTHROPIC_BEDROCK_BASE_URL`, `ANTHROPIC_BEDROCK_MANTLE_BASE_URL`, `AWS_BEDROCK_BASE_URL`,
  `GOOGLE_GEMINI_BASE_URL`,
  `GOOGLE_VERTEX_BASE_URL`, `CO_API_URL` and `CO_BASE_URL` do not move a call.
- **Ignored: another tool's credential.** On the `anthropic` host the client is given the key
  from `ANTHROPIC_API_KEY`, so `ANTHROPIC_AUTH_TOKEN` is not sent. On the `bedrock` host a Claude
  call carries the Bedrock API key or an AWS signature and nothing else, so `ANTHROPIC_API_KEY`
  and `ANTHROPIC_AWS_API_KEY` are not sent to AWS. The headers that
  `ANTHROPIC_CUSTOM_HEADERS` and `OPENAI_CUSTOM_HEADERS` name are not sent, by `analyze` or
  by the `openai` embedding provider. Each client's headers are read back after those are
  dropped, and a client that would still send one is not used: the run exits 78 before any
  request and names the variable to unset.
- **Still read: `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID`.** On the `openai` host and under the
  `openai` embedding provider, the OpenAI client sends them, and they choose the organization
  and project a key bills at OpenAI. They move no request. The GPT route on Amazon Bedrock
  reads neither.
- **Still honored: proxy and certificate variables.** The HTTP library under the OpenAI,
  Anthropic, Google and Cohere clients (`httpx` or `httpx2`) reads `HTTP_PROXY`,
  `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, and the certificate variables `SSL_CERT_FILE`
  and `SSL_CERT_DIR`, and atif-sql leaves that on. A proxy carries a request and does not
  change the URL it names.
- **Not examined: the Google SDK's debugging switches.** `GOOGLE_GENAI_CLIENT_MODE`,
  `GOOGLE_GENAI_REPLAYS_DIRECTORY` and `GOOGLE_GENAI_REPLAY_ID` select that SDK's record and
  replay client, and nothing here turns them off. Leave them unset for a run on the `google`
  host or provider.

On Amazon Bedrock your own AWS endpoint configuration is honored. For `analyze`, the endpoint
is the one the AWS SDK resolves for `bedrock-runtime`: `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`,
`AWS_ENDPOINT_URL`, a profile's `endpoint_url`, `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS`, and
the FIPS and dual-stack settings all apply, so a VPC interface endpoint keeps working, and
`AWS_CA_BUNDLE` or a profile's `ca_bundle` replaces the certificate bundle. A trailing slash on
a configured endpoint is dropped, and the GPT route adds `/openai/v1` and the Claude route
`/anthropic` where the endpoint does not end in it. An `ATIF_SQL_LLM_REGION` that is not a Region code, and an endpoint setting
that names another Region's public `bedrock-runtime` host, end the run with exit 78 before
anything is sent. The `cohere` embedding provider calls through boto3, which reads the same
configuration.

**Permissions on Amazon Bedrock.** Both Bedrock routes of `analyze` call `bedrock-runtime`
with each vendor's own protocol, on that protocol's own route: the Anthropic Messages API
under `/anthropic` for Claude, and the OpenAI Responses API under `/openai/v1` for GPT. The AWS
user guide (`docs.aws.amazon.com/bedrock/latest/userguide/inference.html`, read 2026-12-14)
says the Responses API checks `bedrock:InvokeModel` on the inference profile, on its foundation
models, and on the account's default project,
`arn:aws:bedrock:<region>:<account>:project/default`. A policy with `Resource: "*"` covers it,
and a policy scoped to model ARNs has to name the project. The guide's page on the Messages API
(`.../inference-messages-api.html`, read 2026-12-22) names no action for the `/anthropic`
route. None of this was tested with a scoped policy: the calls made while building it ran
under a role with broad Bedrock access.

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
  `atif-sql embed --limit 500`: under a hosted provider, up to 500 steps of new transcript
  text go to that provider on each pass. The Codex corpus is materialized on the same schedule and is not embedded.
- Once a day (10:20 by the crontab's clock) it runs
  `atif-sql analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000`
  for each Claude Code corpus. That is the four default stages over every session whose last
  step is within 30 days and that a stage has not analyzed since it last changed, with both ceilings set past
  anything a corpus reaches, so they don't bound what a day spends. It passes neither
  `--narrate` nor `--review`.

The third line, the nightly `lake compact`, calls no model. The script has no switch that
turns the embed pass off: the `materialize` line embeds through the provider
`ATIF_SQL_EMBED_PROVIDER` names in the crontab's environment or in `~/.env`. With the variable
unset, a corpus that already holds a store from one hosted provider embeds through that
provider, and a corpus with no store embeds through the local provider, `gemma`. The line
sends nothing under `gemma`.

Both paid calls take a Bedrock bearer token from a file when one exists: the file
`ATIF_SQL_BEDROCK_TOKEN_FILE` names, or the script's default,
`~/.cache/bedrock-keys/current.token`, when that variable is unset. The script exports a
non-empty file's contents as `AWS_BEARER_TOKEN_BEDROCK`. With no token file the calls fall back
to the default AWS credential chain. The script unsets `AWS_PROFILE` and `AWS_DEFAULT_PROFILE`,
so a named profile is never what pays.

For a vendor's own API, the `materialize` and `llm` lanes read keys from a second file: the
one `ATIF_SQL_API_KEYS_FILE` names, or `~/.atif-sql/api-keys.env`. The script parses the file
and does not source it, so nothing in it runs. It takes five names (`OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `GEMINI_API_KEY`, `CO_API_KEY`) and reports any other
line by its number alone. A value in quotes may be followed by a `#` comment. A line whose
value cannot be read as one key loads nothing and is reported by its number: an unquoted value
followed by a comment, a quote that is never closed, other text after a closing quote. It
reads the file only when it is a regular file that you own with no permission for group or
others (`chmod 600`), and it writes no value to the log. A file that the variable names and
that is not there is reported on each run. The script hands the keys to the commands that use
one, `embed`, `analyze --no-dry-run` and `status`, which reports whether each is set;
`materialize`, the Codex pass and the `compact` lane are started without a key, an inherited
one included. Which
host and provider a lane calls come from `ATIF_SQL_LLM_HOST` and `ATIF_SQL_EMBED_PROVIDER`,
on crontab lines of their own or in `~/.env`. Keep a key off the crontab itself, which
`crontab -l` prints.

Under the `gemma` provider, `embed` and `search` in its `hybrid` and `dense` modes run
EmbeddingGemma 2 on this machine instead and send no step text or query anywhere; the only
network call that provider makes is the one-time model download from Hugging Face, at
a pinned revision. It needs the `local` extra (`uv tool install 'atif-sql[local]'`), and
without the extra it stops with the install command and does not fall back to a hosted
provider.

Two commands download a DuckDB extension from DuckDB's extension repository
the first time they need it, and send nothing from a transcript when they do:
`lake rebuild` fetches `ducklake` and, for the text index, `lance`; a real
`embed` run (or `embed --install-extension`) fetches `lance` when it is still
missing, under any provider. No other command installs an extension.

Every other command is local-only: `convert`, `materialize`, `status`,
`query`, `read`, `find`, `sessions`, `describe`, `examples`, `schema`,
`corpus`, the rest of `lake`, and `cron` itself, which prints a schedule and
reads a log.

If your transcripts may not be sent to a third-party model provider, do not run
`analyze --no-dry-run`, keep the embedding provider local, and do not install the `llm`
line of the refresh schedule or let its `materialize` line embed through a hosted provider.
The rest of the tool stays usable without them.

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
`ATIF_SQL_ALLOW_ROOT=1` is set. A `DELETE` or `INSERT` against the attached
embeddings store, which DuckDB's file grants never covered, is refused by name
(see the next paragraph). Caller SQL can still read
`duckdb_settings()`, which lists the granted paths and so every session id;
that's the local user's own corpus listing, not a leak across a boundary.

DuckDB's `lance` extension does not honor that file allowlist. Once it is
loaded on the query connection (an embeddings store exists, or the statement
calls `search_text`), its functions and its replacement scan open any Lance
dataset the user can open, and some of its functions write: they compact a
dataset, rebuild its index and remove its old versions from a `SELECT`.
atif-sql closes this in its own statement gate, not in DuckDB. Before a
statement runs, the gate refuses it when it:

- names a lance function or an attached Lance store: any name `lance`,
  `lance_...` or `__lance...`, read from DuckDB's own tokenizer, so upper
  case, quoting and comments do not hide it;
- calls `query`, `query_table` or `json_execute_serialized_sql`, which run
  SQL built at run time;
- names a table that holds `.lance`, which is a dataset named by its path. In
  a statement that is not a plain `SELECT`, a string that holds `.lance` is
  refused wherever it stands.

The extension's own statements (`CREATE INDEX`, `ALTER INDEX`, `OPTIMIZE`,
`VACUUM LANCE`) are refused with the other statement kinds. What a statement
can still reach is what registration created. `search_text` reads the text
index, scoped to the selected corpus, or to every corpus the lake holds under
`--all-corpora`. `semantic_search` and `message_embeddings` read the
embeddings stores. The rule is a check of names, and it holds as far as its
list does: a function that runs SQL built at run time and is not on the list
would get past it, and nothing below the gate stops the extension. That is
one more reason `query` is not a privilege boundary.
