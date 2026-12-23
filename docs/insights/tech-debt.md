# atif-sql · Tech debt

Counts on this page were taken on 2026-12-12 at release 0.10.0 (commit `3181bb2`), and each row
that carries one names the command that produced it.

**There are no `TODO`, `FIXME`, `HACK`, or `XXX` markers in this repository's code.** Scans
over `packages/*/src` and over `packages/`, `scripts/`, `conformance/`, and `fuzz/` return nothing,
and a scan over
every file `git ls-files` names finds the words only in Vale style lists and in docs pages
that discuss them. That means the marker channel carries no signal here. It does
not mean the codebase is debt-free, and this page exists because the debt is real and
lives elsewhere.

So the register below is assembled from these sources rather than from comments. Every
citation on this page carries its full path, so no reference resolves through a nearby
antecedent.

1. **The suppression config, read as the debt register someone already wrote.** `select = ["ALL"]`
   with a short list of ignores (`pyproject.toml:224-262`), some pyright rules switched
   off (`pyproject.toml:766-811`), ty at `all = "error"` with no rule turned off over `src/`
   (`pyproject.toml:474-475`; the overrides below it relax a few rules for the tests trees
   and the fuzz entrypoints only), and per-site
   `# noqa` / `# pyright: ignore` counts taken by grep. Almost every config entry carries
   its own measured count and its cost-of-removal analysis inline, which is a better debt
   record than a comment marker. It's quoted here, with a measurement on this tree beside
   any count the tree doesn't match.
2. **Version ceilings and the reason attached to each**, read at the pin in the member
   manifests, not inferred from the lockfile.
3. **Platform coverage**, read from the wheel and source-distribution entries `uv.lock` records for each
   native package in the runtime closure and checked against the release notes in `RELEASING.md`.
4. **Asymmetric enforcement between sibling surfaces**: a coverage floor enforced in CI but
   not in the declared definition of done, so a local green run does not measure it.
5. **Test-shape gaps**, read from the test modules themselves: which tests reach real
   transcripts and which run against a double.

Category and cost vocabularies are closed. Categories: `marker`, `wrong abstraction`,
`error handling`, `dead code adjacent`, `deprecated pattern`, `version pin`, `duplicated
logic`, `missing tests`. Cost: `S`, `M`, `L`. No row carries the `marker` category, for
the reason in the first paragraph. Rank is `cost-to-fix × consequence-of-leaving`, so a
cheap fix for a harmless problem sinks and an expensive fix for a structural problem
rises.

## Ranked register

| Rank | Debt item | Category | Cost to fix | Citation |
| --- | --- | --- | --- | --- |
| 1 | Sixteen conversion losses the ATIF v1 converters inherit from harbor's are cataloged as enum members rather than fixed: six `FidelityGap` members for Claude Code and ten `CodexFidelityGap` members for Codex. Those converters are a parity port, so fixing one there means diverging from the oracle on purpose. The ATIF v2 use cases, which write the document the corpus stores, close the ones ATIF v2 has a place for (the parent chain, subagents, record ids, compaction summaries and the cache split for Claude Code; a compaction, a record's id, encrypted reasoning and a `developer` message for Codex), and their loss reports name the rest. Three more `FidelityGap` members aren't inherited: `model_call_records_unread` names a file beside a Claude Code session that neither converter reads, `call_started_records_unread` a record type neither reads, and `wire_tool_inputs_unread` a second copy of a tool call's input that differs from the stored one. One more `CodexFidelityGap` member isn't inherited either, and only the ATIF v2 use case reports it: `codex_images_stored_outside_rollout` names the images Codex kept in a store of its own, which the converter never opens. In an ATIF v1 trajectory, Claude Code gap 3 flattens the `parentUuid` tree by timestamp sort, losing branch and rewind structure, and every v1 conversion reports it. Gap 7 is the converter never writing the event `uuid` into `Step.extra`: enrichment restores step-to-raw-record identity as `step.extra["source_uuids"]`, the corpus layout keeps a parallel `edges.jsonl` sidecar with every raw record's uuid and parent, and the gap is reported only where enrichment refuses to attribute a step. The Codex list includes what a multi-agent session loses under either use case: messages between agents, the tool declarations a session ran with, and a forked sub-agent's inherited history become no step and are counted instead. | `wrong abstraction` | L | `packages/atif-converter/src/atif_converter/domain/fidelity.py:92-137`, `packages/atif-converter/src/atif_converter/domain/codex_fidelity.py:93-192`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:80`, `packages/atif-converter/src/atif_converter/application/convert_and_audit.py:181`, `packages/atif-converter/src/atif_converter/application/emit_claude_code.py:15-26`, `packages/atif-converter/src/atif_converter/application/emit_codex.py:14-23`, `docs/CONTRACT.md:38-40` |
| 2 | Three Unknown-propagation rules are off, and the config names the fix it hasn't built: its record traces 415 findings to their origins and says a `TypedDict` model of the `~/.claude` JSONL record and the ATIF trajectory would close 144 of them. No such model exists, so every JSON-shaped value in the hottest modules is `dict[str, Any]` narrowed by `isinstance`, with the type checker's opinion switched off. Turned back on over this tree (pyright with the three rules set to `error`), they report 1,330 findings, 891 of them under `packages/*/src`. The heaviest files are the converter's Claude Code conversion module at 104, its result-signal module at 92, its Codex conversion module at 79, and atif-duck's columnar producer at 65. | `wrong abstraction` | L | `pyproject.toml:766-802` |
| 3 | SQL statements are assembled as f-strings at 91 sites in 16 modules (`ruff check --select S608 --ignore-noqa packages/*/src`), each carrying a per-line `# noqa: S608` that names what it interpolates. All 91 also carry `# nosec B608`, so bandit reports none of them. Paths from outside reach `read_json` as bound parameters, and the hand-rolled quote-doubling escape `sql_literal` remains for the statement kinds DuckDB won't prepare, such as `ATTACH` and the `COPY` that stages a session's rows. With the scanners silenced, the guard is an AST audit test over twelve modules, which hold 72 of the 91 sites. It does not read the other 19: six in `atif_duck.domain.examples`, which interpolate catalog view and macro names, five in atif-embed's `lance_store`, and eight in four atif-cli modules (`describe`, `find`, `vector_probe`, `sessions`). The config comment that explains the rule still counts 15 sites. | `deprecated pattern` | L | `pyproject.toml:227-230`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:636-643`, `packages/atif-duck/src/atif_duck/domain/sql_literal.py:15-18`, `packages/atif-duck/src/atif_duck/infrastructure/registry.py:1653-1655`, `packages/atif-duck/src/atif_duck/infrastructure/spine_stage.py:199`, `packages/atif-duck/tests/test_sql_text_boundaries.py:54-70`, `packages/atif-duck/tests/test_sql_text_boundaries.py:453`, `packages/atif-cli/src/atif_cli/find.py:72-88` |
| 4 | No test that CI runs reads a real `~/.claude` or `~/.codex` corpus. The live parity tests read local transcripts and skip wherever there are none, CI included. The conformance tests do run sessions through the real converter, a temporary corpus, the lake, and the views on every `mise run check`, and those sessions are synthetic fixtures; the CLI integration tier is a few tests over two more. The migration parity oracles `AGENTS.md` mentions aren't part of this repo. So the sixteen fidelity gaps are policy about real-world record shapes, and CI exercises them only as far as someone wrote a fixture. | `missing tests` | L | `packages/atif-converter/tests/test_parity_live.py:3-9`, `packages/atif-converter/tests/test_parity_live.py:107`, `conformance/tests/test_conformance_runner.py:98-101`, `CONFORMING.md:84-85`, `pyproject.toml:509`, `packages/atif-cli/tests/test_integration.py:3-9`, `AGENTS.md:1654-1657` |
| 5 | Alpine and other musl targets aren't supported: `duckdb` publishes no `musllinux` wheel for 2.0.0 or for 2.0.1, the locked release (only an sdist, which means compiling DuckDB), and DuckDB's extension repository has no `linux_amd64_musl` build of the `lance` extension the vector store is written and read through. The `manylinux`, macOS, and Windows targets have a prebuilt wheel for every native package in the closure. | `version pin` | L | `uv.lock:1139-1142`, `RELEASING.md:228-231`, `RELEASING.md:219-221` |
| 6 | The four size ratchets and the complexity ratchet are set at a measured worst function: `max-statements = 119` for `_friction_async`, which measures 116 statements on this tree (`ruff check --select PLR0915`), three under the limit, `max-branches = 39` and `max-complexity = 38` for `enrich_trajectory`, and `max-args = 19` for `materialize` (the config's comment names the `search` command, which takes ten; the widest commands, `find` and `analyze`, take fifteen). The ratchet stops growth and permanently blesses the current outliers; nothing in the config plans their reduction. | `wrong abstraction` | L | `pyproject.toml:349-372`, `packages/atif-analytics/src/atif_analytics/application/use_cases/friction.py:260`, `packages/atif-converter/src/atif_converter/domain/enrichment.py:241`, `packages/atif-corpus/src/atif_corpus/application/materialize.py:1549` |
| 7 | `TC001`/`TC002`/`TC003` are ignored on the strength of a manual probe the config records: moving 58 imports under `TYPE_CHECKING` broke `typing.get_type_hints` on 159 first-party functions and classes (the three rules flag 37 imports under `packages/*/src` on this tree). The `PLC0415` ignore beside it (182 sites by the config's count, 224 under `packages/*/src` on this tree) has a regression test proving its property in a fresh interpreter; the `get_type_hints` property has none, so the argument that justifies the ignore is not locked. | `missing tests` | M | `pyproject.toml:242-261`, `packages/atif-cli/tests/test_lean_import.py:69` |
| 8 | Every scanner in the `security` tier has its findings exit code swallowed, by a stated contract: findings do not fail the job, only a scanner that produced no usable report does. Gating on those findings is delegated to GitHub code-scanning alerts and branch protection. Inside the repo, only dependency review fails on a vulnerability, and only on a pull request whose dependency changes carry a high or critical advisory; a new advisory against a locked dependency, a new secret, or a new SAST finding fails nothing. | `error handling` | M | `mise.toml:274-280`, `mise.toml:447`, `mise.toml:565`, `.github/workflows/dependency-review.yml:49` |
| 9 | The provider/dimension guard exists as two deliberate twins, 88 lines in atif-duck and 83 in atif-embed, because the independence contract forbids either package importing the other. The drift pin reads the atif-duck twin as SOURCE TEXT, parses it with `ast`, and asserts substrings, including a raw `source.index("raise EmbeddingProviderMismatch")` that silently changes meaning if the raise site is renamed or a second raise appears. The two docstrings differ; the pin covers the recovery string and the interpolation, not the rule. | `duplicated logic` | M | `packages/atif-embed/tests/test_guard_twin_pin.py:3-13`, `packages/atif-embed/tests/test_guard_twin_pin.py:100-102`, `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:5-16` |
| 10 | The prompts, the output schemas of the model stages, the model registry, and the cron lanes have no binding document. CONTRACT-V2, the instruction they were built from, says it is history and binds nothing, and it never described narrate or review. CONTRACT v1 binds the corpus layout, the enrichment pass, the transcript-derived surface, the analytics output layout, and the CLI shapes, and stops there. So nothing can detect drift in what a stage sends to a model or what it must return, which is the only thing a contract document is for. *judgment-call*: the tests pin each schema, and no document says which of those pins are promises. | `dead code adjacent` | M | `docs/CONTRACT-V2.md:3-6`, `docs/CONTRACT.md:5-8` |
| 11 | `FakeConverter`, a scriptable test double, ships inside the installable `atif-sql` wheel under `atif_corpus/infrastructure/`, and it's the converter the atif-corpus end-to-end materialize suite runs against. It fabricates contract-shaped output from the session id without converting the transcript, and it stands in for the real converter adapter in exactly the tests that would catch a state-transition bug. | `wrong abstraction` | S | `packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py:3-9`, `pyproject.toml:107`, `packages/atif-corpus/tests/test_materialize.py:3`, `packages/atif-cli/src/atif_cli/converter_adapter.py:156` |
| 12 | Independently declared `DomainError(Exception)` bases with the same name and no shared ancestor, so a caller composing members cannot write one `except` clause and any symbol-name search cross-attributes them all. | `duplicated logic` | S | `packages/atif-converter/src/atif_converter/domain/errors.py:14`, `packages/atif-embed/src/atif_embed/domain/errors.py:14`, `packages/atif-models/src/atif_models/domain/ports.py:48` |
| 13 | The 89% coverage floor is not part of the declared definition of done. `mise run check` depends on its gates and `test:cov` is not among them, so a local green run can drop coverage below the floor and only the CI job notices. | `missing tests` | S | `mise.toml:249-269`, `pyproject.toml:683`, `.github/workflows/check.yml:90` |

## Explicit markers

**None in code.** This section is empty because the code contains no comment markers, not
because the search was narrow.

- Scanned `packages/*/src` for `\bTODO\b`, `\bFIXME\b`, `\bHACK\b`, `\bXXX\b`: no matches.
- Scanned `packages/`, `scripts/`, `conformance/`, and `fuzz/` with the same pattern: no matches.
- Scanned every file `git ls-files` reports: the only matches are the Vale style lists that
  name the markers (`.vale/styles/proselint/Annotations.yml:6-8`,
  `.vale/styles/Google/Acronyms.yml:56`) and docs pages that discuss them, this one included.
- No `@deprecated` decorator and no `# DEPRECATED` banner sits on any first-party symbol.
  Every `deprecat*` hit in code and config names an UPSTREAM deprecation or is data:
  an osv-scanner flag at `mise.toml:435-436`, short SPDX ids at `.github/workflows/dependency-review.yml:67`,
  model retirement dates in the bundled price table, and example text in an analytics prompt
  at `packages/atif-analytics/src/atif_analytics/application/prompts.py:272`.
- The closest thing to a marker is a comment at `scripts/atif-sql-refresh.sh:135-138`, which
  calls leaving embedding out of the Codex pass a deliberate deferral and semantic search over
  that corpus a follow-up. It names a scope choice rather than a defect, so it has no register
  row.

The absence is enforced, not incidental. `select = ["ALL"]` at `pyproject.toml:224` leaves
flake8-fixme and flake8-todos on, and neither appears among the ignores at
`pyproject.toml:231-262`.
Probed 2026-12-12 by piping a module with one `# TODO: ...` comment to `ruff check` under a
`packages/atif-duck/src/` filename: it exits 1 with `TD002` (missing author), `TD003` (missing
issue link), and `FIX002` (line contains `TODO`). A marker cannot reach `main` past `mise run lint`, so the
debt lives in the channels the register draws on instead of in markers. One more channel
exists and contributes no row: a comment explaining the code by reference to an
implementation no installer of this package can obtain. `grep -riE 'claude-sql|predecessor'
packages/*/src` returns one line,
`packages/atif-converter/src/atif_converter/domain/codex_edges.py:30`, where the word names a
record's previous record in a rollout log. No lint can police that one, so it is empty by review
rather than by gate, which is why it is worth naming here.

## Pattern-level smells

### The toolchain config is the real debt register, and it is load-bearing

Every suppression in `pyproject.toml` carries its measured count and its cost-of-removal
analysis, which makes the config the most honest debt document in the repo, and also
means a large amount of unresolved work is encoded as a rule that is off rather than as an
issue anyone tracks. The disabled Unknown-propagation rules cover a large block of findings and
the config names what would let them back on, none of which exists.
The `TC*` rules are off because a probe found that fixing them breaks
`typing.get_type_hints` on first-party functions. Per-site `# noqa: N818` markers flag
error classes deliberately not named `*Error`. The size limits are pinned at the current
worst function. Reading the config top to bottom is a fuller account of what this
codebase owes than reading its comments, and none of it appears in any tracker.

Shows up in:

- `pyproject.toml:231-262`: the ignores, each with its site count.
- `pyproject.toml:766-811`: the findings traced to origin, plus the stub gap.
- `pyproject.toml:349-372`: the ratchets set at the measured worst.
- `pyproject.toml:474-475`: `[tool.ty.rules] all = "error"` with nothing turned off for
  `src/`, which is what the pattern looks like when it holds: a suppression here would need the
  same measured argument every entry above carries.

Cost: L. The analysis is done and written; the work it defers is a `TypedDict` model of
the JSONL record, stub distributions, and refactors of named functions.

### The converter is a parity port, so it keeps upstream's losses on purpose

`atif-converter` converts Claude Code and Codex transcripts itself, on the public ATIF data
classes vendored under `atif_converter.domain.atif`. harbor's private converters survive only in
the tests, as the parity oracle the port is measured against, live while harbor still ships
them and frozen to goldens after that. The data-loss gaps stay typed as enum members because
the port is a PARITY port: fixing one means deciding to diverge from the oracle. The live
oracle also rests on private upstream methods, so the day harbor drops them, every test that
needs one skips and the frozen goldens are the only reference left.

Shows up in:

- `packages/atif-converter/src/atif_converter/domain/claude_code_conversion.py:1015` and
  `packages/atif-converter/src/atif_converter/domain/codex_conversion.py:1020`: the two
  conversion entry points, one per agent.
- `packages/atif-converter/tests/harbor_oracle.py:128` and
  `packages/atif-converter/tests/harbor_oracle.py:368`: the live oracle call and the diff the
  port is held to.
- `packages/atif-converter/tests/harbor_oracle.py:93`: the skip that takes over when the
  private method is gone.
- `packages/atif-converter/src/atif_converter/domain/fidelity.py:92-103`: the enum docstring
  that names the inherited gaps as kept by choice.

Cost: L. It's the work of register row 1: each gap closed is a deliberate divergence from the
oracle that has to be decided and pinned on its own.

### The independence contract is paid for in copies, and the copies are pinned by text

The independent packages may never import each other, so shared logic is duplicated instead of
extracted. SQL-literal escapers with identical bodies exist in atif-duck and atif-embed, the
composition root carries a third, and the same pure provider/dimension guard exists as twins.
The escapers in the two packages
are the contract's price paid honestly: each package owns one copy, in `domain/`, and no
import would be legal. The guard is the price paid dangerously. The mechanism keeping the
twins honest is a test that reads the other package's file as text, parses it with `ast`,
and asserts substrings, including one raw `str.index` on a `raise` keyword. That test is
fragile in a way an import never is: it passes when the twins agree on a string and
disagree on their logic, and it breaks on a rename that changes nothing.

Shows up in:

- `packages/atif-duck/src/atif_duck/domain/sql_literal.py:31` and
  `packages/atif-embed/src/atif_embed/domain/sql_literal.py:31`: the domain-layer escapers,
  each in its own package's `domain/`, each reached by that package's adapters.
- `packages/atif-cli/src/atif_cli/app.py:202`: the composition root's copy, which
  could legally import either of those above and does not.
- `packages/atif-embed/tests/test_guard_twin_pin.py:100-102`: the substring assertions that
  stand in for a shared import.
- `packages/atif-duck/src/atif_duck/domain/embedding_guard.py:5-16`: the twin whose
  docstring differs from its counterpart's.

Cost: M. Collapsing the guard twins needs a decision about a shared-kernel package the
contract forbids. The escapers need no decision: a shared kernel would absorb them,
and short of one, one copy per package is the contract working rather than failing.

### The scanner tier never fails on a finding

Every scanner in the `security` tier has its findings exit code swallowed (most
sites use a trailing `|| true`, the rest an equivalent flag) under an explicit contract: a
finding does not fail the task, a missing report does. The reasoning is sound, because a
non-zero exit kills the CI step before the SARIF upload. The consequence is that a new secret,
a new SAST finding, or a new advisory against a locked dependency fails no gate inside this
repository, and enforcement for those lives in GitHub code-scanning alerts and branch
protection. Two gates do fail: dependency review fails a pull request whose dependency changes
carry a high or critical advisory, and `security:vex:check` fails `mise run check` when the
OpenVEX suppression ledger drifts from the lockfile. The same asymmetry appears in the
coverage floor: `fail_under = 89` exists, and the task that reads it is not among the gates
`mise run check` depends on, so the declared definition of done does not measure coverage.
bandit's `B608` findings never reach code scanning, because every one of the 91 SQL sites carries
`# nosec B608`, so the SQL review lives in per-line comments rather than in any scanner's
output.

Shows up in:

- `mise.toml:274-280`: the contract, stated plainly.
- `mise.toml:447` and `mise.toml:565`: swallow sites, the second one bandit's.
- `.github/workflows/dependency-review.yml:49`: the severity at which a pull request fails.
- `mise.toml:249-269`: the gates, with `security:vex:check` and without `test:cov`.
- `pyproject.toml:683`: the floor that only `.github/workflows/check.yml:90` enforces.

Cost: M. Splitting each scanner into "run and upload" plus "assert the finding delta
against a baseline" is mechanical; agreeing on the baseline is the work.

### The end-to-end materialize suite runs against a double

The atif-corpus end-to-end materialize suite runs against a fake converter that ships in the
wheel and fabricates its output from the session id, so the state transitions that matter
most are exercised against a double. Three sets of tests push transcripts through the real
converter: the conformance tests, over the synthetic fixture sessions under `conformance/fixtures/`;
the CLI integration tier, over two small synthetic sessions; and the opt-in live parity tests, which
read local transcripts and skip wherever there are none, CI included.

Shows up in:

- `packages/atif-corpus/src/atif_corpus/infrastructure/fake_converter.py:3-9`: the double
  the materialize suite uses instead of the real adapter.
- `conformance/tests/test_conformance_runner.py:98-101`: the fixture sessions run through every
  leg that needs no network.
- `packages/atif-cli/tests/test_integration.py:3-9`: the whole integration tier: a few
  small synthetic sessions.
- `packages/atif-converter/tests/test_parity_live.py:3-9`: the live parity tests, and where
  they skip.

Cost: M. A corpus fixture built from real, scrubbed `~/.claude` records is the whole of
it, and it's what would put the fidelity gaps in front of CI, where no real transcript
reaches them.

## See also

- [impact analysis](impact-analysis.md)
- [contract map](contract-map.md)
- [module map](../architecture/module-map.md)
- [processes](../behavior/processes.md)
- [business logic](business-logic.md)
