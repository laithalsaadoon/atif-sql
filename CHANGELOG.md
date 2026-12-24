## v0.12.0 (2026-12-15)

### BREAKING CHANGE

- the sizes are small, medium, large and xlarge, and the model
behind a size changes. With no model setting, an install on Amazon Bedrock in
the default openai family calls gpt-6-luna for classify, friction and narrate
(unchanged), gpt-6.2-sol for perceived (was gpt-6.1-sol), gpt-6.3-astra for
conflicts (was gpt-6-astra) and claude-sonnet-5-5 for review (unchanged); with
ATIF_SQL_LLM_FAMILY=anthropic it calls claude-opus-5-5 for perceived (was
claude-sonnet-5-5) and claude-fable-5-2 for conflicts (was claude-opus-5-5).
ATIF_SQL_LLM_MODEL_PERCEIVED and ATIF_SQL_LLM_MODEL_CONFLICTS name another
model, the earlier ones included. On Amazon Bedrock the GPT stages call the
OpenAI Responses API on bedrock-runtime, where they called InvokeModel; the
Amazon Bedrock user guide says that route checks bedrock:InvokeModel on the
account's default project as well as on the model, so an IAM policy scoped to
inference-profile and foundation-model ARNs has to add
arn:aws:bedrock:<region>:<account>:project/default, and a policy with
"Resource": "*" needs no change. With ATIF_SQL_LANCE_URI set and
ATIF_SQL_EMBED_PROVIDER unset, a store whose recorded model no provider
recognizes is undecided: embed and search exit 78 and name the model until
ATIF_SQL_EMBED_PROVIDER says which provider wrote the store. Python callers of
atif_models: OpenAiBedrockProvider, AnthropicBedrockProvider,
to_openai_strict, REGISTRY, NAMED_MODELS, RUNNABLE_FAMILIES and
ModelSpec.supports_strict_json are removed; build a provider with
build_structured_provider and read models through MODELS, SIZE_ALIASES and
resolve_model.

### Feat

- choose the model host, and add hosted embedding providers (#145)

## v0.11.0 (2026-12-13)

### BREAKING CHANGE

- `atif-sql[local]` installs ONNX Runtime in place of PyTorch,
and with ATIF_SQL_EMBED_PROVIDER unset a corpus with no Cohere store embeds
and searches with the local provider, where it used Cohere on Bedrock. A
machine that embedded locally on 0.10.0 or older keeps its store, which
selects the fp32 variant by itself, and has to: install the extra again
(`uv tool install --force 'atif-sql[local]'`, no --torch-backend); allow one
run online, because the first embed or search downloads the 1,117 MB fp32
files and exits 70 under HF_HUB_OFFLINE=1 until they are on disk (the
PyTorch checkpoint in the Hugging Face cache is not reused); and unset
ATIF_SQL_GEMMA_MODEL_ID and ATIF_SQL_GEMMA_REVISION, which name the ONNX
repository and its commit. ATIF_SQL_GEMMA_DEVICE=mps is accepted and runs on
the CPU. A machine that relied on the unset default to embed on Bedrock sets
ATIF_SQL_EMBED_PROVIDER=cohere.

### Feat

- **conformance**: record a Codex turn as the release's default model
- **cli**: add --mode hybrid to search, and a variable for the default mode
- add hybrid_search, the lexical and the dense ranking fused by rank
- **duck**: add the rule that fuses the lexical and the dense ranking
- **cli**: rank with search by default, and keep and report the text index
- add search_text, a ranked search macro, and gate what query reaches in Lance
- **duck**: build the text index in the lake and keep it current
- **duck**: add the passage rule and state of a text index
- **embed**: run EmbeddingGemma 2 on ONNX Runtime and pick the provider from the corpus's stores
- **cli**: add guide, which prints the guide a coding agent follows

### Fix

- **converter**: name Claude Code's model-call record file in the loss report, and verify 2.1.346
- **conformance**: verify Codex 0.177.4
- **converter**: price gpt-6.3-astra, the default model of Codex 0.177.3 and later
- **cli**: list exit 64 in status --help, and correct five help rows
- **cli**: name the variable for every refused setting, and never print its value
- **cli**: name the free preview and the cost in every hint that points at a paid run
- **cli**: render every --help page whole, with a line of help for each flag
- **cli**: say in cron install's output which lanes call a paid model
- **cli**: exit 64 with one line on an invalid setting
- **cli**: keep spawned lake workers' debug lines off standard error
- **site**: declare the summary card, and raise the live crawl's page floor to 20
- **site**: remove the directory a pruned page leaves empty
- **site**: keep the agent page's link to the CLI reference on the site

### Perf

- **duck**: place a search_text snippet for the returned steps only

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
- faster conversion and materialize: a process pool, pricing without litellm, typed columnar artifacts (#7)
