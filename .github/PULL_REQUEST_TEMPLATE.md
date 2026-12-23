<!--
Every box below corresponds to something this repository actually enforces: a
mise task, a lefthook hook, an import-linter contract, or a drift test. Nothing
here is aspirational, and nothing that CI checks on its own is repeated here.
Delete the sections that do not apply; do not delete the first two.
-->

## What changes and why

<!-- One paragraph. The "why" is the part review cannot reconstruct from the diff. -->

## Gates

- [ ] **`mise run check` is green locally.** It is the definition of done, and
      it runs every gate `[tasks.check] depends` lists in `mise.toml`;
      CONTRIBUTING.md says what fails each one. `mise run fmt:write` applies the
      formatting the `fmt` gate checks.
- [ ] **`mise run test:cov` is green** if the change adds code. `check` runs the
      suite without measuring it, and the required `coverage` job fails below
      the floor in `[tool.coverage.report] fail_under`.
- [ ] **`mise run docs:citations` is green**, and `mise run docs:install &&
      mise run docs:gate` too if the change touches `docs/`, `site/` or
      `README.md`. Code that moves leaves a docs citation naming the wrong
      lines; `mise run docs:citations:fix` re-points the ones that moved.
- [ ] **Every commit subject is a Conventional Commit** (`type(scope): subject`,
      from `feat|fix|chore|docs|refactor|test|perf|ci`). The `commit-msg` hook
      runs `cz check`, and the release flow derives the version increment from
      these subjects: a `feat:` labeled `chore:` silently costs a minor bump.

## If you touched layers or package boundaries

- [ ] The **layer DAG** still holds for each package you touched
      (`application` > `infrastructure` > `domain`; `atif-models` is
      `infrastructure` > `domain`), and `mise run lint:imports` proves it.
      `atif-duck` has the same two layers and no contract, so there the
      direction (`infrastructure` imports `domain`, never the reverse) is
      yours to check.
- [ ] The **independence contract** still holds: `atif-converter`,
      `atif-corpus`, `atif-duck`, `atif-models`, and `atif-embed` do not import
      each other. `atif-cli` is the only composition root; `atif-analytics` may
      import `atif-models` and nothing else among the seven.
- [ ] A new cross-package dependency is declared in **both** the member's
      `[project.dependencies]` **and** its `[tool.uv.sources]` as
      `{ workspace = true }`, and carries a version constraint: an unconstrained
      intra-workspace name resolves to a stranger's package once published.

## If you added a DuckDB view or macro

- [ ] `DESCRIPTIONS` entry in `atif_duck/domain/catalog.py`.
- [ ] `ARG_EXEMPLARS` entry for every new parameter name.
- [ ] `TABLE_MACRO_NAMES` membership if the DDL is `AS TABLE`.
- [ ] The derived example **executes** against the fixture corpus
      (`packages/atif-duck/tests/test_examples.py`), or there is an `EXCLUSIONS`
      entry saying why it cannot.

## If you changed dependencies

- [ ] `uv.lock` is regenerated and committed (`uv lock`), and `mise run
      lock:check` passes. The `uv-lock-sync` pre-commit job fails on a stale
      lockfile.
- [ ] A `harbor` version change re-ran the **atif-converter** suite and
      `ATIF_PARITY_LIMIT=0 uv run pytest packages/atif-converter/tests/test_parity_live.py`.
      The golden tests report upstream conversion changes; the drift tests
      report model-shape changes. Each is a decision to record, not a re-freeze.
- [ ] No chat model id outside `atif_models/domain/registry.py`, for any
      model host. `atif-models` owns the registry, and each id and price in
      it carries where and when it was read (`atif-embed`'s provider table
      carries the embedding models' defaults).
- [ ] A new dependency is not under a GPL, AGPL, or SSPL license (the
      `dependency diff review` job fails on one), and nothing in `src/` imports
      `harbor`, `litellm` or `sqlglot`, which are dev dependencies only.

## Not in scope for a pull request

- [ ] **No version numbers were hand-edited.** The seven members move in
      lockstep and `.github/workflows/release.yml` is the only thing that writes
      a version (see `RELEASING.md`). A hand-edited version desynchronizes the
      intra-workspace pins and the first symptom is an unresolvable
      `pip install`.
- [ ] `CHANGELOG.md` was not hand-edited; it is generated from commit subjects.
