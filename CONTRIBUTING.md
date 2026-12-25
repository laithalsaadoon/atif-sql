# Contributing to atif-sql

atif-sql is a uv workspace whose root is also the one published distribution:
`pyproject.toml` carries both a `[project]` table (the single `atif-sql` wheel,
which bundles every module tree) and `[tool.uv.workspace] members =
["packages/*"]`. The packages under `packages/` are development members,
not install targets. Everything below is read off the
checked-in config (`mise.toml`, `pyproject.toml`, `lefthook.yml`, and
`AGENTS.md`), so if a claim here and a config file disagree, the config file
wins and this document is the bug.

## First-time setup

```bash
mise trust && mise install && mise run install
```

`mise install` provisions the toolchain pinned in `mise.toml` (`[tools]`:
Python 3.13, the latest `uv`, pyright, `actionlint` and the `shellcheck` it calls, the security
scanners, `node` and `pnpm` for the docs site, and Vale,
each resolved through `mise.lock`; `min_version = "2026.8.1"`). `mise run install`
is `uv sync --all-packages` and depends on `hooks:install`, so it also installs
the lefthook git hooks in the same step.

Python is 3.13 rather than 3.14 on purpose: `mise.toml`'s header records that
harbor (a dev dependency, for the test oracles) floors at
`Requires-Python >=3.12` and 3.13 is the safe pick while harbor's dependency chain
settles on 3.14.

Drive every command through `mise run <task>` rather than calling `uv`, `ruff`,
or `ty` directly. The mise `[env]` block sets `PYTHONDONTWRITEBYTECODE=1` and
`UV_LINK_MODE=copy`, and `[settings] python.uv_venv_auto = "create|source"`
creates and sources the workspace venv; a bare tool invocation can miss all of
that. `mise tasks` lists the tasks with their descriptions, and `mise run hooks:uninstall`
removes the git hooks that `install` put in.

## Definition of done: `mise run check`

`[tasks.check]` in `mise.toml` names its gates in `depends`, and all of them must pass. This
table follows that list, one row a gate:

| Task | Command | What fails you |
| --- | --- | --- |
| `lint` | `uv run ruff check .` | the broad `select` list in `[tool.ruff.lint]` |
| `fmt` | `uv run ruff format --check .` | formatting; `mise run fmt:write` applies it |
| `typecheck` | `uv run ty check` | `[tool.ty.rules] all = "error"`, and `[tool.ty.terminal] error-on-warning = true` means a warning is also a failure |
| `typecheck:pyright` | `pyright` | an error under `[tool.pyright]`, which sets `typeCheckingMode = "strict"` over the same trees |
| `lint:imports` | `uv run lint-imports` | the import contracts below |
| `lint:workflows` | `actionlint` | a workflow under `.github/workflows` that `actionlint` rejects (syntax, expressions, runner labels, `shellcheck` over each `run:` block) |
| `lint:hooks` | `uv run lefthook validate` | a key in `lefthook.yml` that lefthook's own schema rejects |
| `lint:pnpm-lock` | `python3 scripts/verify_single_yaml_document.py site/pnpm-lock.yaml` | `site/pnpm-lock.yaml` holding more than one YAML document, which GitHub's dependency graph cannot read |
| `security:vex:check` | `uv run python scripts/vex_to_osv_config.py ... --check` | either `osv-scanner.toml` (root, beside `uv.lock`, and `site/`, beside `pnpm-lock.yaml`, since osv-scanner reads only the config in a lockfile's own directory) or the `allow-ghsas:` line of `.github/workflows/dependency-review.yml` drifting from `security/atif-sql.openvex.json`, or a ledger PURL version that `uv.lock` or `site/pnpm-lock.yaml` no longer locks; `mise run security:vex` re-renders both |
| `docs:prose` | `python3 scripts/vale_gate.py` | an error-level Vale alert in `docs/**/*.md`, `site/authored/**/*.md`, `README.md`, `AGENTS.md` or `CONTRIBUTING.md`, a run that checked fewer files than that scope holds, or a glob that matched fewer files than its floor in `scripts/vale_gate.py` (`docs/**/*.md` at least 15, `site/authored/**/*.md` at least 8, each root file at least 1), or a rule whose warnings rose past its count in `.vale-baseline.json` (or that warns and is not in it); a baseline that is missing, empty, or does not parse fails as well. `.vale.ini` names the rules and why each one below error sits there, and a new term goes in `.vale/styles/config/vocabularies/atif-sql/accept.txt` |
| `test` | `uv run pytest --no-header -q` | `[tool.pytest.ini_options] testpaths = ["packages/*/tests", "fuzz", "conformance/tests"]` |

Most gates declare `sources`, so mise skips one whose inputs have not moved by
mtime (`typecheck:pyright`, `lint:pnpm-lock`, and `docs:prose` run every time). Run `mise run --force check` when you want them all to execute anyway.

## Beside the gate: coverage and the other required checks

`mise run check` is what to run before a push. A pull request then has to pass the jobs that
the branch rules on `main` require (RELEASING.md lists them under `main checks`), and four of
them run a task that `check` leaves out. The two `check.yml` jobs install with
`mise run install:ci`, which is `uv sync --locked --all-packages` with no hooks, so a stale
`uv.lock` fails there too:

| Required job | Workflow | What it runs |
| --- | --- | --- |
| `quality gates` | `check.yml` | `mise run lock:check`, then `mise run check` |
| `coverage` | `check.yml` | `mise run test:cov`: the suite under branch coverage, failing below the floor that `[tool.coverage.report] fail_under` sets in `pyproject.toml` |
| `build and gate the docs site` | `docs.yml` | `mise run docs:prose`, then `mise run docs:gate` (the next section) |
| `scanners` | `security.yml` | `mise run security`: every `security:*` scanner that `[tasks.security] depends` lists, each reporting to GitHub code scanning (`mise run security:<name>` runs one alone). A finding doesn't fail the task; a scanner that wrote no usable report does |
| `codeql analysis` | `codeql.yml` | CodeQL over the Python source |
| `dependency diff review` | `dependency-review.yml` | the dependencies the pull request adds: one with a known vulnerability of high or critical severity, or one under a GPL, AGPL, or SSPL license, fails it |

Run `mise run test:cov` before pushing a change that adds code: `check` runs the same suite
without measuring it, so `check` can pass on a tree that falls below the floor. The floor
was set just under the suite's measured coverage. Raise it when the suite climbs, and treat
lowering it like relaxing any other gate.

The Vale warnings are a ratchet, not a free pass. `.vale-baseline.json` holds each rule's warning
count over the scope in the table, and `docs:prose` names any rule that rose. Reword the sentence that
added the warning; `vale <file>` lists them. When a change lowers a count, the gate passes and
prints `lower the baseline: mise run docs:prose:baseline`: run that task and commit the file with
the change. A baseline only goes down in review, so a diff that raises a count in it needs the
same scrutiny as a widened `ignore` list.

`Google.EmDash` is an error, not a ratchet: a dash with a space on each side (a line break counts as
a space) fails `docs:prose` on its own. Write a colon, comma, period, or parentheses in its place,
whichever keeps the sentence's sense; `.vale.ini` says why the rule sits at error.
`SECURITY.md`, `RELEASING.md` and `CONFORMING.md` are outside the gate's scope, so nothing fails
on a dash there: they follow the same rule by hand, and `mise exec -- vale <file>` lists one
file's alerts.

## The docs site: `mise run docs:gate`

A change under `docs/` or `site/`, or to `README.md`, also needs
`mise run docs:install && mise run docs:gate`, which
`check` leaves out because it needs node and a site build. CI runs it in `.github/workflows/docs.yml`,
and the pre-push hook runs its link crawl when a push touches either tree or the README. A code change can break
a page too: a citation such as `` `packages/atif-cli/src/atif_cli/app.py:675` `` names lines, and
code that moves leaves the citation pointing at whatever took its place. `docs:citations` runs on
every push and in `docs:gate`, and `mise run docs:citations:fix` re-points every citation it
reports as moved.

| Task | Command | What fails you |
| --- | --- | --- |
| `docs:build` | `pnpm run build` in `site/` | a relative link the build left unresolved (`starlight-links-validator` with `errorOnRelativeLinks`), a fragment naming no heading, or a citation to a path absent at the pinned commit |
| `docs:links` | `python3 scripts/docs_links.py dist` | any internal `href` or `src` in `site/dist` (pages, head, raw `.md` twins, the `llms.txt` bundles) that GitHub Pages would answer with a 404, hidden paths included, or a fragment naming no `id`; also 0 pages, 0 internal links, or a page of the content collection with no route or twin in the build |
| `docs:citations` | `python3 scripts/docs_citations.py` | a citation naming a file git does not track, a line past the end of its file, or a shorthand with no antecedent; or, against the base commit, a citation on a doc line you left alone whose cited lines moved (fixable with `docs:citations:fix`) or were removed or rewritten |
| `docs:gate` | `pnpm run check && pnpm run test` in `site/`, after `docs:citations`, `docs:build`, and `docs:links` | `astro check` and the `vitest` probes over `site/dist` |

`mise run docs:links:live` runs the same crawl over the deployed site, from its sitemap. The
`live-links` job in `docs.yml` runs it after every deploy and every Monday, and fails on any
internal link that does not answer 200.

The two bundles an agent loads whole, `llms-full.txt` and `llms-small.txt`, carry every table
without the padding that aligns its columns: `site/src/lib/llms-tables.ts` takes it out after the
build, because a table padded to its widest cell costs that width in every row.
`site/tests/llms-bundles.test.ts` holds `llms-small.txt` under a ceiling in bytes. When it fails,
shorten what tipped it or decide whether a page belongs in the bundle. Don't raise the number.

### Where each page's text lives

The site publishes three kinds of text, and each is edited in a different place. Every authored
page has an "Edit page" link that opens its file under `site/authored/`, where a token marks
the text that comes from the README.

| Pages | Edit | How the text reaches the site |
| --- | --- | --- |
| The opening of Quick start, Use it with your agent, Ready-made questions, and How it works | `README.md` | Each page under `site/authored/` holds `GENERATED-README-SECTION` and the GitHub anchor of one `##` section of the README. `site/scripts/authored-pages.mjs` writes that section's body in its place, so the README and the site hold one text. `packages/atif-cli/tests/test_ready_made_questions.py` holds each row of the ready-made questions in the README to the catalog: the macro's call form, its argument count, and what it requires. |
| The rest of those four pages, What you can do, Why it exists, the landing page, and For agents | The page's file under `site/authored/` | Copied as written. Below its token, a page holds the depth the README leaves out. `packages/atif-cli/tests/test_task_page.py` fails unless What you can do has a row for every command the CLI registers. The rules for answering from the log belong to the guide in the README: `packages/atif-cli/tests/test_agent_rules.py` fails unless For agents and `AGENTS.md` repeat each one in bold, in the guide's words and order, and `packages/atif-cli/tests/test_guide_cli.py` fails unless `atif-sql guide` prints the guide word for word. |
| Architecture, Behavior, Reference, and the Internals group | `docs/` | Copied by `site/scripts/sync-ccu.mjs`, which adds each page's title. |

An included section is edited for the site as it is copied, and `site/scripts/readme-sections.mjs`
states each rule:

- Its subsections sit one level under the page title, or under the authored heading that
  precedes the token.
- A link to another heading of the README goes to the site page that includes that section. A link
  into `docs/` goes to the published page, a link to any other file of the repository goes to
  GitHub, and a link the README writes in full to `https://laithalsaadoon.github.io/atif-sql/`
  goes to the page it names.
- A GitHub alert such as `> [!TIP]` becomes the Starlight aside of its kind, and a Mermaid fence
  with no caption takes the nearest heading as its caption.
- Text between `<!-- readme-only:start -->` and `<!-- readme-only:end -->` is left out, markers
  included. GitHub and PyPI hide the two comments, so the README can tell a reader there that
  the full account is on the documentation site, and the sentence stays off the page it
  points to. A span wraps whole blocks or part of a paragraph, sits inside one section, and
  does not nest. A marker that begins a line stands alone on it, because GitHub and PyPI read
  a line that begins with `<!--` as HTML and show the rest of it as written, a link included.
  Inside a paragraph, open the span at the end of a line.
  `packages/atif-cli/tests/test_markdown_renders.py` fails on a marker line that carries text.

The build stops, with the page and the token, on a section the README does not have or that has
no text left for a page, a link to a file or a heading that does not exist, a link to a heading
whose title another README heading repeats, or a construct the copy cannot carry: an HTML
comment other than those two markers, an HTML tag that is not closed or that links a path of
the repository, an image stored in the repository, or a reference link or footnote defined
outside the section. A `readme-only` marker with no partner stops it too, with the README line.

Three rules keep the README and the site together:

- **Every `##` section of the README has a decision.** `site/tests/readme-sections.test.ts` fails
  on a section that no page under `site/authored/` includes, unless `README_ONLY_SECTIONS` in
  `readme-sections.mjs` names it with the reason it stays in the README.
- **A product page joins the navigation by name.** The sidebar is built in
  `site/src/lib/content-tree.ts`, in five groups that run from the product to the code (Start
  here, Use it, How it works, Reference, Internals). To add a product page, write the file under
  `site/authored/`, add it to `PRODUCT_PAGES` there, and add its name to `promote` in
  `site/src/lib/llms-patterns.json` so that it leads `llms-full.txt` and `llms-small.txt`. The
  `promote` list is quoted in `security/atif-sql.openvex.json`, so change that statement and run
  `mise run security:vex`. Raise the floor for `site/authored/**/*.md` in `scripts/vale_gate.py`
  with it. `site/tests/product-pages.test.ts` fails on a page under
  `site/authored/` that `PRODUCT_PAGES` does not name, because such a page is in no sidebar
  group and not in `llms.txt`.
- **A hand-written link is a relative `.md` path, as GitHub renders it.** From a page under
  `site/authored/`, `quickstart.md` names another authored page and
  `../../docs/reference/cli.md#query` names a docs tree page. The build turns both into the
  page's route, and into its raw Markdown twin on the Markdown surface.

## Fuzzing: `mise run fuzz`

The two transcript converters read files nobody here wrote, so both are fuzzed with
[Atheris](https://github.com/google/atheris). `fuzz/transcript_targets.py` holds the targets: each
writes one input to disk as a Claude Code session, a Codex rollout, or a zstd-compressed Codex
rollout (`codex_compressed`, whose input is the `.jsonl.zst` file's bytes) and runs both use cases
that read it. The first is the ATIF v2 one materialize runs (`emit_claude_code_v2`,
`emit_codex_v2`), called as the corpus adapter calls it, with the source archive writer. The
second is the ATIF v1 one (`convert_and_audit`, `convert_codex_and_audit`), which the package
still exports and the conformance tool still runs. The compressed target runs
with the reader's decode bounds lowered (8 MiB, 1 MiB a line, 20,000 lines, 100,000 JSON values),
so that an input of fuzzing size can land on either side of each one; the hostile inputs under
`fuzz/regressions/codex_compressed/` hold the shipped bounds. A `DomainError` is the
converter's documented rejection of bad input, and so is an ATIF v2 document the validator of
the SDK has an ERROR for, which the corpus adapter refuses to store. Any other exception is a
finding, and
so is a successful conversion whose artifacts the corpus could not store: a document line that is
not a strict JSON object, a record that names another session, a stored document the validator
refuses when it reads it again, a loss report whose counts do not sum to its census, or an
archived source file that is not the bytes that were converted. Two more are findings because
the session would have rows missing or none: an events stream the SDK cannot consolidate (the
emitters wrote every event of it), and a step marked as a copy of another trajectory that holds
an event no step of the session's own holds.

| Task | Command | What fails you |
| --- | --- | --- |
| `fuzz` | `uv run --group fuzz python fuzz/run_fuzzers.py` | a crash, a timeout or an out-of-memory input in any target; a target missing its harness, seeds or dictionary; atheris absent; or a run that executed no input |
| `fuzz:claude-code`, `fuzz:codex`, `fuzz:codex-compressed` | the same, for one target | the same, for that target |

`ATIF_SQL_FUZZ_SECONDS` sets each target's time bound (default 60). atheris sits in the optional
`fuzz` dependency group, which only installs on Linux x86_64 (it publishes no other wheel), so
`fuzz` stays out of `check`. `check` still replays the committed seeds in `fuzz/corpus/` through
the same targets (`fuzz/test_fuzz_seed_corpus.py`), and `.github/workflows/fuzz.yml` runs `fuzz`
weekly and on pull requests that change the converter or `fuzz/`.

A finding lands in `fuzz/out/<target>/artifacts/` (CI uploads it as `fuzz-findings`). Replay it
with `uv run --group fuzz python fuzz/fuzz_<target>.py <artifact>`, fix the converter, and add
the input to `fuzz/regressions/<target>/` so `check` keeps it fixed (a seed in `fuzz/corpus/`
must convert, and a fixed crash is usually a rejection). A `codex_compressed` finding is often a
file that does not decode to its end, and `packages/atif-cli/tests/test_synthetic_ids.py` fails
on a compressed file it cannot read through. Commit such a finding in one of two forms, and
list it there beside the seed it comes from: the opening bytes of a seed in `CUT_SHORT` (a
frame cut short), or a seed with at most eight bytes overwritten in place in `DAMAGED` (a
frame a changed byte breaks). Either way the file holds nothing its seed does not. A new target is a function in
`TARGETS`, a `fuzz_<name>.py` harness, a `fuzz/corpus/<name>/` seed directory and a
`fuzz/<name>.dict` dictionary; `fuzz` fails until all four exist.

Never reach green by relaxing a gate. Widening an `ignore` list, adding a
blanket per-file ignore, or deleting a contract is a change to the project's
standards, not a fix to your branch. Raise it in the pull request instead.

## Conformance: `mise run conformance`

atif-sql sits between three things that other projects define and move without telling this
repository. They are the session files of Claude Code, the rollouts of Codex, and ATIF (the
spec, the models and validator vendored from harbor, and the `atif` SDK whose adapters write
ATIF v2). A record type the converter has never seen is dropped
without an error, so a format change shows up as a converter that reads less, not as a
failure. The conformance tool runs sessions through the whole chain and reports, for each
point of it, what no longer holds and the file to fix:

```text
Claude Code session --+
                      +--> ATIF <-- atif-sql (the lake, the views, the SQL engine)
Codex rollout --------+
```

The tool lives in `conformance/`, beside `fuzz/` and for the same reason: it is development
tooling with its own data and tests, run by path (`uv run python conformance/run.py`), and no
wheel or sdist carries it. No `atif-sql` command reaches it. This section says what the tool
is made of. [CONFORMING.md](CONFORMING.md) is the runbook for the day an upstream publishes a
release: which task to run, how to read each row, and where each kind of fix goes.

| Task | What it runs |
| --- | --- |
| `conformance` | every session source for both agents through every leg |
| `conformance:offline` | the committed fixtures through the legs that need no network: what a pull request runs |
| `conformance:claude-code`, `conformance:codex` | one agent's sessions through the `shapes`, `convert`, `oracle`, and `engine` legs: the task for a new release of that CLI |
| `conformance:atif` | the `atif` leg: the task for a new harbor release |
| `conformance:oracle` | the `oracle` leg over the fixtures: the task for a new `atif` SDK release (`--atif-version X`) |
| `conformance:engine` | the `engine` leg over the fixtures |
| `conformance:upstream` | the release watch, described below |
| `conformance:test` | the tool's tests and the release watch's tests |

Arguments after the task name go to the tool (`mise run conformance:codex --newest 5`), and
`uv run python conformance/run.py --help` lists them.

Sessions come from three sources behind one interface. `fixtures` are synthetic sessions
committed under `conformance/fixtures/`, in each agent's own directory layout. `local` is a
directory of real sessions read in place, by default your own `~/.claude/projects` and
`~/.codex/sessions` when they exist (`--claude-dir`, `--codex-dir`, and `--newest` to bound
how many it takes); nothing from it is copied into the repository. A default directory that
is absent leaves no row unless the run names the source (`--source local`), which makes it
`not-run`. `live` records fresh
sessions by driving the installed `claude` and `codex` through the scripted scenarios under
`conformance/scenarios/`, in a throwaway configuration directory, against a stand-in for the
model endpoint on `127.0.0.1` that replays scripted responses. The real CLI then writes a
real session file at its real version, no model is called, and no credential is read. The
CLI's proxy variables point at the stand-in too, so a call it tries to make to another host
is refused and named in the report. `--claude-bin`, `--codex-bin`, `--claude-code-version`
and `--codex-version` choose the binary and the version it must report; `--real-model`
records against the real model with your own credentials, and is never the default. A
recording against the stand-in also knows what each session must hold, since the stand-in
scripted every answer, and hands that to the legs with the sessions.

A leg is a group of checks. `shapes` compares the record types, subtypes, content block
types, keys and CLI versions in the sessions with the allowlist, `conformance/known_shapes.json`.
The keys go below a record's first level where the conversion reads: the message of a
Claude Code record, the token counts of a Codex event, each content block, and the
sidecar file of a subagent. A renamed member there is a new key, and without those lists it would pass.
For Claude Code it also lists every file under a session's side directory by form and holds
the forms to the `side_files` section (the `side-files` row), because a release can add a
file there without changing a record: 2.1.339 and later write `subagents/model-calls/calls.jsonl.record`.
`convert` puts each session through the converter (the v2 use cases that `materialize` runs), the
validator of the official `atif` SDK as `atif validate --strict` runs it, and the price
table, and then asks whether the document still carries what the session held (the
`values` row): over any source that no kind of value is missing from the whole set, and
over a recording that each session carries every value its scenario scripted. `oracle`
converts each session twice, with this repository's ATIF v2 emitters and with the
`claude-code` and `codex` adapters the `atif` SDK ships, and compares what the two documents state:
the trajectories and their links, the steps by source and start time, the actions by id and
name, the kind of each canonical overlay, exit codes, approvals, the four token counts, the
compaction steps, and the SDK validator's findings about each. Every difference is held to
`conformance/oracle_differences.json`, where an entry says the official adapter is wrong
(with the SDK file and line), that this repository's output carries more (with the
field), or that neither is wrong and the emitter decided (with what that gives up). A value
only this repository's output states is accepted when it is the one the raw log states. A
difference no entry accepts is drift, and over the fixtures so is an entry no session
shows. The SDK release is the one `uv.lock` pins, run with the dev environment's
interpreter and no network, or the one `--atif-version` names, built in a throwaway
environment. `atif` installs a harbor release into a throwaway environment (`uv run --isolated`,
so the workspace and `uv.lock` stay as they are) and holds the vendored model and validator
files, the `Trajectory` JSON Schema, the accepted spec versions, the ATIF major versions the
release writes, and the ATIF v1 trajectory the converter's v1 use case writes for each session
to it: the newest release `uv` resolves, or the one `--harbor-version` names. `engine` runs
the path after conversion in a temporary corpus and lake: the `materialize` use case, `lake
rebuild` and `lake verify`, every catalog view and macro, every derived example query (the row
names the ones that returned no row), and a comparison of each stored document with its rows, in
counts and in values: every message, model name, tool name, call id, and text result is
compared as a digest, so a column that reads the wrong member is seen and no session text
reaches the report. It then does the same for trajectories written
by harbor's own models with no transcript behind them, so the engine is held to ATIF and not
only to what the converter happens to write. The analytics views are outside it: they read
the output of the analyze pipelines, which no session produces.

The isolated environment resolves under this repository's `[tool.uv] exclude-newer = "72 hours"`
rule and any `exclude-newer-package` entry beside it, so a harbor or `atif` release less than 72 hours
old that no such entry admits cannot be installed, and its rows are `not-run` and say so.
An entry left in place after the window has reached its instant keeps every later harbor
release out, and the `upstream-release` row says to delete it.

Every leg reports rows of one shape: the point of the chain (`claude-code`, `codex`, `atif`
or `engine`), the upstream version tested, the check, a status, the evidence, and where to
fix it (a file and, where known, the symbol or allowlist section in it). A status is `pass`,
`drift` (something in this repository has to change), or `not-run` (the check did not look,
and says why). A row is identified by its check, its point and its session source; the
`atif` and `engine` rows cover both agents of a source and label each agent's part of the
evidence. The Markdown report on stdout lists the drift rows first, as a work list:
make the change each row names and run the task again until it lists none. `--json-out`
writes the same rows as JSON.

| Exit code | Meaning |
| --- | --- |
| 0 | every row passed |
| 1 | at least one row is drift |
| 3 | no drift, and at least one row could not run, or the report has no row |
| 2 | usage error, which includes a selection that leaves no leg or no source to run |

Evidence holds names, counts, digests, and paths. The one thing that can quote a session is
an error message, so over the `local` source the report gives an error's type and withholds
its message; `--quote-errors` prints it. An oracle row names a difference by its field and a
few words from a closed vocabulary, and over the `local` source it leaves out the id of the
record the difference sits on.

A full run reads your own sessions, drives an installed Claude Code and Codex, and reaches
the network, so it stays out of `check`. Its tests run under `check`, and one of them is the offline run over
the fixtures, so a change to the converter that breaks the chain on the fixtures fails there.

A new leg is a module under `conformance/atif_conformance/legs/` that exports a `Leg`, and a
new source one under `sources/` that exports a `Source`; `atif_conformance/registry.py` lists
both. `atif_conformance/model.py` documents what each receives and returns.

### What moved upstream: `mise run conformance:upstream`

The release watch is the trigger: it says which releases to run the tool for.
`.github/conformance-pins.json` holds, for each upstream, the release this repository was last
verified against and the date.
`scripts/conformance_release_watch.py check` compares those pins with what is published, and
`.github/workflows/conformance.yml` runs it every day, then runs the tool against each release
that is newer than its pin.

| Upstream | Releases come from | Notes come from | Structure check |
| --- | --- | --- | --- |
| Claude Code | the `npm` registry document of `@anthropic-ai/claude-code`, up to its `latest` dist-tag | the `## X.Y.Z` sections of `CHANGELOG.md` in `anthropics/claude-code` | none |
| Codex | GitHub releases of `openai/codex` tagged `rust-vX.Y.Z` | each release body | the enums `ResponseItem` and `RolloutItemWire` at the newest tag |
| harbor | GitHub releases of `harbor-framework/harbor` | each release body | none |
| atif | the PyPI document of `atif`: final versions with a file that is not yanked | the body of the GitHub release of `harbor-framework/atif` tagged `python-vX.Y.Z` | none |

A release GitHub marks `draft` or `prerelease` is skipped, and so is a PyPI version that is
not a final `X.Y.Z` or that was yanked; the report names a yanked one. A PyPI version with
no GitHub release tagged for it is listed with no notes found and links to its PyPI page. The Claude Code pin follows
`latest` because that is the build a plain install delivers, so it is the first one whose
session files a maintainer can produce and check. The `next` dist-tag runs ahead of it and
`stable` trails it; the report shows where both stand without counting them.

For every release newer than its pin the report lists the note lines that match a term in
`.github/conformance-terms.json`, with the matched terms beside each line. The file holds
named term groups and, per upstream, the groups that apply; a term matches at the start of a
word in any case, so `persist` also finds `persisted`. A match is a prompt to read the line. A
release can change the format without saying so, which is why Codex gets the second check: the
script fetches the two enums that define the rollout wire format, derives the name `serde`
writes for each variant, and requires each to be a key of `codex.response_item_types` or
`codex.record_types` in `conformance/known_shapes.json`.

Claude Code has no such check. It publishes no source for its session files, and its `npm`
package is a compiled binary that gives no steady place to read record type names from. Of
four releases tried on 2026-12-09, 2.1.332 and 2.1.337 held the names in one table a script
could find, 2.1.300 had no such table, and 2.1.341 no longer held the quoted names at all. So
this side reads release notes only, and the check against real session files is
`mise run conformance:claude-code` with that release installed.

| Exit code | Meaning | The scheduled run |
| --- | --- | --- |
| 0 | no pin is behind, and the Codex enums match `conformance/known_shapes.json` | green |
| 3 | releases newer than a pin are pending review | green, with one open issue per upstream |
| 4 | a Codex enum writes a name `conformance/known_shapes.json` does not list | red |
| 1 | a fetch or a parse failed; an enum that moved or no longer parses counts as one | red |

The scheduled workflow has three jobs. `watch` runs that check. `conform` runs once per
upstream that has a pending release. It has read access only, and no step is handed a
token. For Claude Code and Codex it installs the release from `npm` into a temporary prefix
(lifecycle scripts off) and runs `mise run conformance:claude-code --source live` or
`mise run conformance:codex --source live` against that binary; for harbor it runs
`mise run conformance:atif` and `mise run conformance:engine` with `--harbor-version`; for
the `atif` SDK it runs `mise run conformance:oracle` with `--atif-version`. It
tests up to three releases per upstream in a run: when more are pending it takes the oldest
two, where a change first shows, and the newest, which is the one the pin moves to, and
names the ones in between as not run. `issues` is the only job that can write, and it reads
the other two jobs' artifacts and nothing an upstream published.

Pending releases stay green on purpose, and so do drift and not-run rows on a new release:
they are work for a person, and a run that is red every day until someone does it stops
being read. Red means the workflow could not do its job: the watch's exit codes 1 and 4, a
release that could not be installed, or a run of the tool that ended without a report that
agrees with its exit code. The issue is the record. Its title names the upstream and the
newest version. Its body lists what the conformance tool found on each tested release (the
verdict, each drift row with its `fix here` lines, each not-run row with its reason), the
releases since the pin, the flagged lines, the enum comparison, and a checklist. The
workflow rewrites it when the upstream state or a tool result changes and closes it once the
pin has caught up. The first line of the issue carries a digest of the state it was written
for, and a run compares that digest and never the text, so ticking the checklist or editing
the issue does not bring on a rewrite. The digest covers each open row's identity and
`fix here` lines and leaves out its evidence, because a fresh recording names new session
files on every run. A rewrite replaces the text and clears the checklist. To set an upstream
aside, close its issue: no new one opens until the state changes, which a newer release or a
different finding does. Note text and text from a tool report sit inside fenced blocks, so a
handle or a pull request number in either notifies nobody. An upstream whose results are
missing or incomplete keeps its issue as it is, and the job fails so the gap is seen. A run
started by hand only reports, unless its `sync_issues` box is ticked.

To move a pin, start from the issue's drift rows and do what its checklist says for that
upstream ([CONFORMING.md](CONFORMING.md) walks through it), then edit
`.github/conformance-pins.json` in the same pull request:

- **Claude Code or Codex.** With the new release installed, run
  `mise run conformance:claude-code` or `mise run conformance:codex` and fix each drift row at
  the file it names. The last row left is the version itself: set `verified_through` in
  `conformance/known_shapes.json`, then `version` and `verified_on` in the pin, and `tag` for
  Codex.
- **harbor.** Follow the harbor bump described later in this file, then set `version`, `tag`
  and `verified_on`. A test holds the harbor pin equal to `UPSTREAM_VERSION`, and another
  holds each pin equal to the matching `verified_through`.
- **atif.** Run `mise run conformance:oracle --atif-version X` and fix or classify each
  drift row as CONFORMING.md describes. Then move the SDK: write `atif[pydantic]==X` in the
  three manifests that require it and in `PINNED_SDK_REQUIREMENT`, and run `uv lock`. Set
  `atif_version` in `conformance/oracle_differences.json` once each cited SDK line is read at
  that release, and set `version` and `verified_on`. Tests hold the manifests, the lock, the
  classification file and the pin to each other.

`mise run conformance:upstream` runs the same check from a laptop; it needs the network, so it
stays out of `check`. Set `GITHUB_TOKEN` or `GH_TOKEN` when the 60 requests an hour that
GitHub allows without one get in the way. The parsers and the whole check run offline in
`packages/atif-cli/tests/test_conformance_release_watch.py`, which `check` runs and which the
workflow runs with the tool's tests on a pull request that touches the script, the pins, the
terms, anything under `conformance/`, or any shipped module (`packages/*/src/**`). The same
job then runs `mise run conformance:offline`, and only exit 0 passes: a change that breaks the
chain on the fixtures, or stops a leg from looking, fails the pull request. When Codex moves
an enum to another file the scheduled run goes red and says so: point `wire_enums` in the pins
file at the new path.

## Commits

Commit messages must be [Conventional Commits](https://www.conventionalcommits.org):
`type(scope): subject` with `type` one of `feat|fix|chore|docs|refactor|test|perf|ci`.
The format is enforced, not advisory: `lefthook.yml`'s `commit-msg` hook runs
`mise exec -- uv run cz check --allow-abort --commit-msg-file {1}`, configured by
`[tool.commitizen]` in
`pyproject.toml` (`name = "cz_conventional_commits"`, with
`allowed_prefixes = ["Merge", "Revert", "Pull request", "fixup!", "squash!"]`
as the only exemptions). `cz check` also accepts `build`, `bump`, `revert`, and `style`;
the shorter list is this repository's convention.

The other hooks in `lefthook.yml` run a subset of the gate early, so a clean
`mise run check` before you commit means the hooks have nothing to say:

- **pre-commit**: on staged `**/*.py`, `ruff format` and `ruff check --fix`
  (both `stage_fixed: true`, so fixes are re-staged for you); `betterleaks git --staged`
  over the staged diff, which blocks a staged secret and is the one hook `check` doesn't
  cover; and `uv lock --check` whenever a `pyproject.toml` or `uv.lock` is staged.
- **pre-push**: `mise run` of `lint`, `typecheck` (ty only), `lint:imports`, `lint:workflows`,
  `lint:hooks`, `lint:pnpm-lock`, `docs:prose`, and `test`, plus
  `mise run docs:install && mise run docs:links` (a site build and the crawl of `site/dist`)
  when the push touches `docs/`, `site/`, or `README.md`.

The pre-push `typecheck`, `lint:imports`, docs link crawl, and `test` jobs are skipped during a
merge or rebase (`skip: [merge, rebase]`); `mise run check` is what covers those.

Two more pre-push jobs run on every push. `docs-citations` runs `mise run docs:citations`,
because code that moves can leave a citation naming the wrong lines with no docs file touched.
`forbid-local-only` refuses a push that carries a branch under `local-only/`: that prefix is
for private working state, and the job is what keeps a `git push --all` from publishing it.

Work on a branch, and open a pull request against `main`.

## The import contracts you will trip

`[tool.importlinter]` in `pyproject.toml` declares contracts over the
root packages. These shape the whole workspace:

1. **Independence.** `atif_converter`, `atif_corpus`, `atif_duck`,
   `atif_models`, and `atif_embed` may never import each other. If you need
   two of them in one flow, compose them in `atif_cli`; it is the only
   composition root and may import them all.
2. **`atif_analytics` composes `atif_models` and nothing else of ours.** A
   `forbidden` contract pins its remaining edges shut: it may not import
   `atif_converter`, `atif_corpus`, `atif_duck`, `atif_embed`, or `atif_cli`.
   The independence contract is why `atif_embed` reads the corpus through its own DuckDB adapter
   over the documented corpus layout rather than through `atif_duck`.

The rest are `layers` contracts:
`application > infrastructure > domain` for `atif_converter`, `atif_corpus`,
`atif_embed`, and `atif_analytics`, and `infrastructure > domain` for
`atif_models`. Dependencies point inward: a `domain` module importing from
`infrastructure` fails `lint:imports`.

Other rules live in ruff rather than import-linter:

- **stdlib `logging` is banned workspace-wide.** `[tool.ruff.lint.flake8-tidy-imports.banned-api]`
  maps it to "Use loguru via `from loguru import logger`".
- **Relative imports are banned entirely** (`ban-relative-imports = "all"`).
  Import by absolute package path.

## Adding things

**A dependency.** Use `uv add --package <member> <dep>` (or
`uv add --dev <dep>` for the shared dev group in the root `pyproject.toml`) so
`pyproject.toml` and `uv.lock` move together. Commit both: `uv lock --check`
runs in the pre-commit hook and as `mise run lock:check`, and a stale lock is a
failure. Two rules decide which releases can come in. `[tool.uv] exclude-newer = "72 hours"`
keeps the resolver from seeing a release until it is 72 hours old, unless an
`exclude-newer-package` line beside it admits one package up to a stated instant (harbor
0.31.0 has one, with the time after which it is deleted), and the
`dependency diff review` job fails a pull request that adds a dependency under a GPL, AGPL, or
SSPL license. `mise run upgrade` re-resolves every dependency to its newest allowed version
(`uv lock --upgrade`, then a sync), and `mise run tools:bump` does the same for the tools
`mise.lock` pins at `latest`; read either diff as the list of what the repository runs next.

**A dependency on a sibling package.** Declare it in the member's
`[project.dependencies]` *and* add `[tool.uv.sources] <pkg> = { workspace = true }`
(both, per `AGENTS.md`). The independence contract above still applies.

**A new package.** `packages/*` is globbed as a workspace member, but these
places in the root `pyproject.toml` list packages explicitly and will not pick
it up on their own: `[tool.hatch.build.targets.wheel] packages`, `[tool.ruff] src`,
`[tool.ruff.lint.isort] known-first-party`, `[tool.ty.environment] root` plus
`[tool.ty.src] include`, `[tool.pyright] include` plus `extraPaths`,
`[tool.coverage.run] source`, `[tool.bandit] exclude_dirs`,
`[tool.importlinter] root_packages` (with its layers contract), and a
`[[tool.pyright.executionEnvironments]]` entry for its `tests` tree. Its third-party
requirements also go into the root `[project] dependencies`, the list the published wheel
carries: `packages/atif-cli/tests/test_distribution.py` holds that list equal to the union of
the members'. Outside `pyproject.toml`, the `MODULES` set in the preflight of
`.github/workflows/publish.yml` names every module tree the wheel must hold.

The new member also needs the license wiring every existing member has:
`license = "Apache-2.0"` with `license-files = ["LICENSE"]` in `[project]`, and
a `LICENSE` symlink to the repo root (`ln -s ../../LICENSE
packages/<name>/LICENSE`). `license-files` globs are resolved inside the
member's own directory and `..` is rejected, so the symlink is what puts the
license text into the wheel's `dist-info/licenses/`; Apache-2.0 §4(a) requires
it, and `uv build` fails outright if the file is missing.

**A DuckDB view or macro.** The catalog is static and drift-tested. Per
`AGENTS.md`, adding an object means adding a `DESCRIPTIONS` entry in
`atif_duck/domain/catalog.py`, an `ARG_EXEMPLARS` entry in `atif_duck/domain/examples.py`
for any new parameter name, `TABLE_MACRO_NAMES` membership if the DDL is `AS TABLE`, and a
derived example that actually executes (or a documented `EXCLUSIONS` entry, in the same
`examples.py`). The tests
in `packages/atif-duck/tests/` fail until that is true.

**A chat model, a model host, or an embedding provider.** A chat model is a `ModelCard` in
`atif_models/domain/registry.py` and its id under each host that serves it in `HOST_MODEL_IDS`,
each with the page it was read from and the date. No other package writes a chat model id. An
embedding provider is a row in `atif_embed/domain/provider_table.py` and, for a vendor's API, a
model class in `atif_embed/infrastructure/pydantic_ai_embedder.py`. A host or provider with a
key variable of its own adds it to the test fixtures that clear credentials ("Never spend money
in a test"), and a setting it adds needs its row in `docs/reference/configuration.md`.

**A record type, subtype, or payload type.** The converter's taxonomy and the allowlist of
known record shapes move together, and `conformance/tests/test_conformance_known_shapes.py`
fails until they agree: an enum member in `domain/fidelity.py` or `domain/codex_fidelity.py`,
an entry with its disposition in `conformance/known_shapes.json`, and a converter schema
bump, because the loss report's counts change. `AGENTS.md` ("Conformance") has the steps.

**A fixture, or an id in an example.** Name a session by an id no agent could have written: a
UUID whose three middle groups are each one digit four times or one digit and three zeros,
such as `00000000-0000-4000-8000-000000000001` for a Claude Code session and
`00000000-0000-7000-8000-000000000001` for a Codex one. Both agents name sessions with random
UUIDs, so an id copied from your own session directory reads like one typed for a test, and
publishing it says which sessions are yours. Write the rest of a fixture by hand too, in the
shape the agent writes, and never trim it from a real session: prompts and tool output, token
counts (round ones), timestamps (on the minute), a home directory of a placeholder user such as
`/home/alice`, and neutral names for an MCP server, a skill or a model provider (`store`,
`example-plugin:build`, `relay`). `packages/atif-cli/tests/test_synthetic_ids.py` reads every
file git would commit, compressed ones decompressed, and fails on a UUID of any other shape
that it does not list, on a compressed file it cannot read to its end, on a home directory of
anyone but a placeholder or a service account such as `ubuntu`, on an AWS account in an ARN
that is not a documented example, on a host named by its private address. If you keep a list of names your tree must not hold (your
own internal systems, plugins, domains), put it in a file outside the repository, one name a
line, and set `ATIF_PRIVATE_NAMES_FILE` to its path: the same test then fails on any of them,
however it is joined into a path, an id or a tool name. No such list is committed, as words or
as digests.

## harbor and litellm are test oracles, not dependencies

Neither is installed with atif-sql. Both sit in the root `[dependency-groups] dev`,
and `packages/atif-converter/tests/test_dev_only_imports_guard.py` fails if any
member's `src/` imports either one. The `atif` SDK that harbor installs with it is another
matter: atif-sql depends on it at run time (the next section).

**The ATIF models are vendored.** The data classes from `harbor.models.trajectories`
(RFC 0001) and `harbor.utils.trajectory_validator` live in
`atif_converter.domain.atif`, copied from harbor 0.31.0 under Apache-2.0. Each file
carries an attribution header and is otherwise upstream's file byte for byte, with
the import path rewritten; ruff and ty skip the directory so no formatter rewrites
it into ours. `UPSTREAM_VERSION` in its `__init__` records the release, and `meta.json`
stamps it as `harbor_version`. The conversion from a Claude Code session or a Codex
rollout to a `Trajectory` is ours, in `atif_converter.domain.claude_code_conversion`
and `atif_converter.domain.codex_conversion`, ported from harbor and held to parity
with harbor 0.31.0. One thing harbor does since 0.28.0 is not ported: given a directory that holds a
Codex thread and the sub-agent threads it spawned, harbor nests each child's trajectory in its
parent's and adds the child's totals to the parent's. Here one rollout is one session. The
oracle stages one rollout alone, where harbor nests nothing, so the two agree, and
`TestSubagentNesting` in `tests/test_codex_conversion_port.py` pins what harbor does with two.

harbor itself is used in two places, both tests:

- `tests/test_vendored_atif.py` compares every vendored file to the installed
  harbor's source, compares the two JSON Schemas, and round-trips the goldens and
  the converter's enriched output through both sets of models and both validators,
  valid and broken inputs alike.
- `tests/harbor_oracle.py` reaches harbor's private converters as the PARITY
  ORACLE, and three things hang off it:
  - `tests/goldens/*.trajectory.json`: the oracle's output for each synthetic
    fixture, frozen. `test_harbor_oracle.py` asserts the live oracle still equals
    the frozen one, so an upstream behavior change surfaces as a named JSON-path
    diff, not as a port that mysteriously "fails parity".
  - `test_parity_claude_code.py` / `test_parity_codex.py`: our converters equal the
    oracle on the fixtures AND the goldens. The golden half never skips, so parity
    stays checkable the day harbor removes the private method.
  - `test_parity_live.py`: the newest `ATIF_PARITY_LIMIT` local sessions of each
    agent (`0` = all), converted both ways and diffed. Skips in CI; run it with
    `ATIF_PARITY_LIMIT=0` before a release, and after any harbor bump.

So a harbor bump is a lockfile edit plus one reading: run the atif-converter suite
and read its failures as upstream-behavior reports. A model change fails
`test_vendored_atif.py`, naming the file; re-vendor it (copy upstream's file under
the existing header, rewrite the import path) and move `UPSTREAM_VERSION`. A
conversion behavior change fails the golden test. Each is a decision about whether
the port follows upstream. Move the `harbor` pin in `.github/conformance-pins.json` with
`UPSTREAM_VERSION`; the release watch reports every harbor release newer than it.
Re-freeze the goldens only after that decision:
`ATIF_FREEZE_GOLDENS=1 uv run pytest packages/atif-converter/tests/test_harbor_oracle.py -k freeze`.

**Prices are vendored data.** `atif_converter/domain/model_prices.json` is a filtered
copy of litellm's public `model_prices_and_context_window.json` (MIT; the notice and
the source ref travel in its `meta` block), holding only the Claude and OpenAI text
models our transcripts name, plus local overrides for models litellm doesn't price
yet. Refresh it by hand, never by editing the JSON:

```bash
uv run scripts/update_prices.py --ref v1.112.0   # a litellm tag, branch, or commit
```

The script drops an override once upstream prices the same key and says so; delete
that override from the script then. Move the dev `litellm` pin to the same release
when you can, because `tests/test_pricing_identity.py` compares arithmetic only over
entries the installed litellm shares with the table and fails when too few do. Every
changed rate changes `total_cost_usd` for that model's sessions on their next
materialize, so read the diff as a pricing change. A bare Claude id the table gains
(`claude-opus-5-6`, not `us.anthropic.claude-opus-5-6`) also needs its row in atif-duck's
`DEFAULT_PRICING` and in the oracle of `packages/atif-duck/tests/test_duck_views.py`, or
`packages/atif-cli/tests/test_price_tables_agree.py` fails.

## The ATIF SDK is a dependency, and `sqlglot` is a dev tool

The converter writes every ATIF document through the official `atif` SDK, and every reader loads
one through it (`atif[pydantic]==2.0.0`): format detection, the
consolidation of an events document, the v1 upgrade and downgrade, validation and the built-in
canonical action normalizer belong to the SDK. Don't write a second copy of any of them here.
Two modules import it, inside function bodies: `atif_converter/infrastructure/atif_sdk.py` and
`atif_duck/infrastructure/atif_documents.py`. `packages/atif-cli/tests/test_lean_import.py` fails
when starting the CLI imports it, and `packages/atif-converter/tests/test_atif_adapters.py` fails
when a second module of the converter does.

The requirement is one release on purpose: the `atif` pin of `.github/conformance-pins.json`,
the release the conformance oracle was run against. The SDK consolidates every document, types
the calls its table knows, validates the result and stamps its release into the canonical
overlays it makes, so its release is part of what decides the stored bytes, and a range would
hand a fresh install a release the oracle never saw. The three manifests that require the SDK
(the root's, atif-converter's and atif-duck's) say the same `==`, and
`packages/atif-converter/tests/test_converter_schema_version.py` holds them to each other, to
the pin and to the installed SDK, beside `CONVERTER_SCHEMA_VERSION` and the source digest.
Moving it is a step of the `atif` pin's checklist, after the release watch ran the oracle
against the new release and its drift was fixed or classified, and it is reviewed like a code
change, with the same question (can a stored byte change?) and the same answer (bump the schema
version). A new release re-converts nothing by itself: `meta.json` records the release each
session was stored with (`atif_sdk_version`). harbor, a dev-only oracle, requires
`atif[pydantic]>=2.0,<2.1`, so the pin stays inside that range until a harbor release widens it.

**What the exact pin costs, and who pays.** `uv tool install atif-sql`, the documented install,
gives atif-sql an environment of its own, and there the pin costs nothing. The same wheel is
also a library, and it registers the two `atif.adapters` entry points that `atif convert --from
atif-sql-claude-code` runs, so it can be installed into an environment beside other packages
that require the SDK. In that environment the `==` binds all of them: one that needs another
`atif` release (a package whose floor is higher than the pin, a fix the SDK published as a later
release, the `atif` CLI at a newer release) cannot hold atif-sql, and the resolver refuses the
install or falls back to an older atif-sql. The cost is taken because a range moves it to
every corpus instead: a release the oracle never ran against would consolidate, validate and
stamp stored documents with nobody having looked. It is paid down by releasing. When the SDK
publishes a release, the conformance watch opens its issue; the pin's checklist ends with an
atif-sql release that requires the new SDK.
Until that release, the way to hold both is the documented one: atif-sql in an environment of
its own.

**One loader, and no other reader of a stored document.** `materialize` stores a session as one
ATIF v2 trajectories document, and every read path (the lake load, a query with no lake, `read`,
`analyze`, `embed`) loads it through `atif_duck.infrastructure.lake._stage_session`. Don't add a
second reader of `trajectory.atif.jsonl` or of an ATIF v1 `trajectory.json`: a package that
needs a session's rows takes a relation or a port that atif-cli hands it. What ATIF v2 has no
typed field for is written under `extensions["io.github.laithalsaadoon.atif-sql"]`; the member
names live in `atif_converter.domain.v2`, are twinned in `atif_duck.domain.atif_sql_extension`,
and `packages/atif-cli/tests/test_extension_names_twin_pin.py` holds the two together. A new
member needs both, a row in the table at the top of `atif_duck.domain.compat`, and a
`CONVERTER_SCHEMA_VERSION` bump.

`sqlglot` sits in the root `[dependency-groups] dev` beside harbor and litellm, and
`packages/atif-converter/tests/test_dev_only_imports_guard.py` fails on a `src/` import of it. Its one user is `scripts/generate_spine_ddl.py`.

**The lake's ATIF v2 tables are generated.** Three files in `atif_duck/domain/atif_v2/` are one
thing: `warehouse.sql` (upstream's file byte for byte, with its commit, URL and sha256 in the
package's `__init__`), `warehouse.duckdb.sql` and `spine_columns.json` (what the script writes
from it). To take a newer upstream file, replace `warehouse.sql`, move the three constants, and
run:

```bash
uv run python scripts/generate_spine_ddl.py          # rewrite the two generated files
uv run python scripts/generate_spine_ddl.py --check  # exit 1 when they are stale
```

`packages/atif-duck/tests/test_spine_ddl.py` fails on an edited vendored file, on a stale generated
one, and on DDL that DuckDB won't run. A changed column changes the lake's schema digest, so
`LAKE_SCHEMA_VERSION` and the digest pinned in `packages/atif-duck/tests/test_lake.py` move with
it, and the next `materialize` rebuilds an existing lake.

**Upstream's conformance documents are vendored test inputs.**
`packages/atif-duck/tests/fixtures/atif_upstream/` holds the documents of
`harbor-framework/atif` (Apache-2.0) at the commit `UPSTREAM.json` names, each with its sha256,
beside upstream's `LICENSE`. The loader tests read them, and the no-drop test
(`packages/atif-duck/tests/test_spine_no_drop.py`) holds that every value in them reaches a lake
table, the `meta` record's members included. Two things a document holds are not kept, and the
test leaves both out on purpose: the `meta` record's `manifest`, a preview of the file's own
records that goes stale when a stored document is upserted, and a record of an unknown type,
which the `atif` reader removes before the loader sees the document. Refresh the documents as a
set, from one upstream commit, and rewrite the manifest with them.

## Never spend money in a test

Three paths can call a paid model host and bill the caller:

- `atif-sql analyze --no-dry-run` (the LLM pipelines) calls the host `ATIF_SQL_LLM_HOST`
  names, which is Amazon Bedrock or the OpenAI, Anthropic, or Gemini API.
- `atif-sql embed` calls the embedding provider when it is a hosted one: Cohere Embed v4 on
  Amazon Bedrock, or the OpenAI, Gemini, or Cohere API.
- `atif-sql search` in its `hybrid` and `dense` modes embeds its query through the same
  provider (a plain `atif-sql search` ranks text and calls no model).

The two bulk paths are guarded, and the guards are part of the
contract. The local provider (`ATIF_SQL_EMBED_PROVIDER=gemma`) bills nothing but downloads
its model on first use, so its tests run a fake ONNX session and a fake of the `tokenizers`
library instead, and pass with or without the `local` extra installed:

- `analyze` is dry-run by default; `--no-dry-run` is what makes it spend.
- `embed` refuses a real run with no scope: no `--limit` and no `--all` exits 64.

The test suite must stay offline: fake the port, never the credential. If a
change makes a call to any of those hosts reachable from `pytest`, that is a defect in the
change.

The adapter tests stand in for the model at three depths, and a test for a new host or
provider takes the shallowest one that can fail on the defect it guards:

| Stand-in | Where | What it shows |
| --- | --- | --- |
| A fake of the port | The pipeline tests in `packages/atif-analytics/tests` and the command tests in `packages/atif-cli/tests` | What a pipeline or a command does with an answer or an error. No adapter runs. |
| A scripted pydantic-ai model behind the adapter's factory | `packages/atif-models/tests/test_pydantic_ai_provider.py` passes a `FunctionModel` as `model_factory`, and `packages/atif-embed/tests/test_pydantic_ai_embedder.py` passes a fake `EmbeddingModel` | What the adapter asks for, and how it maps a response or one of pydantic-ai's errors: retries, refusals, truncation, usage, the error taxonomy. |
| The host's real model class and SDK client over a mock HTTP transport | `packages/atif-models/tests/test_provider_wire.py`, `packages/atif-embed/tests/test_embedder_wire.py`, and `packages/atif-analytics/tests/test_rejected_unit.py`, which runs the real `classify` pipeline over that adapter | The request each host would receive, read as bytes, the URL it goes to, and each host's own response and error JSON. It is the gate on what pydantic-ai puts on the wire for each host. |

Those suites start every test with no credential. A fixture that every test gets, in
`packages/atif-models/tests/conftest.py` and in `packages/atif-cli/tests/conftest.py`, removes
the key variables, the AWS credential variables, and the endpoint variables, points the AWS
config files at nothing, and turns the instance metadata service off. The embedder's test
file removes its providers' key variables the same way. A test that needs a host to look
configured sets a made-up value itself. A new host or provider adds its key variable to those
fixtures in the same change.

One test runs the real local model, and only when asked: it checks that the `fp32` variant
writes the vectors recorded from the PyTorch model in
`packages/atif-embed/tests/fixtures/gemma_pytorch_vectors.json`, which is what lets it read a
store written through PyTorch. It downloads the pinned model (1,117 MB, and 207 MB more for
the `q4` case) into `ATIF_SQL_GEMMA_MODEL_DIR`, runs on the CPU, and bills nothing. Run it
before a release that moves the pinned revision, `onnxruntime`, or `tokenizers`:

```bash
ATIF_SQL_TEST_GEMMA_PARITY=1 uv run --all-packages --extra local \
  pytest packages/atif-embed/tests/test_gemma_parity.py -s
uv sync --all-packages   # afterwards: take the extra back out of the workspace environment
```

## Experiments

An experiment goes under `experiments/` as a numbered protocol with a README (and, once run, a
REPORT); the directory comes with the first one. Nothing there is wired into a gate: pytest's `testpaths` only
collects `packages/*/tests`, `fuzz` and `conformance/tests`, and outputs are written to `experiments/**/out/`,
which `.gitignore` excludes. An experiment's recorded numbers are measurements;
if you re-run one, add your measurement rather than editing the one already recorded.
