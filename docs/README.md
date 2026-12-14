# atif-sql · Documentation

This is the index of the codebase docs: how atif-sql is built, what each command does step by
step, the reference pages, and what the code quietly assumes. What atif-sql is, the quick start,
and what you can do with it are on the [docs site](https://laithalsaadoon.github.io/atif-sql/) and
in the [README](../README.md).

Every factual claim in these pages carries a `path:LOC` citation into source.
Citations come as full paths or as shorthands, and each one resolves into a
source file. The docs site build turns each one into a link and fails on the first citation naming
a file that does not exist at the commit it links to, or a shorthand with no resolvable antecedent.
`mise run docs:citations` also fails on a line outside its file and, against the base commit, on a
citation whose cited lines a change moved or removed without editing the citation, so a citation
here resolves to the code it names or the tree does not ship.

## Start here

| If you want to | Read |
| --- | --- |
| Understand how it fits together | [System overview](architecture/system-overview.md) |
| Run it | [CLI](reference/cli.md), with the commands grouped by job |
| Find what was said, run, or returned in a past session and read it word for word | [Find and read](reference/cli.md#find-and-read) in the CLI reference: [`sessions`](reference/cli.md#sessions), [`find`](reference/cli.md#find), [`read`](reference/cli.md#read), then [`query`](reference/cli.md#query) for what those three don't answer |
| Know what leaves the machine and what costs money | [What costs money](reference/cli.md#what-costs-money) names the three commands that can call a paid model and says when each one does, and [`cron`](reference/cli.md#cron) says what the schedule spends with nobody present. [Business logic: cost and spend](insights/business-logic.md#cost-and-spend) has the table of what each analysis stage sends to a model. [What reaches the network](diagrams/structural/dependency-graph.md#what-reaches-the-network) lists where a request goes for each model host and each embedding provider. [Configuration](reference/configuration.md) has the variables that pick the model host, the embedding provider, the models, and the ceilings |
| Look up a view, a macro, an environment variable, or an exit code | [Views and macros](reference/views-and-macros.md) and [Configuration](reference/configuration.md) |
| Know what happens when a command runs | [Processes](behavior/processes.md) |
| Change something without breaking it | [Impact analysis](insights/impact-analysis.md) |
| Debug a failure | [Debugging guide](insights/debugging-guide.md) |
| Know what the code is bound to keep doing | [`CONTRACT.md`](CONTRACT.md), the living specification |

## Architecture

- [System overview](architecture/system-overview.md): the path from a session file to an answer,
  what is deterministic and what calls a model, where the data lives, and how the packages fit.
- [Module map](architecture/module-map.md): one section per package, with the files in each that
  carry the weight and the line to open.
- [Data flow](architecture/data-flow.md): five flows traced end to end, each as a sequence
  diagram: `materialize`, `query`, the retrieval commands, `analyze`, and `embed` with `search`.
  Each says what it reads, what it writes, and what leaves the machine.

## Behavior

- [Processes](behavior/processes.md): what each command does as numbered, cited steps, in the
  order a corpus is built and used. The scheduled refresh and the minor flows come last.
- [State machines](behavior/state-machines.md): the seven lifecycles that keep their state on
  disk: a corpus session, its lake write, the lake, the embed store's schema version, a narrated
  session, a reviewed session, and a retry-queue row.

## Reference

- [CLI](reference/cli.md): every command, grouped by job, with its usage, every flag, and what it
  costs. This is the public contract: atif-sql ships one installable distribution and the command
  is its supported entry point.
- [Views and macros](reference/views-and-macros.md): every view and macro `query` reads, with what
  it requires, its columns or its signature, and a statement that runs. The page is generated from
  the catalog.
- [Configuration](reference/configuration.md): every environment variable with its default and the
  commands that read it, how a setting is resolved, which corpus a command reads, and every exit
  code with what clears it.
- [Internal modules](reference/public-api.md): a map of the Python modules inside the wheel, for
  someone changing the code. Nothing on it is a supported API.

## Analysis

Both pages state the date they were measured and the method, so either can be repeated.

- [Risk hotspots](analysis/risk-hotspots.md): the source files ranked by a score over uncovered
  lines and branches, size ratchets, scanner findings, type-checker defects, and unguarded IO
  windows, with each input's source. Commit churn is deliberately excluded and the page says why.
- [Dead code](analysis/dead-code.md): the few definitions nothing references, which can be
  deleted, and the longer list of names a module exports that only the module itself uses.

## Diagrams

- [Components](diagrams/architecture/components.md): one class per package with its entry points,
  and one edge per import that exists.
- [Dependency graph](diagrams/structural/dependency-graph.md): which package imports which, the
  third-party distributions each declares, and what reaches the network at run time, with the
  destination of each model host and each embedding provider.
- [Sequences](diagrams/behavioral/sequences.md): six call sequences at the level of the functions
  that make the calls: `materialize`, `query`, `find` and `read`, one judgment stage of `analyze`,
  `narrate`, and `review`.

## Insights

- [Impact analysis](insights/impact-analysis.md): the high-impact surfaces, each with the
  downstream effects and the gate that catches you for missing one.
- [Debugging guide](insights/debugging-guide.md): the exit codes, a failure-mode index with the
  check that clears each symptom, the log and error surfaces, and a first-checks ladder ordered
  cheapest first.
- [Contract map](insights/contract-map.md): the contracts with producer, consumer, and shape,
  including the units, base, and scope of every numeric field crossing a seam.
- [Business logic](insights/business-logic.md): the domain rules: validations, invariants,
  calculations, and policies, with the test that pins each one where a test exists. The rules of
  narration, review, the lake, and the retrieval commands are here.
- [Tech debt](insights/tech-debt.md): a ranked register with cost of removal. The workspace carries
  no `TODO`/`HACK`/`FIXME` markers, so the register is built from version ceilings, justified lint
  suppressions, install weight, and platform gaps instead.

## Documents this tree deliberately omits

- **`analysis/ownership.md`**: every commit in the history names either the one maintainer or a
  GitHub bot account. A per-person ranked table and a bus-factor list would be noise dressed as
  analysis.
- **`reference/rpc-tools.md`**: there is no RPC, MCP, or HTTP surface. `fastapi`, `uvicorn`,
  `starlette`, and the supabase client stack do appear in the locked dev dependency closure, arriving
  transitively through harbor, and no first-party module imports any of them.

An empty file in either slot would imply absence by omission rather than by silence, which is why
neither exists.

## The two contract files

[`CONTRACT.md`](CONTRACT.md) is the living specification: the corpus layout, the converter, the
core views and macros, the analytics output layout, and every CLI command. It outranks the other
pages here. Where a page disagrees with it, the page cites source and flags the disagreement
rather than picking a side.

[`CONTRACT-V2.md`](CONTRACT-V2.md) is history: the instruction the analytics stages, vector search,
the model registry, and the cron lanes were first built from. It binds nothing, and its first
section lists where the code differs from it.
