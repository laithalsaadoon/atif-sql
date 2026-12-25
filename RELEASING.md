# Releasing

`atif-sql` ships **one thing**: a fully loaded CLI a user installs with one command.

```bash
uv tool install atif-sql     # or: uvx atif-sql schema
```

Versions are cut by [commitizen][cz] from Conventional Commit subjects, and published to PyPI
with [Trusted Publishing][tp]: OIDC, with no API token in any secret and no long-lived
credential to rotate or leak.

[cz]: https://commitizen-tools.github.io/commitizen/
[tp]: https://docs.pypi.org/trusted-publishers/

## One version for the repository

The directories under `packages/` are **internal organization**, not separate products.
They exist so `import-linter` can enforce layer boundaries (`application > infrastructure >
domain`) and the independence contract that keeps `atif_converter`, `atif_corpus`,
`atif_duck`, `atif_models`, and `atif_embed` from importing each other. Nobody is expected to
depend on one of them, and nothing in this repository supports doing so.

So there is one version number, and every member moves with it. There is no per-package
changelog and no independent version history, because there is no independently consumed
package to have one. `[tool.commitizen] version` in the root `pyproject.toml` is the single
source of truth, and its `version_files` list rewrites the published `[project] version`, the
member manifests, and the dev pins between them from that one value.

## The release tool is commitizen, not release-please

commitizen already gates every commit message: `lefthook.yml`'s `commit-msg` hook runs
`cz check`, configured by `[tool.commitizen]`. Deriving the version bump from the same
implementation that accepted the commit is the whole argument:

- **One Conventional Commits parser, not two.** A second tool means a commit that `cz check`
  accepts and the release tool classifies differently, which surfaces as a version that is
  quietly wrong rather than as a failure.
- **The bump is reproducible on a laptop.** `uv run cz bump --dry-run` computes exactly what
  CI computes, from the locked commitizen in `uv.lock`. A GitHub Action's release logic cannot
  be run locally at all, so its answer can only be observed after it has been committed.
- **`version_files` rewrites arbitrary text in arbitrary files**, which is what a version living
  in many places needs: one bump moves the published `[project] version`, `version = "0.3.0"` in
  every member manifest, and `"atif-duck==0.3.0"` in the ones that carry dev pins. Keeping those
  in step by hand is the failure this repository is most likely to ship.
- **No new dependency.** commitizen is already in `[dependency-groups] dev`.

What release-please would add is a bot-authored release PR as a review surface. That surface
is weaker than it looks: GitHub starts no workflow run from an event raised by the default
`GITHUB_TOKEN`, so the release PR would run **no CI**, and the review would be of a diff no
gate had seen. `release.yml` gets the same review value by running `mise run check` on the tree
it is about to tag, and the human decision points live where they matter: dispatching the
workflow, publishing the draft release, and approving the `pypi` environment.

## What actually gets published: one distribution

**One distribution goes to PyPI.** `atif-sql` is a single wheel carrying every module
tree (`atif_cli`, `atif_analytics`, `atif_converter`, `atif_corpus`, `atif_duck`,
`atif_embed`, `atif_models`), so `uvx atif-sql` claims one name, needs one Trusted Publisher,
and resolves no sibling from an index. The packages under `packages/*` stay workspace members
for development: that is what keeps the layer and independence contracts enforceable and each
package's tests where they belong. Only the publishing shape is singular.

The published requirement list is the **union** of every member's third-party requirements,
declared once in the root `[project.dependencies]`. Nothing derives it at build time, so
`packages/atif-cli/tests/test_distribution.py` asserts it: the union equals the declaration
exactly, no `atif-*` requirement reaches the metadata, every module tree appears in
`[tool.hatch.build.targets.wheel] packages` with a `py.typed` beside it, and no two members
declare the same package under different constraints. Each of those assertions was
verified to fail against the defect it names.

### Why hatchling and not uv_build

uv_build resolves every module under a single `module-root` (default `src`), and these modules
live under `packages/*/src/`. Probed 2026-08-28 against `uv_build>=0.11.14,<0.13`, driven
through `uv build --force-pep517`:

| Attempt | Result |
| --- | --- |
| `module-name = ["mod_a", "mod_b"]` with both under one `module-root` | Works: one wheel, both modules at top level. The list form is real. |
| `module-root = "packages"`, `module-name = ["atif_cli", "atif_duck"]` against the real `packages/<dist>/src/<module>` layout | `IO error for operation on .../packages/atif_cli: No such file or directory`. Every entry resolves as `<module-root>/<name>` and `module-root` is a single directory, so separate per-package `src` roots cannot be reached. |
| `module-name = ["packages.atif-cli.src.atif_cli"]` (the documented dotted form) | Builds, and the wheel is broken: the module lands at `site-packages/packages/atif-cli/src/atif_cli/`, so `import atif_cli` fails. It fails silently, which is worse than the error above. |
| `[tool.uv.build-backend.data] purelib = "packages/atif-duck/src"` | Gathers **one** sibling tree into `<dist>.data/purelib/`, which installers unpack into site-packages. A list is rejected: `invalid type: sequence, expected path string`. One directory cannot cover the rest. |

hatchling's `[tool.hatch.build.targets.wheel] packages` takes a path per module, so one wheel
spans every tree with **no source movement**, which is what keeps `[tool.ruff] src`,
`[tool.ty]`, `[tool.pyright]`, `[tool.coverage.run]`, `[tool.bandit]`, the import-linter
contracts, and every doc citation valid. Verified 2026-08-28: the wheel carries the workspace's `.py`
files, every top-level module, the `atif-sql` console script, and `Requires-Dist`
entries with no `atif-*` among them.

## What the preparation preflight asserts

`publish.yml` preparation checks these properties (`release.yml` checks the third) before it attaches draft assets, and fails with a pointer to
this file when one is missing. Each is a defect `twine check` passes over (the metadata stays
structurally valid and the damage is semantic), and each is permanent once a release goes
out under the wrong name or with an unpinned requirement.

**1. The distribution name is the command name.** The console script is `atif-sql`, so the
distribution is `atif-sql`: `uv tool install <name>` has to install a tool whose command is
`<name>`, and a mismatch also puts the tool directory under the wrong name
(`~/.local/share/uv/tools/<distribution>`). The directory and the module stay `atif_cli`. A
distribution name and a module name are independent by design, and renaming the module would
touch `[tool.ruff] src`, `[tool.ty]`, `[tool.pyright]`, `[tool.coverage.run]`, `[tool.bandit]`,
and the import-linter contracts for no gain.

**2. The wheel carries every module, and requires no sibling.** Every module tree reaches PyPI
inside one file, so the ways that goes wrong are a tree missing from
`[tool.hatch.build.targets.wheel] packages` and a requirement on an unpublished sibling. Each
installs cleanly and fails on the user's machine:

- **A missing tree is invisible to every other gate.** Development puts all the modules on
  `sys.path` whether or not the wheel would carry them, so tests, type checkers, and
  import-linter all pass on a manifest that would ship one short. The preflight reads the archive
  itself and asserts each top-level module is inside it, with its `py.typed`
  beside it, a marker whose absence hides a package's annotations from consumers under PEP 561,
  which is how `atif_embed` shipped `Typing :: Typed` and no marker.
- **A sibling requirement resolves from a namespace this project does not own.** `[tool.uv.sources]
  <pkg> = { workspace = true }` is a **local** source no PyPI installer sees, so a member listed
  in `[project.dependencies]` becomes a real `Requires-Dist` naming a project that was never
  published. Measured against real PyPI on 2026-08-28, that gave: `Because atif-analytics was not
  found in the package registry and atif-cli==0.1.0 depends on atif-analytics, we can conclude
  that atif-cli==0.1.0 cannot be used.` A sibling name that somebody registers is worse than
  that error: a bare name binds to whatever the newest release under that name happens to
  be, owned by whoever registered it.

`packages/atif-cli/tests/test_distribution.py` pins the manifest side of both in `mise run
check`; the preflight pins the artifact side, because a manifest that is right and a wheel that
is wrong are different failures.

**3. `[tool.commitizen]` carries the version wiring.** commitizen's `version_provider` defaults
to reading `version` out of `[tool.commitizen]` itself, which stays the source of truth; the
root's `[project] version` is what a wheel carries and moves through `version_files`. Both hold
one string. `release.yml` asserts the commitizen key exists before it runs the gate, because
without it `cz bump` has nothing to read and fails only after `mise run check`, with
`[NO_VERSION_SPECIFIED]`. "Restoring the version wiring" at the end of this file has the block.

**4. The CLI reports the distribution's version.** cyclopts resolves a default `--version` by
looking the calling module's name up in the installed metadata. The module is `atif_cli` and the
distribution is `atif-sql`, so `importlib.metadata.version("atif_cli")` raises
`PackageNotFoundError` and cyclopts answers **`0.0.0`**. `atif_cli.app` therefore names the
distribution explicitly, through a callable so `importlib.metadata` stays off the import path
until `--version` is actually asked for (the line is under "Restoring the version wiring").
`publish.yml` compares the installed CLI's `--version` against the tag, so a regression here
cannot reach PyPI quietly.

The configuration implementing all of them lives in `packages/atif-cli/pyproject.toml`,
`packages/atif-analytics/pyproject.toml`, root `pyproject.toml`, and
`packages/atif-cli/src/atif_cli/app.py`, each with the reasoning in a comment beside the line it
governs. These properties of `[tool.commitizen]` are worth knowing before editing it:

- `pre_bump_hooks = ["uv lock", "git add uv.lock"]`. `uv.lock` records every member's version,
  so rewriting the member manifests leaves the lockfile describing the previous release and
  `mise run lock:check` fails on the release commit itself. These hooks run after the version
  files are rewritten and before the commit, the only window where the re-resolved lockfile can
  land in the same commit as the versions it resolves. `git add` is separate because commitizen
  stages only the files it rewrote.
- The pin entries in `version_files` are per-file rather than globbed, because `--check-consistency`
  requires a hit in every matched file and some members carry no intra-workspace
  pin.

Verify the wiring without committing anything: `--version-files-only` rewrites the files and
stops, so `git diff` shows exactly which lines the next real bump moves. Measured 2026-08-28:
the changed lines are the `[tool.commitizen] version` key, the published
`[project] version`, each member's `version =` line, and the dev pins.

`--version-files-only` does more than rewrite those files, and undoing it needs every step below.
Measured 2026-08-28: `pre_bump_hooks` re-resolves `uv.lock` at the new version and **stages** it,
and `update_changelog_on_bump` writes `CHANGELOG.md`. So commit first (a dirty tree here is
work a restore will take with it), and clean up deliberately rather than with `git restore -p`,
which is interactive and silently does nothing if you answer `n`.

```bash
git status --short                      # must be empty; commit anything here FIRST
uv run cz bump --version-files-only --check-consistency --yes
git diff --stat                          # expect only the lines listed above, plus CHANGELOG.md

git checkout -- .                        # the version rewrites and CHANGELOG.md
git restore --staged --worktree uv.lock  # the staged re-lock
git status --short                       # must be empty again
```

### The lockfile moves with the distribution name

`uv.lock` records the distribution name, so renaming one invalidates it and `uv lock --check`,
which `check.yml` runs before the gate, fails until it is re-resolved. A rename and its `uv
lock` must land in ONE commit, or CI fails on a lockfile instead of on the rename.

## Install weight is a property of the release

The default install runs every command, so its weight is what every user pays, and it belongs
in the release record. One extra gates a capability: `atif-sql[local]` adds onnxruntime,
tokenizers, numpy and huggingface-hub for the EmbeddingGemma provider
(`ATIF_SQL_EMBED_PROVIDER=gemma`), which a corpus with no Cohere store uses unless the variable
says otherwise. Without the extra, `embed` and `search --mode dense` under that provider exit 78 with the
install command, and every other command works. The four bring nine packages of their own
(click, filelock, flatbuffers, fsspec, hf-xet, packaging, protobuf, pyyaml and tqdm), none
of which the default install holds. The model is not part of the install: the provider downloads
it on first use (see `ATIF_SQL_GEMMA_VARIANT` in `docs/reference/configuration.md`).
Measure the default install against `uv.lock` on CPython 3.13, linux x86_64, into a fresh venv (never the workspace one):

```bash
unset VIRTUAL_ENV
uv export --frozen --no-dev --no-hashes --no-emit-workspace --no-emit-project \
  --no-header --no-annotate > /tmp/runtime.txt          # the third-party runtime closure
uv venv -p 3.13 /tmp/weight && \
  uv pip install --no-compile --python /tmp/weight/bin/python -r /tmp/runtime.txt
du -sk /tmp/weight/lib/python3.13/site-packages          # installed on disk, no bytecode
```

Count the requirement lines for the dependency roster (the `sys_platform == 'win32'` lines
don't install on linux or macOS), and record both numbers in the release PR rather than
here, where they would go stale. For the extra's weight, run the recipe again with `--extra
local` added to `uv export` and a second venv, and record the difference between the two. The weight sits in the analytics and vector paths:
`polars-runtime-32`, `pyarrow`, and `duckdb` are most of it. DuckDB's `lance` extension, which
`embed`, `query` and `search` use for the vector store, isn't part of this closure: `atif-sql embed`
downloads it into DuckDB's own extension directory, so the recipe above doesn't count it.

**Prebuilt wheel coverage is complete on every glibc target.** Every package in the closure
that ships native code has a wheel CPython 3.13 installs (cp313 or abi3) for manylinux x86_64,
manylinux aarch64, macOS arm64, and Windows x86_64, so a first `uvx atif-sql` compiles nothing
on any of them (read off `uv.lock` on 2026-12-13: duckdb, jiter, polars-runtime-32, pyarrow,
pydantic-core and zstandard). Check it again when a native package joins the closure. The
`local` extra's native packages have the same four wheels (read off PyPI on 2026-12-13 for the
versions `uv.lock` holds: hf-xet, numpy, onnxruntime, protobuf, pyyaml and tokenizers), so
installing the extra compiles nothing either.

Alpine and other musl targets are not supported: `duckdb` publishes no musllinux wheel for 2.0.0
or for 2.0.1 (only an sdist, which means compiling DuckDB from source), and DuckDB's extension
repository has no `linux_amd64_musl` build of the `lance` extension (checked 2026-11-03), so the
vector store could not be written or read there even after that build.

**harbor and litellm are not in the closure.** harbor's agent runtime brings a web server
(`fastapi`, `uvicorn`, `starlette`), the whole `supabase` client stack, `litellm` and through
it `openai`, `tiktoken`, `tokenizers`, `huggingface-hub`, and `aiohttp`, and atif-sql needs
none of it from harbor: only the ATIF data classes, the validator, and one price lookup per step
(`tokenizers` and `huggingface-hub` enter an install through the `local` extra alone). The data
classes and the validator are vendored in `atif_converter.domain.atif` and the prices in
`atif_converter/domain/model_prices.json` (see CONTRIBUTING), so both distributions are dev
dependencies only. `uv tree --frozen --no-dev --invert --package harbor` (and `--package
litellm`) prints nothing, and `test_dev_only_imports_guard.py` fails if `src/` imports either, or `sqlglot`.

**The `atif` SDK is in the closure at one exact release.** `atif[pydantic]==X` is the release
the conformance oracle ran against, and a tool install never notices it. An environment that
holds atif-sql as a library, or for its `atif.adapters` entry points, beside a package that
needs a newer `atif` cannot resolve until an atif-sql release requires that SDK. A new SDK
release is therefore a reason to release: move the pin by its checklist in
`.github/conformance-pins.json`, then cut a release. `CONTRIBUTING.md` has the reasons under
"What the exact pin costs, and who pays".

**lancedb is not in the closure.** atif-embed writes its Lance store through DuckDB's `lance`
extension, the one atif-duck reads it with, so the closure holds neither `lancedb` nor the six
packages only it would pull in (`deprecation`, `lance-namespace`,
`lance-namespace-urllib3-client`, `numpy`, `packaging`, `tqdm`; the last three are in the
`local` extra's closure and not in the default one). `uv tree --frozen
--invert --package lancedb` prints nothing, and `packages/atif-cli/tests/test_no_lancedb.py`
fails if anything under `packages/` imports it or any manifest or the lock brings it back.

## Rolling back

A rollback is `uv tool install --force atif-sql==<version>`. It installs that release's code
with the newest dependencies its wheel allows, which is not the set the release was tested on:
`uv.lock` isn't in the wheel, and the wheel requires ranges. For DuckDB the range is
`duckdb>=1.5.2,<2` through 0.4.0 and `duckdb>=2.0.0,<3` from 0.5.0 on. On 2026-12-12 that
resolves DuckDB 1.5.6 for 0.4.0 and older and 2.0.1 for every release from 0.5.0 on
(`uv pip compile` over `atif-sql==<version>`), so a rollback to 0.5.0 through 0.9.0 runs a newer
DuckDB than the 2.0.0 those releases locked, and any install of 0.10.0 does the same once a
DuckDB newer than 2.0.1 and below 3 is published. To install the DuckDB a release locked, pin
it in the same command:

```bash
uv tool install --force 'atif-sql==0.9.0' --with 'duckdb==2.0.0'
```

Checked 2026-12-12 with uv 0.13.9 into a scratch tool directory: the environment holds
atif-sql 0.9.0 and DuckDB 2.0.0. `--with` pins one package; every other dependency still
resolves to the newest its range allows.

What a rollback costs depends on what the older release finds on disk. Each release applies
its own rules to the corpus, the lake and the embeddings store, and these are the values those
rules compare, with the DuckDB each release was built and tested on:

| Release | `CONVERTER_SCHEMA_VERSION` | `COLUMNAR_SCHEMA_VERSION` | `LAKE_SCHEMA_VERSION` | DuckDB in the release's `uv.lock` | DuckDB the wheel requires | Embeddings store written with |
| --- | --- | --- | --- | --- | --- | --- |
| 0.2.0, 0.3.0 | 9 | 2 | 1 | 1.5.6 | `>=1.5.2,<2` | lancedb 0.39.0 |
| 0.4.0 | 10 | 2 | 1 | 1.5.6 | `>=1.5.2,<2` | lancedb 0.39.0 |
| 0.5.0 | 10 | 2 | 1 | 2.0.0 | `>=2.0.0,<3` | lancedb 0.39.0 |
| 0.6.0, 0.7.0, 0.8.0 | 11 | 2 | 1 | 2.0.0 | `>=2.0.0,<3` | DuckDB's `lance` extension |
| 0.9.0 | 14 | 3 | 1 | 2.0.0 | `>=2.0.0,<3` | DuckDB's `lance` extension |
| 0.10.0 | 15 | 3 | 1 | 2.0.1 | `>=2.0.0,<3` | DuckDB's `lance` extension |
| 0.11.0, 0.12.0 | 17 | 3 | 1 | 2.0.1 | `>=2.0.0,<3` | DuckDB's `lance` extension |
| 0.13.0 | 21 | 3 | 2 | 2.0.1 | `>=2.0.0,<3` | DuckDB's `lance` extension |

Add a row with each release. `git show v<version>:<path>` reads any cell:
`packages/atif-converter/src/atif_converter/domain/schema_version.py`,
`packages/atif-duck/src/atif_duck/domain/columnar.py`,
`packages/atif-duck/src/atif_duck/domain/lake.py`, `uv.lock`, and `pyproject.toml` for the
range. Read the row being left
against the row being installed:

- **A different converter schema re-converts the whole corpus.** A session whose
  `meta.converter_schema` differs from the running release's is stale, so the older release's
  next `materialize` converts every session again (a source-removed one from its archive), and
  the newer release does the same on the way forward. No release shares 0.10.0's value, so
  every rollback from 0.10.0 pays this, and so does the upgrade back.
- **A release reads only the trajectory file it knows.** 0.12.0 and every release before it
  store each session as an ATIF v1 `trajectory.json.zst` and read nothing else. A release that
  stores the session as one ATIF v2 trajectories document (`trajectory.atif.jsonl.zst`) still
  reads the v1 file of a session it has not converted. So after a rollback across that line, a
  session stored as a v2 document is in no view until the older release's `materialize` has
  converted it again, which it does for every session whose source or source archive is on
  disk, because the converter schema differs.
- **From 0.13.0 a prompt's image is not in its text.** 0.12.0 and every release before it end
  the text of a user step that holds an image with one `[image sha256:<hash> <media type> <n>
  bytes]` line. A session that 0.13.0 or a later release converts holds the person's own text
  in `steps.message`, and the image is a typed part of the step, which `images` lists. So a
  `find` or a `search` for that marker matches nothing after the upgrade, and matches again
  once an older release has converted the session. The changelog section that was generated
  for 0.13.0 does not name this difference; this entry is where it is written down.
- **A different columnar or lake schema makes the lake stale.** The lake records the
  `COLUMNAR_SCHEMA_VERSION` it was loaded under, its own `LAKE_SCHEMA_VERSION` and a digest of
  its table definitions; a release that expects another value of any of them reads
  each session from its own files until its next `materialize` rebuilds the lake. The two
  versions are separate numbers: 0.12.0 and 0.13.0 share the columnar value and differ in the
  lake's, so the lake is stale across that line in both directions.
  `atif-sql lake status` says which state it is in, and `atif-sql lake rebuild` builds a fresh
  lake from the per-session artifacts, which are the source of truth either way.
- **DuckDB 1.5 can't open a lake catalog that DuckDB 2.0 has written.** A release whose wheel
  requires `duckdb<2` (0.4.0 and older) then reads the per-session files and its lake writes
  fail, so a rollback that far needs a `lake rebuild` on the old release before its lake is
  usable.
- **0.5.0 and older open the embeddings store with lancedb.** The next section is the check
  that says whether they still can.
- **0.10.0 and older run the local provider on PyTorch, and Cohere when nothing is set.** Later
  releases run it on ONNX Runtime and choose the provider from the corpus's stores. Going back
  across that line changes three things, and "Rolling back to 0.10.0 or older: the local
  provider" below says what to do about each: the provider an unset
  `ATIF_SQL_EMBED_PROVIDER` means, which local stores the release can read, and what the `local`
  extra installs.

Not checked: whether an install pinned to DuckDB 2.0.0 opens a lake catalog after 2.0.1 has
written to it. A rollback without the pin installs 2.0.1 today and doesn't meet that case.
Either way, run `atif-sql lake status` on the rolled-back install; the remedy for a lake it
can't use is the same `lake rebuild`.

### Rolling back to 0.10.0 or older: the local provider

Releases after 0.10.0 embed locally through ONNX Runtime, in one of two variants with a store
each, and decide the provider from the corpus's stores when `ATIF_SQL_EMBED_PROVIDER` is unset.
0.10.0 and older embed locally through sentence-transformers and PyTorch, into one store, and
use Cohere on Bedrock when the variable is unset. A rollback across that line meets this:

- **An unset `ATIF_SQL_EMBED_PROVIDER` means `cohere` again.** On a corpus with no Cohere store
  the newer release embeds and searches locally at no charge; the older one sends the same
  commands to Amazon Bedrock and bills the AWS account, or fails for lack of credentials. Set
  `ATIF_SQL_EMBED_PROVIDER=gemma` wherever `embed` and `search` run, the crontab included,
  before the rollback.
- **A `q4` store is not read.** It sits in `<corpus>/embeddings_lance_gemma_q4` under the
  recorded model `google/embeddinggemma-2:q4@daa72c51`, a directory and a model the older release never
  looks for, so its `search` under `gemma` reports no embeddings (exit 2) and its `embed`
  starts a store of its own in `<corpus>/embeddings_lance_gemma`. Nothing is damaged: keep the
  `q4` directory and the newer release reads it again on the way forward. Pointing
  `ATIF_SQL_LANCE_URI` at it from the older release is refused (exit 65 from `search`, 78 from
  `embed`), because the recorded model differs: its vectors are in another space.
- **An `fp32` store is read by both.** It keeps the directory (`embeddings_lance_gemma`) and
  the recorded model (`google/embeddinggemma-2`) the PyTorch path writes, and the vectors agree:
  `packages/atif-embed/tests/test_gemma_parity.py` compares the ONNX model against vectors
  recorded from the PyTorch one, and on 2026-12-13 every cosine was above 0.99999. Run it
  before a release that moves the pinned model revision, onnxruntime or tokenizers
  (CONTRIBUTING.md has the command).
- **The `local` extra is the PyTorch one again.** `uv tool install --force
  'atif-sql[local]==0.10.0' --torch-backend cpu` installs torch, torchvision, transformers,
  sentence-transformers and pillow, and the first run downloads `google/embeddinggemma-2`
  (about 1.5 GB) into the Hugging Face cache. The ONNX files under `~/.atif-sql/models` are not
  used by the older release and can stay for the way forward.

Going forward across the line, a corpus with a Cohere store needs nothing: it keeps `cohere`,
its directory and its recorded model. A machine that embedded locally on 0.10.0 or older keeps
its vectors, which the `fp32` variant reads and extends, and needs four things:

1. **The extra, installed again.** `uv tool install --force 'atif-sql[local]'`, with no
   `--torch-backend` flag. The extra holds ONNX Runtime where it held PyTorch; a tool
   environment is rebuilt, and in any other environment torch, torchvision, transformers,
   sentence-transformers and pillow stay installed and unused until they are removed.
2. **One run that may reach the network.** The store selects `fp32` by itself, and its first
   `embed` or `search` downloads the `fp32` files, 1,117 MB, into `~/.atif-sql/models`. The
   PyTorch checkpoint in the Hugging Face cache (`models--google--embeddinggemma-2`, about
   1.5 GB) is not reused and can be deleted. Under the schedule that download happens
   unattended. With `HF_HUB_OFFLINE=1` set, as the 0.10.0 pages suggested, that first run exits
   70 until one run is allowed online; after it no run reaches the network.
3. **`ATIF_SQL_GEMMA_MODEL_ID` and `ATIF_SQL_GEMMA_REVISION` unset.** They name the ONNX
   repository and its commit. A value kept from 0.10.0 (`google/embeddinggemma-2`, or its
   revision) exits 70 on every run, because that repository holds no ONNX files.
4. **Nothing for `ATIF_SQL_GEMMA_DEVICE=mps`,** which is accepted and runs on the CPU with a
   warning: ONNX Runtime has no MPS device.

A corpus with no store that relied on the unset default to embed on Bedrock sets
`ATIF_SQL_EMBED_PROVIDER=cohere`, or installs the extra and embeds locally. An empty Cohere
dataset, which 0.10.0 and older created at the end of a run that embedded nothing, does not
count as a store.

### Rolling back to 0.5.0 or older: the embeddings store

atif-sql 0.5.0 wrote the embeddings store with `lancedb` 0.39.0, and every release since
writes it through DuckDB's `lance` extension. Rolling back that far is safe only while lancedb
0.39.0 can open what the extension writes, so the safety rests on one extension build. The
check passed on 2026-11-03 against:

- DuckDB 2.0.0 with `lance` extension build `86118537da` (`SELECT extension_version FROM
  duckdb_extensions() WHERE extension_name = 'lance'`), which bundles lance-table 12.0.0, the
  Lance core lancedb 0.39.0 ships.
- New stores at data storage version 2.2, the version lancedb 0.39 and 0.40 create
  (`DATA_STORAGE_VERSION` in `atif_embed.infrastructure.lance_store`). atif-sql 0.5.0's own store
  code, under lancedb 0.39.0 and 0.40.0, read stores this tree created, searched them, appended
  to them, deleted from them, compacted them and indexed them.
- Copies of two long-lived stores, which are at data storage version 2.1: appends from this
  tree keep them at 2.1, and 0.5.0 reads the result.

**The check passed again on 2026-12-25 on DuckDB 2.0.1, for a fresh store only.** `uv.lock`
holds DuckDB 2.0.1 from release 0.10.0 on, and an install of any release from 0.5.0 on has
resolved 2.0.1 since it reached PyPI on 2026-11-20. Run on the commit 0.13.0 was cut from, the
task below wrote a store at data storage version 2.2 through DuckDB 2.0.1, for which DuckDB's
repository serves the same `lance` extension build, `86118537da`. lancedb 0.39.0 read that
store, searched it, appended a row and compacted it, and the extension read and extended it
again. The second half of the 2026-11-03 check was not rerun: no copy of a long-lived store at
storage version 2.1, with an index that lancedb built, has been written to through DuckDB 2.0.1
and then opened with lancedb 0.39.0. So a rollback to 0.5.0 without re-embedding is checked for
a store created at 2.2, and unproven for an older store that DuckDB 2.0.1 has written to,
whichever release wrote to it. The release owner rechecks before relying on it, and whenever
`duckdb` moves in `uv.lock`, a newer DuckDB below 3 reaches PyPI, or the extension moves to a
new build. The task runs the DuckDB the workspace locks. `INSTALL lance` on a fresh machine
fetches whatever build DuckDB's repository serves for that DuckDB version, and `UPDATE
EXTENSIONS` moves an installed one:

```bash
mise run release:lancedb-rollback
```

It writes a store through the extension. Then, under `uv run --isolated --no-project --with
lancedb==0.39.0`, it reads the store, searches it by cosine, appends a row and compacts it.
Last, it reads and extends the store through the extension again, which is rolling forward
after a rollback. Each step prints one JSON line, and the first names the DuckDB version and
extension build it checked: when it passes on a new build, add that build and the date to the
list in this section. When it fails, a release on that build can't be rolled back to 0.5.0
without re-embedding.

The task covers a fresh store at storage version 2.2 and lancedb 0.39.0 only. A store that
has lived through earlier releases can be older: the two checked on 2026-11-03 are at 2.1 and
carry an IVF_HNSW_SQ index that lancedb built. So when the build moves, also copy each such
store to a scratch directory, write to the copy through the extension, and open, search,
append to and compact it with lancedb 0.39.0. 0.39.0 is the
version a rollback installs, because atif-sql 0.5.0 pins `lancedb>=0.30,<0.40`.

## The normal path

1. Land Conventional Commits on `main`. `feat:` moves the minor, `fix:` the patch, and a `!`
   or a `BREAKING CHANGE:` footer moves the minor too while `major_version_zero` holds.
2. **Dry run.** `release` is `workflow_dispatch`-only and `dry_run` defaults to true, so the
   first press is always free:

   ```bash
   gh workflow run release.yml
   ```

   It runs `mise run check`, computes the next version, and writes the rendered changelog
   section to the job summary. Nothing is committed, tagged, or pushed.
3. **Cut it.** Dispatch again with `dry_run: false`. The job runs the gate again, then
   `cz bump --yes --changelog --check-consistency --annotated-tag`, pushes the bump commit and
   the annotated tag, and opens a **draft** GitHub release whose notes are the changelog
   section `cz` just wrote.

   ```bash
   gh workflow run release.yml -f dry_run=false
   ```
4. **Wait for preparation, then publish the draft.** `release.yml` dispatches `publish.yml`
   at the tag to build, test, sign, and attach all six assets. Wait for that run to pass and
   review the notes and assets before pressing "Publish release". Publication locks the tag
   and assets and starts the PyPI workflow.
5. **Approve the `pypi` environment.** Publication mode downloads and verifies the immutable
   wheel and sdist, then waits for review before sending those exact files to PyPI. It does
   not rebuild them.

## What a GitHub release carries, and how to verify it

Every release carries the same six assets, staged by `mise run release:assets` on the tag (the
attestation bundle by the `attest` job) and attached to the draft by `publish.yml` preparation:

| Asset | What it is |
| --- | --- |
| `atif_sql-<v>-py3-none-any.whl`, `atif_sql-<v>.tar.gz` | The distributions, byte for byte the ones uploaded to PyPI |
| `atif_sql-<v>.cdx.json`, `atif_sql-<v>.spdx.json` | CycloneDX and SPDX SBOMs of the locked runtime closure the release gate tested (`uv export --no-dev` over `uv.lock`) |
| `SHA256SUMS` | The digest of each of the four files above |
| `atif_sql-<v>.intoto.jsonl` | Two Sigstore bundles, one per line: SLSA v1 build provenance over all five files above, and an SBOM attestation over the two distributions |

The attestations are signed through Sigstore with `publish.yml`'s own OIDC identity, so the
signer is the workflow file at the tag, not a key someone holds. GitHub's attestation API
stores the same bundles, so verification needs only the file:

```bash
v=0.2.0
gh release download "v$v" -R laithalsaadoon/atif-sql -D "atif-sql-$v"
cd "atif-sql-$v"
sha256sum --check SHA256SUMS
for f in atif_sql-$v-py3-none-any.whl atif_sql-$v.tar.gz atif_sql-$v.cdx.json atif_sql-$v.spdx.json SHA256SUMS; do
  gh attestation verify "$f" --bundle "atif_sql-$v.intoto.jsonl" -R laithalsaadoon/atif-sql \
    --signer-workflow laithalsaadoon/atif-sql/.github/workflows/publish.yml
done
```

Drop `--bundle` to verify against the attestation API instead. A wheel installed from PyPI
verifies the same way, and PyPI shows its own PEP 740 attestation for each file on the
project page.

`publish.yml` preparation runs `gh attestation verify` on every asset, then
`scripts/verify_release_assets.py --attestations`, before attaching files to the draft. It
runs at the tag, and verification binds the signatures to that tag's commit and ref. A stray
file, a mismatched version or digest, an SBOM for another version, or incomplete provenance
fails preparation, and so does an sdist that holds a file from outside the module trees, the
manifests, the README and the license. An upload retry compares existing files against the
saved artifacts and uploads only missing files. It never replaces an asset.

Publishing the draft locks its tag and all six assets. Publication mode downloads those
immutable assets, checks GitHub's release attestation, verifies provenance and the SBOM
signatures, and checks the asset manifest again. Only the verified wheel and sdist reach the
reviewer-gated PyPI job. It builds no replacement files and uploads no GitHub assets.

### Why the release is a draft

GitHub starts no workflow run from an event raised by the default `GITHUB_TOKEN`. A release
that `release.yml` created *and published* would raise `release: published` into a void, and
`publish.yml` would never fire. The usual workaround is a Personal Access Token or a GitHub
App: a long-lived credential created to defeat a safety mechanism.

Leaving the release as a draft turns the constraint into the design. The human who reviews the
notes and presses Publish is the actor whose event starts the publish, and no token has to
exist. It also separates two decisions that deserve separating: "these are the release notes"
is reversible; "these bytes are on PyPI" is not, because a version can be yanked but never
replaced or reused.

## The PyPI trusted publisher

`atif-sql` is a project on PyPI with one trusted publisher, and a publish is accepted only
when the run's OIDC claims match every field of it:

| Field | Value |
| --- | --- |
| PyPI project name | `atif-sql` |
| Owner | `laithalsaadoon` |
| Repository name | `atif-sql` |
| Workflow name | `publish.yml` |
| Environment name | `pypi` |

One, because one distribution. The module boundaries under `packages/*` are not published
and need no registration.

These properties of the registration decide whether a release works:

- **The environment name is optional to PyPI and mandatory here.** It is the claim that ties a
  publish to the reviewer-gated environment. Omitted, any workflow run in this repository
  could publish, and PyPI emails the project owners to point that out.
- **The match is exact.** Renaming `publish.yml` or the `pypi` environment, or moving the
  repository to another owner, needs the publisher edited on the project's Publishing page
  first. A publish that does not match fails with a 403 and a PyPI response naming the
  publisher it could not find: check the workflow filename, the environment name, and the
  repository owner's case.
- **A project that is not on PyPI yet starts from a pending publisher.** This is what a
  fork that publishes under its own name does. Unlike npm, PyPI can bootstrap a project that
  does not exist: the publisher is registered with the same five fields on the **account**
  page, <https://pypi.org/manage/account/publishing/>, and the first successful publish
  creates the project and converts the pending publisher into a normal one. A pending
  publisher does not reserve the name: it stays valid only until somebody else registers
  that project, at which point it is silently invalidated. Until it exists, the publish fails
  with the same 403.

`publish.yml` has a single publish job, and the count matters for a reason worth keeping: PyPI
mints one macaroon per OIDC exchange, carrying a `ProjectID` caveat listing the projects
attached to the matched publisher, and warehouse reifies at most **one** pending publisher per
exchange (read 2026-08-28 in `warehouse/oidc/views.py`). A repository publishing N projects
therefore needs N exchanges on its first release. N is 1 here.

## No TestPyPI rehearsal

A TestPyPI pass would double the trusted-publisher surface, for a
rehearsal that cannot rehearse the thing that matters.

- What it would catch (invalid metadata, a malformed sdist or wheel) `publish.yml` already
  catches offline and deterministically, with `twine check` plus an actual
  `uv tool install --reinstall --find-links dist atif-sql` followed by running the installed command.
- What it cannot catch is a resolution against PyPI's index, because TestPyPI's index holds
  different packages. An install test there resolves a different graph than a user's.
- The remaining failure a rehearsal would find is a misconfigured publisher, and TestPyPI
  would only prove that *TestPyPI's* publisher is configured.

Against that, a second set of registrations is a standing chance that a drifted TestPyPI
publisher fails a real release for a reason unrelated to the release. The argument for adding
one would be a change that makes the artifact's shape uncertain, such as a build-backend
switch. The single-wheel shape this file describes is what ships, so nothing about the
artifact is in question.

## Repository settings this depends on

| Setting | Where | Why |
| --- | --- | --- |
| Environment `pypi` with **required reviewers** | Settings → Environments | The gate on the irreversible step. Without reviewers the environment exists, the OIDC claim matches, and the gate is decorative. Its name must match the `Environment name` on the trusted publisher. |
| **Private vulnerability reporting** enabled | Settings → Advanced Security | `SECURITY.md` and `.github/ISSUE_TEMPLATE/config.yml` both route reports to `/security/advisories/new`, which 404s while this is off. |
| **Require review from Code Owners** in the `main review` ruleset | Settings → Rules → Rulesets | `.github/CODEOWNERS` only *requests* review until this is on; with it off the file is a notification list. |
| `default_workflow_permissions` = `read` | Settings → Actions | Every workflow here declares its own per-job permissions, so the default needs no write. |
| Ruleset `main history` on the default branch | Settings → Rules → Rulesets | Refuses deletion and non-fast-forward pushes. No bypass actor. See below. |
| Ruleset `main checks` on the default branch | Settings → Rules → Rulesets | The check jobs required on an up-to-date branch. The deploy key is the only bypass actor. See below. |
| Ruleset `main review` on the default branch | Settings → Rules → Rulesets | Pull requests with two approvals, Code Owner review, the latest push approved, review threads resolved, stale approvals dismissed. Bypass actors: the deploy key, and the repository admin role for pull requests only. See below. |
| Environment `release` with secret `RELEASE_DEPLOY_KEY`, deployments from `main` only | Settings → Environments | The private half of the write deploy key `release.yml` pushes the bump commit and tag with. See below. |
| **Immutable releases** on | Settings → General → Releases | Preparation attaches all signed assets to the draft. Publishing locks those assets and the tag before the PyPI job downloads them. |
| Pages **Source = GitHub Actions** | Settings → Pages | `docs.yml` deploys through `actions/deploy-pages`, which needs the Actions source rather than a branch. `base: SITE_BASE` in `site/astro.config.ts` (`"/atif-sql/"`, from `site/src/lib/repo.ts`) matches the resulting project-site path. |
| The AI-crawler policy, at the ORIGIN root | The `laithalsaadoon.github.io` user-pages repository | `robots.txt` is per-origin (RFC 9309 §2.3), so a project site served from a path segment cannot own one: Astro emits this site's copy to `/atif-sql/robots.txt`, which no crawler fetches. The file crawlers obey is the one that repository serves at `https://laithalsaadoon.github.io/robots.txt`, which covers every project site under the origin (it answered 200 on 2026-12-12, with every crawler class allowed). `site/public/robots.txt` is this site's statement of the policy and has no protocol effect; the origin's file differs from it in detail. Outside this repository's reach, so no gate here can assert it. |

### The release push and branch protection

The goal: every change to `main` is reviewed and checked, the history cannot be rewritten, and
a release still lands without a person pressing a button for the bump commit. `main` carries
three rulesets, which OpenSSF Scorecard's Branch-Protection check reads:

| Ruleset | Rules | Bypass |
| --- | --- | --- |
| `main history` | Deletion and non-fast-forward pushes are refused. | None. |
| `main checks` | `quality gates`, `coverage`, `codeql analysis`, `dependency diff review`, `build and gate the docs site` and `scanners` must pass on a branch that is up to date with `main`. | The deploy key, always. |
| `main review` | A pull request with two approvals, Code Owner review, the most recent push approved, review threads resolved, and stale approvals dismissed on a new push. | The deploy key, always. The repository admin role, for pull requests only. |

The rulesets are split because a bypass skips every rule in its ruleset. The repository has
one maintainer, who cannot approve their own pull request, so the maintainer's bypass sits on
`main review` alone and works only while merging a pull request. `main checks` has no
maintainer bypass: CI stays required for everyone except the release push. Merge a pull
request as the maintainer with `gh pr merge --admin`, or the bypass checkbox in the web UI,
once the required checks are green.

`fuzz` and the external link crawl are not required checks. `fuzz` runs only for pull
requests that touch the converter, the harnesses or its own workflow, so a required `fuzz`
would block every other pull request waiting on a check that never starts. The link crawl
depends on third-party hosts being reachable.

To read what is enforced on `main`, without changing anything:

```bash
gh api repos/laithalsaadoon/atif-sql/rules/branches/main --jq '[.[].type]'
# required_status_checks, deletion, non_fast_forward, pull_request
```

`release.yml` pushes the bump commit and the tag to `main` directly. `GITHUB_TOKEN` pushes as
`github-actions[bot]`, which no ruleset bypass list can name, so the push goes through a
**deploy key** instead. Deploy keys can be a bypass actor, so the key is one on `main checks` and
`main review`, and never on `main history`: even the release push cannot delete `main` or rewrite
its history. Setup, once:

```bash
ssh-keygen -t ed25519 -N '' -C 'atif-sql release.yml' -f release_deploy_key
gh repo deploy-key add release_deploy_key.pub -R laithalsaadoon/atif-sql \
  --allow-write --title 'release.yml push'
gh api -X PUT repos/laithalsaadoon/atif-sql/environments/release \
  -F 'deployment_branch_policy[protected_branches]=false' \
  -F 'deployment_branch_policy[custom_branch_policies]=true'
gh api -X POST repos/laithalsaadoon/atif-sql/environments/release/deployment-branch-policies \
  -f name=main -f type=branch
gh secret set RELEASE_DEPLOY_KEY --env release -R laithalsaadoon/atif-sql < release_deploy_key
shred -u release_deploy_key release_deploy_key.pub
```

Only a run of the `release` job on `main` can read the key, and `release.yml` refuses a
non-dry run without it before it checks anything out. To rotate it, repeat the setup and delete
the old key under Settings → Deploy keys.

Without the key, `release.yml` cannot push, and a direct push from the maintainer meets
`main checks` and `main review` with no bypass. Either restore the key with the preceding
setup block, or cut the bump commit through a pull request and push only the tag. Tags are not
covered by these branch rulesets. The tool is the same one CI runs, from the same lockfile;
`--version-files-only` rewrites the version files and the changelog and runs the
`pre_bump_hooks`, which re-lock `uv.lock`, without making a commit or a tag:

```bash
git switch main && git pull --ff-only
git switch -c release-prep
uv run cz bump --version-files-only --changelog --check-consistency --yes
VERSION="$(uv run cz version --project)"
git add -u && git add CHANGELOG.md
git commit -m "chore(release): $VERSION"
git push -u origin release-prep
gh pr create --fill
```

When the checks are green, merge with `gh pr merge --admin`, then tag the merged commit and
open the draft release:

```bash
git switch main && git pull --ff-only
VERSION="$(uv run cz version --project)"
git log -1 --format=%s    # the release commit, "chore(release): <version>"
git tag -a "v$VERSION" -m "chore(release): $VERSION"
git push origin "v$VERSION"
gh release create "v$VERSION" --draft --verify-tag \
  --title "v$VERSION" \
  --notes-file <(uv run cz changelog --dry-run "$VERSION")
```

Create the tag after the merge, not before: a squash or rebase merge gives the change a new
hash, and the tag must name the commit that is on `main`.

Prepare the assets at the existing tag:

```bash
gh workflow run publish.yml --ref "v$VERSION" -f "tag=v$VERSION" -f prepare=true
```

Wait for preparation to succeed and all six assets to appear. Review the draft, publish it,
then approve the `pypi` deployment.

## Cutting a specific version

`release.yml` takes an `increment` input (`PATCH`, `MINOR`, `MAJOR`) that overrides what
commitizen derives from the commit subjects. Prefer it to a `Release-As:` trailer: the input is
recorded on the workflow run, while a trailer has to survive a squash-merge to be read at all.

```bash
gh workflow run release.yml -f dry_run=false -f increment=MINOR
```

## Retrying a publish

A publish fails for reasons that have nothing to do with the bytes: a publisher whose claims
do not match, a PyPI outage, a runner without a tool. Retry against the existing tag
rather than spending another version:

```bash
gh workflow run publish.yml -f tag=v0.2.0
```

The publish step sets `skip-existing: true`, so a re-run after a partial upload completes the
legs that failed instead of taking a 400 on the ones that succeeded. PyPI refuses to overwrite
an existing filename either way, so this cannot replace bytes.

## Failure signatures

| Symptom | Cause |
| --- | --- |
| `[tool.commitizen] in pyproject.toml carries no 'version' key` | The `version` key was removed from `[tool.commitizen]`. Property 3 above, and the block under "Restoring the version wiring". |
| `<wheel>: Name is '<name>', expected 'atif-sql'` | The root `pyproject.toml` declares a `[project] name` other than `atif-sql`. Property 1 above. |
| `<wheel>: requires unpublished sibling(s): [...]` | An `atif-*` requirement reached the root `[project.dependencies]`. Property 2 above. |
| `Version is '0.1.0', tag says '0.2.0'` | The tag and the manifests disagree: a `cz bump` that partially applied, or a hand-moved tag. |
| `the installed CLI reports version '0.0.0'` | `cyclopts.App` has no explicit `version=`, so it looked up the module name instead of the distribution name. The line is under "Restoring the version wiring". |
| `EOFError` from `cz bump`, no other output | `--get-next` without `--yes` opens a prompt and dies on a non-TTY. |
| `mise run lock:check` fails on the release commit | `pre_bump_hooks` is missing from `[tool.commitizen]`, so `uv.lock` still records the previous versions. |
| `commitizen found no version-bumping commit since the last tag` | Nothing to release. Land a `feat:`/`fix:`, or dispatch with an explicit `increment`. |
| `CurrentVersionNotFoundError: Current version ... is not found in <path>` | A `version_files` entry points at a file whose version was hand-edited. `--check-consistency` is doing its job. |
| `GH006: Protected branch update failed` | The push did not use the deploy key, or the key is not a bypass actor of the `main checks` and `main review` rulesets. A maintainer's direct push gets this too: their bypass covers merging a pull request only. See "The release push and branch protection". |
| `The release environment has no RELEASE_DEPLOY_KEY secret` | The deploy key setup has not happened yet. Same section. |
| Preparation refuses a draft with existing assets | Rerun the failed upload job to reuse its saved artifacts. A fresh build cannot replace existing assets. |
| Immutable release verification fails | The release is still a draft, immutability is disabled, or its attestation does not verify. Publication stops before PyPI. |
| 403 from PyPI naming a publisher it cannot find | The trusted publisher does not match the run's claims (workflow filename, environment name, repository owner). For a project that is not on PyPI yet, the pending publisher does not exist. See "The PyPI trusted publisher". |
| `expected exactly one wheel and one sdist, found <n> and <m>` | `uv build --out-dir dist` built no root distribution, or built more than the root project (an `--all-packages` build adds the seven dev manifests). |

## Restoring the version wiring

`release.yml` and `publish.yml` each stop with a message that sends a maintainer here for a
piece of wiring. Both pieces live in the tree, so the first move is to read them as they last
shipped: `git show <last release tag>:pyproject.toml` and
`git show <last release tag>:packages/atif-cli/src/atif_cli/app.py`.

**The `[tool.commitizen]` block**, in the root `pyproject.toml`. `version` is the last
release's, without the `v`; the comments beside each key in the file say why it is there:

```toml
[tool.commitizen]
name = "cz_conventional_commits"
allow_abort = false
allowed_prefixes = ["Merge", "Revert", "Pull request", "fixup!", "squash!"]
version = "<the last release, such as 0.10.0>"
version_scheme = "pep440"
tag_format = "v$version"
major_version_zero = true
update_changelog_on_bump = true
changelog_file = "CHANGELOG.md"
bump_message = "chore(release): $new_version"
pre_bump_hooks = [
    "uv lock",
    "git add uv.lock",
]
version_files = [
    'pyproject.toml:^version',
    'packages/*/pyproject.toml:^version',
    'packages/atif-cli/pyproject.toml:^\s*"atif-',
    'packages/atif-analytics/pyproject.toml:^\s*"atif-models==',
]
```

The four `version_files` entries are what keep the published `[project] version`, the seven
member manifests and their intra-workspace pins in step. `uv run cz bump --version-files-only
--check-consistency --yes` on a clean tree proves the block (the cleanup steps are under
"What the preparation preflight asserts").

**The `version=` argument**, in the `cyclopts.App(...)` call of
`packages/atif-cli/src/atif_cli/app.py`:

```python
app = cyclopts.App(
    name="atif-sql",
    version=lambda: _version_of("atif-sql"),
)
```

The call carries more arguments than the two shown. `_version_of` wraps
`importlib.metadata.version`, imported inside the function so the lookup stays off the import
path.
