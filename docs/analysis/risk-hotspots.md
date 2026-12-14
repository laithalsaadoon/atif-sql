# atif-sql · Risk hotspots

Measured 2026-12-12 on release 0.10.0 (commit `3181bb2`). Ten files carry the most risk by the
score below, out of the 154 first-party source files that were scored. What separates them is test
coverage and three size ratchets, because both type checkers pass at zero and the scanners report two
warnings in the scored files, both in one file.

| Rank | File | Score | `C` | `H` | `W` | `U` | Trend | Citation |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `atif_converter.domain.codex_conversion` | 8.5 | 0 | 0 | 0 | 85 | → flat | `packages/atif-converter/src/atif_converter/domain/codex_conversion.py` |
| 2 | `atif_converter.domain.pricing` | 8.3 | 0 | 0 | 0 | 83 | ↑ rising | `packages/atif-converter/src/atif_converter/domain/pricing.py` |
| 3 | `atif_cli.app` | 7.8 | 0 | 0 | 0 | 78 | ↑ rising | `packages/atif-cli/src/atif_cli/app.py` |
| 4 | `atif_analytics.application.use_cases.friction` | 5.7 | 1 | 0 | 0 | 47 | → flat | `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py` |
| 5 | `atif_analytics.infrastructure.corpus_reader` | 5.3 | 0 | 0 | 0 | 53 | ↑ rising | `packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py` |
| 6 | `atif_converter.domain.enrichment` | 5.3 | 2 | 0 | 0 | 33 | → flat | `packages/atif-converter/src/atif_converter/domain/enrichment.py` |
| 7 | `atif_converter.domain.claude_code_conversion` | 5.2 | 0 | 0 | 0 | 52 | ↑ rising | `packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py` |
| 8 | `atif_converter.domain.result_signals` | 5.1 | 0 | 0 | 0 | 51 | → flat | `packages/atif-converter/src/atif_converter/domain/result_signals.py` |
| 9 | `atif_analytics.application.use_cases.review` | 4.9 | 0 | 0 | 0 | 49 | ↑ rising | `packages/atif-analytics/src/atif_analytics/application/use_cases/review.py` |
| 10 | `atif_corpus.application.materialize` | 4.6 | 1 | 0 | 0 | 36 | → flat | `packages/atif-corpus/src/atif_corpus/application/materialize.py` |

Four files outside the ten carry a signal a reader may be looking for:

| Rank | File | Score | Why it is named here |
| --- | --- | --- | --- |
| 14 | `atif_analytics.application.use_cases.narrate` | 3.5 | The other stage that runs on request and bills one call per window; `U` is 35. |
| 16 | `atif_analytics.infrastructure.parquet_cache` | 2.5 | The one unguarded IO window in the tree (`H` is 1); every analysis stage writes through it. |
| 21 | `atif_duck.infrastructure.registry` | 2.3 | Holds 27 of the 91 SQL statements built as text (ruff's count), more than any other file; `U` is 23. |
| 26 | `atif_cli.find` | 1.4 | The only file with scanner warnings at the measured commit (`W` is 2). Both sites carry bandit's marker now, which takes 1.0 off this score. |

## The score and where each input came from

`2 × T + 2 × E + 0.5 × W + 1 × C + 1 × H + U/10`. Every input is a count a command produces, tied
to lines of source. `U/10` puts a file's uncovered units on the same scale as one located defect.

| Input | What it counts | Value on this tree | Source, and when it ran |
| --- | --- | --- | --- |
| `T` | Defects a type checker located in the file | 0 in every file | `ty check` printed `All checks passed!` and pyright strict printed `0 errors, 0 warnings, 0 informations` in the `quality gates` job of the `check` workflow on `3181bb2`, 2026-12-11. Read from that job's log; not rerun. |
| `E`, `W` | `error`- and `warn`-severity findings from the scanner tier (`mise.toml:679`) | `E` is 0; `W` is 2, both in `atif_cli.find` | The open code-scanning alerts on `main` at `3181bb2`, read 2026-12-12 with `gh api 'repos/{owner}/{repo}/code-scanning/alerts?state=open&ref=refs/heads/main'`. bandit 1.9.4 was also rerun over `packages` on 2026-12-12 and reports the same five findings. |
| `C` | Size and complexity ratchets (`pyproject.toml:341-352`) that a function in the file sits at | 4, in three files | `ruff check packages --select C901,PLR0912,PLR0913,PLR0915` with each limit lowered by one, 2026-12-12. |
| `H` | Unguarded concurrency or IO windows; a window whose own docstring names its recovery does not count | 1 | Read 2026-12-12: every site under `packages/*/src` that writes, renames, or removes a file. |
| `U` | Missed lines plus missed branches under the branch-coverage config (`pyproject.toml:638`) | 1,438 in the tree, 1,238 in the scored files | The `coverage` job of the same workflow run, 2026-12-11: its `--cov-report=term-missing` table. Not rerun, because it needs the whole suite (4,889 tests, which took 17 minutes in that run's `quality gates` job). |

Notes on the inputs:

- **`U` is exact, though the job's table rounds.** The table gives each file's missed lines, and
  lists a branch that was not taken only when both of its ends ran. coverage.py's own parser
  (`coverage.python.PythonParser`) gives every branch a file holds, so a branch is counted as missed
  when its line never ran, when its destination never ran, or when the table lists it. Summed over
  the tree that is 886 missed lines and 552 missed branches, which is the job's own total: 92.46%
  of 14,692 statements and 4,380 branches. The floor is `fail_under = 89` (`pyproject.toml:663`).
- **Three kinds of file are left out of the ranking.** The twelve files of the vendored harbor
  tree are upstream's code kept byte for byte, and 126 of their 183 uncovered units are in harbor's
  validator module.
  `packages/atif-analytics/src/atif_analytics/domain/ports.py` reads as 17 missed lines of 17 because
  every import of it sits under `TYPE_CHECKING`
  (`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:68-72`), so the
  module never executes; that is a measurement artifact.
- **`C` counts four ratchets.** `max-statements = 119` is set by `_friction_async`,
  `max-branches = 39` and `max-complexity = 38` by `enrich_trajectory`, and `max-args = 19` by
  `materialize` (`pyproject.toml:342-345`, `:352`). `max-returns = 5` is met by fifteen functions
  in fourteen source files, so it singles out no file and is not counted.
- **The scanners.** Twelve alerts are open: five from bandit, four from `semgrep`, and three from
  Scorecard, which grades the repository and names no source line. bandit's two warnings are the
  `B608` findings in `atif_cli.find`, described under that file below. Its other three are
  `LOW`-severity notes: the `subprocess` import and call that read the crontab
  (`packages/atif-cli/src/atif_cli/cron.py:379`, `:385`) and a record-type constant it takes for a
  password (`packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:56`). `semgrep`
  reports three MD5 uses in `conformance/`, outside the scored tree, and the 72-hour dependency
  cooldown at `pyproject.toml:125`, which the comment at `:116-124` says is deliberate.
- **SQL built as text is audited, not scanned.** ruff counts 91 statements under `packages/*/src`
  that interpolate (`ruff check --select S608 --ignore-noqa`), in 16 files, 27 of them in the
  registry. bandit, which splits statements differently, counts 90 with `--ignore-nosec`, 28 of them
  in the registry. Each carries ruff's marker and bandit's, naming what it interpolates
  (the two in `atif_cli.find` gained bandit's after this measurement). [Tech debt](../insights/tech-debt.md)
  has the row and names the test that audits them.

Churn is not an input. One person wrote 195 of the 220 commits and every one of the 93 that change
a file under `packages/*/src`; the other 25 are `dependabot[bot]` and `github-actions[bot]` commits. The history
holds no merge commit and opens with one commit that added 276 files, so commit frequency measures
the order the code was written in. The `Trend` column still reports it: `↑ rising` means two or more
commits in the 30 days ending 2026-12-12, which is more than one standard deviation (1.59) over the
median of 0 across the 167 source files. 88 of the 220 commits fall in that window. It adds nothing to
the score, and `↓ falling` cannot occur.

## Per-file breakdown

Line ranges after a function name are the function's own lines, and the uncovered lines are from the
coverage table in the previous section.

### `atif_converter.domain.codex_conversion`

The Codex rollout conversion, ported from harbor line for line
(`packages/atif-converter/src/atif_converter/domain/codex_conversion.py:6-12`). 55 of its 85
uncovered units are one function, `_tool_call_step` (`:445-513`), which no test reaches and no
rollout can: the docstring of its caller says the `tool_call` kind is "kept for the same reason
harbor keeps it" and unreachable (`:393-394`). The score is therefore
mostly the price of parity with upstream. What is left is small and real: the grouping of events by
API call (`:271-344`) and the pricing fallback (`:595-667`) each have a few untested arms.

### `atif_converter.domain.pricing`

litellm's cost arithmetic over a vendored price table
(`packages/atif-converter/src/atif_converter/domain/pricing.py:3-14`). The uncovered units are
spread over the code that loads the table and names a model's provider: `_expand_model_aliases`
(`:379-396`), `_infer_provider` (`:431-460`), `_compile_rules` (`:351-376`), and `_coerce_rate`
(`:523-533`). Most are arms that decline to price a model, and a model the table can't price is
`NULL`, never a wrong number. The risk is a decline arm that should price, which would show up as a
missing cost, not as an error.

### `atif_cli.app`

The composition root, and the only module that imports the other members together
(`packages/atif-cli/src/atif_cli/app.py:3-9`). It has more commits than any other source file: 34,
ten of them in the window. Its uncovered units sit in `status` (`:1709-1958`, the table rendering at
`:1873-1899`), in `registered_connection` (`:2653-2764`), which every reading command opens the
catalog through, and in `materialize` (`:1023-1221`). Two of those gaps are error paths a user meets:
the exit 78 refusal when a pass is aimed at the other agent's corpus (`:1189-1198`), and the exit 64
for a malformed `ATIF_SQL_QUERY_MEMORY_LIMIT` or `ATIF_SQL_QUERY_THREADS` (`:2704-2713`). It builds
no SQL text of its own: `search_rows` (`:3973`) binds its values as parameters.

### `atif_analytics.application.use_cases.friction`

The tiered friction detector: a human-turn filter, a pattern-match tier, deterministic stamps, and a model
call for the rest
(`packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:3-28`). One function
carries both signals at the measured commit. `_friction_async` (`:259-526`) sets the
`max-statements = 119` ratchet there and holds most of the file's 47 uncovered units, among them
the row a pattern match writes (`:224-238`, which on the cited tree sits in `_fast_tiers`,
`:212-257`, where ruff counts 116 statements in `_friction_async`), the exit taken when the fast
tiers answer everything (`:389-395`), and the stop at the dollar ceiling (`:423-433`). That last arm decides which sessions are left for the next run when the money runs out,
and no test executes it.

### `atif_analytics.infrastructure.corpus_reader`

What every pipeline reads sessions through
(`packages/atif-analytics/src/atif_analytics/infrastructure/corpus_reader.py:3-11`). Its uncovered
units are the arms for files that are absent or unreadable: `read_tool_result_file` (`:303-334`),
which fetches a persisted tool result from the session's source archive for narrate,
`read_task_notices` (`:342-381`), and `complete_session_dirs` (`:212-225`). Each logs and returns
nothing, so a failure here reads downstream as a shorter transcript.

### `atif_converter.domain.enrichment`

A pure pass that restores record identity and authorship marks after conversion
(`packages/atif-converter/src/atif_converter/domain/enrichment.py:3-25`). It exists because the
ported conversion, like harbor's, puts no record identity on a step, so the pass re-walks the
records in harbor's order (`:27-31`). `enrich_trajectory` (`:241-456`) sets two ratchets,
`max-branches = 39` and `max-complexity = 38`. The uncovered arm that matters is the user-step
mismatch (`:394-403`): it logs a warning and stops attributing user steps from that step on, so it
narrows what enrichment covers without failing.

### `atif_converter.domain.claude_code_conversion`

The Claude Code conversion, ported from harbor with its structure kept recognizable
(`packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:6-18`). Its 52
uncovered units are thinly spread over the event normalizers and `_estimate_step_costs`
(`:447-531`), where the arm that swallows a pricing error into "unpriced" is untested
(`:506-513`). The live parity test covers more of this file on a machine that has transcripts, and
CI has none.

### `atif_converter.domain.result_signals`

The second pass after conversion, which writes typed tool outcomes, attachments, and subagent fields
under `extra` (`packages/atif-converter/src/atif_converter/domain/result_signals.py:3-12`). No
function holds more than three of its 51 uncovered units. They are single defensive arms across its small parsers, so the score reflects the file's size (419 statements, 216 branches) more than
one gap.

### `atif_analytics.application.use_cases.review`

The review stage: a triage call, then review calls whose findings pass a quote check before they
are stored (`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:3-47`). The
uncovered units are in the run loop, not the check: `_review_async` (`:861-935`), where the stop at
the dollar ceiling (`:887-895`) and the handling of a failed call (`:901-903`) are untested, and
`_pending` (`:782-859`), where the retry-queue drain (`:811-819`) and the skip by session kind
(`:841-842`) are. As in friction, the least-tested arms are the ones that decide what a later run
picks up.

### `atif_corpus.application.materialize`

The materialize pass (`packages/atif-corpus/src/atif_corpus/application/materialize.py:3-24`).
`materialize` (`:1501-1830`) sets the `max-args = 19` ratchet. Eight of its 36 uncovered units are
the pool worker's setup and task functions (`:816-862`), which run in spawned processes that the
coverage run does not follow (`pyproject.toml:639`), so they read as missed although the pool tests
execute them. The gaps that are real are the arm at
`packages/atif-corpus/src/atif_corpus/application/materialize.py:1253-1258`, for a session with no
source and an unreadable metadata file, and the failure of a re-conversion from the archive
(`:1756-1762`).

### `atif_analytics.infrastructure.parquet_cache`

Rank 16, and described here because it holds the one `H`. `write_part` writes a new
`part-<time_ns>.parquet` straight into the directory that readers glob
(`packages/atif-analytics/src/atif_analytics/infrastructure/parquet_cache.py:102-103`, `:86`), with
no write-then-rename. Readers drop a file of 16 bytes or fewer (`:32`, `:60`), which catches a stub
and not a larger shard that is still being written; such a shard reaches `pl.read_parquet` (`:129`)
and fails there. One process appends per corpus in the scheduled run, so the window needs a second
`analyze`, or a `query` over the analytics views, at the moment of a write. Narrate and review write
their rows through the same call
(`packages/atif-analytics/src/atif_analytics/application/use_cases/narrate.py:594-602`,
`packages/atif-analytics/src/atif_analytics/application/use_cases/review.py:400-403`).

### `atif_cli.find`

Rank 26 at the measured commit, on the tree's two scanner warnings. `_FIND_SQL` and
`_FIND_ALL_CORPORA_SQL` (`packages/atif-cli/src/atif_cli/find.py:72-78`, `:83-88`) are f-strings
over module constants. At that commit each carried `# noqa: S608` without `# nosec B608`, so ruff
was satisfied and bandit reported both as `B608` at `MEDIUM` severity. Each carries both markers
now, naming what it interpolates, and every value in them is a bound parameter (`:69-71`). The
file still sits outside the AST audit that reads the other SQL builders.

## See also

- [tech debt](../insights/tech-debt.md)
- [impact analysis](../insights/impact-analysis.md)
- [dead code](dead-code.md)
- [module map](../architecture/module-map.md)
- [processes](../behavior/processes.md)
