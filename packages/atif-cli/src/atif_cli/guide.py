# SPDX-License-Identifier: Apache-2.0

"""``atif-sql guide``: the guide a coding agent follows when it uses this CLI.

A coding agent learns a tool from the instructions file it reads at the start
of a session: ``CLAUDE.md`` for Claude Code, ``AGENTS.md`` for Codex. This
command prints the text to put there, so one line appends it::

    atif-sql guide >> CLAUDE.md

:data:`GUIDE` is the fenced block in the README's "Use it with your agent"
section, word for word. The README is the owner: ``tests/test_guide_cli.py``
fails when the two differ, and ``tests/test_agent_rules.py`` holds the rules
on the docs site's page for agents and in ``AGENTS.md`` to the same block.

The text is a constant so that it ships in the wheel with no package data,
and the command opens no corpus, reads no setting and calls no model.

Lean at import: the stdlib only.
"""

from __future__ import annotations

import sys

#: The guide, as the README prints it. Edit the README's block and this
#: constant together.
GUIDE = """\
## Past sessions (atif-sql)

The `atif-sql` CLI holds the history of past agent sessions on this
machine. Use it when a question is about earlier work: what was asked,
what was decided, what a command printed.

When to look:

- Before fixing an error:
  `atif-sql find '<error text>' --since 14d`, then `read` what
  followed.
- Before changing a commit:
  `atif-sql find '<commit hash>' --since 14d`, then `read` what led
  up.
- Before proposing a design: `atif-sql search '<topic>' --since 14d`,
  then `read` the hit and on.
- When picking work back up: `atif-sql sessions --since 7d`, then
  `read` a session's last steps.
- Before relying on an earlier report: `read` the steps behind its
  claims, then its findings.

The commands:

- `atif-sql materialize`: bring the history up to date first. Free. A
  session still being written, this one included, is not in it yet.
- `atif-sql sessions --since 7d`: list sessions, newest first, one
  line each, with the first sentence of the session's story when one
  exists.
- `atif-sql search '<text>' --since 14d`: the best few passages about
  a topic, in your own words, ranked. It calls no model and is free,
  unless `ATIF_SQL_SEARCH_MODE` is set to `hybrid` or `dense`
  (rule 7). It reads messages, tool arguments, and the start and end
  of each tool result, and matches word forms (`migrate` finds
  `migrations`), not typos or phrases. `-k N` sets how many hits come
  back.
- `atif-sql find '<terms>' --since 14d`: an exact identifier, path, or
  error string, and every place it came up. Free. It matches the words
  as typed, anywhere in a tool result.
- `atif-sql read '<ref>'`: read a passage word for word. Every
  `sessions` line and every `search` or `find` hit carries a `ref` to
  pass here. A hit's `ref` is one step. For the steps around it, run
  `atif-sql read <session_id> --from N --to M`, or `--around N`.
- `atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`: anything
  else. Run `atif-sql schema` and `atif-sql examples` before writing
  SQL.
- Stories and findings: run that capped `query` over `session_stories`
  for a session's whole story, and over `session_findings` for what a
  review of it found. Both hold only what
  `atif-sql analyze --narrate` and `--review` have stored. No row for
  a session, or exit 65 from the view, can mean that the stage has
  not run or has not covered that session. For findings it can also
  mean that a review read the session and stored none:
  `session_reviews` has a row for each session a review read, with
  `findings` 0 when it stored none. A model wrote each story and
  finding, so it is a pointer: `read` the steps before you repeat it.
  `session_narration` has a row per stretch of a session, with
  `first_step_id` and `last_step_id`, and
  `atif-sql read <session_id> --uuid <uuid>` opens a finding's
  evidence step.
- `atif-sql search '<text>' --mode hybrid`: the same ranking, with a
  step moved up when its message is also close in meaning, and steps
  found by meaning alone after it. Use it for a question worded
  differently from the passage. Each hit's `arms` says what found it.
  `dense` sees only a step's message, so a `lexical` hit is no weaker
  for lacking it. When it returns the same hits as the default mode,
  `--mode dense` is the one to try.
- `atif-sql search '<text>' --mode dense`: rank step messages by
  meaning alone. It always returns its nearest steps, however far they
  are: read `sim` and the step before you trust a hit.
- `hybrid`, `dense` and `atif-sql embed`, which makes the embeddings
  those two need, are free under the local provider and paid under a
  hosted embedding provider, so ask first unless the person has said
  the local provider is in use.
- Codex sessions are a second corpus. Add `--agent codex` to
  `materialize`, `sessions`, `find`, `read`, or `query` to reach it.
  `search` takes no `--agent`: run
  `ATIF_SQL_AGENT=codex atif-sql search '<text>'`.

Rules:

1. Bound every search by date, and widen only when nothing it returned
   answers the question.
2. Before answering, search the days after a hit for the same terms.
   The latest statement wins.
3. Quote a person only from the `human_turns` view. Other `user` steps
   are hooks and notices.
4. A snippet or a summary is a pointer. `read` the steps before saying
   what happened, and cite the `ref` that `read` printed.
5. Leave `turn_audit` sessions out unless they are the question. They
   are automated reviews that quote other sessions. `sessions`,
   `search` and `find` leave them out already, and `--kind all` brings
   them back.
6. If the log does not hold the answer, say so, and give the dates and
   terms you tried.
7. Ask before running `atif-sql analyze --no-dry-run`,
   `atif-sql embed`, or `atif-sql search` in its `hybrid` or `dense`
   mode, whether `--mode` or `ATIF_SQL_SEARCH_MODE` selects it. They
   can call a paid model.
"""


def guide() -> None:
    """Print the guide that tells a coding agent how to answer from past sessions.

    The guide is a short Markdown section: when to look at past sessions, the
    commands an agent runs to list, find, read and query them, where a
    session's story and findings are read, and the rules for answering from
    them. Append it to the instructions file your agent reads at the start of
    a session, then ask the agent about earlier work in plain language.

    ```
    atif-sql guide >> CLAUDE.md    # Claude Code
    atif-sql guide >> AGENTS.md    # Codex
    ```

    Run it in a project directory to cover that project, or append to the
    user-level file, ``~/.claude/CLAUDE.md`` or ``~/.codex/AGENTS.md``, to
    cover every project. The output is the same Markdown on a terminal and on
    a pipe, and it opens with a blank line so that the heading starts on a
    line of its own in a file that does not end with one. The command reads no
    session, opens no corpus and calls no model.

    A second run appends a second copy. It prints the guide of the installed
    version, so after an upgrade delete the section it added from the file and
    append the guide again.

    ## Exit codes

    - 0: the guide was printed
    """
    sys.stdout.write(f"\n{GUIDE}")
