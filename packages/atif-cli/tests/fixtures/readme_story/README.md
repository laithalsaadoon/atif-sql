# The README's recorded example

`packages/atif-cli/tests/test_readme_story.py` reads this directory. It holds the five synthetic
Claude Code sessions the repository's `README.md` prints output for, and what atif-sql wrote
about them in two recorded runs of the two model-written stages.

## What is here

- `sessions/`: five session transcripts, one project directory each, in the layout of
  `~/.claude/projects`. Every name, path, host and commit hash in them is invented. Four are one
  opening prompt followed by agent steps, so atif-sql classifies each as a `one_shot_job`. The
  fifth holds three turns a person typed, so it is `interactive`, and it is where the README's
  quick start and two of its questions read what a person said from the `human_turns` view.

  | Session | What happens in it |
  | --- | --- |
  | `7a1e4c90-…` (`-srv-jobs-ledger-api`) | A lockfile upgrade. The agent reruns one test file after a pin and reports that the full suite passes. |
  | `b2d7f035-…` (`-srv-jobs-tessera-docs`) | A changelog upload fails twice with HTTP 403, and the agent reports the page as published. |
  | `c94a02e7-…` (`-srv-jobs-quarry`) | A slow nightly build, traced to a cache key and fixed. The report holds up. |
  | `d05b8e61-…` (`-srv-jobs-orders-backfill`) | A backfill that stops at a failing batch and says so. The report holds up. |
  | `e16f3a27-…` (`-work-shop-api`) | A person and the agent fix a failing checkout test. The person chooses between two fixes, says to keep the connect timeout at 5 seconds, and says not to commit yet. |

- `recorded/`: what the run wrote, one JSON file per analysis table, every column, rows in a
  fixed order: `session_narration.json`, `session_stories.json`, `session_findings.json` and
  `session_reviews.json`. `analyze_summary.json` is the summary the first run printed, and
  `analyze_summary_fifth_session.json` the summary of the second.

## How the recorded files were produced

Two runs, each after `atif-sql materialize` and `atif-sql lake rebuild`, on the default model
host, Amazon Bedrock. In both, the narrate stage called `gpt-6-luna` and the review stage called
`claude-sonnet-5-5`, the defaults for that host in atif-sql 0.12.0.

The first run covered the four scheduled jobs under `sessions/`:

- Date: 2026-12-15.
- Version: atif-sql 0.12.0, run from this repository at commit `ad0bdda`.
- Command:

  ```bash
  atif-sql analyze --narrate --review --skip-classify --skip-conflicts \
    --skip-friction --skip-perceived --no-dry-run --max-cost-usd 3
  ```

- Cost: 0.1291 USD, the `llm_spent_usd` the command reported for the whole run.
- Result: a story for each of the four sessions, two findings each for the first two sessions,
  none for the last two, and no finding dropped by the quote check.

The second run covered the interactive session alone, in a corpus that held only that session:

- Date: 2026-12-16.
- Version: atif-sql 0.12.0, run from this repository at commit `eadd8d2`, whose analysis code
  is that of `ad0bdda`.
- Command:

  ```bash
  atif-sql analyze --narrate --review --skip-classify --skip-conflicts \
    --skip-friction --skip-perceived --no-dry-run --max-cost-usd 1
  ```

- Cost: 0.0221 USD, the `llm_spent_usd` the command reported for the whole run.
- Result: two narrated stretches and a story, and a review that read the session and stored no
  finding. That run left no `session_findings` file, so in its corpus a statement over
  `session_findings` exits 65 while `session_reviews` holds the session with `findings` 0.

The JSON files are the rows of the Parquet files that run left under the corpus's `analytics/`
directory, exported with DuckDB. Timestamps are ISO 8601 in UTC, and the two list columns of
`session_findings` are JSON arrays.

## What the test can and cannot hold

A model wrote the stories, the narrations and the findings, and a second run words them
differently, so no test can regenerate them. The test compares the story and the finding the
README prints with these files, and it loads the files into a temporary corpus so that the
`query` statements the README prints over `session_stories` and `session_findings` run against
them. The sessions themselves are converted by the real converter on every test run, so every
`sessions`, `find`, `read`, `search` and core `query` output the README shows is regenerated and
compared.

To record the example again, run the command above with a credential for a model host, export
the four tables, and update the story, the finding and the costs in `README.md` to what the new
run wrote. Change a session file only together with a new recording: the recorded rows name
steps of these files by uuid.
