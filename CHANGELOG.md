## v0.10.0 (2026-12-11)

### Feat

- **conformance**: report a Codex sub-agent rollout whose trajectory holds its parent's turns
- **converter**: convert and materialize zstd-compressed Codex rollouts

### Fix

- **cli**: print a Bash result once in read's text output
- **converter**: follow harbor 0.28.0, so a Codex step names its own model and a sub-agent session holds only its own turns
- **conformance**: verify Codex 0.177.1 and ask for a pinned release by name
- **conformance**: read compressed Codex rollouts in the tool and fuzz the reader
- **cli**: return search and find hits that tie in one fixed order
- **deps**: override css-what to 8.1.0 in the docs site

## v0.9.0 (2026-12-10)

### Feat

- **duck**: add hop examples that read a keyword hit or a story as its steps
- **cli**: share one scope grammar, session resolver and step reference across retrieval commands
- **cli**: list sessions, describe a view, and point story rows at a step range
- **cli**: find steps by keyword in messages, tool arguments, and tool results
- **cli**: add read, and give each search hit its step, time, session kind and a reference
- **duck**: add the transcript table macro, a session's steps with their calls and results
- **cli**: cap query output with --max-rows and --max-cell-chars
- **duck**: list a Codex sub-agent session under the session that spawned it
- **converter**: keep what a multi-agent Codex rollout says about tools, parents and agents
- **conformance**: the engine leg loads ATIF into a corpus and a lake and holds every query surface to it
- **conformance**: hold the vendored ATIF models and validator to an upstream harbor release
- **conformance**: record Codex rollouts by driving the real CLI against a local stand-in
- **conformance**: record Claude Code sessions by driving the installed CLI against a local stand-in
- **conformance**: a development tool that runs sessions through the chain and names what to fix
- **conformance**: an allowlist of record shapes, held to the converter's code
- **converter**: name every known record type so `other` means unknown

### Fix

- **conformance**: leave the keyword search example out of what the fixtures must populate
- **cli**: search a session named by --session whatever its kind
- **cli**: clip a map keyed by dates under --max-cell-chars
- **cli**: exit 64 on a --since or --until outside the calendar
- **cron**: delete only rotated logs and read more crontab spellings
- **cron**: find the refresh script from the crontab and rotate the lane log
- **converter**: keep the depth a Codex sub-agent rollout states
- **duck**: keep a person's mid-turn message a human turn, and report an origin kind no rule names
- **duck**: keep machine-written user steps out of human_turns
- **converter**: keep what a Claude Code user record says about its author
- **converter**: litellm v1.112.0 prices, and 1-hour cache writes at the 1-hour rate
- **test**: count a process reaped during the read of its state as gone
- **conformance**: hold the chain to the values a session carries, and never pass a run that checked nothing
- **conformance**: keep the values of local variables out of a logged traceback

### Perf

- **duck**: strip a user message once in step_author
- **corpus**: look up each session's watermark entries instead of filtering them all

## v0.8.0 (2026-11-19)

### Feat

- **analytics**: review sessions into findings whose quotes are checked against the steps

### Fix

- **analytics**: give each review call about one window of steps
- **analytics**: review a session whose last steps render nothing
- **analytics**: tell the narrator where a window sits, who wrote each line, and what the view cuts
- **security**: drop the http-cache-semantics VEX statement
- **site**: align the satteri processor with astro 7.4.7
- **deps**: rename ty rule unresolved-import to import-not-found

## v0.7.0 (2026-11-15)

### Feat

- **analytics**: narrate sessions window by window, subagents included

## v0.6.0 (2026-11-03)

### Feat

- **cron**: the compact lane logs a nightly vector probe and its 7-night tripwire
- **cli**: status --vector-probe times search's exact kNN over the store
- **embed**: write vectors through DuckDB's lance extension

### Fix

- **cron**: clear the embed terminal marker on any change inside the store
- **cron**: read every help probe whole, so a long --help can't hide a flag
- **embed**: VACUUM the store even when OPTIMIZE fails
- **cli**: the probe reads its query vector in one statement
- **embed**: a store the lance extension can't open is terminal, not empty
- **cli**: mark the probe's constant-name SQL for Bandit the way the store code does
- **cron**: say what the tripwire means instead of pointing at a plan outside the repo

## v0.5.0 (2026-10-28)

### Fix

- **duck**: size the newline-delimited read bounds from the longest line
- **cli**: refuse PRAGMA, MULTI and unnamed statement kinds in the query sandbox
- **embed**: size each batch's read_json bound from its own documents
- **duck,embed**: write SQL lambdas with the lambda keyword

## v0.4.0 (2026-10-15)

### Feat

- **gates**: fail on a docs citation whose lines moved or don't exist

### Fix

- **site**: name Codex CLI in the description every page and llms.txt carry

## v0.3.0 (2026-10-12)

### Feat

- **analytics**: keep tool-result bodies out of LLM transcripts by default
- **models,analytics**: GPT-6 and Claude 5.5 families, prompts tuned for both

## v0.2.0 (2026-10-11)

### BREAKING CHANGE

- the message_trajectory, message_clusters, cluster_terms,
session_communities and community_profile views and the autonomy_trend,
success_rate_by_work, sentiment_arc, cluster_top_terms and
community_top_topics macros are gone; session_classifications drops the
autonomy and success_outcome aliases.
- the six sibling distributions are no longer published, and
`packages/atif-cli` is named `atif-cli` again — `atif-sql` is the root's name.
Nothing was ever released under either shape, so no installed version changes.

### Feat

- **release**: sign, attest and attach the release assets with SBOMs
- **embed**: EmbeddingGemma 2 text-only local provider
- **gates**: retire the spaced em dash in the docs and make Google.EmDash an error
- **converter**: emit Codex exec scripts' nested MCP calls and commands as tool calls
- **gates**: crawl the built and the deployed docs site for internal 404s
- **gates**: ratchet the Vale warnings per rule against .vale-baseline.json
- **gates**: give the Vale prose gate a file floor per glob and gate CONTRIBUTING.md
- **gates**: add the Vale prose gate over the published docs
- **corpus**: store session JSON compressed, drop per-session parquet, add corpus slim
- analyze reads session data from the lake
- **lake**: an explicit memory budget for compact, used by the nightly lane
- **cron**: a nightly compact lane for the lake
- **embed**: discover from the lake, prune orphans, search the lake
- **duck**: query every corpus through one DuckLake
- **converter**: harbor 0.23.0 and litellm v1.102.0; price every Claude Code step
- human-authored turns only, deterministic session outcomes, cut the trajectory and structural pipelines (#18)
- images by reference, typed tool outcomes, subagent links (#16)
- session_events artifact, NULL-not-$0 pricing, reported cost, honest loss gaps (#15)
- **corpus**: keep every session, archive raw sources, re-convert on schema change (#17)
- Codex CLI transcript support end to end (#5)
- **hooks**: refuse any push of a local-only/* ref
- atif-sql — ATIF-native analytics over Claude Code agent trajectories

### Fix

- **converter**: guard every string-set membership test on transcript fields
- **converter**: reject non-string uuids and payload types instead of crashing
- **security**: render the OpenVEX suppressions beside the docs site lockfile too
- **docs**: resolve relative .md links, publish the favicon and serve the root twin at index.md
- **converter**: store the bytes of every Codex tool output image the port names
- **converter**: hold parity with harbor 0.24.0's converters (#41)
- **analyze**: re-read sessions that moved, read ahead only lake rows, survive a rebuild
- **query**: count reclaimable page cache as cgroup headroom
- **converter**: keep agent.extra lists in first-seen order
- **duck**: create the lake writer lock owner-only
- **duck**: merge and rewrite lake files on one thread
- **converter**: is_error and exit_code for Codex exec scripts
- **converter**: archive a parsed sidecar through the verifying read only
- **refresh**: hard per-lane memory cap for the cron lanes (+ two test time bombs) (#14)
- **query**: size registration to the host, private spill dir, no root, no extension installs at query time (#10)
- **sql**: bind paths as parameters, validate session ids at the boundary, prove constant-only SQL text (#8)
- **ci**: stop caching the scanner toolchain
- **ci**: lock the node toolchain so a --locked install can resolve it

### Refactor

- **converter**: vendor the ATIF models and price data; harbor and litellm become dev-only (#19)
- **converter**: own the ATIF conversion; harbor becomes a public-API dependency (#6)
- publish one bundled distribution instead of seven

### Perf

- **converter**: read each session once for the converter and the audit (#9)
- 4.0x on the five-task panel via a certified frontier climb (#7)
