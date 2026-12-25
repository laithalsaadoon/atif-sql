## v0.13.0 (2026-12-25)

### BREAKING CHANGE

- the wheel requires the `atif` SDK at one exact release,
`atif[pydantic]==2.0.0`, where 0.12.0 required no `atif`. `uv tool install
atif-sql` gives atif-sql an environment of its own and is unaffected. An
environment that holds atif-sql as a library, or for its `atif.adapters`
entry points, beside a package that needs another `atif` release does not
resolve. CONTRIBUTING.md, under "What the exact pin costs, and who pays",
says how to hold both.
- a session converted again keeps its step numbers except
in two input shapes, which lose one number and no text or call. A Codex
message that is not the assistant's, written between a call and that
call's output: the call is under its response's step, so
`tool_calls.step_id` and `tool_results.step_id` read that step's number,
and no step states the number 0.12.0 gave the call's own step. Two
Claude Code assistant records with no `message.id` that continue from
one record: the step-level relations read both under the first one's
number, their texts joined by a blank line. Claude Code writes a
`message.id`, and with one each record keeps its number.
- 0.12.0 has a built-in rule for one audit prompt and
ignores ATIF_SQL_AUTHOR_PREFIX_RULES. After the upgrade, with the
variable unset, a session that such a prompt opens is a `one_shot_job`:
`find`, `sessions` and `search` list it by default and `analyze` reads
it as a job. Set the variable to the opening of your own audit prompt
before upgrading, in the crontab and the shell, for example
ATIF_SQL_AUTHOR_PREFIX_RULES='[["audit_prompt", "Audit the turn below"]]',
and those sessions keep the kind `turn_audit`.
- no built-in rule assigns the `audit_prompt` author class. A
store that relied on it sets ATIF_SQL_AUTHOR_PREFIX_RULES to name its own
prefix.
- no built-in rule gives `audit_prompt` any more, so with
the variable unset no session is a `turn_audit`. An installation whose
audit hook opens its prompt with a fixed sentence sets
ATIF_SQL_AUTHOR_PREFIX_RULES='[["audit_prompt", "<that opening>"]]'
wherever it runs atif-sql (the shell and the crontab), and its sessions
keep the kinds they had.
- the corpus stores `trajectory.atif.jsonl.zst` in place of
`trajectory.json.zst`, CONVERTER_SCHEMA_VERSION is 21 and the lake schema
version is 2, so every session converts again and the lake rebuilds on the
next `materialize`. ATIF v1 is available on demand with `export --to atif-v1`.
- a converted session's stored document is
`trajectory.atif.jsonl.zst`. `status` no longer reports `query path`,
`columnar_sessions` or `json_sessions`, and `examples --requires lake` is
gone: the spine views hold rows on both read paths. For a session converted
again, a tool result's `content` no longer ends in `[stdout]`, `[metadata]`
and `[error]` blocks, a compaction and an API error are `system` steps, a
call the log holds no result for has no `tool_results` row, a record with no
timestamp reads as the epoch, `steps.source_uuids` lists the step's own
records and not its tool results', and `sessions.trajectory_path` names
`trajectory.atif.jsonl`.
- the lake's schema version is 2. A lake an earlier release
wrote is stale: the next `materialize` rebuilds it from the corpus, as
`lake rebuild` does, and `query` reads the per-session files until then.
No corpus file changes.
- on the bedrock host a Claude call goes to
<bedrock-runtime endpoint>/anthropic/v1/messages. An endpoint the AWS
configuration names in place of the public one (AWS_ENDPOINT_URL_BEDROCK_RUNTIME,
a VPC endpoint's policy, a gateway) has to serve that path. The AWS user
guide names no IAM action for the route; the calls made while building this
ran under a role with broad Bedrock access.
- the model behind two sizes and the default reviewer are
the 5.6 models. With no model setting, review calls claude-sonnet-5-6 on
the bedrock and anthropic hosts, and with ATIF_SQL_LLM_FAMILY=anthropic the
perceived stage calls claude-opus-5-6. On Amazon Bedrock the account needs
access to those models, and for claude-opus-5-6 the aws_review data
retention mode or an approval for zero data retention; on the anthropic
host claude-opus-5-6 needs 30-day retention or that approval too.
ATIF_SQL_LLM_MODEL_REVIEW=claude-sonnet-5-5 and
ATIF_SQL_LLM_MODEL_PERCEIVED=claude-opus-5-5 name the 5.5 models.

### Feat

- **duck**: take the audit prompt's opening from ATIF_SQL_AUTHOR_PREFIX_RULES
- read, write and store ATIF v2 (#160)
- **conformance**: verify Codex 0.180.0 and record a rollout whose images are stored elsewhere
- **converter**: name the images a Codex rollout keeps outside it
- **conformance**: classify two Codex usage shapes and show four more shapes in the fixtures
- **cli**: `status` counts the sessions still stored as an ATIF v1 trajectory
- **corpus**: record the atif SDK release each session is stored with
- **converter**: keep a Codex step's own record time when its start is restated
- store each session as its ATIF v2 document and read it through one loader
- **duck**: read the converter's extension members in the compatibility relations
- **converter**: give a shell command's overlay the working directory of the environment it names
- **conformance**: hold the ATIF v2 emitters to the official atif adapters
- **conformance**: watch the atif SDK on PyPI as a fourth upstream
- **converter**: type the calls the SDK's table leaves untyped, with the lake's rule table
- **converter**: map a Codex rollout to ATIF v2 events
- **converter**: map a Claude Code session to ATIF v2 events
- **converter**: add the shared half of the ATIF v2 output and register two SDK adapters
- **cli**: ingest ATIF documents from any producer
- **duck**: make the ATIF v2 spine the lake's base tables
- **duck**: load any ATIF document into spine rows with nothing dropped
- **duck**: vendor ATIF v2's warehouse projection and generate its DuckDB DDL
- **models**: call Claude on Amazon Bedrock through bedrock-runtime's Messages API route
- **models**: make Claude Sonnet 5.6 and Opus 5.6 the medium and large Claude models
- **cli**: have the guide say when to look, and where stories and findings are read

### Fix

- **deps**: take domutils 4.1.2 and parse5 8.1.1 in the docs site (#164)
- refuse malformed author rules as a usage error, and close two fuzz blind spots (#179)
- **converter**: state a reasoning count on every record with no message.id
- **converter**: fix three defects that two stricter fuzz checks find
- **converter**: number a Claude Code response whose message.id is not a string
- **duck**: rebuild a text index whose kinds a built-in audit rule gave
- **duck**: refuse author prefix rules that are not JSON as a usage error
- keep fixtures synthetic, and take the audit prompt's opening from a setting (#177)
- keep every step with text or a call in the step-level relations, and read past one unreadable document (#175)
- **converter**: number a Claude Code result with no call by its call
- **converter**: note the step keys of every event of a Claude Code response
- **converter**: give a script's call its script's number when the script's output states it
- **duck**: stop on an unread document only where the lake holds its rows
- **converter**: give a Codex rollout that names itself as its parent no parent
- **converter**: number a step by the records the consolidator made it of
- **converter**: pair a Codex token_count that matches no record with the oldest waiting one
- **converter**: keep the step of a Codex response whose usage record is written twice
- **conformance**: read a part's text and tokens in its step, as the loader does
- **duck**: keep a session's lake rows when its stored document cannot be read
- **duck**: read a step written as several steps as one step
- **converter**: a Claude Code type that is not a string is no set key
- **converter**: pair a Codex token_count with its own usage record
- **conformance**: accept the user steps of a command a person ran, as the emitter's decision
- **conformance**: list the records a Codex compaction and error become a step from as converted
- **cli**: `export` refuses a stored document whose file is cut short
- **conformance**: the backward-clock entry says the record's own time is kept
- **converter**: keep the record's time on a step an output with no call opens
- **converter,conformance**: tell a Codex harness fragment the way the Codex source does
- **conformance**: verify Claude Code 2.1.357
- **conformance**: mark U+0085 as a line boundary, and show the Codex adapter dropping such a record
- **conformance**: accept a difference only when this side's value is the one the log states
- **conformance**: compare a session the emitter calls empty with the official output
- **cli**: `export --to atif-events` says when the events are not the stored document's
- **cli**: `read --uuid` finds the step for a record that repeats a tool result
- **cli**: a stored session a read without the lake cannot stage is named, with exit 65
- **conformance**: point the shapes rows at the v2 emitters and report a v1 use case that raises
- **cli**: the ATIF v1 export keeps which calls failed and names each loss
- **converter**: the SDK adapters write the stored document and fail in one line
- **converter**: let a Codex token_count end a response that no usage record ends
- **converter**: give two Codex helpers and three tests the types the checkers ask for
- **converter**: mark the steps a Codex fork copied from its parent thread
- **converter**: make a step of each Codex compaction, whichever record holds it
- **converter**: let a second output fail a Codex call
- **converter**: close a Codex script left unanswered when its turn ends
- **converter**: stop reading a cost from a Codex token_count
- **converter**: add Codex reasoning tokens a usage block counts outside its output
- **converter**: let a Codex token_count end no call once usage records exist
- **converter**: count a Codex token_count that follows no modeled item
- **converter**: end a Codex model call at a user or system step and at a tool output
- **converter**: call a Codex user message the harness's only for the elements Codex writes
- **converter**: keep Codex text holding a non-finite number as text
- **converter,duck**: keep a step's number and key when its session is converted again
- **converter**: make one trajectory of each inline sidechain that names no agent
- **converter**: write a document as strict JSON whatever a record holds
- **ingest**: read a stored document's records at line feeds only
- **ingest**: report a failed lake write first, and count the sessions the lake took
- **duck**: refuse a stored document that is cut short, and read one of several frames
- **duck**: read a subagent's depth and parent agent from lineage
- **duck**: do not count a copied step twice when the copy states no cost
- **duck**: make a step's key unique in its corpus and a session's keys injective
- **ingest**: take turns on a corpus lock so two runs keep each other's sessions
- **duck**: join a call to its result inside its session
- **conformance**: classify the overlay atif-sql gives an untyped call
- **conformance**: report a release with no adapters as not run
- **conformance**: name a step by any inherited record stamped at its start
- **converter**: keep the Codex emitter to its own errors on records of any shape
- **converter**: write a blob digest and a line separator the way a reader takes them
- **duck**: read back a v1 cached-token count the SDK's upgrade set aside
- **cli**: have ingest write sessions as it reads, so a large batch does not grow in memory
- **duck**: turn a dead staging worker into a lake error that names its batch
- **duck**: log the events file a staging worker wrote
- **cli**: bound what ingest reads, read zstd input, and survive a session it cannot store
- **conformance**: report a session the lake's writers refused as a failed load
- **cli**: keep a list of ingested sessions owed to the lake, and write them next time
- **duck,cli**: leave a session that cannot be loaded out of the lake, and say so
- **duck**: keep what a document's meta record carries, and compare it in the no-drop test
- **duck**: type a plan only when it is a list, and keep a numeric task id
- **duck**: scope the code-mode exec rule to Codex trajectories
- **duck**: read an action's error as a failed result, and keep a data part's payload
- **duck**: sum a native session's cost over its trajectories
- **duck**: tell a subagent's steps by lineage, not by depth
- **duck**: key a call and a step across the session, not inside one trajectory
- **duck**: count a copied step once in the step-level views
- **conformance**: say the lake reads ATIF v2 and the converters write v1, after harbor 0.31.0
- **site**: take table padding out of the llms bundles, and put the small bundle's ceiling back
- **converter**: price the Amazon Bedrock profile ids of Claude Opus 5.6 and Sonnet 5.6
- **models**: sign Bedrock Claude calls with frozen credentials, and say where they go
- **duck**: leave a synthetic-model step out of cost_estimate's unpriced_steps
- **duck**: price Claude Fable 5.2 and six more models the converter prices in cost_estimate
- **deps**: take domutils 4.1.2 and parse5 8.1.1 in the docs site
- **converter**: verify harbor 0.31.0 and report the ATIF v2 it writes
- **conformance**: verify Codex 0.179.0
- **converter**: conform to Claude Code 2.1.354 and price the two models it defaults to
- **cli**: have the guide say what a missing story or finding can mean, and teach a range read

### Refactor

- **converter**: read untyped JSON through two typed helpers

### Perf

- **duck**: pause the cyclic garbage collector while a session is staged
- **converter**: build a session's documents without the passes that change nothing
- **converter**: name repeated Codex call ids without rescanning
- **duck**: stage a stored document without copying it whole
- **duck**: hold less of a session while it is staged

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
