---
title: Use it with your agent
description: Give your coding agent a short guide to the CLI, then ask about past sessions in plain language and get answers with references you can open.
sidebar:
  order: -3
---

GENERATED-README-SECTION use-it-with-your-agent

## The commands your agent runs

The agent works with four verbs, and a reference carries it from one to the next.

| Verb | The agent runs | To answer | What comes back |
| --- | --- | --- | --- |
| List | `atif-sql sessions --since 7d` | What happened, and when? | One entry per session: id, start, kind, steps, cost, the first thing a person typed, and a `ref`. Pages of 50. |
| Find | `atif-sql find '<terms>'` by words, or `atif-sql search '<text>'` by meaning | Where did this come up? | `find` returns ranked snippets from messages, tool arguments, and tool results, from the last 30 days and 20 at a time unless told otherwise, with no model call. `search` returns step messages ranked by meaning; it needs `embed` to have run and costs one query embedding on Bedrock. Every hit has a `ref`. |
| Read | `atif-sql read '<ref>'` | What exactly was said and run there? | The steps in order, word for word. Each step has its tool calls and tool results. At most 60 steps and 32,000 characters a call, with what was cut and how to continue. |
| Query | `atif-sql query '<sql>'` | Anything the others don't answer | Rows from the views: counts, joins, costs, and the analysis tables. |

The hop is the same everywhere. A `ref` is a step reference of the form
`atif://<corpus>/<session>#<from>-<to>`, and `read` takes one in place of a session id, so going
from a hit to the passage is one call with nothing retyped. `read <session> --around <step>`
shows the steps on each side of a hit.

For SQL, three commands orient the agent. `atif-sql schema` lists every view with its columns
and every macro with its signature, without opening the corpus. `atif-sql examples` prints
tested queries to copy. `atif-sql describe <view>` shows one view's row count, time range, and
two sample rows.

:::tip
Output is a table on a terminal and JSON on a pipe, so an agent gets JSON without asking. The
JSON carries fields the table leaves out, such as each session's `ref`.
`sessions`, `find`, `search`, and `read` cap what they print and say what they cut. `query`
returns whatever the SQL returns, so an agent that doesn't know the size of an answer adds
`--max-rows 50 --max-cell-chars 2000`, or you set `ATIF_SQL_QUERY_MAX_ROWS` and
`ATIF_SQL_QUERY_MAX_CELL_CHARS` once. A result that was cut comes back as an object that leads
with `"truncated": true`, never as a bare array.
:::

## One question, end to end

Take the question about the connect timeout: where did it come up, how was it fixed, and what
did you say about it? An agent with the guide answers it in four moves, the second of them two
commands. Each of them is free.

```bash
# 1. Where did the words come up? Bounded by date, at most 3 hits, free.
atif-sql find 'connect timeout' --since 14d -k 3
# 2. Read the failing step word for word, then read on from the step after it.
atif-sql read 'atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2'
atif-sql read 3f6c --from 3
# 3. What did the person say? Only human_turns holds a person's words.
atif-sql query --max-rows 50 --max-cell-chars 2000 \
  "SELECT step_id, message FROM human_turns WHERE session_id = '3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001' ORDER BY step_id"
# 4. Did a later session change it?
atif-sql find 'timeout' --since 2026-12-09
```

<details>
<summary>What each command returned</summary>

`find` returns its own settings under `query` and the matches under `hits`. This is one hit of
three:

```json
{
  "session_id": "3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001",
  "step_id": 2,
  "ts": "2026-12-08T17:54:19.000Z",
  "source": "agent",
  "matched_in": "results",
  "tool_name": null,
  "terms_matched": 2,
  "kind": "interactive",
  "snippet": "E httpx.>>>Connect<<<Timeout: connect timeout after 5.0s (payments.test:8443) 1 failed in 5.31s [stdout] E h...",
  "ref": "atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2"
}
```

`read` on that reference returns the step, with what a later call needs to continue. This is
its output with some fields left out:

```json
{
  "ref": "atif://projects-cd23c3e6/3f6c1a52-9d0e-4b7a-8c11-5e2a7d90b001#2-2",
  "more_before": true,
  "more_after": true,
  "prev_to": 1,
  "next_from": 3,
  "truncated": false,
  "steps": [
    {
      "step_id": 2,
      "source": "agent",
      "message": "Running the failing test first.",
      "tool_calls": [
        {
          "tool_use_id": "toolu_02",
          "name": "Bash",
          "arguments": "{\"command\":\"pytest tests/test_checkout.py -q\",\"description\":\"pytest\"}"
        }
      ],
      "tool_results": [
        {
          "tool_use_id": "toolu_02",
          "content": "E   httpx.ConnectTimeout: connect timeout after 5.0s (payments.test:8443)\n1 failed in 5.31s\n\n[stdout]\nE   httpx.ConnectTimeout: connect timeout after 5.0s (payments.test:8443)\n1 failed in 5.31s\n\n[error] tool reported failure",
          "is_error": true,
          "stdout_repeat": true
        }
      ]
    }
  ]
}
```

`content` is the text as stored, and it holds this Bash result twice. Claude Code records a
Bash result both as the result and as a structured copy of the command's output, and the copy
follows the result as a `[stdout]` block. `stdout_repeat` says so. A terminal gets the text
format, which prints such a result once.

`read 3f6c --from 3` returns steps 3 to 9, the rest of the session. `3f6c` is a prefix of the
session id that no other session shares. These are steps 4 to 6 as a terminal prints them:

```text
[step 4]
[agent 2026-12-08T17:54:41.000Z] The settings point at port 8443. Checking which port the test stub listens on.
[tool_use:Bash 2026-12-08T17:54:41.000Z] {"command":"grep -rn 'PaymentsStub(' tests/","description":"grep"}
[tool_result toolu_04 2026-12-08T17:54:41.000Z] tests/conftest.py:12:    stub = PaymentsStub(port=9443)
[step 5]
[tool_use:Edit 2026-12-08T17:54:52.000Z] {"file_path":"/home/dev/shop-api/config/settings.toml","old_string":"payments.test:8443","new_string":"payments.test:9443"}
[tool_result toolu_05 2026-12-08T17:54:52.000Z] The file config/settings.toml has been updated.
[step 6]
[tool_use:Bash 2026-12-08T17:55:03.000Z] {"command":"pytest tests/test_checkout.py -q","description":"pytest"}
[tool_result toolu_06 2026-12-08T17:55:03.000Z] 1 passed in 0.42s
```

`query` returns the person's two turns, whole, because the result fit under the caps:

```json
[{"step_id": 1, "message": "The checkout test fails with a connect timeout. Find out why and fix it."}, {"step_id": 8, "message": "Good. Keep the timeout at 5 seconds, do not raise it."}]
```

The last `find` returns `"hits": []`: no later session mentions the timeout.

</details>

From those steps the agent can answer with its sources. The test failed with
`httpx.ConnectTimeout` because the settings pointed at port 8443 while the test stub listened on
9443 (steps 2 to 4). The agent changed the port and the test passed (steps 5 and 6). The person
then said to keep the timeout at 5 seconds (step 8), and no later session changed that.

The sessions in this example are the ones the [quick start](quickstart.md) uses.
[For agents](agents.md) gives the reasoning behind the guide's rules for answering from the log,
and so does the "Agent query workflow" section of the repository's
[AGENTS.md](https://github.com/laithalsaadoon/atif-sql/blob/main/AGENTS.md#agent-query-workflow).
[What costs money](quickstart.md#what-costs-money) says what the three paid commands spend and
send.
