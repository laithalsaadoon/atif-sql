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

The `atif-sql` CLI holds the history of past agent sessions on this machine. Use it when a
question is about earlier work: what was asked, what was decided, what a command printed.

- `atif-sql materialize`: bring the history up to date first. Free. A session still being
  written, this one included, is not in it yet.
- `atif-sql sessions --since 7d`: list sessions, newest first, one line each.
- `atif-sql find '<terms>' --since 14d`: find where words, a path, or an error came up. Free.
  `-k N` sets how many hits come back.
- `atif-sql search '<text>'`: find by meaning when the words are unknown. It needs embeddings
  from `atif-sql embed`. Both are free with `ATIF_SQL_EMBED_PROVIDER=gemma` set and paid on
  Amazon Bedrock without it, so ask first unless the person has said the local provider is on.
- `atif-sql read '<ref>'`: read a passage word for word. Every `sessions` line and every `find`
  or `search` hit carries a `ref` to pass here.
- `atif-sql query --max-rows 50 --max-cell-chars 2000 '<sql>'`: anything else. Run
  `atif-sql schema` and `atif-sql examples` before writing SQL.
- Codex sessions are a second corpus. Add `--agent codex` to `materialize`, `sessions`, `find`,
  `read`, or `query` to reach it. `search` takes no `--agent`: run
  `ATIF_SQL_AGENT=codex atif-sql search '<text>'`.

Rules:

1. Bound every search by date, and widen only when it comes back empty.
2. Before answering, search the days after a hit for the same terms. The latest statement wins.
3. Quote a person only from the `human_turns` view. Other `user` steps are hooks and notices.
4. A snippet or a summary is a pointer. `read` the steps before saying what happened, and cite
   the `ref` that `read` printed.
5. Leave `turn_audit` sessions out unless they are the question. They are automated reviews
   that quote other sessions. `sessions` and `find` leave them out already.
6. If the log does not hold the answer, say so, and give the dates and terms you tried.
7. Ask before running `atif-sql analyze --no-dry-run`, `atif-sql embed`, or `atif-sql search`.
   They can call a paid model.
"""


def guide() -> None:
    """Print the guide that tells a coding agent how to answer from past sessions.

    The guide is a short Markdown section: the commands an agent runs to list,
    find, read and query past sessions, and the rules for answering from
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
