# Conforming to a new Claude Code, Codex, or ATIF release

atif-sql sits between three things other projects define and change without telling this
repository: the session files Claude Code writes, the rollouts Codex writes, and ATIF (the
spec, the models and validator this repository vendors from harbor, and the `atif` SDK,
whose own `claude-code` and `codex` adapters are what harbor writes ATIF v2 with).

```text
Claude Code session --+
                      +--> ATIF <-- atif-sql (the lake, the views, the SQL engine)
Codex rollout --------+
```

Conformance is this repository's ability to show that the chain still holds end to end, and
when it does not, to say at which point and which file to edit. `mise run conformance` is the
development tool that does it. This page is the runbook for the day one of the three moves:
run the task, read the report, make the fix it names, move the pin.

The tool lives in `conformance/`. No wheel carries it and no `atif-sql` command reaches it.
`CONTRIBUTING.md` ("Conformance") describes its parts; `AGENTS.md` ("Conformance") has the
allowlist's layout. `.claude/agents/conformance.md` defines the agent that works this runbook
and reviews a change to the chain against it.

## What is checked at each point

Every check reports one row: the point, the upstream version tested, the check, a status,
the evidence, and where to fix it. A status is `pass`, `drift` (something in this repository
has to change), or `not-run` (the check did not look, and says why). A check that could not
look is never a pass.

| Point | Leg | Check | Drift means |
| --- | --- | --- | --- |
| `claude-code`, `codex` | `shapes` | `read-sessions` | never drift; `not-run` when a session file could not be read, when a line written in full is not a JSON object, or when the sidecar of a subagent is not one |
| | | `record-types` | a record type the allowlist does not list |
| | | `subtypes` | a system subtype, attachment type, response item, event or item type it does not list, or a kind of author on a Claude Code user record (`origin.kind`) it does not list |
| | | `content-blocks` | a content block type it does not list, or a message content that is no longer text or a list of blocks |
| | | `keys` | a key the allowlist does not list: on a record or payload type, in an object below it that the conversion reads (a message, a token count), on a content block, or in the sidecar of a subagent |
| | | `side-files` | Claude Code only: a file under a session's side directory whose form (the first directory, `*`, the suffix) the allowlist's `side_files` section does not list |
| | | `cli-version` | sessions from a CLI newer than the allowlist's `verified_through` |
| | `convert` | `convert` | the converter raised on a session |
| | | `validate` | the validator of the official `atif` SDK, run as `atif validate --strict` runs it, rejects a document the converter wrote |
| | | `price` | a model that used tokens has no price, or a step that used tokens names no model |
| | | `values` | the documents do not carry what the sessions held: a kind of value (answer text, prompt text, a model, token counts, tool names, tool results, step times) is missing from the whole set, a recorded session lacks a value its scenario scripted, or a Codex sub-agent rollout's trajectory holds its parent's turns or lacks its own |
| | `oracle` | `oracle-emit` | this repository's ATIF v2 emitter raised on a session (one it calls empty is skipped here and compared in the rows below when the official adapter writes steps for it) |
| | | `oracle-adapter` | the official adapter refuses a file, and no entry of `conformance/oracle_differences.json` accepts that; `not-run` when the `atif` release could not be reached |
| | | `oracle-trajectories` | the two outputs differ in which trajectories a session has, or in a trajectory's `parent_reason`, its parent trajectory or the action that spawned it, and no entry accepts the difference |
| | | `oracle-steps` | a step only one output holds, or holds more often, or holds under another `source` or in another trajectory, or a step both hold that starts at another time, and no entry accepts it; a session this repository's emitter calls empty and the official adapter writes steps for |
| | | `oracle-actions` | an action (by `action_id`) only one output holds, or holds more often, or holds under another tool name or in another trajectory, and no entry accepts it |
| | | `oracle-action-fields` | for an action both hold under one name: another kind of canonical overlay, or an exit code, an approval or `errored` that only one states, and no entry accepts it |
| | | `oracle-tokens` | for a step both hold: one of the four token counts differs, or only one states a cost or a response id, and no entry accepts it; an entry accepts a count or a response id of this repository's only when it is the one the step's own records state |
| | | `oracle-compaction` | one compaction is not one compaction step in both outputs, and no entry accepts it |
| | | `oracle-strict` | the SDK's validator has a finding at WARNING or above: any about this repository's document, or one about the official adapter's that no entry accepts |
| | | `oracle-classification` | over the fixtures, a matcher of `conformance/oracle_differences.json` matched no difference (the entry is stale, or no fixture shows it), or the file is not in the form its reader takes |
| `atif` | `atif` | `upstream-release` | never drift; `not-run` when harbor could not be installed |
| | | `vendored-models` | a vendored model or validator file differs from that harbor release, or the files match and the recorded release is older |
| | | `json-schema` | the `Trajectory` JSON Schema differs from upstream's |
| | | `spec-version` | upstream accepts or writes an ATIF version the vendored models do not, rejects the version a converter stamps, writes an ATIF major version nobody here has read, or no longer writes the converters' major version |
| | | `validate-output` | upstream's validator rejects what the converter writes |
| `engine` | `engine` | `materialize` | a session that converts is not in the corpus, or is stored differently from the converter's output |
| | | `lake` | the lake did not load, or `lake verify` finds a difference |
| | | `views-bind` | a catalog view or macro does not bind, or its columns differ from the catalog |
| | | `examples` | a derived example query fails; `not-run` when one returns no row over the Claude Code fixtures, which hold what every view reads |
| | | `invariants` | a trajectory and its rows disagree: on the counts of steps, tool calls and tool results, on the token sums, on the value of a message, model name, tool name, call id or text result (compared as digests), or on the agent, version, model or cost |
| | | `reference-load` | a trajectory written by harbor's own models, with no transcript behind it, does not load |
| | | `reference-query` | it loads, and a view, macro, example, or fact fails over it |

Which leg answers which question:

| Question | Leg | What it runs |
| --- | --- | --- |
| Does the allowlist list everything the CLI writes? | `shapes` | the tool's own scan of the session files |
| Does the conversion the corpus gets still work, and does it keep the values? | `convert` | the ATIF v2 use cases `materialize` calls |
| Is the ATIF v2 this repository writes what the official adapters write, and where it is not, why? | `oracle` | the ATIF v2 emitters (`emit_claude_code_v2`, `emit_codex_v2`) and the `atif` SDK's own adapters, on the same sessions |
| Are the vendored ATIF v1 models and validator still harbor's, and does harbor's validator accept what the ATIF v1 use cases write? | `atif` | a harbor release in a throwaway environment |
| Do the corpus, the lake and the views take it? | `engine` | `materialize`, `lake rebuild`, every view and example |

The corpus stores what the ATIF v2 emitters write, so the `convert` and `engine` legs run
them the way `materialize` does, and the `oracle` leg holds the same output to the official
adapters. The `atif` leg is the one that still runs the ATIF v1 use cases: they stay in the
package, and no corpus holds what they write.

Sessions come from three sources, and each row says which one it ran over:

- `fixtures`: synthetic sessions committed under `conformance/fixtures/`. Always available;
  the only source a pull request uses.
- `local`: a directory of real sessions read in place, by default your own
  `~/.claude/projects` and `~/.codex/sessions` when they exist (`--claude-dir`, `--codex-dir`,
  and `--newest N` for how many of the newest it takes, 20 by default). A default directory
  that does not exist leaves no row, unless you asked for the source by name
  (`--source local`): then it is a `not-run` row.
- `live`: fresh sessions, recorded by driving the installed `claude` and `codex` through
  scripted scenarios (a text turn, a tool call, a failing tool, thinking or reasoning,
  compaction, for Claude Code a sub-agent, a tool result too large to keep in the
  transcript, a session started as a named agent, a prompt that carries the keyword
  `ultrathink` and a file written, for Codex a second turn that resumes the session and
  a prompt with an image under the feature that keeps images outside the rollout, and
  for both a turn with no model configured) in a throwaway configuration directory. The
  CLI talks to a stand-in for its model endpoint on `127.0.0.1` that replays scripted
  responses, so the real CLI writes a real session file at its real version with no model
  call and no credential. Because the stand-in scripted every answer, the tool knows what
  each recorded session must hold, and the `values` row asks the converted trajectory for
  it: each prompt and answer, the reasoning, each tool call with its arguments and its
  result, the model, and the token counts the stand-in reported.

## 1. Run the task

Each task prints a Markdown report and exits 0 (every row passed), 1 (drift), or 3 (no drift,
and something could not run). Arguments after the task name go to the tool;
`uv run python conformance/run.py --help` lists them. A run that checks nothing never exits
0: a selection that leaves no leg or no source (`--offline` with a leg that needs the
network, or with only the `live` or `local` source) is a usage error, exit 2, and a leg that
no session reached is a `not-run` row.

| Your goal | Run | Needs |
| --- | --- | --- |
| Check a Claude Code release | `mise run conformance:claude-code` | `claude` on `PATH`, or `--claude-bin` |
| Check a Codex release | `mise run conformance:codex` | `codex` and `node` on `PATH`, or `--codex-bin` |
| Check a harbor release | `mise run conformance:atif` then `mise run conformance:engine --harbor-version X` | `uv` and the network |
| Check an `atif` SDK release | `mise run conformance:oracle --atif-version X` | `uv` and the network; without the flag, nothing beyond the dev environment |
| Check the engine after changing a view | `mise run conformance:engine` | nothing beyond the dev environment |
| Check everything at once | `mise run conformance` | all of the above |
| See which releases are newer than the pins | `mise run conformance:upstream` | the network |

To test one release without touching your own install, put it in a throwaway prefix and
name the binary and the version it must report:

```bash
npm install --prefix /tmp/cc @anthropic-ai/claude-code@X
mise run conformance:claude-code --source live \
  --claude-bin /tmp/cc/node_modules/.bin/claude --claude-code-version X

npm install --prefix /tmp/cx @openai/codex@X
mise run conformance:codex --source live \
  --codex-bin /tmp/cx/node_modules/.bin/codex --codex-version X

mise run conformance:atif --harbor-version X
mise run conformance:engine --harbor-version X

mise run conformance:oracle --atif-version X
```

A live recording takes a few seconds per agent. The ATIF leg builds a throwaway environment
that holds the harbor release (`uv run --isolated`), so nothing is installed into the
workspace and `uv.lock` does not change. Without `--harbor-version` it takes the newest
release `uv` resolves.

The oracle leg asks one `atif` SDK release: the one `--atif-version` names, else the `atif`
pin. When that is the release `uv.lock` pins, the SDK installed in the dev environment
answers and the leg needs no network, which is how `mise run conformance:offline` and a pull
request run it. Any other release is built in a throwaway environment
(`uv run --isolated --no-project --with 'atif[pydantic]==X'`), and the workspace and
`uv.lock` stay as they are. An offline run never builds one: it uses the installed SDK and
its rows say so, and asked by version for another release it is `not-run`.

Useful flags: `--workdir DIR` keeps the recordings, the stand-in's request log, the
converted trajectories, and the temporary corpora and lakes for inspection; `--json-out FILE`
and `--markdown-out FILE` write the report to files; `--source`, `--agent` and `--leg`
narrow a run.

What a run reads and writes: it reads session files in place and writes only under its
working directory, never under a session directory, the repository, `~/.atif-sql`,
`~/.claude` or `~/.codex`. Evidence lines hold names, counts, digests and paths, never a
value from a session. An error message is the one thing that can quote a value: the
converter, the validator and DuckDB each say what they failed on. Over the fixtures and a
recording that value is synthetic and the message is printed. Over the `local` source the
report gives the error's type and withholds its message, and the shipped packages' loggers
are silenced meanwhile; `--quote-errors` prints the messages when you need them, in a report
you then keep to yourself. A validator's message is withheld the same way, since it names
the value it refused. An oracle row describes a difference by its field and a few words from
a closed vocabulary; the id of the record it sits on is printed over the fixtures and
recordings, and left out over the `local` source.

## 2. Read the report

The report opens with the verdict and a table per point (versions tested, rows passed,
drifted, not run), then lists the sessions each source delivered. `## Drift: N to fix` is the
work list: each numbered row has its evidence and a `Fix here:` list of files, with the
symbol or allowlist section to edit where the tool knows it. `## Not run` gives each
reason. `## Passed` is a table.

Work from the top. Fix the first drift row at the file it names, run the task again, and
repeat until the report lists no drift. Rows often fall together: one new record type can
also be a `validate` or an `invariants` row further down the chain.

## 3. Make the fix

There are four kinds: one per moving part, and one for a difference from the official
adapters.

### A new record type, subtype, block type or key (points `claude-code` and `codex`)

The CLI writes something the allowlist, `conformance/known_shapes.json`, does not list.

- **`record-types`**: add the member to `RecordType` (`atif_converter.domain.fidelity`) or
  `CodexRecordType` (`domain.codex_fidelity`), decide whether the converter converts,
  captures or drops it, and list it in the matching section of the allowlist with that
  disposition. `AGENTS.md` ("Conformance") has the steps. Naming a record type changes the
  loss report, so it needs a converter schema version bump.
- **`subtypes`** and **`content-blocks`**: the same without an enum member. The row names the
  allowlist section and the set in the converter that decides the disposition. A new
  `origin_kinds` name is a kind of author Claude Code has started to write on user records:
  until `ORIGIN_AUTHOR_RULES` (`atif_duck.domain.authorship`, and its twin in
  `atif_analytics.domain.authorship`) names it, every step of that origin counts as
  machine-written, so read a real record of that kind and decide whether a person wrote it.
- **`keys`**: read what the key carries in a real session, decide whether the conversion
  should read it, then add it to the key list the row names. A new key the converter should
  read is conversion work; one it can ignore is one line in the allowlist. The key lists go
  below a record's first level where the conversion reads: `nested_keys` (scopes are paths
  such as `assistant.message` or `event_msg/token_count.info.last_token_usage`),
  `content_block_keys` (by block type) and `sidecar_keys` (`agent-*.meta.json`). A new key
  there, beside a `price` or `values` row over the same sessions, is a rename: the member
  the conversion reads is gone and this is its new name. A row that says a scope "is not an
  object", or a `content-blocks` row naming `(not text or a list of blocks)`, is a value
  that changed kind, and is fixed in the conversion, not in the allowlist.
  `toolResultParts` is a key the conversion ignores. Claude Code 2.1.352 and later write it
  on the user record that carries an `Agent` call's result (a recording of 2.1.351 lacks
  it and one of 2.1.352 holds it; no release note names it): a list of objects with a `kind`
  (`note`, `wording`, `report`, `other` in a recording) and a `length`, which say how the
  result's one text divides into the sub-agent's report and the harness's wording around
  it. The lengths add up to the text's length. The text itself and `toolUseResult` are
  where they were, and the trajectory already holds the report alone under the step's
  `extra.tool_result_metadata`, so the key is listed and not read.
  `toolResultWriteKind` is another. Claude Code 2.1.352 and later write it on the user
  record that carries a `Write` call's result (recordings of 2.1.351 lack it and those of
  2.1.352 to 2.1.358 hold it; no release note names it): `create` for a file the call
  made and `update` for one it replaced, the same word as `toolUseResult.type` of that
  record, which is where it was and which the trajectory keeps under the result's
  `extra.tool_result_metadata.tool_use_result`. The `write-file` scenario
  records it. No scenario called `Write` before, so no recording held the key and it was
  first met in a `local` session.
  `images` is a key of a Codex rollout line, beside `type` and `payload`, and the
  conversion counts its entries. Codex 0.180.0 writes it under the `rollout_image_blobs`
  feature (under development and off by default at that release; read in
  `codex-rs/rollout/src/image_envelope.rs` at `rust-v0.180.0` and in a recording): a list
  with one object per image the release kept in its image store, each a `pointer` to the
  member the image was in, a `digest`, a `prefix` and, where known, `dimensions`. The
  member itself holds a stand-in picture. The key is listed for `response_item`,
  `event_msg` and `compacted`, the three record types the writer looks for images in; a
  recording holds it on `response_item`, and the other two were read off the source. The
  entries' keys are listed under the nested scope `line.images[]`, the one scope that
  starts at the line and not at a payload. "A new on-disk form" below says what the
  trajectory loses.
- **`convert`** and **`validate`**: the converter raised, or wrote a document the validator of
  the official `atif` SDK rejects. The row names the session and the agent's emitter under
  `atif_converter/domain/v2/`.
- **`price`**: a model has no price. Refresh the price table with
  `scripts/update_prices.py`; never edit the JSON by hand. Over `live` sessions the
  model is usually the release's new default: each agent's default-model scenario
  (`07-default-model` for Codex, `10-default-model` for Claude Code) runs with no
  model configured, so the session names the model that release picks (every other scenario
  runs as a model the recorder names, which the table holds). From Codex 0.177.3 that
  default is `gpt-6.3-astra`, for everyone who configures no model. From Claude Code
  2.1.354 it is `claude-opus-5-6` for a session that reaches the Claude API with an API
  key, which is what a recording is, and recordings of 2.1.355 to 2.1.358 name the same
  model; the 2.1.354 notes make Opus 5.6 and Sonnet 5.6
  (`claude-sonnet-5-6`) the default Opus and Sonnet "on most plans and providers", and
  name the exceptions (Enterprise plans until an admin allows them, the Claude apps
  gateway, some Amazon Bedrock regions). Both are priced from overrides. When no litellm
  release prices the model yet, check its rates on the vendor's pricing page and add it to
  `OVERRIDES` in the script with that source (a bare Claude id also needs its row in
  `DEFAULT_PRICING`; see "Prices are vendored data" in `CONTRIBUTING.md`). A step priced
  from an override carries
  `metrics.extra.cost_source`, and the parity oracle expects that label on it and on the
  session total (`tests/test_codex_override_pricing.py` in atif-converter). When the row
  says steps used tokens and name no model, no price is missing: the conversion lost the
  model, and the row names the conversion module and the member each agent's sessions carry
  it in.
- **`values`**: the conversion ran, the validator accepted the result, and something the
  session held is not in the trajectory. "No agent step names a model, in N of them" means
  the whole set lost that kind of value, which is what reading a renamed member looks like;
  the `keys` row of the same sessions usually names the new member. Over `live` sessions a
  line names the scenario and the scripted value that is missing ("scenario tool-call: the
  result of tool call 1 (`Read`) is not marked failed"). Fix the conversion, or the scenario
  file the row lists when the CLI now stores that answer differently and the trajectory is
  right. The row prints counts and scenario names, never the text.
  A line that counts "user and system step(s)" against a rollout's own records is a Codex
  sub-agent rollout: it opens with a copy of its parent's turns, its `session_meta` says at
  which ordinal its own history starts (`subagent_history_start_ordinal`), and the tool
  read that boundary itself. More steps than the rollout's own prompts means the parent's
  turns were converted again; fewer means the cut took some of the sub-agent's own. The
  cut is `inherited_record_flags` in `domain/codex_fidelity.py`.
  A line that counts "image(s) kept in Codex's image store" is a rollout whose lines list
  images under `images`: the tool counted the entries with its own reader, and the
  trajectory's `stored_image_count`, under the atif-sql extension namespace, says another
  number. The count is `stored_image_count` in the same module.
- **`side-files`**: Claude Code wrote a file under a session's side directory (the
  directory named after the session) that no reader here was taught. Read what a file of
  that form holds, in a recording, then decide. A form the converter should read goes
  through `discover_session_files` or `discover_sidecar_files`
  (`atif_converter.infrastructure.raw_records`) and is listed `converted`. A form it leaves
  to the source archive is listed `dropped`; when it holds something no transcript record
  does, name that as a `FidelityGap` the way `model_call_records_unread` names
  `subagents/model-calls/calls.jsonl.record`. A form the output depends on, read or named,
  is also watched by the corpus (`WATCHED_SIDE_FILE_GLOBS` in
  `atif_corpus.infrastructure.scanner`), and a test holds the three to each other
  (`conformance/tests/test_conformance_side_files.py`). The section lists the forms a
  recording holds, and a passing row names the ones its sessions held: the sub-agent
  scenario writes a transcript and its sidecar, the compaction scenario the model-call
  record, and the large-result scenario a saved tool result (`tool-results/*.txt`, the
  whole output of a tool whose result the transcript keeps as a preview; `analyze --narrate`
  reads it from the source archive). The section has been compared with recordings only.
  Over `local` sessions the row can name a form an older release wrote, or one no scenario
  makes a release write: that is the row at work, no gate runs `local`, and the form is
  listed the same way, after reading what a file of that form holds.
- **`cli-version`**: the last row left on a healthy new release. It is the pin, described
  under step 4.

A drift row over `live` sessions only deserves one more look before you edit the allowlist:
compare with `--source local`. The stand-in sends less than the real API does, so a key can
be missing or null because of the stand-in, and that is fixed in the stand-in
(`conformance/atif_conformance/live_claude/standin.py` or `live_codex/standin.py`).

### A new on-disk form (points `claude-code` and `codex`)

The CLI stores a session somewhere else, under another name, or in another encoding. Codex's
compressed rollout is the example: `rollout-<ts>-<uuid>.jsonl.zst`, the plain file's bytes
as one zstd frame, written by the `local_thread_store_compression` feature (under
development and off by default at 0.177.1) in place of a rollout a week old. No record
changes, so no `shapes` row can see it, and a reader that was not taught the form lists
nothing and fails nowhere. The tool's own scan (`atif_conformance/scan.py`) is taught the
form first, and a fixture stored in it
(`conformance/fixtures/codex/sessions/2026/01/03/`) then makes each untaught reader a row:

- **`read-sessions`** `not-run`: the scan could not decode the file (not zstd, cut short,
  or past its size bound).
- **`convert`**: the converter refuses the file. The readers are
  `atif_converter.infrastructure.raw_records` (`open_transcript_text`) and the suffix
  check in `harbor_adapter.require_transcript_file`.
- **`materialize`**, "reads no session id from its file name": the session converts and
  the corpus's discovery never lists it. Fix `SourceLayout` in
  `atif_corpus/domain/source_layout.py` and the scan in `infrastructure/scanner.py`.

A new file beside a Claude Code session is the other kind of form change, and it has a
row of its own: `side-files`, above. Claude Code 2.1.339 and later write
`subagents/model-calls/calls.jsonl.record` for a session that compacted. The changelog
has no note of it and no record of the main transcript says so, so no row that reads
records can see the file.

Claude Code 2.1.354 and later also save the files a connector offers in a folder named
`connector-downloads` under `~/.claude/projects` (its notes: in the terminal, VS Code and
the desktop app, not with `-p`, and on Team and Enterprise plans once an owner allows file
transfers). It holds no session. The released binary keeps each saved file in a directory
of its own below that folder, so a file there, whatever its suffix, is deeper than a
session file and under no session's side directory: the corpus's discovery, the converter
and this tool's session grouping never take it, and a test holds each of the first and
the last to that (`test_infrastructure.py` in atif-corpus, `test_conformance_sources.py`
here). No recording can make the CLI write one, so where the folder sits (under the root,
or under a project) was not read off a file a release wrote, and the tests plant both.

Codex 0.180.0 can keep a rollout's images outside the rollout, which is a third kind: the
session file is where it was, and part of what it held is in another file. With the
`rollout_image_blobs` feature on (under development and off by default at 0.180.0, and
only for a thread with paginated history: a recording of `codex exec` states
`history_mode: paginated`, and which mode an interactive session gets was not read), an inline
image goes to `rollout-images/images_1.sqlite` under the Codex home, keyed by a digest of
its bytes, the record keeps a small stand-in picture that reads "Image unavailable", and
the line lists the stored image under `images`. The `08-image-store` scenario turns the
feature on and attaches an image, so a recording holds such a line, and its
`lines_must_hold` fails the recording of a release that stops writing one. The converter
does not open the store: it is outside the sessions directory, a rollout says nothing of
where its Codex home is, and Codex itself reads an image there only for the session that
owns it. So the loss is named and not repaired. The loss report says
`codex_images_stored_outside_rollout`, the trajectory's `stored_image_count` (under the
atif-sql extension namespace) is the number of images the rollout's own lines list, and
the `values` row holds that number to the tool's own count. The ATIF v1 use cases, which
the `atif` leg still runs, report neither. What a reader of the lake gets is the
stand-in: the step's image, its blob, and its row in the `images` view are that picture.
The count has no column of its own in the lake, like the other counts the Codex emitter
writes on a trajectory: `atif_trajectories.extensions` holds it, and a query finds such a
session by the gap's name in `loss_reports.gaps_observed`. Whether a release will turn
the feature on by default is not established.

A form change also goes through the `codex_compressed` fuzz target (or a new one), the
fixtures, and the text that names the file: `docs/CONTRACT.md`, the README, and the
`convert` help.

### A difference from the official adapters (leg `oracle`)

The `atif` SDK's `claude-code` and `codex` adapters and this repository's emitters read the
same session and state something else about it. A drift row lists each such difference no
entry of `conformance/oracle_differences.json` accepts, one line per session and kind:

```text
<session>: 2 unclassified difference(s) on `step` (side=ours-only, ours=1, source=user, record=user-meta), at m-1, m-2
```

The check is the row's name, the word in backticks is the field, and the words in
parentheses are the facts: which output holds the thing (`ours` is this repository's,
`theirs` the official adapter's), how often this repository's holds it, which way a count
leans, and the name the tool gives the raw record the difference sits on
(`atif_conformance/oracle/raw.py` lists the names). The ids after `at` are record, action
or trajectory ids of a synthetic session; over `local` sessions they are left out. To see
both outputs, run with `--workdir DIR`: each session's two documents are kept under
`DIR/oracle/<source>/<agent>/<n>/`, as `ours.atif.jsonl` and one `official-<n>.atif.jsonl`
per file the official adapter converted.

Where this repository's output states a value the official output does not, the fact says
whether that value is the one the session's own records state. The tool reads the records
itself and takes nothing from either output:

| Fact | Says |
| --- | --- |
| `ours=logged` on a token count | the count is the one the step's usage block states, read inclusively; `other` when it is not, `unread` when the step's records state no usage the tool can read |
| `ours=logged` on `response_id`, `parent_action_id`, `approval` | the response id a record of the step states; the call the log says spawned the subagent; an approval on a call whose result states a decision. `other` otherwise |
| `condition=usage-exclusive`, `usage-reasoning-outside` on a token count | the step's usage block leaves its cache tokens out of `input_tokens`, or its reasoning tokens out of `output_tokens`: a count smaller than the part it would have to hold, or the block's own `total_tokens`, says so. A block that leaves both out is `usage-exclusive` |
| `log=error`, `no-error`, `unread` on `errored` | what the call's first result says of `is_error`, and for a Codex script whether a call it ran failed or its output says it did |
| `record=copied` | several transcripts hold the record or the call, and this output keeps it once, in the transcript it belongs to; `copied-elsewhere` when it keeps it in another |
| `record=nested` | the rollout holds a completed item of that id, completed while that script was open; any other nested call is `unknown` |
| `record=no-transcript` | a subagent a spawn result names, with no transcript file; `unnamed` when no result names it |
| `record=user-command` | a Claude Code user record, not marked `isMeta`, whose text is the markup the CLI writes for a command a person ran: it opens with one of `<command-name>`, `<command-message>`, `<command-args>`, `<local-command-stdout>` and `<local-command-stderr>` and closes with one (`command_markup` in `raw.py`; a recording of 2.1.357 that types `/compact` holds the first four); any other prompt is `user` |
| `record=message-harness-context` | an unlabeled Codex `role: user` message whose every text block is one whole fragment the Codex harness writes (`harness_fragment` in `raw.py`: the marked fragments of `CODEX_HARNESS_MARKERS`, the internal context, an `<external_*>` element, a hook prompt, and three warnings of earlier releases, each told the way the Codex source at `rust-v0.179.0` tells it; the converter's emitter applies the same rule in `domain/v2/codex.py`); anything else unlabeled is `message-user` |
| `ours=other-than-logged`, `parent=other-than-logged` | a rollout's `parent_reason`, or a parent trajectory, where the log names another |
| `recorded=kept`, `absent`, `other` on `start_time` | whether a step that starts at another time than the official one states its record's own time as `recorded_time` under the step's extension of this repository |

An entry is written for the logged value, so the same difference with a wrong value of this
repository's is a drift row. What has no such fact is compared by presence only: a cost, an
exit code, and the kind of a canonical overlay.

Read the raw record first, then decide which of four things the difference is.

- **This repository's output is wrong.** Fix the map
  (`atif_converter.domain.v2.claude_code` or `domain.v2.codex`) with a test, and list
  nothing. A difference where ours is the wrong side has no class. That includes one where
  the official output states something the log states and ours does not.
- **The official adapter is wrong** (`theirs-wrong`): its output misstates the log, or
  breaks a rule of the format. The entry carries what an upstream issue needs, written so it
  can be pasted into one: `evidence.official` (what the adapter does, in full sentences, and
  the rule it breaks), `evidence.sdk` (each place in the SDK as `atif/<path>.py:<line>` or
  `:<first>-<last>`, read at the release the file's `atif_version` names), and
  `evidence.raw` (what the raw log says, in field names). A finding of the SDK's validator
  about the official document is evidence only when it follows from such a defect: a
  WARNING about a value the adapter copied faithfully from the log is not one.
- **This repository's output carries more** (`ours-carries-more`): the official output is
  right as far as it goes and ours keeps something the log states that it does not write,
  or reads a form of the session the official adapter does not read. The entry's `field`
  names the ATIF member and where its value comes from.
- **Neither is wrong, and the emitter decided** (`ours-decides`): both outputs state the
  log within what the format allows, and they differ because the emitter chose one reading
  of something the format leaves open (which of two results is a call's output, what a step
  that the clock puts before its predecessor starts at, whether a refused call errored,
  whether the records the CLI writes for a command a person ran are `user` or `system`
  steps).
  The entry's `decision` says what the emitter writes and why (`ours`), what the official
  adapter writes (`official`), where in the SDK (`sdk`), and what the emitter's reading
  does not carry that the official one does (`gives_up`). If you cannot name what is given
  up, or the reason is that changing the emitter is work, it is the first case.

An entry also has an `id` (`<agent>/<name>`, which a report and the converter's own oracle
tests cite), its `agent`, and `matchers`. A matcher names a `check`, a `field`, and under
`when` a value for every fact a difference on that field carries (`SIGNATURES` in
`atif_conformance/oracle/classification.py` lists them). It matches a difference whose
check, field and facts are exactly those: there is no pattern syntax and no fact can be left
open, so copy the facts from the drift line. One cause often shows on several fields (a
record the official adapter drops is a missing step, a renamed action and four token
counts), and each is one matcher of the same entry. Two entries cannot hold the same
matcher. A line whose facts read `other`, `unread`, `other-than-logged`, `copied-elsewhere`,
`unnamed` or `unknown` is one where the tool could not hold this repository's value to the
log: it is the first case until the record shows otherwise, and a test keeps those words
out of the committed file.

Every matcher has to match something in the committed fixtures, so add a synthetic session
under `conformance/fixtures/` that shows the difference, with made-up values and the
placeholder ids the other fixtures use. A new fixture session goes through every leg, and
the tests that pin a count of fixtures move by what you added. Then run
`mise run conformance:offline`: the row passes, and `oracle-classification` lists the entry
with the sessions and occurrences it accepted.

A session the emitter says holds nothing to convert is still handed to the official
adapter. When that adapter writes steps for it, the session is compared as one this
repository wrote nothing for, and every step and trajectory of the official output is a
drift line. When it refuses the session or writes no step for it, the two agree and the
session is skipped.

An `oracle-classification` drift row is the other direction: a matcher that matched nothing
over the fixtures. Either the release under test no longer differs there, which is how an
upstream fix shows, and the matcher goes (the entry with its last one); or the fixture that
showed it changed, and the difference is still real, so restore a fixture that shows it.
Over `local` and `live` sessions an entry the sessions do not show is no finding.

The converter's own oracle tests
(`packages/atif-converter/tests/test_v2_claude_code_oracle.py` and
`test_v2_codex_oracle.py`) read the same file, so an entry that is renamed or removed fails
there until the test that cites it follows.

### An ATIF model change (point `atif`)

harbor changed a model, the validator, or the spec version.

- **`vendored-models`** names each file that differs. Copy upstream's file at that release
  under the five header lines of the vendored one in
  `packages/atif-converter/src/atif_converter/domain/atif/`, rewrite
  `harbor.models.trajectories` to `atif_converter.domain.atif`, and move the release in the
  header's second line. A file only upstream has is a new vendored file and an export.
- **`json-schema`** lists the fields that moved (`$defs.<Model>.properties.<field>`). It
  clears once the files are re-vendored. Its list is also the engine's work list: a new
  field needs a column, or a decision that it has none.
- **`spec-version`**: upstream accepts or writes a newer ATIF version. Re-vendoring clears
  the model half. Whether the converters move their stamp (`SCHEMA_VERSION` in
  `claude_code_conversion.py`, `_SCHEMA_VERSION` in `codex_conversion.py`) is a decision,
  because the stamp tells a reader which fields to expect. When upstream rejects the stamped
  version the row says so, and the edit is no longer optional.
  The row also asks the release which ATIF major versions it writes, because a release
  can write a second one through another package and leave every vendored file as it
  was. harbor 0.30.0, 0.31.0 and 0.32.0 do: each requires the `atif` SDK (`atif[pydantic]>=2.0,<2.1`, with
  models of its own for ATIF v2.0) and, for every job that leaves `atif_versions` unset,
  a trial of an agent the SDK has an adapter for (Claude Code and Codex among them)
  writes `trajectory.atif.jsonl` and `trajectory.atif-e.jsonl` beside the ATIF v1
  `trajectory.json`, which it still writes. `--atif-version` is hidden in each release's
  help, and only a job that asks for major version 2 alone drops the v1 file. harbor
  0.28.0 and 0.29.0 have no such setting. A major version the release offers that is
  neither the converters' own nor listed in `ATIF_MAJORS_NOT_YET_HELD`
  (`conformance/atif_conformance/legs/atif.py`) is drift: read what the release writes
  and who gets it, then either read and write it here or list it there with what was
  read. A listed one is named in the passing row on every run. No major version is
  listed. The converters write ATIF v2: the emitters stamp `ATIF-v2.0` on the document
  the corpus stores, which the `atif` SDK consolidates from their events and validates.
  The `oracle` leg holds that document to the `atif` SDK's own adapters.
  The ATIF v1 use cases still stamp `ATIF-v1.7`, and the vendored models and validator
  hold ATIF-v1.0 to ATIF-v1.8 and are still upstream's byte for byte. The lake reads
  both: its loader takes a v2 document as it is and a v1 trajectory through the `atif`
  SDK's upgrade, and `atif-sql ingest` takes the `trajectory.atif.jsonl` a harbor trial
  writes. The row turns to drift again when a release
  stops offering major version 1, or when its Claude Code or Codex agent stops writing
  it, because the parity oracle then has no upstream conversion to compare with.
- **`validate-output`**: upstream's validator rejects what the converter writes. Re-vendor
  first; if the row stays, fix the conversion or the enrichment that emits the field the
  message names. The row is also drift when the ATIF v1 use case raises on a fixture or a
  recorded session the ATIF v2 conversion got through: the session is named with what was
  raised, and the place to fix is the use case (`convert_and_audit`,
  `convert_codex_and_audit`). Over your own sessions the same thing is `not-run` for those
  sessions, because nothing the corpus stores comes from that use case.

Then run `mise run conformance:engine --harbor-version X`, which loads trajectories written
by that release's own models.

### An engine change (point `engine`)

The trajectories are valid ATIF and the corpus, the lake, or a view does not take them.

- **`materialize`**: the evidence quotes the corpus pass or names the records and members
  that differ between the stored document and the converter's output.
- **`lake`**: "did not load" carries the loader's error, usually a value a spine column
  can't type; a verify difference names the table and the session.
- **`views-bind`** and **`examples`**: the evidence names the view or macro. Fix its DDL
  where the row points, or the catalog entry in `atif_duck/domain/catalog.py` when the DDL
  is right. The `examples` row also says how many examples returned rows and names the ones
  that returned none: a query over a view that holds nothing for those sessions ran and
  showed nothing. Over the Claude Code fixtures, which call every tool a view reads by name
  (`TodoWrite`, `TaskCreate`, `TaskUpdate`, `Skill`, `Agent`) and hold an image, an empty
  example makes the row `not-run`: either the view stopped reading the call, or a new view
  needs a fixture session that exercises it.
- **`invariants`**: the line names the session, the fact, and both sides. A count that is
  lower in the rows points at the expression that reads that step member. A fact named
  "digest" compares the values themselves: the two digests differ when the column holds
  other text than the trajectory, for example when it reads the wrong member, even though
  every count agrees.
- **`reference-load`** naming unset fields: a new harbor release added fields. Set them in
  `full_document` in `conformance/isolated/reference_trajectories.py`, run again, and decide
  whether a column should carry them.

Run with `--workdir DIR` to keep the corpus and lake of each source under `DIR/engine/`.

## 4. Move the pin

`.github/conformance-pins.json` records the release of each upstream this repository was
last verified against. Move it in the same pull request as the fixes, once a run against
that release lists no other drift.

| Upstream | Edit |
| --- | --- |
| Claude Code | `claude_code.verified_through` in `conformance/known_shapes.json`; `version` and `verified_on` of `claude-code` in the pins file |
| Codex | `codex.verified_through` in `conformance/known_shapes.json`; `version`, `tag` and `verified_on` of `codex` in the pins file |
| harbor | `UPSTREAM_VERSION` in the vendored package's `__init__.py`; `uv lock --upgrade-package harbor==X`; `version`, `tag` and `verified_on` of `harbor` in the pins file |
| atif | `atif[pydantic]==X` in the three manifests that require the SDK (`pyproject.toml`, `packages/atif-converter/pyproject.toml`, `packages/atif-duck/pyproject.toml`) and in `PINNED_SDK_REQUIREMENT` of `packages/atif-converter/tests/test_converter_schema_version.py`, then `uv lock`; `atif_version` in `conformance/oracle_differences.json`; `version` and `verified_on` of `atif` in the pins file |

Tests hold each pin equal to the matching `verified_through`, the harbor pin equal to
`UPSTREAM_VERSION`, and the `atif` pin equal to the installed SDK, to the classification
file's `atif_version` and to the one release the manifests require, so they move together or
`mise run check` fails. Moving the harbor dev
pin also moves the parity oracle: run the atif-converter suite and read its failures as
`CONTRIBUTING.md` describes under "harbor and litellm are test oracles, not dependencies".

The `atif` pin moves once `mise run conformance:oracle --atif-version X` lists no drift. It
is also the release an install gets: the SDK writes and validates every stored document, so the
manifests require exactly the pinned release, and no release reaches an install before the
oracle has run against it. That has a cost for anyone who installs atif-sql as a library or
for its `atif.adapters` entry points, beside another package that needs a newer `atif`: the
two cannot share an environment until an atif-sql release requires that SDK. So moving this
pin is not done until atif-sql is released with it (`CONTRIBUTING.md`, "What the exact pin
costs, and who pays").
Before it does, read each `theirs-wrong` entry's SDK places at release X: a test holds
every cited line to a line that exists in the installed SDK, and only a reader can say
that it is still the line the evidence describes. harbor constrains which `atif` releases
can be locked (0.32.0 requires `atif[pydantic]>=2.0,<2.1`), so a release outside that range
waits for the harbor release that admits it.

Finish with `mise run conformance` and `mise run check`.

## When a row is not-run

`not-run` says nothing about the release; it says the check did not look.

| Row | Reason says | What to do |
| --- | --- | --- |
| `sessions` (live) | no `claude` or `codex` on `PATH` | install it, or name one with `--claude-bin` or `--codex-bin` |
| `sessions` (live) | the binary reports another version than the run asked for | install the version you named |
| `sessions` (live) | the CLI exited nonzero, did not finish, or wrote no session file | rerun with `--workdir DIR` and read the CLI's output under `DIR/live/<agent>/` |
| `sessions` (live) | the CLI made fewer or more model calls than the scenario scripts | the release changed when it calls the model, or renamed a tool: adjust the scenario under `conformance/scenarios/` |
| `sessions` (live) | the session the CLI wrote holds no record type or attachment type its scenario names under `session_must_hold` | the scenario exists to make a release write that name (`agent-setting` for a session started as a named agent, `ultrathink_effort` for the keyword, `call-started` for a call that writes a file), and this release no longer does: read what the kept recording holds in its place, then change the scenario and the allowlist together |
| `sessions` (live) | no line of the rollout the CLI wrote carries a member its scenario lists under `lines_must_hold` | the Codex scenario exists to make a release write that member (`images`, under the `rollout_image_blobs` feature), and this release no longer does, or no longer under that feature key: read the kept rollout and the release's feature list, then change the scenario and the allowlist together |
| `sessions` (live) | a default-model scenario's model calls asked for no model name, or for more than one | the scenario leaves the model to the release, so nothing says which model its session must name: read the request log, then make the scenario simpler or teach the stand-in the new call |
| `sessions` (local) | the run asked for the `local` source and the directory is absent | name one with `--claude-dir` or `--codex-dir`, or drop `--source local` |
| `shapes`, `convert` | the leg had nothing to check | no source delivered sessions to it; the `sessions` row above it says why |
| `read-sessions` | a line written in full is not a JSON object, or a file ends in a line cut short | the names on that line were compared with nothing; the row names the file. Only the `local` source accepts a last line cut short, as a session still being written |
| `examples` | an example returned no row over the Claude Code fixtures | fix the view, or add a fixture session that holds what the view reads |
| `oracle-adapter` | the isolated `atif` environment did not start, timed out or exited nonzero | fix the environment (`uv`, the network); a release inside the `exclude-newer` window waits, as below |
| `oracle-adapter` | an offline run was asked for another release than the installed SDK | run without `--offline`, or without `--atif-version` |
| other `oracle-*` rows | no official output to compare with | the `oracle-adapter` row of the same sessions has the reason |
| `upstream-release` | `uv` is missing, or the network is | fix the environment |
| `upstream-release` | the release is inside the `exclude-newer` window | wait: see below |
| engine rows | DuckDB's ducklake extension is not installed, in an offline run | run `mise run conformance:engine` once with the network |

One recording that fails makes that agent's whole `live` source not-run, so a missing
scenario can never read as a pass.

The stand-in's request log, `requests.jsonl` in the kept working directory, has one line per
request the CLI made: the route, how it was answered, and the structure of the request,
never its text. A call the CLI tried to make to another host is refused there and named in
the report's Sessions table; find the release's switch that turns the call off and add it to
the recorder (`standin_environment` in `live_claude/recorder.py`, `config_toml` in
`live_codex/recorder.py`).

The ATIF and engine legs build their harbor environment, and the oracle leg its `atif`
environment, under this repository's `[tool.uv] exclude-newer = "72 hours"` rule. A release
less than 72 hours old cannot be installed, so its rows are `not-run` and name the window,
and for harbor "the newest release" means the newest one at least 72 hours old. The daily workflow tests the release again once the
window has passed. The one exception is a release that an `exclude-newer-package` entry
for harbor in the root `pyproject.toml` admits, up to the instant the entry states: the
legs resolve under that entry too, and the `upstream-release` row names it, with
`--harbor-version` and without. Adding such an entry is the maintainer's call and never a
way to clear a `not-run` row.

uv reads such an entry as harbor's cutoff in place of the window. Until the window reaches
the instant it states (72 hours after it), that only admits more. Left in place after that,
it keeps out every harbor release uploaded later, however old: "the newest release" stops
at the admitted one, and a newer release asked for by version is `not-run`. The
`upstream-release` row then says the entry is past its time and to delete it, and on the
`not-run` row its fix-here line names `tool.uv.exclude-newer-package` in `pyproject.toml`.
That is the row to act on: delete the line and run `uv lock`.

## What the workflow does with a new release

`.github/workflows/conformance.yml` runs daily and on dispatch, in three jobs:

1. `watch` compares the pins with what is published (`mise run conformance:upstream`),
   lists the release-note lines that mention the session or rollout format, and holds the
   Codex wire enums to the allowlist. Claude Code is read from npm, Codex and harbor from
   their GitHub releases, and the `atif` SDK from PyPI, with its notes from the GitHub
   release tagged `python-v<version>`; a PyPI release that was yanked is never pending.
2. `conform` runs once per upstream that has a release newer than its pin. It installs each
   pending Claude Code or Codex release from npm into a temporary prefix and runs the live
   recording against it; for harbor it runs the ATIF leg and the engine leg against the
   release; for the `atif` SDK it runs the oracle leg against the release
   (`mise run conformance:oracle --atif-version X`). It tests up to three releases per
   upstream in a run: the oldest two and the
   newest when more are pending, with the ones in between named as not run. It holds no
   secret and no write permission.
3. `issues` keeps one issue per upstream, titled "Conformance watch: <upstream> X is newer
   than the verified Y". The issue carries the flagged note lines and, per tested release,
   the tool's verdict, each drift row with its `fix here` lines, and each not-run row with
   its reason. That issue is the work list; start at "What the conformance tool found".

Pending releases, drift and not-run rows keep the workflow green: they are work for a
person, and the issue records it. Red means the workflow could not do its job: a fetch
failed, a Codex wire enum writes a name the allowlist lacks, a release could not be
installed, or the tool ended without a report. The full reports of each run are in the
`conformance-conform-<upstream>` artifact.

On a pull request the workflow runs the tool's tests and `mise run conformance:offline`
(the fixtures through every leg that needs no network), and only exit 0 passes.

## Recording against a real model

`--real-model` drives the CLI against the real model endpoint with the credentials in your
environment instead of the stand-in. It spends money, it is never the default, and no test
or workflow sets it. The scenarios run as the recorder's own model, except each agent's
default-model scenario (`07-default-model` for Codex, `10-default-model` for Claude Code),
which runs as whatever model the installed release defaults to for your account, at that
model's rates, and fails the recording when your key has no access to it. Use the flag when
you suspect the stand-in is hiding a shape the real API produces.

## What the tool does not check

- A recording is minutes old, and Codex compresses a rollout only after a week and only with
  `local_thread_store_compression` on, so no `live` session is ever in the compressed form.
  The fixture and the `codex_compressed` fuzz target hold that form; to see a release write
  it, age a recorded rollout's mtime past 7 days in a kept `--workdir`, run that release's
  `codex exec` once with the feature enabled, and read the result with `--source local`.
- Only non-interactive runs are recorded (`claude --print`, `codex exec`), so a record that
  only an interactive session writes appears in `local` sessions and not in `live` ones.
- Five names were first met in sessions a host starts as a named agent (Claude Code run
  with `--agent` by a program, not typed into by a person), and a recording writes three
  of them. The `named-agent` scenario writes the record type `agent-setting` (`agentSetting`,
  the agent's name, and `sessionId`). The `ultrathink` scenario writes the attachment type
  `ultrathink_effort` (a `type` and nothing else: the keyword was in the prompt, which the
  user step already holds); it needs the keyword only, and that scenario starts no agent.
  Both are counted and dropped, and cost a reader of the lake nothing a step held; a
  recording of 2.1.346 writes both, so neither is new. The `write-file` scenario writes
  the record type `call-started`, and it starts no agent either. Each of the three
  scenarios lists its name under `session_must_hold`. No recording writes the other two
  names, the keys `wireToolInputs` and `staysIfReplyIsCut`, though the named-agent
  scenario starts the CLI the same way, so what makes a release write them is not
  established, and neither is the release each starts at: the released binaries were
  searched for the names (2.1.330, and 2.1.345 to 2.1.358), a name in a binary says the
  release knows it and not that it writes it, and the sessions read were written by
  2.1.345 to 2.1.348 and 2.1.351 to 2.1.358. A hand-written fixture holds the two keys
  and a `call-started` record for a `Bash` call, and the keys reach a report only through
  `local` sessions:
  - `call-started` (a record type; the binary holds the name from 2.1.349 and not in
    2.1.348, and the sessions read that hold it are 2.1.351's and later, with none of
    2.1.349 or 2.1.350 read): a tool call the CLI started, with the call's id
    (`toolUseId`), the tool's `name` and `input`, and the prompt and row it follows
    (`promptUuid`, `lastRowUuid`). It carries no `version`, so the release that wrote
    one is read off the other records of its file. It is counted and dropped, and the
    loss report names `call_started_records_unread`. Which calls get one was read off
    files and is no rule a source states. A recording of 2.1.348 makes the `write-file`
    scenario's `Write` call and keeps no such record, and recordings of 2.1.354, 2.1.357
    and 2.1.358 keep
    one for that call, ahead of the record of the prompt
    it follows, and none for the `Read` and `Agent` calls of the other scenarios or for
    their two `Bash` calls (an `ls` of a directory that is not there, and a `seq`). A
    recording runs `claude --print` with a configuration directory of its own and an API
    key at a custom base URL, and whether a setting it does not vary turns the record
    off is not established. The
    sessions read of 2.1.351 to 2.1.358 hold them for `Bash`, `Edit` and `Write` calls and
    for no other tool. A step's tool calls come from `tool_use` blocks alone,
    so a call with a `call-started` record and no `tool_use` block in any of the session's
    files is in no step. One read of real sessions held such records and a later read of
    the same directory held none, and a session that was being written while it was read
    held a started call with no result yet, which fits a record written before the
    call runs; whether a finished session keeps one with no block, and whether such a
    call ran, is not established.
    The 2.1.349 notes say a resumed session is now told that a command or
    edit may have run already when the CLI was killed in the middle of a reply; that this
    record is how is likely and not established.
  - `wireToolInputs` (a key of the `assistant` record; the binary holds the name in every
    release searched, and sessions of every release read hold the key, so where it starts
    is not established): a second copy of the record's tool inputs, keyed by call id. The
    stored arguments of a tool call are the `tool_use` block's, as they always were, and
    the copy is not read into the trajectory. A copy can equal the block's input. Where
    one is another JSON value (`1` is not `true`), or has no `tool_use` block of its id
    in the same record to compare with, the loss report names
    `wire_tool_inputs_unread`. Two kinds of difference were seen: a `Bash` call whose
    `command` under `wireToolInputs` is longer and contains the block's, and, in records
    of 2.1.354, an `Edit` call whose block input holds `replace_all` where the copy has
    no such member and every member both hold is equal. Which of the two
    copies is the one that ran is not established, so for such a `Bash` call
    `tool_calls.arguments` may not be the command that ran. Where both exist, the
    `call-started` record's input is the block's.
  - `staysIfReplyIsCut` (a key of the `assistant` record; the binary holds the name in
    every release searched, and the sessions read hold the key from 2.1.347 and not in
    2.1.345 or 2.1.346; what changed there is not established): `true` on records whose
    content is thinking alone. It is not read, and costs no value a step holds; what the
    CLI does with the mark is not established.
- The Claude Code default-model scenario names the model a release picks for an API key
  at a custom base URL, which is what the stand-in is to the CLI: `claude-opus-5-6` from
  2.1.354 to 2.1.358. A release picks by plan and provider, and a recording has one of
  each, so the
  default of a subscription plan, of an Enterprise plan, and of Amazon Bedrock, Google
  Cloud or Microsoft Foundry reaches the `price` row only through `local` sessions. The
  bare ids `claude-opus-5-6` and `claude-sonnet-5-6` have a price, and so do their Amazon
  Bedrock inference profile ids with the `global.`, `us.` and `us-gov.` prefixes and Sonnet
  5.6's with `in.`, from the AWS Price List. The profile-less ids
  (`anthropic.claude-opus-5-6`, `anthropic.claude-sonnet-5-6`) have none, because they name
  no profile and the profiles differ in price: a session on one has no `total_cost_usd`. On
  the Claude API, fast mode and US-only inference cost more than the table's rates for
  every Claude model, and no step is priced for either.
- The Codex default-model scenario names the default of the bundled catalog under a custom
  provider, which is the direct OpenAI id. The ids the same model has on Amazon Bedrock
  (`openai.gpt-6.3-astra`, and its `us.` and `global.` forms) reach the `price` row only
  through `local` sessions recorded against Bedrock, and they have no price. On Google
  Vertex AI Codex keeps the bare id, and a price is keyed by model name alone, so such a
  session is priced at OpenAI's direct rates; whether Vertex AI bills the same was not
  checked.
- No row compares an ATIF v1 trajectory with harbor's own v1 converter. That comparison is
  the parity oracle, which is a test (`CONTRIBUTING.md`, "harbor and litellm are test oracles, not
  dependencies"). To hold a Codex recording to it, keep the recording with `--workdir DIR`
  and give the live parity test the rollouts under it. A root that does not exist skips
  that agent's half, so naming both keeps the run off your own sessions:

  ```bash
  ATIF_PARITY_CODEX_ROOT=DIR/live/codex/codex-home/sessions ATIF_PARITY_CLAUDE_ROOT=DIR/none \
    ATIF_PARITY_LIMIT=0 uv run pytest packages/atif-converter/tests/test_parity_live.py
  ```

  The recording holds one rollout a scenario, and the run before a release goes over real
  sessions, which hold what no scenario scripts.
- The scenarios cover what the list of sources names. A Codex sub-agent, `apply_patch`, MCP calls and
  web search are not scripted; a new scenario is a new JSON file under
  `conformance/scenarios/`. The one Codex scenario with an image runs with
  `rollout_image_blobs` on, so no recording holds a Codex image inline, and none holds an
  image in a tool's output or a generated one: the hand-written fixture lists a generated
  image on an `event_msg` line, and the `compacted` form was read off the source only.
- Codex's image store (`rollout-images/images_1.sqlite`) is never opened, by the converter
  or by this tool, so nothing here says whether the image a line lists is still in it.
- Codex 0.180.0 adds members to items the conversion drops, which no key list covers: `kind`
  (`toolResult`, `delegation` or `automation`) and `is_steer` on a `FunctionCallOutput` item,
  and `file_environment` on an `AgentMessage` item and on the `agent_message` event (read in
  `codex-rs/protocol/src/items.rs` and `protocol.rs` at `rust-v0.180.0`). No recording
  holds one, and no step reads one: a tool result's text comes from the
  `function_call_output` response item, which did not change. A new event,
  `mcp_tool_call_progress`, is never written to a rollout (`codex-rs/rollout/src/policy.rs`).
- The analytics views and macros are not part of `views-bind` and `examples`: they read the
  output of the analyze pipelines, which no session produces.
- The oracle leg compares what the two ATIF v2 documents state about structure: the
  trajectories and their links, steps by source and by start time, actions by id and name,
  the kind of a canonical overlay, exit codes, approvals, `errored`, the four token counts,
  a cost and a response id, compaction steps, and the validator's findings. Where this
  repository's output states a value the official one does not, it is held to the raw log
  for: a token count, a response id, the call that spawned a subagent, a subagent's parent,
  a rollout's `parent_reason`, where a copied record is kept, the calls a script ran, an
  approval's presence and `errored`. It is compared by presence only for a cost, an exit
  code and the kind of an overlay, so a wrong price or exit code passes. The leg does not
  compare content at all (text, arguments, outputs), nor end times, `status`, environments,
  stop reasons, model names, or the members of an overlay beyond its kind and exit code
  (the official `shell_command` overlay carries a `cwd`, for one).
- A difference both outputs share is not seen: the oracle holds this repository's value to
  the log only where the two outputs differ. A call a Codex script ran that this repository
  drops shows nowhere, because the official adapter writes none of them.
- For a Codex usage block the tool reads which counts hold their parts off the block's own
  `total_tokens`. A block with no total, or one that fits two readings, is read as written
  unless a count is smaller than the part it would hold; a block the tool cannot read makes
  any count of this repository's on that step a drift line (`ours=unread`).
- The official Codex adapter numbers its events, so a Codex step is tied to the other
  output's by its trajectory, its start time and its place among the steps that start at
  that instant. Two outputs that split one instant's records into steps differently show as
  a step each side holds alone.
- The classification file is held to the fixtures. A difference only real sessions show
  is a drift row over `local` sessions until someone reads the record behind it and
  writes the fixture and the entry.
- No leg loads a document the official adapters wrote into the lake. `atif-sql ingest`
  takes one, and the tests under `packages/atif-duck/tests/` hold the loader.
- The `atif` leg checks the ATIF v1 trajectory the v1 use cases write, which the corpus
  no longer stores: see "Which leg answers which question".
- An ATIF field with no column in the lake is not compared, because there is nothing to
  compare it with. A step's reasoning is one: the convert leg checks that the trajectory
  carries it, and no view has a column for it.
- The members of `session_meta.source.subagent.thread_spawn` (`parent_thread_id`, which the
  inherited-history cut reads, among them) have no key list: `source` is plain text in an
  ordinary session and an object in a sub-agent's, and a nested scope reports a value that
  is not an object. A rename there shows in the `values` row over `local` sub-agent
  rollouts, not in `keys`.
- A side file's form is its first directory and its suffix, so a new directory of files
  with a listed suffix (`subagents/<new>/x.jsonl`) is not a `side-files` row. A `*.jsonl`
  there is a transcript to every reader: its records are scanned, and a new name in them
  is a row. The records inside a `dropped` side file are not scanned at all.
- Keys are compared at a record's first level and in the objects listed under
  `nested_keys`, `content_block_keys` and `sidecar_keys`. A tool's input and a tool's
  structured result are free-form and are not walked.
- The `values` row asks a recording for exact values and any other source for a floor: a
  kind of value missing from every session of the set. One session of twenty that lost its
  answer text is not seen over `local` sessions.
- The `side-files` row reads names, never contents, and over a recording it sees only the
  files the scenarios make a release write. What a side file's records mean for the
  trajectory is a decision a person makes by reading one.
- A release that says nothing is compared with the last one by recording both. The notes
  of Claude Code 2.1.355, 2.1.356 and 2.1.357 are one line each ("Bug fixes and reliability
  improvements"), and the one line of 2.1.358 is about how auto mode checks an `rm` on
  Windows. Recordings of 2.1.354 to 2.1.357 hold the same record types, the same
  keys with values of the same kind at every depth (a tool's input and structured result
  included, which the `keys` row does not walk), the same side-file forms and the same
  models, and the four binaries hold the same Claude model ids. Recordings of 2.1.357 and
  2.1.358, made in one run, were compared the same way and differ in the version stamp
  alone, and the two binaries hold the same Claude model ids, the same names of files
  that end in `.jsonl`, and the same record type names where the binary spells one as a
  `type:` literal. That comparison was made by hand and is no row, and it covers what
  the eleven scenarios make a release write.
- Claude Code's documentation of `~/.claude` (as read on 2026-12-23) names three things
  on disk that no recording writes and no local session read holds, so nothing here was
  read off a file a release wrote, and no reader was changed for them:
  - `<session>/mcp-tasks/`, under a session's side directory: what a resumed session
    needs to follow its running MCP tasks, and the results of finished ones. The released
    binaries hold the name (2.1.300, 2.1.330, 2.1.346 and 2.1.354 to 2.1.358). The
    `side_files` section has no form for it, so a session that holds a file there is a
    `side-files` drift row over `local` sessions: read what the file holds before
    listing the form.
  - `<session>.jsonl.superseded-<timestamp>`, beside the session file: an earlier
    transcript of the session that the CLI set aside. The same binaries hold the name.
    It does not end in `.jsonl`, so the corpus's discovery does not list one planted
    beside a session, and the session is what its current file holds.
  - `<session>.orphaned-<timestamp>-<suffix>.jsonl`, beside the session file: the other
    name the documentation gives a transcript set aside. It ends in `.jsonl` one level
    under the root, so the corpus's discovery lists one planted beside a session as a
    session of its own, named after the whole file stem, and its turns would then be in
    the lake beside the session's current ones. Which releases write it, when, and
    whether its records repeat the current file's is not established.
- The recorded scenarios call `Read`, `Write`, `Bash` and `Agent`. A key that a release
  writes on the result of another tool (`Edit`, a web or MCP tool) reaches a report only
  through `local` sessions, as `toolResultWriteKind` did before a scenario called `Write`.
  The tools behind the todo, task
  and skill views are not offered to a non-interactive run, so a change to their input
  shape shows in `local` sessions and in the fixtures' views, not in a recording.
