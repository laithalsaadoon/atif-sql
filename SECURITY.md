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
"won't fix" when someone gets to it — and please keep the report private until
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
already have. Two properties are still worth stating plainly.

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
transcripts — same disk encryption, same backup policy, same care before
pasting a result into a chat or an issue. `query`, `read`, `find`, `sessions`,
`describe` and `search` all print transcript text.

**2. `analyze` and `embed` send transcript text to Amazon Bedrock.**
`atif-sql analyze` sends session content to the configured Bedrock models for
the LLM pipelines; `atif-sql embed` sends step text to Cohere Embed v4 on
Bedrock. Both bill your AWS account, and both are guarded so that the network
call is a deliberate act: `analyze` is dry-run unless you pass `--no-dry-run`,
and `embed` exits 64 on an unscoped real run (no `--limit`, no `--all`).
`atif-sql search` also reaches Bedrock, but sends only the query string you
type — it embeds that one string, then runs the kNN locally. With
`ATIF_SQL_EMBED_PROVIDER=gemma`, `embed` and `search` run EmbeddingGemma 2 on
this machine instead and send no step text or query anywhere; the only network
call that provider makes is the one-time model download from Hugging Face, at
a pinned revision.

Two commands download a DuckDB extension from DuckDB's extension repository
the first time they need it, and send nothing from a transcript when they do:
`lake rebuild` fetches `ducklake`, and a real `embed` run (or
`embed --install-extension`) fetches `lance`, under either provider. No other
command installs an extension.

Every other command is local-only: `convert`, `materialize`, `status`,
`query`, `read`, `find`, `sessions`, `describe`, `examples`, `schema`, `cron`,
`corpus`, and the rest of `lake`.

If your transcripts may not be sent to a third-party model provider, do not run
`analyze` or `embed`. The rest of the tool remains fully usable without them.

**Not a privilege boundary.** `atif-sql query` executes the SQL you hand it, and
DuckDB can read and write local files. The tool assumes the caller already owns
the shell and the data; do not treat it as a sandbox, and do not wire it behind
an interface that lets an untrusted party choose the SQL, the corpus root, or
the environment. What the hardened connection does do is keep an injected
statement from writing the transcript artifacts or reaching the network: only
an allowlist of statement kinds runs, so the file-facing ones (`COPY`,
`EXPORT`, `ATTACH`, `DETACH`, `INSTALL`, `LOAD`, `PREPARE`, `EXECUTE`, and
`PRAGMA`, which can hold one) are refused before execution, the only granted
directory is a private per-process spill dir, no extension is ever installed
at query time, and `query`, `read`, `find`, `sessions`, `describe`, `search`
and `analyze` refuse to run as root (file modes don't bind uid 0) unless
`ATIF_SQL_ALLOW_ROOT=1` is set. One write does get through: `DELETE` and
`INSERT` reach the embeddings store, which is derived data that
`atif-sql embed --all --no-dry-run` rebuilds. Caller SQL can still read
`duckdb_settings()`, which lists the granted paths and so every session id;
that's the local user's own corpus listing, not a leak across a boundary.
