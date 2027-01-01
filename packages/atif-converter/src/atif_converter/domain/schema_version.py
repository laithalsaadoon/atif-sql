# SPDX-License-Identifier: Apache-2.0

"""The converter-owned version of what a conversion produces.

The package version (``converter_version`` in ``meta.json``) moves with every
release, including ones that change nothing a corpus holds. This number moves
only when the artifacts a conversion writes change shape or meaning, so a
materialize pass can re-convert exactly the sessions an older converter wrote:
materialize stamps it into every ``meta.json`` as ``converter_schema`` and
treats a session recording a different value as stale, whether or not its
source moved. A source-removed session re-converts from its raw source archive.

THE RULE: bump this in the same commit as any change that can alter a byte of
any artifact for any input. A refactor that provably changes no output does not
bump it. ``packages/atif-converter/tests/test_converter_schema_version.py`` pins
a digest of the converter's code (docstrings and comments excluded) beside this
value, so any converter code change fails that test until someone decides:
bump if output can change, then re-pin the digest either way.

History:

* 1 — every converter before this constant existed (implicit).
* 2 — ``session_events.jsonl`` (hooks, injected context, API errors,
  compaction boundaries, cost-state, mode changes); ``records_captured`` in
  ``loss_report.json`` and the structural gaps reported only when enrichment
  didn't repair them; an unpriced model yields ``total_cost_usd`` NULL instead
  of $0; ``final_metrics.extra.reported_cost_usd`` from Claude Code's
  ``cost-state``; local price overrides for claude-opus-5-5 / claude-fable-5-1.
  In the same version: inline base64 attachments replaced by blob placeholders
  (and the bytes handed out for the corpus blob store); typed ``is_error`` /
  ``exit_code`` / ``interrupted`` / ``images`` on observation results;
  ``agent_id`` read from ``agentId`` and filled on every sidechain step;
  ``trajectory.extra.subagents`` from the ``agent-*.meta.json`` sidecars.
  Both change sets ship together and no corpus was ever stamped with only one
  of them, so one bump separates every version-1 session from every version-2
  one.
* 3 — harbor 0.23.0: every priced Claude Code step carries
  ``metrics.cost_usd`` and ``metrics.extra.cost_source`` (an unpriced step
  carries neither), and ``meta.json`` records ``harbor_version`` 0.23.0. Prices
  from litellm v1.102.0, which also prices claude-fable-5-1, so its local
  override retired and its sessions are labeled ``litellm_estimate``.
* 4 — Codex ``is_error`` / ``exit_code`` for code-mode ``exec`` scripts, from
  the script's own header and the items its nested commands, MCP calls and
  patches complete; ``is_error`` from the ``status`` of ``FileChange`` and
  ``CollabAgentToolCall`` items.
* 5 — Claude Code ``agent.extra`` lists (``cwds``, ``git_branches``,
  ``agent_ids``) in first-seen order instead of set order, so a session
  converts to the same bytes in every process.
* 6 — prices from litellm v1.103.2, whose arithmetic bills cache writes and
  cache reads at the input rate for a model that publishes no cache-creation
  or cache-read rate (every OpenAI text model's cache writes, and cached
  tokens of the 46 entries with no cache-read rate), where v1.102.0 billed
  them $0. The table also adds flex rates for gpt-5.1 and gpt-5.2 and moves
  o4-mini's flex cache-read rate. ``total_cost_usd`` and ``metrics.cost_usd``
  change for every such session.
* 7 — harbor 0.24.0: ``meta.json`` records ``harbor_version`` 0.24.0. The
  Claude Code port itself puts each event's ``agentId`` on every step the
  event becomes (prompts, tool results and turns, which enrichment filled
  before) and writes ``is_sidechain`` and ``agent_id`` right after ``id`` in
  ``extra``, harbor's key order; a snake_case ``agent_id`` key names no
  subagent (harbor #3434). A Codex tool output that is a list of content blocks or
  items is its text parts joined by newlines, with an inline image as its blob
  placeholder, where it was Python's ``str()`` of the list; a non-string
  ``output`` inside an output object is its JSON text; a JSON scalar output
  keeps its raw text (harbor #3467). A Codex ``web_search_call`` carries its
  item id, or ``<api call>_web_search_<n>``, where its id was empty (harbor
  #2972).
* 8 — every Codex tool output image the port writes a blob placeholder for is
  lifted by the pre-pass too: an MCP ``image`` block with inline base64 (by
  ``mimeType`` or ``mime_type``), and an ``input_image`` whose data URL
  carries parameters or whose base64 is wrapped. Its bytes reach the blob
  store, its result carries ``extra.images``, and a tool output list the port
  dumps as JSON (one element of an unknown type) holds the placeholder item
  where it held the base64. Placeholder text is unchanged.
* 9 — a Codex code-mode ``exec`` script's nested MCP calls and commands (the
  ``McpToolCall`` / ``CommandExecution`` items attributed to it) are tool
  calls of their own on its step, after the ``exec`` call, with
  ``extra.nested_in``, ``via`` and ``duration_ms``, and one result each
  carrying its content and its own ``is_error`` / ``exit_code`` (and
  ``images``: the pre-pass lifts images out of those items' MCP results too).
  The ``exec`` result's own fields are unchanged.
* 10 — prices from litellm v1.104.2. Upstream now prices claude-opus-5-5 at the
  rates its local override carried, so that override retired and its sessions
  are labeled ``litellm_estimate``. The table adds 34 ids (GPT-6 Luna and Sol, and
  Bedrock ids of Claude Opus 5.5, Mythos 5 and 5.1, and Fable 5 among them), rates
  for ``anthropic.claude-mythos-preview``, Bedrock's EU regional rates for
  ``eu.anthropic.claude-opus-4-5-20251101-v1:0`` and a 1h cache-write rate for
  ``jp.anthropic.claude-opus-4-7``. It drops the priority rates of gpt-5.1-codex,
  gpt-5.1-codex-mini, gpt-5.2-codex and gpt-5.1/5.2/5.3-chat-latest, so a priority
  step on those bills at the standard rates. Upstream deleted the models past their
  deprecation date (Claude 3.x, claude-opus-4-1, claude-opus-4-20250514,
  claude-sonnet-4-20250514 and older GPT-4 ids among them), so a session on one of
  those is unpriced.
* 11 — prices from litellm v1.106.3, with its threshold scan ported. The table adds
  28 ids: Claude Haiku 5.5 and Sonnet 5.5 (direct and every Bedrock region), GPT-6.1
  Sol, and a few OpenAI preview ids, so sessions of the new Claude and GPT-6.1 models
  that were unpriced now carry a cost. GPT-6 Astra gains its ultrafast rates, the
  four Bedrock gpt-oss ids gain flex and priority rates, and claude-sonnet-4-5 and
  the two Bedrock claude-3-5-sonnet ids lose their above-200k rates, so a long
  prompt on those bills at the base rate. The scan now reads a threshold from any
  of the four rate families and from the request's own tier variant, and applies
  every exceeded threshold lowest first, so a key the highest one leaves out keeps
  the lower threshold's rate. The new ``balanced`` tier reads its own keys.
* 12 — prices from litellm v1.109.1. The table adds five ids (gpt-6.1-terra direct
  and as ``us.openai.`` and ``global.openai.`` on Bedrock, gpt-6-rosalind and
  gpt-6-astra-law), so sessions on those that were unpriced now carry a cost.
  gpt-5-nano and gpt-5-nano-2025-08-07 lose their priority input rate, so a priority
  step on those bills input at the standard rate. No Claude rate changes and no id
  is removed. Upstream dropped ``max_tokens`` from every entry and added 12-hour
  cache-write rates to nine OpenAI ids; the arithmetic here reads neither.
* 13: ``loss_report.json`` counts more record types under their own names
  instead of ``other``. Claude Code: ``api-request``, ``api-request-blob``,
  ``api-request-shape``, ``api-request-route``, ``atis-latch``, ``tools-used``,
  ``fork-context-ref``, ``launched``, ``custom-title``, ``agent-name``,
  ``file-history-snapshot`` and ``file-history-delta``. Codex:
  ``inter_agent_communication_metadata``, ``inter_agent_communication``,
  ``dynamic_tools_updated``, ``retained_context``, ``security_risk_score`` and
  ``realtime_item``. Each is still dropped, so ``records_converted``,
  ``records_captured``, ``records_dropped``, the trajectory and every other
  artifact are unchanged; only the keys of ``record_counts`` move, and
  ``other`` goes back to meaning a type this converter has never looked at.
* 14: prices from litellm v1.112.0, and cache writes priced by cache lifetime. The
  table adds 35 ids: Claude Fable 5.2 and Mythos 5.2 (direct and five Bedrock ids
  each), GPT-6.2 Sol and GPT-6.2 Astra (direct and three Bedrock ids each),
  gpt-6.2-astra-law, gpt-6-cyber, and 13 more Bedrock ids, so sessions on those
  that were unpriced now carry a cost. gpt-6-rosalind's rates fall by a third and
  gpt-6-astra-law gains above-272k rates. No Claude rate changes and no id is
  removed. A Claude Code step whose ``usage.cache_creation`` reports 1-hour cache
  writes bills them at the entry's ``cache_creation_input_token_cost_above_1hr``,
  as harbor 0.28.0 does (harbor #4345), where every write billed at the 5-minute
  rate, so ``metrics.cost_usd`` and ``total_cost_usd`` rise for each such step and
  session. A model with no 1-hour rate, and a step that reports no split, bill as
  before.
  Also in 14: a Claude Code user step carries what its record said about its author:
  ``extra.origin`` is the record's ``origin.kind`` (``human``,
  ``task-notification``, ``coordinator`` or ``peer``) and ``extra.is_meta`` is
  ``True`` for an ``isMeta`` record. Both keys are absent when the record has
  neither, so a step from such a record is unchanged. ``session_events.jsonl``
  keeps the ``turn_duration`` system records (one per finished turn, with
  ``durationMs``, ``messageCount`` and ``pendingBackgroundAgentCount``), which
  counted as dropped before: ``records_captured`` rises and ``records_dropped``
  falls by their number.
  Also in 14, for Codex multi-agent rollouts: a tool call whose record names a
  ``namespace`` carries it in ``tool_calls[].extra.namespace`` (the tool name
  is unchanged). A sub-agent rollout's ``agent.extra`` carries
  ``parent_thread_id``, ``agent_nickname``, ``agent_path`` and
  ``multi_agent_version`` from its ``session_meta``, and ``spawn_depth``, the
  depth its ``thread_spawn`` states. ``session_events.jsonl``
  gains ``thread_settings_applied`` events and the ``item_completed`` events
  of ``SubAgentActivity`` and ``ContextCompaction`` items, so
  ``records_captured`` rises and ``records_dropped`` falls by as many.
  In ``loss_report.json``, ``gaps_observed`` can name
  ``codex_agent_messages_dropped``, ``codex_additional_tools_dropped`` and
  ``codex_inter_agent_metadata_dropped``; ``trajectory.extra`` counts the
  first two as ``codex_agent_message_count`` and
  ``codex_additional_tools_count``.
* 15: the conversion follows harbor 0.28.0, and ``meta.json`` records it as
  ``harbor_version``. Codex: a step is named and priced with the model of the
  ``turn_context`` in force when its request's first output arrived, where
  every step took the rollout's first model, so ``model_name`` and
  ``metrics.cost_usd`` change for a session that switched models, and
  ``agent.model_name`` is the model of the session's first output. Output that
  no ``turn_context`` precedes names no model and has no cost, which leaves
  ``total_cost_usd`` absent for that session. ``final_metrics`` keeps a zero
  ``total_prompt_tokens``, ``total_completion_tokens`` or
  ``total_cached_tokens`` where it wrote nothing. A rollout whose
  ``session_meta`` carries no usable ``id`` takes its file's stem as the
  trajectory's ``session_id``, not its day directory's name. A sub-agent
  rollout that states ``subagent_history_start_ordinal`` loses the records
  below it, which are a copy of its parent's turns (harbor 0.26.0, #3435; the
  maintainer's decision to follow it): they make no step, no
  ``session_events`` row, no attachment and no ``source_uuids`` entry, the
  session's metrics are its own requests', and such a rollout with nothing of
  its own is reported empty. ``edges.jsonl`` and ``record_counts`` still cover
  every record of the file; the inherited ones count in ``records_dropped``,
  ``gaps_observed`` names ``codex_inherited_history_dropped`` and
  ``trajectory.extra.codex_inherited_record_count`` says how many.
  ``codex_compaction_count`` and the two item counts beside it count the
  rollout's own records. Claude Code: an assistant record from the
  ``<synthetic>`` model (an API error or an interruption notice) carries no
  ``metrics`` (harbor 0.28.0), so its tokens leave the step.
* 16: the price table prices ``gpt-6.3-astra``, the model Codex defaults to
  from 0.177.3, from OpenAI's published rates (a local override, until a
  litellm release carries the entry). A step on that model gains
  ``metrics.cost_usd``, where it had none, and its session gains
  ``total_cost_usd``. Codex: a step priced from a local override carries
  ``metrics.extra.cost_source`` (``litellm_estimate+local_overrides``), and so
  does ``final_metrics.extra`` when the session total sums such a step; a step
  priced from litellm's own data carries no label, as before. No other
  model's rate changes. The model's Amazon Bedrock ids
  (``openai.gpt-6.3-astra`` and its ``us.`` and ``global.`` forms) stay
  unpriced.
* 17: Claude Code: ``loss_report.json`` names ``model_call_records_unread``
  under ``gaps_observed`` for a session whose side directory holds a
  ``*.jsonl.record`` file (Claude Code 2.1.339 on writes
  ``subagents/model-calls/calls.jsonl.record``: the request and token usage
  of a model call made outside the main thread, such as a compaction's
  summary request). The file is not read, so no other artifact changes; the
  source archive already kept it.
* 18: Claude Code: ``loss_report.json`` counts ``agent-setting`` and
  ``call-started`` records under their own names in ``record_counts``, where
  they were ``other`` (``agent-setting`` names the agent a session started
  with ``claude --agent`` runs as; ``call-started`` holds a tool call the CLI
  started, seen in sessions a host starts as a named agent). Both
  are dropped, as they were. ``gaps_observed`` names
  ``call_started_records_unread`` for a session that holds a ``call-started``
  record, and ``wire_tool_inputs_unread`` for one where an assistant record's
  ``wireToolInputs`` (a second copy of its tool calls' inputs) holds another
  JSON value than the input of the ``tool_use`` block of the same call, holds
  a copy under an id that no ``tool_use`` block of the same record carries,
  or is not an object. The release either name starts at is not established.
  The stored arguments of a tool call stay the block's, and these records
  change no trajectory, edge or session event. Same generation: the price
  table prices ``claude-opus-5-6`` and ``claude-sonnet-5-6``, the Opus and
  Sonnet that Claude Code defaults to from 2.1.354, from Anthropic's published
  rates (two local overrides, until a litellm release carries the entries). A
  step on either model gains ``metrics.cost_usd`` where it had none, labeled
  ``litellm_estimate+local_overrides`` under ``metrics.extra.cost_source``,
  and its session gains ``total_cost_usd`` with the same label in
  ``final_metrics.extra``. No other model's rate changes. The models' Amazon
  Bedrock ids stay unpriced.
* 19: ``meta.json`` records ``harbor_version`` 0.31.0. The vendored models and
  validator are harbor 0.31.0's, which are harbor 0.28.0's byte for byte, and
  no release between them changed what harbor's conversion of a Claude Code
  session or a Codex rollout writes, so no trajectory, edge, session event or
  loss report changes: the one byte that moves is the release ``meta.json``
  names.
* 20: the price table prices the Amazon Bedrock inference profile ids of Claude
  Opus 5.6 and Sonnet 5.6: the ``global.``, ``us.`` and ``us-gov.`` profiles of
  ``anthropic.claude-opus-5-6`` and ``anthropic.claude-sonnet-5-6``, and
  ``in.anthropic.claude-sonnet-5-6``, from the AWS Price List's rows for
  us-east-1, ap-south-1 and the two AWS GovCloud (US) Regions (seven local
  overrides, until a litellm release carries the entries). A step that names
  one gains ``metrics.cost_usd`` where it had none, with the
  ``litellm_estimate+local_overrides`` label, and its session gains
  ``total_cost_usd``. No other model's rate changes. The profile-less ids
  (``anthropic.claude-opus-5-6``, ``anthropic.claude-sonnet-5-6``) stay
  unpriced.
* 21: the corpus stores what the ATIF v2 emitters write. A session's stored
  document is ``trajectory.atif.jsonl``, one ATIF v2 trajectories document
  that the official ``atif`` SDK consolidates from the events the emitters
  map each raw record to, in place of the ATIF v1.7 ``trajectory.json``:
  every byte of it is new.

  The keys of a session. Each step states its number in the session
  (``session_step_id``) and, where it is not its first event id, the record
  it is keyed by (``primary_uuid``), by the rule the ATIF v1 conversion of
  this release follows, so a session converted again keeps its
  ``steps.step_id``, ``source_uuids[0]``, embedding keys and ``tool_use_id``
  wherever both conversions make the step, and the step reads the same
  text; ``packages/atif-cli/tests/test_key_stability.py`` holds this on every
  fixture and lists what is not kept. Where a model call ends inside what
  the ATIF v1 conversion read as one step (a Codex turn none of whose
  responses a usage record or a ``token_count`` event ends; a Claude Code
  response on two sibling paths), the document holds that step as several
  steps that state one number, and the step-level relations read them as
  the one step: its ``message`` is every part's text joined by a blank line
  in session order, its ``source_uuids`` every part's records, each of its
  token columns the sum over the parts that state it, and its ``ts``,
  ``model_name`` and ``llm_call_count`` the first part's, so the step is
  counted once. One difference of text stays: the ``[image sha256:...]``
  line the v1 conversion ended a prompt's text with is not text (the image
  is the step's ``images`` entry). A step the emitters do not make leaves
  its number unused: a stored reference to it finds nothing, and the
  embedding store's row for it is an orphan. ``search`` joins a hit to its
  step, so it returns no orphan, and no ``embed`` run removes one until
  ``atif-sql embed --prune-orphans --no-dry-run`` does. A session last
  converted by an earlier release whose step rules differed (a Codex session
  stored by 0.8.0 or earlier is the known case) can read other step numbers,
  as after any conversion by a newer converter: a step's primary uuid is
  kept, so ``read --uuid`` still finds it, and an
  ``atif://<corpus>/<session>#<from>-<to>`` reference made before the
  upgrade should be checked. A step the ATIF v1
  conversion made none of (an API error, a compaction record with no
  summary, a result that names neither a call nor a tool, the calls and
  results only a Claude Code record with a repeated ``uuid`` holds, a Codex
  ``compacted`` or ``error`` record, a Codex response with no item a step is
  made of, a Codex response that is only calls no output answers) states no
  number: it is a row of ``atif_steps`` and of no step-level view. Every
  other step that holds text or a call states its number, whichever events
  the consolidator makes the step of: a step that comes out of the
  consolidation with none takes the number and the primary record of the
  first of its events, else of its calls, whose record the numbered list
  has. So an output that answers no call is a numbered step, a response
  keeps its number when usage with no items or a record with no number is
  written onto its step, a Codex call whose ``call_id`` is used again
  before its output is in the step of that output, and a script's own call
  is of the script's step. Two shapes leave a number the ATIF v1 conversion
  gave stated by no step, and lose no text and no call. A Codex message
  that is not the assistant's, written between a call and that call's
  output: the v1 conversion made the call a step of its own after the
  message, and the call is an action of its response's step, so
  ``tool_calls.step_id`` and ``tool_results.step_id`` read that step's
  number. And two Claude Code assistant records with no ``message.id`` that
  continue from one record while the first states no stop reason: the
  second states the first's number, and the step-level relations read both
  under it, their texts joined by a blank line (with a ``message.id``, which
  Claude Code writes, each keeps its own). Also not kept: the record id of a second result for an
  answered call, or of a fork's copy of one, is in no step; a Codex
  ``call_id`` used twice names its first call; ``read --uuid`` for a record
  that holds a result and text answers with the text's step; and the steps
  a Codex fork copied from its parent thread are rows of ``atif_steps``
  only, marked ``original_trajectory_id``, while the fork's own steps keep
  their numbers.

  What changes in the rows read from the document: a compaction is a
  ``system`` step with ``compaction`` set, and for Codex each compaction is
  one step whichever record holds it; a subagent, a retried response and a
  rewound turn are trajectories of their own, and so is each inline
  sidechain that names no agent; a record marked ``isMeta`` is a step and
  keeps the mark; text beside a tool result in one record (an interruption
  notice, a hook's note) is a step after that result, on the same path; a
  refusal is the action's ``approval``; a result with no call is an action,
  and its step counts no model call; a tool result is the result's own
  content, without the blocks the v1 conversion appended to it
  (``[stdout]``, ``[stderr]``, ``[exit_code]``, ``[interrupted]``,
  ``[is_image]``, ``[metadata]`` and ``[error]``), so a search of
  ``tool_results.content`` for one of those markers matches nothing in a
  session converted again, and ``tool_results.is_error``, ``exit_code`` and
  ``interrupted`` and the ``images`` relation carry what the markers said.

  Claude Code: of two ``user`` or ``assistant`` records with one ``uuid``,
  the one written is the one the numbered list reads (the main transcript
  first, then each side file), whichever trajectory is written first, and a
  record that can be no step takes no ``uuid`` from a later one. A copy
  that declares a call no other record declares states its response's
  number. A ``message.id`` that is not a string names its response by its
  text, to the numbered list and to the emitter alike. A record with no
  ``uuid`` in a subagent's transcript has an event id that names its
  trajectory, so no two records of a session share one. An assistant
  record with no ``message.id`` states ``reasoning_tokens`` always (0 when
  its usage has none), because the consolidator can add it to the step of
  the record before it. A record that
  continues from an earlier one starts no sibling trajectory when the
  records written since had added to that earlier record's step: it is
  written after the last one, and the step stays one step of the session's
  own, where a branch inside it would leave what they added in a step
  marked as a copy.

  Codex: an unlabeled ``role: user`` message is a ``system`` step only when
  every text block of it is one whole fragment the harness writes, told the
  way Codex's own test for a contextual message tells it; a prompt that is
  an element of the person's own (``<task>…</task>``) is a ``user`` step. A
  ``user`` or ``system`` step ends the model call before it. A usage block
  that counts input tokens without the cached ones is read as such, and one
  that counts reasoning tokens outside ``output_tokens`` has them added
  (``reported_output_tokens`` keeps the block's own number). In a rollout
  with ``token_count`` events only, a response with no item a step is made
  of is a ``response_without_items`` step that carries its usage, and a
  repeated ``token_count`` closes no call. Nor does the ``token_count`` of
  a response a ``token_usage_record`` ended, however far it trails that
  record: it is the event of the oldest record still waiting for one that
  states the same counts, or, where it states the counts of no waiting
  record and no item of a later response was written, the event of the
  oldest record still waiting, whose usage it then states. A
  ``token_usage_record`` that states the
  ``response_id`` of a response an earlier record ended ends nothing when
  no item was written since (the first record's usage stands, and the
  response is one numbered step); after new items it ends their call, which
  states no response id. No cost is read from a
  ``token_count``: every Codex cost is ``estimated``. A fork's copied
  records are steps marked ``original_trajectory_id``, the session's totals
  count the fork's own steps, and the trajectory states
  ``copied_record_count``. The copy is told from the fork's own records by
  the ``thread_settings_applied`` event that names the fork: a fork's
  rollout with no such event has its copied records read as the fork's own
  steps and counted in its totals, as ATIF v1 read them. A rollout that
  names itself as its parent or as the thread it was forked from has no
  parent. A rollback starts no sibling trajectory when the turns it undoes
  had added to the step it would branch after (a second output for a call
  that step holds): the next step is written after the last one. Text that holds
  ``NaN``, ``Infinity`` or a number too large for a float is kept as text.

  Codex images kept outside the rollout: a rollout line that carries a
  top-level ``images`` list names images Codex kept in its image store in
  place of the line's inline ones (Codex 0.180.0's ``rollout_image_blobs``
  feature, under development and off by default at that release), and the
  record holds a stand-in picture where each image was. For a rollout whose
  own records hold such a list, the loss report names
  ``codex_images_stored_outside_rollout`` under ``gaps_observed`` and the
  trajectory's ``stored_image_count``, under the atif-sql extension
  namespace, says how many images the lists name. The store is not read, and
  the image a step or an action carries for such a member is the stand-in
  the rollout holds.

  Times: a step stamped earlier than the step before it states that step's
  time and keeps its record's own as ``recorded_time``; a record before the
  first dated one takes that record's time, and only a session with no
  dated record reads the epoch. A ``timestamp`` that is a time and no
  RFC 3339 one (a space for the ``T``, a time with no colons, an offset
  with seconds) is stated again in UTC, since the SDK reads RFC 3339 only.
  In the stored bytes a non-finite number is
  the string ``NaN``, ``Infinity`` or ``-Infinity``, and U+0085, U+2028 and
  U+2029 are escaped, so every line end ends a record.

  The loss report names none of the gaps ATIF v2 closes (the parent chain,
  inlined subagents, record ids, compaction summaries, the cache split), and
  the document carries it as an ``extension`` record. ``edges.jsonl`` and
  ``session_events.jsonl`` are as they were. ``meta.json`` gains
  ``atif_findings`` for a document the ATIF validator warns about, and
  ``atif_sdk_version``, the release of the ``atif`` SDK that consolidated and
  validated the document. That release is stamped into every canonical
  overlay the SDK's own table made, so another release of the SDK can
  store different bytes for the same source; it is provenance and makes no
  session stale. The converter requires one release of the SDK, the one the
  conformance oracle was run against, and
  ``tests/test_converter_schema_version.py`` pins that requirement beside
  this number.

  Readers of a lake: a lake written before this generation has another
  schema digest, so the next ``materialize`` rebuilds it. A
  ``tool_use_id`` names one call inside its session, so a join of
  ``tool_calls`` to ``tool_results`` is on ``(session_id, tool_use_id)``.
* 22: ``meta.json`` records ``harbor_version`` 0.32.0. The vendored ATIF v1
  models and validator are harbor 0.32.0's, which are harbor 0.31.0's byte for
  byte, and the release changed neither harbor's conversion of a Claude Code
  session or a Codex rollout nor the range of ``atif`` SDK releases it
  requires. No stored document, edge, session event or loss report changes:
  the one byte that moves is the release ``meta.json`` names.
"""

from __future__ import annotations

from typing import Final

CONVERTER_SCHEMA_VERSION: Final = 22

__all__ = ["CONVERTER_SCHEMA_VERSION"]
