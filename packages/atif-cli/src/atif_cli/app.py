# SPDX-License-Identifier: Apache-2.0

"""The atif-sql CLI (cyclopts) — the workspace's composition root.

The ONLY package that may import another workspace member, and it imports
five: atif-converter, atif-corpus, atif-duck, atif-embed, and atif-analytics.
Those five may never import each other, so every cross-package seam (the
ConverterPort adapter, the clock, version pins, the DuckDB connection) is
wired here, per docs/CONTRACT.md §CLI.

The nineteen registered commands: nine ``@app.command`` functions, seven
commands that live in their own modules (``read``, ``find``, ``sessions``,
``describe``, ``guide``, ``ingest``, ``export``), and the ``cron``, ``lake``
and ``corpus`` sub-apps:

* ``convert``      one-shot convert+audit for a single session JSONL
* ``export``       one session of the corpus as an ATIF v2 or v1 document
  (:mod:`atif_cli.export`)
* ``materialize``  sync the materialized corpus (RealConverter behind the port)
* ``ingest``       store ATIF documents from any producer and load them into the lake
  (:mod:`atif_cli.ingest`)
* ``status``       corpus freshness — read-only, fast
* ``query``        SQL over the atif-duck views/macros with classified errors
* ``analyze``      run the analytics pipelines; ``--no-dry-run`` CALLS THE MODEL HOST, spends money
* ``embed``        backfill step embeddings into the Lance store; CALLS THE EMBEDDING PROVIDER,
  which is paid unless it is the local one
* ``search``       rank steps for a query; its ``hybrid`` and ``dense`` modes embed the query,
  so they CALL THE EMBEDDING PROVIDER too
* ``read``         one session's steps in order with their tool calls and results
* ``find``         keyword search over messages, tool arguments and tool results
* ``examples``     derived, test-executed example queries (also ``query --examples``)
* ``schema``       static catalog dump, no DuckDB bind, <50ms
* ``sessions``     one line per session, newest first, paged (:mod:`atif_cli.sessions`)
* ``describe``     one view's columns, row count and two sample rows (:mod:`atif_cli.describe`)
* ``guide``        the guide a coding agent follows, from a constant (:mod:`atif_cli.guide`)
* ``cron``         sub-app: ``install`` (prints, never writes) and ``status``
* ``lake``         sub-app: ``rebuild``, ``verify``, ``status``, ``compact`` for
  the DuckLake every corpus is queried through
* ``corpus``       sub-app: ``slim`` converts a corpus to the compressed layout

A command that can reach a paid model is marked above because its spend is not
recoverable. The model host is the one ``ATIF_SQL_LLM_HOST`` names (Amazon
Bedrock, or the OpenAI, Anthropic or Gemini API) and the embedding provider
the one ``ATIF_SQL_EMBED_PROVIDER`` names or the corpus's stores decide. Each
command guards itself differently: ``analyze`` defaults to a DRY RUN that only
plans and estimates, a bare ``embed`` exits 64 rather than choosing a scope
for the caller, and ``search`` embeds one query string per invocation in those
two modes and none in its default ``lexical`` mode.

Two agents
----------
``convert``, ``materialize`` and ``status`` take ``--agent claude-code|codex``.
The flag picks three things at once and they must move together: which
converter reads a transcript, which discovery layout finds one, and which
source root and corpus slug the settings default to. One corpus root therefore
holds exactly one agent's sessions, which is what lets everything downstream —
the DuckDB views, the analytics pipelines, the embedding store — stay unaware
that a second agent exists.

Agent-friendly defaults
-----------------------
* ``--format auto`` emits a human table on a TTY and JSON on a pipe.
* DuckDB errors classify into parse/catalog/runtime -> exit 64/65/70 with a
  JSON error envelope on non-TTY (see :mod:`atif_cli.errors`).

Heavy imports (duckdb, the ATIF models via atif_converter, pydantic via atif_corpus)
are DEFERRED into the command bodies that use them so the fast path
(``schema`` / ``--help`` / ``--version``) stays on a lean import graph —
pinned by the fresh-interpreter lean-import test in ``tests/test_lean_import``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, cast

import cyclopts

from atif_cli.corpus import corpus_app
from atif_cli.cron import cron_app
from atif_cli.describe import describe as describe_command
from atif_cli.errors import EMBED_COST, EMBED_HINT, EXIT_CODES, ClassifiedError
from atif_cli.export import ExportForm, export
from atif_cli.find import find
from atif_cli.guide import guide
from atif_cli.ingest import ingest
from atif_cli.lake import lake_app
from atif_cli.output import (
    MIN_CELL_CHARS,
    OutputCaps,
    OutputFormat,
    emit_cursor,
    emit_error,
    emit_json,
    resolve_format,
)
from atif_cli.read import format_ref, format_ts, read
from atif_cli.scope import KindScope, ScopeError, parse_window, utc_now
from atif_cli.search_text import SearchMode
from atif_cli.sessions import sessions as sessions_command

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from datetime import datetime

    from atif_corpus.application.materialize import MaterializationReport
    from atif_duck.infrastructure.lake import LakeCorpus, RefusedSession
    from atif_duck.infrastructure.text_index import TextIndexOutcome
    from atif_embed.domain.errors import DomainError as EmbedDomainError
    from atif_embed.infrastructure.settings import EmbedSettings

#: What ``atif-sql --help`` opens with: the product's one-line description. It
#: is the package summary in ``pyproject.toml`` word for word
#: (``tests/test_help_renders.py`` compares them), and the docs site holds that
#: summary equal to its own description and the landing page's.
TAGLINE = (
    "atif-sql gives your coding agent a memory of past sessions: one CLI it runs to list, search, "
    "read and query the Claude Code and Codex sessions on your machine."
)

# How a command's docstring becomes its ``--help`` page, and what that asks of the
# docstring (``tests/test_help_renders.py`` renders every page and fails on each):
#
# * The first paragraph is the one-line summary the command table shows. The
#   rest, up to ``Parameters``, is the description, rendered as Markdown
#   (cyclopts' default ``help_format``). Headings are ``## Title``: a dashed
#   ``Examples`` or ``Notes`` heading is a numpydoc section, which cyclopts
#   parses and never prints. Examples go in a fenced block. A placeholder in
#   angle brackets goes inside backticks, or Markdown drops it as HTML.
# * The numpydoc ``Parameters`` section gives each flag its row in the table,
#   keyed by the Python parameter name, one entry per parameter. It comes
#   last: a paragraph after it is read as one more parameter and lost.
# * docstring_parser picks the style by counting the sections each style
#   finds, so no line may start with a reST field or role (``:data:`X```): it
#   ends the description there. Cross-references for maintainers go in
#   comments beside the command, not in its docstring.
app = cyclopts.App(
    name="atif-sql",
    help=TAGLINE,
    # The DISTRIBUTION, which is not the module. cyclopts resolves a default
    # `--version` by looking the calling module's name up in the installed metadata;
    # the module is `atif_cli` and the distribution is `atif-sql`, so the default
    # lookup raises PackageNotFoundError and cyclopts answers `0.0.0`. A callable
    # also keeps `importlib.metadata` out of the import path until `--version` is
    # actually asked for, which is what the lean-import test pins.
    version=lambda: _version_of("atif-sql"),
)

# The `cron` subcommand group (install / status) — lean stdlib+cyclopts module,
# safe to register eagerly (see atif_cli.cron's module docstring).
app.command(cron_app)
# The `lake` subcommand group (rebuild / verify / status / compact): lean at
# import like `cron`, every heavy import deferred into its command bodies.
app.command(lake_app)
# The `corpus` subcommand group (slim): lean at import, like `lake`.
app.command(corpus_app)
# `read` lives in its own module, lean at import like the groups above.
app.command(read)
# `find` lives in its own module, lean at import like the groups above.
app.command(find)
# `sessions` and `describe` live in their own modules too.
app.command(sessions_command, name="sessions")
app.command(describe_command, name="describe")
# `guide` prints a constant: its module imports the stdlib only.
app.command(guide)
# `ingest` lives in its own module, lean at import: the ATIF SDK, duckdb and
# the corpus writer are imported inside its body.
app.command(ingest)
app.command(export)


# ---------------------------------------------------------------------------
# Shared plumbing
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """ISO-8601 UTC instant — the CLI layer owns the wall clock."""
    from datetime import UTC, datetime

    return datetime.now(tz=UTC).isoformat()


def _version_of(distribution: str) -> str:
    """Installed version of ``distribution``, or ``"unknown"`` off-venv."""
    import importlib.metadata

    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _sql_str(value: str) -> str:
    """Escape a Python string as a single-quoted SQL literal."""
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


#: Env override for the DuckDB memory cap ``query`` runs under: any size
#: literal DuckDB's ``SET memory_limit`` accepts (``6GB``, ``512MiB``, ``2000000000B``).
QUERY_MEMORY_LIMIT_ENV = "ATIF_SQL_QUERY_MEMORY_LIMIT"

#: Env override for the DuckDB thread count ``query`` runs under.
QUERY_THREADS_ENV = "ATIF_SQL_QUERY_THREADS"

#: Env default for ``query --max-rows``: how many rows ``query`` writes before
#: it stops and reports the cut. Unset or ``0`` is no cap.
QUERY_MAX_ROWS_ENV = "ATIF_SQL_QUERY_MAX_ROWS"

#: Env default for ``query --max-cell-chars``: how many characters of one cell
#: ``query`` writes before it clips the middle. Unset or ``0`` is no cap.
QUERY_MAX_CELL_CHARS_ENV = "ATIF_SQL_QUERY_MAX_CELL_CHARS"

#: Set to ``1`` to let ``query``, ``search`` and ``analyze`` run as uid 0.
ALLOW_ROOT_ENV = "ATIF_SQL_ALLOW_ROOT"

#: Target for ``query``'s DuckDB memory cap when the host can afford it: the
#: base views (``tool_calls``, ``tool_rank``) need several GiB on a multi-GB
#: corpus, and a tighter cap turns working queries into OutOfMemory. A
#: target, not a floor: it never exceeds what the host has (the old 8 GiB
#: floor set a "limit" above physical RAM on an 8 GiB guest).
_QUERY_MEMORY_TARGET_BYTES = 8 * 1024**3

#: Never cap below this. DuckDB needs room to open the readers at all, and a
#: host with less available than this fails to register whatever the cap says.
_QUERY_MEMORY_MIN_BYTES = 512 * 1024**2

#: Cap budgeted per DuckDB thread when deriving the thread count. A
#: ``read_json`` reader reserves about twice its ``maximum_object_size`` per
#: thread, and that bound is sized from the longest line of the files it
#: reads (a session's edges), so 2 GiB a thread keeps a registration under
#: the cap.
_QUERY_BYTES_PER_THREAD = 2 * 1024**3


#: Where this process's cgroup v2 membership is listed (``0::/<path>``).
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
#: The cgroup v2 unified hierarchy's mount point.
_CGROUP_ROOT = Path("/sys/fs/cgroup")
#: /proc/meminfo, read for ``MemAvailable``.
_PROC_MEMINFO = Path("/proc/meminfo")


def _read_cgroup_int(path: Path) -> int | None:
    """An integer cgroup file (``memory.max``, ``memory.current``); ``None`` for ``max`` or unreadable."""
    try:
        text = path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _reclaimable_file_bytes(level: Path) -> int:
    """Page cache the kernel can reclaim from this cgroup: ``active_file`` plus ``inactive_file``.

    Read from ``memory.stat``; 0 when the file is missing or unreadable, which
    leaves ``memory.current`` as the (conservative) usage.
    """
    try:
        text = (level / "memory.stat").read_text(encoding="ascii")
    except OSError:
        return 0
    total = 0
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key in {"active_file", "inactive_file"} and value.strip().isdigit():
            total += int(value)
    return total


def _cgroup_memory() -> tuple[int | None, int | None]:
    """``(limit, headroom)`` bytes from this process's cgroup v2 chain; ``None`` when unlimited.

    A limit can sit on any ancestor (``systemd-run --scope -p MemoryMax=``
    sets it on the scope; a container runtime on a parent), so every level
    from the process's own cgroup up to the root is read: the limit is the
    smallest ``memory.max``, and the headroom the smallest ``memory.max`` minus
    what that level holds and cannot give back. ``memory.current`` counts page
    cache, which the kernel reclaims under pressure, so the level's
    ``active_file`` and ``inactive_file`` from ``memory.stat`` are subtracted
    first, the same way ``MemAvailable`` counts reclaimable cache as free on
    the host. Without that, a slice full of cache reports almost no room and
    every query and lake command drops to the floor. A host without cgroup v2
    (macOS, a v1 host) has no ``0::`` line and answers ``(None, None)``.
    """
    try:
        lines = _PROC_SELF_CGROUP.read_text(encoding="ascii").splitlines()
    except OSError:
        return None, None
    relative = next((line[3:] for line in lines if line.startswith("0::")), None)
    if relative is None:
        return None, None
    level = _CGROUP_ROOT / relative.lstrip("/")
    limit: int | None = None
    headroom: int | None = None
    while True:
        level_max = _read_cgroup_int(level / "memory.max")
        if level_max is not None:
            limit = level_max if limit is None else min(limit, level_max)
            used = _read_cgroup_int(level / "memory.current") or 0
            used = max(0, used - _reclaimable_file_bytes(level))
            room = max(0, level_max - used)
            headroom = room if headroom is None else min(headroom, room)
        if level == _CGROUP_ROOT or _CGROUP_ROOT not in level.parents:
            break
        level = level.parent
    return limit, headroom


def _host_memory() -> tuple[int, int]:
    """``(physical, available)`` bytes this process can use.

    Physical comes from ``os.sysconf``. Available is Linux's ``MemAvailable``
    from ``/proc/meminfo`` (what a new allocation can really get, reclaimable
    page cache included); where that file is absent (macOS) available is
    taken as physical. A cgroup v2 ``memory.max`` below either one lowers it
    (:func:`_cgroup_memory`): /proc/meminfo describes the host, and a query
    capped by its cgroup that sized itself from the host would be OOM-killed
    instead of spilling.
    """
    physical = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    available = physical
    try:
        with _PROC_MEMINFO.open(encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    limit, headroom = _cgroup_memory()
    if limit is not None:
        physical = min(physical, limit)
    if headroom is not None:
        available = min(available, headroom)
    return physical, min(physical, available)


def _query_memory_limit_bytes() -> int:
    """Bytes to cap ``query``'s DuckDB heap at, derived from the host.

    Half of physical RAM or :data:`_QUERY_MEMORY_TARGET_BYTES`, whichever is
    larger, but never above 80% of physical RAM (DuckDB's own default) and
    never above 80% of the memory available right now, floored at
    :data:`_QUERY_MEMORY_MIN_BYTES`. On a 128 GiB host that is 64 GiB; on an
    8 GiB guest with 6 GiB free it is 4.8 GiB, where the previous rule said
    8 GiB and DuckDB's default said 6.4 GiB, neither of which the guest had.
    """
    physical, available = _host_memory()
    target = max(int(physical * 0.5), _QUERY_MEMORY_TARGET_BYTES)
    ceiling = min(int(physical * 0.8), int(available * 0.8))
    return max(_QUERY_MEMORY_MIN_BYTES, min(target, ceiling))


def parse_size(text: str) -> int:
    """Bytes for a DuckDB-style size literal; raises ``ValueError`` on anything else."""
    return _parse_size(text)


def query_memory_limit_bytes() -> int:
    """The host- and cgroup-derived DuckDB cap; the ``lake`` commands open their writers under it."""
    return _query_memory_limit_bytes()


def now_iso() -> str:
    """The wall clock as an ISO-8601 UTC instant, for a command in its own module."""
    return _now_iso()


def version_of(distribution: str) -> str:
    """The installed version of ``distribution``, for a command in its own module."""
    return _version_of(distribution)


def _query_threads(memory_limit_bytes: int) -> int:
    """DuckDB threads for ``query``: one per :data:`_QUERY_BYTES_PER_THREAD` of cap.

    Capped at the CPUs this process may run on (``sched_getaffinity``, which
    sees a container's cpuset where ``cpu_count`` does not) and floored at
    one. DuckDB's own default is the core count, which is what made a 4 vCPU
    guest reserve four readers' worth of memory it did not have.
    """
    affinity = getattr(os, "sched_getaffinity", None)
    cpus = len(affinity(0)) if affinity is not None else (os.cpu_count() or 1)
    return max(1, min(cpus, memory_limit_bytes // _QUERY_BYTES_PER_THREAD))


_SIZE_UNITS: dict[str, int] = {
    "B": 1,
    "KB": 10**3,
    "MB": 10**6,
    "GB": 10**9,
    "TB": 10**12,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
}

_SIZE_RE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*")


def _parse_size(text: str) -> int:
    """Bytes for a DuckDB-style size literal (``6GB``, ``512 MiB``, ``123B``)."""
    match = _SIZE_RE.fullmatch(text)
    if match is None:
        problem = f"{text!r} is not a size (expected e.g. 6GB, 512MiB, 2000000000B)"
        raise ValueError(problem)
    number, unit = match.group(1), (match.group(2) or "B").upper()
    if unit not in _SIZE_UNITS:
        problem = f"{text!r} has an unknown unit (use B, KB, MB, GB, TB, KiB, MiB, GiB, TiB)"
        raise ValueError(problem)
    return int(float(number) * _SIZE_UNITS[unit])


@dataclass(frozen=True, slots=True)
class QueryResources:
    """What ``query`` hands DuckDB before it registers anything."""

    memory_limit_bytes: int
    threads: int


def _query_resources() -> QueryResources:
    """Resolve the memory cap and thread count for one ``query`` process.

    :data:`QUERY_MEMORY_LIMIT_ENV` and :data:`QUERY_THREADS_ENV` override the
    host-derived values; the thread default follows whichever cap is in
    force, so a caller who lowers the cap gets fewer threads for free.
    Raises ``ValueError`` on a malformed override; the command turns that
    into exit 64.
    """
    memory_env = os.environ.get(QUERY_MEMORY_LIMIT_ENV, "").strip()
    threads_env = os.environ.get(QUERY_THREADS_ENV, "").strip()
    if memory_env:
        memory = _parse_size(memory_env)
        if memory <= 0:
            problem = f"{QUERY_MEMORY_LIMIT_ENV} must be a positive size"
            raise ValueError(problem)
    else:
        memory = _query_memory_limit_bytes()
    if threads_env:
        threads = int(threads_env)
        if threads < 1:
            problem = f"{QUERY_THREADS_ENV} must be a positive integer"
            raise ValueError(problem)
    else:
        threads = _query_threads(memory)
    return QueryResources(memory_limit_bytes=memory, threads=threads)


def _cap_limit(flag_value: int | None, flag: str, env: str, minimum: int) -> int | None:
    """One output cap for ``query``: the flag when given, else its env default.

    ``0`` from either source is no cap, which is how a flag lifts a default
    the environment set. Raises ``ValueError`` naming the flag or the
    variable at fault.
    """
    source = flag
    value = flag_value
    if value is None:
        raw = os.environ.get(env, "").strip()
        if not raw:
            return None
        source = env
        try:
            value = int(raw)
        except ValueError:
            value = -1
    if value == 0:
        return None
    if value < minimum:
        problem = f"{source} must be 0 (no cap) or an integer of at least {minimum}"
        raise ValueError(problem)
    return value


def _query_output_caps(max_rows: int | None, max_cell_chars: int | None) -> OutputCaps:
    """Resolve the row and cell caps one ``query`` writes its result under.

    Raises ``ValueError`` on a malformed flag or env default; the command
    turns that into exit 64.
    """
    return OutputCaps(
        max_rows=_cap_limit(max_rows, "--max-rows", QUERY_MAX_ROWS_ENV, 1),
        max_cell_chars=_cap_limit(
            max_cell_chars, "--max-cell-chars", QUERY_MAX_CELL_CHARS_ENV, MIN_CELL_CHARS
        ),
    )


def _configure_query_resources(con: Any, resources: QueryResources, spill_dir: Path) -> None:
    """Size the connection to the host BEFORE registration.

    Registration is the heaviest thing ``query`` does (the eager JSON readers
    reserve memory per thread), so the cap and thread count must be in force
    before it runs, not after, which is where they used to be applied. The
    spill directory is set here for the same reason: a registration that
    spills must spill into the private directory. Extension auto-install and
    auto-load are switched off so nothing during registration can reach the
    network; the lance extension is LOADed only when it is already installed
    (:func:`atif_duck.infrastructure.registry.load_lance_extension`).
    """
    con.execute(f"SET threads={int(resources.threads)}")
    con.execute(f"SET memory_limit='{int(resources.memory_limit_bytes)}B'")
    con.execute(f"SET temp_directory={_sql_str(str(spill_dir))}")
    con.execute("SET autoinstall_known_extensions=false")
    con.execute("SET autoload_known_extensions=false")


@contextmanager
def _private_spill_dir() -> Generator[Path]:
    """A per-process spill directory outside the corpus, gone when the process is.

    ``mkdtemp`` creates it mode 0700 under the system temp dir. It is the
    ONLY directory the sandbox grants, so it is where DuckDB spills a query
    that exceeds ``memory_limit``; it used to be ``<corpus_root>/.duckdb_tmp``,
    inside the tree ``materialize`` scans, and files written there by caller
    SQL persisted between runs. Removed on every exit path, error included,
    after the connection is closed.
    """
    path = Path(tempfile.mkdtemp(prefix="atif-sql-query-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _refuse_root(command: str, fmt: OutputFormat) -> None:
    """Exit 77 when running as uid 0, unless :data:`ALLOW_ROOT_ENV` is ``1``.

    The corpus artifacts are written mode 0444, which is what stops a
    ``COPY ... TO`` at a granted parquet from succeeding at the filesystem.
    Root ignores file modes, so as uid 0 that protection is gone and caller
    SQL could overwrite the corpus (as uid 0 a ``COPY ... TO`` at a granted
    file rewrites ``steps.parquet`` as a one-row file). The override exists for
    containers that have no other user; it logs a warning so the run is on
    record.
    """
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    if os.environ.get(ALLOW_ROOT_ENV, "").strip() == "1":
        from loguru import logger

        logger.warning(
            "atif-sql {} is running as root because {}=1; the 0444 file modes no longer "
            "protect the corpus from the SQL this process runs",
            command,
            ALLOW_ROOT_ENV,
        )
        return
    err = ClassifiedError(
        kind="root_refused",
        exit_code=EXIT_CODES["root_refused"],
        message=f"atif-sql {command} refuses to run as root (uid 0)",
        hint=f"run it as an unprivileged user, or set {ALLOW_ROOT_ENV}=1 to override "
        "(a warning is logged; root can then overwrite corpus files from SQL)",
    )
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


#: Statement kinds the query sandbox executes. Everything else is refused
#: before execution, by name, using DuckDB's own parser on the hardened
#: connection. The refused kinds are the ones that name a file or defer a
#: statement past this check: COPY and COPY_DATABASE (DuckDB's ``allowed_paths``
#: grants are read-write, so ``COPY ... TO <granted parquet> (USE_TMP_FILE
#: false)`` would overwrite corpus data, and root ignores the 0444 mode that
#: used to stop it), EXPORT, ATTACH, DETACH, LOAD, EXTENSION (INSTALL, and
#: every statement a loaded extension's own parser adds: with lance loaded,
#: ``CREATE INDEX ... ON '<dataset>'``, ``DROP INDEX``, ``ALTER INDEX ...
#: OPTIMIZE``, ``OPTIMIZE``, ``VACUUM LANCE`` and ``SHOW INDEXES``, which write
#: to or describe a Lance dataset named by its path whatever the allowlist
#: says; ``tests/test_search_cli.py`` pins each), PREPARE and EXECUTE (a
#: prepared COPY parses as PREPARE). An allowlist, so a statement kind a future
#: DuckDB adds is refused until someone reads what it does.
#:
#: PRAGMA and MULTI are out because DuckDB 2.0's parser no longer says what
#: they hold. 1.5 expanded a PRAGMA while parsing, so ``PRAGMA table_info``
#: came back as SELECT and ``COPY FROM DATABASE`` as COPY_DATABASE; 2.0 hands
#: back the unexpanded PRAGMA for every pragma and for ``COPY FROM DATABASE``
#: and ``IMPORT DATABASE`` alike, and one MULTI for a PIVOT that has to build
#: its column list first, whatever statement wraps it (``COPY (PIVOT ...) TO``
#: is one MULTI). Their SELECT forms still run: ``pragma_table_info('t')``,
#: ``DESCRIBE``, ``SHOW TABLES``, and PIVOT with an explicit ``IN`` list.
_QUERY_STATEMENT_KINDS: frozenset[str] = frozenset(
    {
        "SELECT",
        "EXPLAIN",
        "SET",
        "VARIABLE_SET",
        "CREATE",
        "CREATE_FUNC",
        "DROP",
        "ALTER",
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE_INTO",
        "CALL",
        "TRANSACTION",
        "VACUUM",
        "ANALYZE",
    }
)


def _refused_statement_kinds(con: Any, sql: str) -> list[str]:
    """Statement kinds in ``sql`` outside :data:`_QUERY_STATEMENT_KINDS`, in order, once each.

    ``extract_statements`` is the parser ``execute`` uses, so there is no
    second grammar to disagree with it, and it runs on the hardened
    connection so a PRAGMA that reads a file while parsing meets the same
    allowlist the query would. A parse error propagates as DuckDB's own
    ``ParserException`` (exit 64), exactly as ``execute`` would have raised it.

    A statement whose type the Python binding has no member for is refused as
    ``UNKNOWN``: DuckDB 2.0's ``StatementType`` raises ``ValueError`` there
    (``UPDATE EXTENSIONS`` is type 29), where 1.5 answered ``???``.
    """
    refused: list[str] = []
    for statement in con.extract_statements(sql):
        try:
            kind = str(statement.type.name)
        except ValueError:
            kind = "UNKNOWN"
        if kind not in _QUERY_STATEMENT_KINDS and kind not in refused:
            refused.append(kind)
    return refused


#: Config options caller SQL may still change after the sandbox locks. Only
#: ``TimeZone``: rendering timestamps in the reader's zone is an ordinary
#: analytics need and grants no filesystem or network reach. Everything else
#: (``threads``, ``errors_as_json``, ``memory_limit``, the allowlists) stays
#: frozen, because a widenable allowlist is not an allowlist.
_QUERY_UNLOCKED_CONFIGS: tuple[str, ...] = ("TimeZone",)


def _lazy_read_paths(*corpus_roots: Path) -> list[Path]:
    """Analytics parquets a registered view reads LAZILY, at caller-query time.

    Without a lake ``register_raw`` loads the sessions it stages into TEMP
    TABLEs, and ``register_vss`` holds the Lance store open through an
    ATTACH, so both survive the sandbox with no allowlist entry. The
    analytics views are ``read_parquet`` over files on disk, bound but not
    read until the caller selects from them — those paths are the ones that
    must stay reachable. The other lazily-read set, the lake's data files,
    is reported by ``register`` itself (``RawSources.lazy_read_paths``).
    """
    return sorted(
        p for root in corpus_roots for p in (root / "analytics").rglob("*.parquet") if p.is_file()
    )


def _harden_query_connection(
    con: Any,
    *,
    corpus_root: Path,
    spill_dir: Path,
    columnar_paths: Sequence[Path] = (),
    analytics_roots: Sequence[Path] = (),
) -> None:
    """Sandbox a fully-registered connection before it runs caller SQL.

    ``query`` executes SQL an agent composed while reading third-party text
    out of the transcript corpus, so the statement is untrusted: without this
    it reaches ``read_text`` on any file the user can read, ``COPY`` to any
    path, ``ATTACH`` of unrelated databases, and ``INSTALL httpfs`` for
    network egress.

    The memory cap, thread count and spill directory are NOT set here any
    more: :func:`_configure_query_resources` applies them before
    ``register`` runs, because registration is what needs them. This
    function arms the allowlists and freezes the configuration.

    Reach is granted at two granularities, and the split is what keeps
    injected SQL from overwriting the corpus it was read from:

    * ``allowed_directories`` holds ONLY ``spill_dir``, the per-process
      private directory from :func:`_private_spill_dir`, which must accept
      writes for a query that exceeds ``memory_limit`` to complete at all.
      It lives outside the corpus and is removed when the process exits, so
      nothing written there persists and nothing under the corpus root is
      writable. (DuckDB grants a directory read-write, so a ``COPY`` into it
      would succeed at this layer; the statement gate in :func:`query`
      refuses COPY before it gets here.)
    * ``allowed_paths`` holds the individual files the views read lazily:
      the analytics parquets from :func:`_lazy_read_paths` and the
      files in ``columnar_paths`` (the lake's data files, where
      ``register`` bound this connection to a lake). A file grant lets
      ``read_parquet`` open that exact path. Nothing else under the corpus
      is named, so ``read_text`` of a session's stored document is refused. DuckDB
      has no read-only grant, on 1.5.5 or 2.0.0 (measured: a ``read_parquet`` relation
      bound before ``enable_external_access=false`` is refused at query time
      without a grant, and ``duckdb_settings()`` lists no write switch), so
      each grant is read-write and ``COPY ... TO <granted parquet>
      (USE_TMP_FILE false)`` would overwrite it. Two things close that: the
      statement gate refuses COPY for any uid, and :func:`_refuse_root`
      keeps the producer's 0444 modes meaningful by refusing uid 0.

    Four ordering constraints, each one required:

    * Both allowlists must be set BEFORE ``enable_external_access``. On their
      own they block nothing; disabling external access is what arms them,
      and DuckDB then refuses to widen either list.
    * Those settings are rejected pre-boot, so they cannot move into
      ``duckdb.connect(config=...)`` — and they must follow ``register`` so
      the corpus globs and the Lance ATTACH still bind.
    * ``allowed_configs`` must precede ``lock_configuration``, which is what
      makes its exemptions mean anything.
    * ``lock_configuration`` must come LAST (it freezes every option above,
      including itself). Without it the memory cap is decorative: caller SQL
      can just ``SET memory_limit`` back up.
    """
    con.execute(f"SET allowed_directories=[{_sql_str(str(spill_dir))}]")
    lazy_paths = ", ".join(
        _sql_str(str(path))
        for path in (*columnar_paths, *_lazy_read_paths(*(analytics_roots or (corpus_root,))))
    )
    con.execute(f"SET allowed_paths=[{lazy_paths}]")
    unlocked = ", ".join(_sql_str(name) for name in _QUERY_UNLOCKED_CONFIGS)
    con.execute(f"SET allowed_configs=[{unlocked}]")
    con.execute("SET enable_external_access=false")
    con.execute("SET lock_configuration=true")


def _corpus_settings(
    source_root: Path | None,
    corpus_root: Path | None,
    agent: str | None = None,
) -> Any:
    """Resolve CorpusSettings, letting explicit flags override env/defaults.

    When ``--source-root`` is given without ``--corpus-root``, the corpus
    root re-derives from the OVERRIDDEN source root's slug, so re-pointing
    the source can never write into another source's corpus. An explicit
    ``ATIF_SQL_CORPUS_ROOT`` in the env wins over that re-derivation, because
    a pinned root is a deliberate statement about where artifacts belong.

    ``agent`` is applied at CONSTRUCTION rather than copied in afterwards,
    because it is what the settings' own defaults for both roots derive from:
    a copy would leave a Codex run pointed at the Claude Code source root.
    """
    import os

    from atif_corpus.domain.agents import AgentSource as CorpusAgentSource
    from atif_corpus.domain.slug import corpus_slug
    from atif_corpus.infrastructure.settings import CorpusSettings

    settings = (
        CorpusSettings(agent=_resolve_agent(agent, CorpusAgentSource))
        if agent is not None
        else CorpusSettings()
    )
    if source_root is not None:
        resolved_corpus = corpus_root
        if resolved_corpus is None and "ATIF_SQL_CORPUS_ROOT" not in os.environ:
            resolved_corpus = Path.home() / ".atif-sql" / "corpus" / corpus_slug(source_root)
        settings = settings.model_copy(
            update={
                "source_root": source_root,
                **({"corpus_root": resolved_corpus} if resolved_corpus is not None else {}),
            }
        )
    elif corpus_root is not None:
        settings = settings.model_copy(update={"corpus_root": corpus_root})
    return settings


def corpus_settings(agent: str | None, corpus_root: Path | None) -> Any:
    """The corpus settings a command in its own module resolves ``--agent`` and ``--corpus-root`` with."""
    return _corpus_settings(None, corpus_root, agent)


def _env_agent() -> str:
    """The ``ATIF_SQL_AGENT`` setting, or the default spelling.

    ``materialize`` / ``status`` / ``query`` read this through
    ``CorpusSettings``, which is env-aware for every field. ``convert`` takes no
    corpus settings at all, so it would have ignored the variable and run the
    Claude Code converter over a Codex rollout — which fails with "no
    convertible events", blaming the transcript for the wrong adapter.
    """
    import os

    return os.environ.get("ATIF_SQL_AGENT", "claude-code")


def _resolve_agent(value: str, agent_enum: Any) -> Any:
    """Parse an ``--agent`` value, or exit 64 naming the accepted spellings.

    cyclopts would coerce a StrEnum parameter itself, but the enum lives behind
    a DEFERRED import (it comes from atif-converter, which builds the ATIF
    models), and the lean-import test pins that atif_converter stays out of
    the fast path. So the
    flag is typed ``str`` at the signature and parsed here, inside the command
    body, with the same exit code an unparseable path would get.
    """
    try:
        return agent_enum(value)
    except ValueError:
        accepted = ", ".join(member.value for member in agent_enum)
        print(f"error: unknown --agent {value!r} (expected one of: {accepted})", file=sys.stderr)
        raise SystemExit(EXIT_CODES["invalid_input"]) from None


# ---------------------------------------------------------------------------
# convert
# ---------------------------------------------------------------------------


# The one-shot convert-and-audit of docs/CONTRACT.md §CLI. `edges.jsonl` is part of
# the conversion's output there, so `--trajectory-out` always writes it; on a
# stream there is no "beside the output", so stdout carries no edges.
@app.command
def convert(
    session_jsonl: Path,
    *,
    agent: str | None = None,
    include_subagents: Annotated[bool, cyclopts.Parameter(negative="--no-subagents")] = True,
    to: ExportForm = ExportForm.ATIF,
    trajectory_out: Path | None = None,
) -> None:
    """Convert one agent transcript (Claude Code session or Codex rollout) to ATIF.

    Prints the session as one ATIF v2 trajectories document, and nothing else
    on standard output, so the output is a file ``atif validate`` reads.
    ``--to atif-events`` prints the ATIF v2 events document it was
    consolidated from, and ``--to atif-v1`` one ATIF v1 trajectory written
    from it by the official ``atif`` SDK (standard error names each kind of
    thing ATIF v1 has no place for, with its count; whether a call failed,
    its exit code and whether it was interrupted are kept in the ``extra``
    of its result). The loss report, what the conversion could not carry
    into ATIF, is an ``extension`` record of both v2 documents. With
    ``--trajectory-out`` the document goes to that file, ``edges.jsonl`` is
    written beside it, and stdout carries the two paths and a JSON document,
    ``{"loss_report": ..., "validation_errors": [...]}``. Nothing is written
    to a corpus, and no model is called.

    ## Exit codes

    - 0: converted, and the document is valid ATIF
    - 2 ``empty_session``: the transcript holds nothing to convert
    - 64 ``invalid_input``: the path is not a transcript the converter reads, or
      ``--agent`` names no agent
    - 65 ``validation_error``: the document was written, and the ATIF
      validator reported an error for it (standard error lists each one)
    - 70 ``runtime_error``: the conversion failed

    Parameters
    ----------
    session_jsonl
        The transcript. A Claude Code session is a ``<session>.jsonl`` under
        ``~/.claude/projects/<project>/``. A Codex rollout is a
        ``rollout-<ts>-<uuid>.jsonl`` under
        ``~/.codex/sessions/<YYYY>/<MM>/<DD>/``, plain or with ``.zst`` added
        once Codex has compressed it.
    agent
        Which agent wrote it: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``. It selects the converter, and
        the record taxonomy and fidelity policy the loss report is written
        against.
    include_subagents
        Convert the ``<session>/subagents/**.jsonl`` side files along with the
        main transcript. Claude Code only: a Codex rollout has no side files, so
        the flag is accepted and ignored for it.
    to
        The form to write: ``atif`` (the default, the ATIF v2 trajectories
        document the corpus stores), ``atif-events`` or ``atif-v1``.
    trajectory_out
        Write the document to this file, and ``edges.jsonl`` beside it, in
        place of printing the document.
    """
    from atif_cli.export import print_notes, render, write_document
    from atif_converter.application.emit_claude_code import emit_claude_code_v2
    from atif_converter.application.emit_codex import emit_codex_v2
    from atif_converter.domain.agents import AgentSource
    from atif_converter.domain.errors import (
        DomainError,
        EmptySessionError,
        InvalidSessionInput,
    )
    from atif_converter.infrastructure.atif_sdk import SEVERITY_ERROR

    resolved_agent = _resolve_agent(agent or _env_agent(), AgentSource)
    try:
        if resolved_agent is AgentSource.CODEX:
            conversion, report = emit_codex_v2(session_jsonl)
        else:
            conversion, report = emit_claude_code_v2(
                session_jsonl, include_subagents=include_subagents
            )
        document, notes = render(conversion, to)
    except InvalidSessionInput as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_CODES["invalid_input"]) from exc
    except EmptySessionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_CODES["empty_session"]) from exc
    except DomainError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_CODES["runtime_error"]) from exc

    errors = [str(finding) for finding in conversion.findings if finding.severity == SEVERITY_ERROR]
    write_document(document, trajectory_out)
    if trajectory_out is not None:
        edges_out = trajectory_out.parent / "edges.jsonl"
        edges_out.write_text("".join(f"{line}\n" for line in conversion.edges_lines))
        print(f"trajectory: {trajectory_out}")
        print(f"edges: {edges_out} ({len(conversion.edges_lines)} lines)")
        print(json.dumps({"loss_report": report.to_json(), "validation_errors": errors}, indent=2))
    print_notes(notes)
    for finding in conversion.findings:
        print(f"atif validate: {finding}", file=sys.stderr)
    if errors:
        raise SystemExit(EXIT_CODES["validation_error"])


# ---------------------------------------------------------------------------
# materialize
# ---------------------------------------------------------------------------


def _print_report(
    report: MaterializationReport,
    fmt: OutputFormat,
    text_index: TextIndexOutcome | None = None,
    lake_refused: Sequence[RefusedSession] = (),
) -> None:
    """Emit a MaterializationReport: human lines on TTY, JSON otherwise.

    An unreadable session lands in no other counter — not materialized, not
    up-to-date, not skipped-live, not failed, and never marked — so a pass
    that could only stat nothing prints all zeroes and reads as an idle,
    complete corpus unless ``unreadable`` is shown alongside them. A rejected
    session (a transcript whose name fails the session id boundary) is the
    same kind of silence and gets the same treatment; its name is printed
    ``repr``-quoted because the whole point is that it carries odd characters.

    ``removed`` counts sessions whose source vanished THIS pass. Nothing is
    deleted any more: their artifacts are kept and marked
    ``source_present: false``, and ``retained`` counts every session kept
    without a source. ``empty`` counts transcripts with nothing to convert,
    which are recorded rather than failed; ``from_archive`` counts
    source-removed sessions re-converted from their raw source archive.

    ``findings`` counts the sessions written this pass whose stored document
    the ATIF validator noted something about without refusing it; each is a
    line on stderr, and its ``meta.json`` records the rules under
    ``atif_findings``. A document the validator refuses is a failure.

    ``text_index`` is what the pass left the text index as (``None`` when it
    was not attempted: ``--no-lake``, or no lake yet). An index left behind
    is a line on stderr, like a pending lake write: the pass itself is fine,
    and the next one catches the index up.

    ``lake_refused`` is the sessions the lake write left out and does not
    retry: the stored document cannot be loaded, or the rebuild of a stale
    lake could not read one this pass did not hand over (one it did hand over
    is pending). Each is a line on stderr and a ``lake_refused_sessions`` entry.
    """
    from atif_cli.lake import print_refused, refused_payload
    from atif_cli.text_index import outcome_line, outcome_payload

    payload = {
        "materialized": report.materialized_count,
        "up_to_date": report.up_to_date_count,
        "skipped_live": report.skipped_live_count,
        "failed": report.failed_count,
        "failures": [{"session_id": f.session_id, "error": f.error} for f in report.failures],
        "empty": report.empty_count,
        "empty_session_ids": list(report.empty_session_ids),
        "removed": report.sessions_removed,
        "removed_session_ids": list(report.removed_session_ids),
        "retained": report.retained_count,
        "from_archive": report.archive_count,
        "from_archive_session_ids": list(report.archive_session_ids),
        "findings": len(report.finding_session_ids),
        "finding_session_ids": list(report.finding_session_ids),
        "unreadable": report.unreadable_count,
        "unreadable_session_ids": list(report.unreadable_session_ids),
        "rejected": report.rejected_count,
        "rejected_session_ids": list(report.rejected_session_ids),
        "total_seconds": round(report.total_seconds, 3),
        "convert_seconds": round(report.convert_seconds, 3),
        "workers": report.workers,
        "artifact_seconds": round(report.artifact_seconds, 3),
        "lake_synced": report.sink_synced_count,
        "lake_pending": len(report.sink_pending_session_ids),
        "lake_pending_session_ids": list(report.sink_pending_session_ids),
        "lake_error": report.sink_error,
        "lake_seconds": round(report.sink_seconds, 3),
        "lake_refused": len(lake_refused),
        "lake_refused_sessions": refused_payload(lake_refused),
        "text_index": outcome_payload(text_index),
    }
    if resolve_format(fmt) is OutputFormat.TABLE:
        print(
            f"materialized: {report.materialized_count}  "
            f"up-to-date: {report.up_to_date_count}  "
            f"skipped-live: {report.skipped_live_count}  "
            f"failed: {report.failed_count}  "
            f"empty: {report.empty_count}  "
            f"removed: {report.sessions_removed}  "
            f"retained: {report.retained_count}  "
            f"from-archive: {report.archive_count}  "
            f"unreadable: {report.unreadable_count}  "
            f"rejected: {report.rejected_count}"
        )
        print(
            f"total: {report.total_seconds:.2f}s  "
            f"(convert: {report.convert_seconds:.2f}s summed over {report.workers} worker(s), "
            f"lake: {report.sink_synced_count} synced in {report.sink_seconds:.2f}s)"
        )
        if report.sink_error is not None:
            print(
                f"  LAKE PENDING {len(report.sink_pending_session_ids)} session(s): "
                f"{report.sink_error}",
                file=sys.stderr,
            )
        print_refused(lake_refused, label="LAKE REFUSED")
        if text_index is not None and text_index.error is not None:
            print(f"  TEXT INDEX {text_index.summary()}", file=sys.stderr)
        elif text_index is not None:
            print(outcome_line(text_index))
        for failure in report.failures:
            print(f"  FAILED {failure.session_id}: {failure.error}", file=sys.stderr)
        for session_id in report.finding_session_ids:
            print(
                f"  FINDINGS {session_id}: stored, and the ATIF validator noted something "
                "(see atif_findings in its meta.json)",
                file=sys.stderr,
            )
        for session_id in report.unreadable_session_ids:
            print(f"  UNREADABLE {session_id}", file=sys.stderr)
        for session_name in report.rejected_session_ids:
            print(f"  REJECTED {session_name!r}", file=sys.stderr)
    else:
        emit_json(payload, fmt)


def worker_log_setup() -> None:
    """Give a spawned pool worker the stderr sink :func:`main` gives the parent.

    A spawned worker is a new interpreter that never runs :func:`main`, so it
    starts with loguru's default DEBUG sink: without this every debug line
    emitted in a worker lands on the CLI's stderr. Every pool takes it as its
    initializer: materialize's convert pool, and the pool sessions are staged
    on, by the lake loader (``lake rebuild``, ``lake verify``, ``corpus slim``,
    materialize's lake sync) and by a command that reads a corpus with no
    lake. Reads :data:`LOG_LEVEL_ENV` the way ``main``
    does, because the environment is what a spawned child inherits.
    Module-level so the executor can pickle it.
    """
    from loguru import logger

    logger.remove()
    try:
        logger.add(sys.stderr, level=_stderr_log_level())
    except ValueError:
        logger.add(sys.stderr, level=DEFAULT_LOG_LEVEL)


# One scan, plan, convert, write pass through atif-corpus's materialize use case,
# with atif-converter's converter behind the ConverterPort
# (atif_cli.converter_adapter). The CLI owns the wall clock and the version pins
# stamped into meta.json.
@app.command
def materialize(
    *,
    agent: str | None = None,
    force: bool = False,
    quiesce_seconds: int | None = None,
    source_root: Path | None = None,
    corpus_root: Path | None = None,
    sessions: str | None = None,
    workers: int | None = None,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Convert new and changed sessions into the corpus, and update the lake.

    One pass finds the transcripts that changed since the last pass and are no
    longer being written to, converts each to ATIF v2, and writes its artifacts
    under ``<corpus>/sessions/<id>/``: ``trajectory.atif.jsonl.zst`` (the
    session as one ATIF v2 trajectories document), ``edges.jsonl.zst`` and
    ``session_events.jsonl.zst`` (zstd), ``loss_report.json``, ``meta.json``
    and a compressed copy of the source files. It then replaces those sessions' rows in the lake, which is what
    ``query`` and the other reading commands read, and their passages in the
    text index under the lake, which is what ``search`` ranks. A session whose
    transcript has disappeared keeps its artifacts. No model is called.

    The report counts what the pass did: ``materialized``, ``up_to_date``,
    ``skipped_live`` (still being written), ``failed`` (each with its error;
    a session whose document the ATIF validator refuses is one), ``empty``,
    ``removed`` and ``retained`` (source gone, artifacts kept),
    ``from_archive``, ``findings`` (stored, with a validator warning recorded
    in its ``meta.json``), ``unreadable``, ``rejected``, and ``lake_synced``
    and ``lake_pending``. ``text_index`` says what the pass left the text index as:
    ``current``, ``behind`` (a write to it failed; the pass is unaffected and
    the next one catches the index up), ``extension_missing`` (DuckDB's lance
    extension is not installed, so there is no index; ``atif-sql lake rebuild``
    installs it), or null when there is no lake or ``--no-lake`` was given.

    ## Exit codes

    - 0: the pass ran; a session that failed is in the report, not in the exit
      code
    - 64 ``invalid_input``: ``--workers`` below 1, or an ``--agent`` that names
      no agent
    - 78 ``terminal_state``: the corpus root holds another agent's sessions;
      nothing was written
    - 78 ``suspicious_scan``: the source root holds no session while the corpus
      holds some, so nothing was marked as removed; check ``--source-root``

    Parameters
    ----------
    agent
        Which agent's transcripts to find and convert: ``claude-code`` or
        ``codex``. Default: ``ATIF_SQL_AGENT``, else ``claude-code``. It selects
        the discovery layout, the converter and, unless a root is given, both
        default roots, so ``--agent codex`` alone converts
        ``<CODEX_HOME>/sessions`` into its own corpus and leaves the Claude Code
        one alone.
    force
        Convert every quiescent session again, whatever the watermark says.
    quiesce_seconds
        How long a transcript must have gone unwritten before it is converted.
        Default: ``ATIF_SQL_QUIESCE_SECONDS``, else 300.
    source_root
        The transcript root, in place of the default: ``ATIF_SQL_SOURCE_ROOT``,
        else ``<CLAUDE_CONFIG_DIR>/projects`` or ``<CODEX_HOME>/sessions`` by
        ``--agent``.
    corpus_root
        The corpus directory to write, in place of the default:
        ``ATIF_SQL_CORPUS_ROOT``, else ``~/.atif-sql/corpus/<slug>``.
    sessions
        Plan only these sessions this pass: session ids separated by commas. The
        watermark entries of every other session are left as they are.
    workers
        Processes for the convert and write stage. Default:
        ``ATIF_SQL_MATERIALIZE_WORKERS``, else ``min(8, cpu_count)``. ``1`` is
        the single-process path; above that a process pool converts sessions in
        parallel and writes the same bytes. Below ``1`` exits 64.
    lake
        After the sessions are in place, replace their rows in the lake at
        ``ATIF_SQL_LAKE_ROOT`` (default ``~/.atif-sql/lake``), one transaction
        per batch. It does nothing until ``atif-sql lake rebuild`` has created
        the lake. A failed lake write leaves the sessions in
        ``<corpus>/sink_pending.json`` and the next pass tries them again; the
        report's ``lake_pending`` counts them. ``--no-lake`` skips the lake and
        the text index, and leaves that file alone.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    from atif_cli.converter_adapter import RealConverter
    from atif_cli.text_index import finish_materialize, text_index_config
    from atif_converter.domain.atif import UPSTREAM_VERSION as ATIF_MODELS_VERSION
    from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
    from atif_corpus.application.materialize import (
        CorpusAgentMismatchError,
        SuspiciousEmptyScanError,
        materialize as materialize_use_case,
    )
    from atif_corpus.domain.source_layout import layout_for
    from atif_duck.infrastructure.lake import DuckLakeSessionSink, LakeLayout
    from atif_duck.infrastructure.lake_settings import LakeSettings

    settings = _corpus_settings(source_root, corpus_root, agent)
    lake_settings = LakeSettings()
    source_layout = layout_for(settings.agent)
    session_filter = (
        [s for s in (part.strip() for part in sessions.split(",")) if s]
        if sessions is not None
        else None
    )
    worker_count = workers if workers is not None else settings.materialize_workers
    if worker_count < 1:
        emit_error(
            ClassifiedError(
                kind="invalid_input",
                exit_code=EXIT_CODES["invalid_input"],
                message=f"--workers must be >= 1, got {worker_count}",
                hint="pass --workers 1 for the single-process path",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["invalid_input"])
    sink = (
        DuckLakeSessionSink(
            LakeLayout(lake_settings.lake_root),
            lock_timeout_seconds=lake_settings.lake_lock_timeout_seconds,
            load_batch_size=lake_settings.lake_load_batch_size,
            memory_limit_bytes=_query_memory_limit_bytes(),
            stage_workers=lake_settings.lake_stage_workers,
            stage_worker_setup=worker_log_setup,
            text_index=text_index_config(lake_settings),
        )
        if lake
        else None
    )
    try:
        report = materialize_use_case(
            source_root=settings.source_root,
            corpus_root=settings.corpus_root,
            converter=RealConverter(agent=settings.agent),
            source_layout=source_layout,
            materialized_at=_now_iso(),
            # The harbor release the vendored ATIF models match; harbor itself
            # isn't installed with atif-sql, so this is provenance, not a lookup.
            harbor_version=ATIF_MODELS_VERSION,
            # The release that did the converting, looked up under the ONE
            # published distribution. `atif-converter` isn't a distribution in the
            # bundled wheel, so looking it up answered "unknown" for every
            # installed run. Provenance only: staleness keys on the schema below.
            converter_version=_version_of("atif-sql"),
            # The converter's own output version. A session recording another
            # one re-converts, from its source archive if the source is gone.
            converter_schema=CONVERTER_SCHEMA_VERSION,
            # No per-session parquet any more, so no columnar schema to
            # expect: a session written with them (before `corpus slim`) is
            # as current as one written without, and the lake loads either.
            quiesce_seconds=(
                quiesce_seconds if quiesce_seconds is not None else settings.quiesce_seconds
            ),
            force=force,
            session_ids=session_filter,
            workers=worker_count,
            worker_setup=worker_log_setup,
            session_sink=sink,
            sink_batch_size=lake_settings.lake_sync_batch_size,
        )
    except CorpusAgentMismatchError as exc:
        # One corpus holds one agent. Nothing was removed and nothing written —
        # the same posture as a suspicious scan, and the same exit code, because
        # an unattended lane must branch on it rather than retry.
        emit_error(
            ClassifiedError(
                kind="terminal_state",
                exit_code=EXIT_CODES["terminal_state"],
                message=str(exc),
                hint="point --corpus-root / ATIF_SQL_CORPUS_ROOT at this agent's own corpus",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["terminal_state"]) from exc
    except SuspiciousEmptyScanError as exc:
        # The corpus's loudest data-loss tripwire, so it gets a code an
        # unattended lane can branch on. Uncaught it would exit 1, which a
        # caller cannot tell apart from a crash — and the two want opposite
        # responses: a crash is worth retrying, a wrong source_root is not.
        emit_error(
            ClassifiedError(
                kind="suspicious_scan",
                exit_code=EXIT_CODES["suspicious_scan"],
                message=str(exc),
                hint="check --source-root / ATIF_SQL_SOURCE_ROOT; nothing was removed",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["suspicious_scan"]) from exc
    # The sink syncs the text index after each batch; this is the catch-up for
    # a pass that handed nothing over, and the first build.
    text_outcome = (
        finish_materialize(sink, lake_settings, _query_memory_limit_bytes())
        if sink is not None
        else None
    )
    _print_report(report, fmt, text_outcome, tuple(sink.refused) if sink is not None else ())


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _decided_embed_settings(
    fmt: OutputFormat,
    corpus_root: Path,
    *,
    install_extension: bool = False,
    all_corpora: bool = False,
) -> EmbedSettings:
    """The embedding settings for one corpus, or exit 64 naming the bad one.

    ``ATIF_SQL_EMBED_PROVIDER`` and ``ATIF_SQL_GEMMA_VARIANT`` are taken from
    the environment when set. Unset, the stores ``corpus_root`` already holds
    vectors in decide them (``EmbedSettings.for_corpus``): a corpus that holds
    one paid provider's store keeps that provider, and one with no store gets
    the local provider, so no command reaches a paid provider unless a store
    or the environment names it. With ``all_corpora`` every corpus the lake holds has a say
    (``EmbedSettings.for_corpora``), so the answer doesn't depend on which
    corpus is selected.

    A width the selected provider cannot emit (``ATIF_SQL_OUTPUT_DIMENSION=1024``
    with ``ATIF_SQL_EMBED_PROVIDER=gemma``) is malformed input, not a traceback.
    The error is the one :func:`_invalid_setting` builds for every settings
    class, written here in the format the command was given.

    Raises
    ------
    atif_embed.domain.errors.EmbeddingProviderUndecided
        No variable names the provider, and the stores can't decide it:
        ``ATIF_SQL_LANCE_URI`` names a store whose recorded model can't be
        read or belongs to no provider, or the corpus holds stores from two
        or more paid providers.
    """
    from pydantic import ValidationError

    from atif_embed.infrastructure.settings import EmbedSettings

    try:
        settings = EmbedSettings()
        if all_corpora and settings.lance_uri is None:
            return settings.for_corpora(_lake_corpus_roots() or [corpus_root])
        return settings.for_corpus(corpus_root, install_extension=install_extension)
    except ValidationError as exc:
        err = _invalid_setting(exc)
        if err is None:
            raise
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc


def _embed_settings(
    fmt: OutputFormat,
    corpus_root: Path,
    *,
    install_extension: bool = False,
    all_corpora: bool = False,
) -> EmbedSettings:
    """:func:`_decided_embed_settings`, or exit 78 when the provider can't be decided.

    For the commands that embed or rank: with the provider unknown they can
    neither call the right model nor check the store against it, and a guess
    could bill. The error says why and what to run.
    """
    from atif_embed.domain.errors import EmbeddingProviderUndecided

    try:
        return _decided_embed_settings(
            fmt, corpus_root, install_extension=install_extension, all_corpora=all_corpora
        )
    except EmbeddingProviderUndecided as exc:
        err = _embed_error(exc)
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc


@dataclass(frozen=True, slots=True)
class _VectorBinding:
    """What ``query`` and ``status`` bind for vector search.

    ``settings`` is ``None`` when the provider is undecided, and ``undecided``
    then says why and what to set. ``store`` is the one store to bind, or
    ``None`` when the corpus holds several paid providers' stores and nothing
    names one. ``model`` and ``dim`` are the identity the bound store is
    checked against, ``None`` to bind it unchecked.
    """

    settings: EmbedSettings | None
    store: Path | None
    model: str | None = None
    dim: int | None = None
    undecided: str | None = None


def _vector_binding(
    fmt: OutputFormat, corpus_root: Path, *, all_corpora: bool = False
) -> _VectorBinding:
    """What ``query`` and ``status`` bind: the settings, the store, and the identity to check.

    These two never embed, so an undecided provider doesn't stop them. When
    ``ATIF_SQL_LANCE_URI`` names a store whose provider can't be read, that
    store binds unchecked: it can't be read in that state, so there is nothing
    a check would protect. When the corpus holds stores from two or more
    paid providers, no store binds: reading one of them would be a guess at
    which vectors a caller's query vector belongs with.
    """
    from atif_embed.domain.errors import EmbeddingProviderUndecided

    try:
        settings = _decided_embed_settings(fmt, corpus_root, all_corpora=all_corpora)
    except EmbeddingProviderUndecided as exc:
        why = f"{exc}; {exc.hint}" if exc.hint else str(exc)
        store = Path(str(exc.store)) if exc.store is not None else None
        return _VectorBinding(settings=None, store=store, undecided=why)
    model, dim = settings.expected_embedding_identity()
    return _VectorBinding(
        settings=settings, store=settings.resolve_lance_uri(corpus_root), model=model, dim=dim
    )


def _lake_corpus_roots() -> list[Path]:
    """The root of every corpus the lake holds, in name order (empty without a readable lake)."""
    from atif_duck.infrastructure.lake import LakeLayout, registered_corpora
    from atif_duck.infrastructure.lake_settings import LakeSettings

    corpora = registered_corpora(LakeLayout(LakeSettings().lake_root))
    return [corpora[name].root for name in sorted(corpora)]


def _embed_error(exc: EmbedDomainError) -> ClassifiedError:
    """An embedding ``DomainError`` as the error a command prints.

    Terminal against transient decides the exit code: a terminal state (a
    provider mismatch, a provider without its extra, a hosted provider with
    no API key or one it refuses) needs an operator and exits 78, which the
    refresh lane answers by suppressing retries; anything else exits 70 and
    the next tick tries again. The hint is the error's own, when its raiser
    gave one.
    """
    kind = "terminal_state" if exc.terminal else "runtime_error"
    return ClassifiedError(
        kind=kind,
        exit_code=EXIT_CODES[kind],
        message=str(exc),
        hint=exc.hint,
    )


def _require_provider_key(embed_settings: EmbedSettings, fmt: OutputFormat) -> None:
    """Exit 78 when the selected embedding provider reads an API key and none is set.

    For ``search`` in a mode that embeds its query. Without the key the
    query can't be embedded whatever the store holds, so the search stops
    here, before it opens its connection, and the error names the variable.
    Presence is all that is read: no request is made, and a key the provider
    refuses surfaces from the embedding call with the same exit code. The
    local and the Bedrock provider read no such variable and pass.
    """
    from atif_embed.domain.errors import DomainError
    from atif_embed.infrastructure.providers import (
        ensure_provider_installed,
        missing_provider_key,
    )

    try:
        if missing_provider_key(embed_settings):
            ensure_provider_installed(embed_settings)
    except DomainError as exc:
        err = _embed_error(exc)
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc


def _vector_surface(corpus_root: Path, fmt: OutputFormat) -> dict[str, Any]:
    """How ``query`` and ``search`` will see the embeddings store, without installing anything.

    The extension check reads ``duckdb_extensions()`` on a throwaway
    connection (the local extension directory, a few milliseconds, no
    network); the store check is the directory ``embed`` writes, resolved the
    way ``query`` and ``search`` resolve it (``ATIF_SQL_LANCE_URI`` wins, then
    the selected provider's directory under the corpus root).
    """
    import duckdb

    from atif_duck.infrastructure.registry import lance_extension_installed
    from atif_embed.infrastructure.providers import (
        missing_provider_key,
        provider_installed,
        provider_ready,
    )

    binding = _vector_binding(fmt, corpus_root)
    embed_settings, store = binding.settings, binding.store
    con = duckdb.connect()
    try:
        installed = lance_extension_installed(con)
    finally:
        con.close()
    store_present = store is not None and store.is_dir()
    if store is None:
        # Several paid providers' stores and nothing names one: `search` and
        # `embed` stop on this, and `query` binds no vectors.
        state, note = "provider_undecided", str(binding.undecided)
    elif store_present and installed:
        state, note = "ready", f"store at {store}"
    elif store_present:
        state = "extension_missing"
        note = (
            "store present but the lance DuckDB extension is not installed; "
            "run `atif-sql embed --install-extension`"
        )
    else:
        state, note = (
            "no_store",
            "no embeddings store; `atif-sql embed --help` says how to fill one and what a run costs",
        )
    return {
        # None when no variable names the provider and the stores can't decide it.
        "embed_provider": embed_settings.embed_provider if embed_settings else None,
        "embed_provider_installed": provider_installed(embed_settings) if embed_settings else None,
        # Installed, and its API key set where it reads one: what `embed` and
        # an embedding `search` check before they start. The refresh script
        # reads it to tell when a missing key has been supplied.
        "embed_provider_ready": provider_ready(embed_settings) if embed_settings else None,
        # The variables a vendor API's key is read from when none is set, or
        # the one whose key has whitespace at an end. Empty for the local
        # provider (no credential) and Bedrock (only a call tests its AWS ones).
        "embed_provider_missing_key": (
            list(missing_provider_key(embed_settings)) if embed_settings else None
        ),
        # None when the corpus holds several paid providers' stores and nothing names one.
        "embeddings_store": str(store) if store is not None else None,
        "lance_extension_installed": installed,
        "embeddings_store_present": store_present,
        "vector_search": state,
        "note": note,
    }


def _host_block() -> dict[str, Any]:
    """``status``'s account of the model hosts the six ``analyze`` stages call.

    The hosts are the ones the stages resolve to under the settings in force:
    ``ATIF_SQL_LLM_HOST``, and any other host a stage's
    ``ATIF_SQL_LLM_MODEL_<STAGE>`` names. For each, the block says which
    stages call it, with which model, and whether a credential is present, by
    variable name and never by value. No model is called.

    The check is the static one (``static_only=True``). It reads what is
    written down: a key variable, and for Amazon Bedrock also the two static
    AWS key variables and keys for the selected profile in the shared
    credentials and config files. It runs on the caller's thread, starts no
    program and opens no connection. The full check asks the AWS SDK's
    credential chain, which can run a profile's credential helper, call a
    token service, or wait on the instance metadata address; ``status`` is a
    report a person runs many times and the refresh script runs on each
    materialize tick, so it leaves that to ``analyze --no-dry-run``, which
    makes the full check before it calls a model. When what is written down does not settle
    it, the host's ``ready`` is ``None`` (not checked) and ``note`` says why.

    A model or analytics setting that ``analyze`` would refuse is reported in
    the block and does not end the command: ``status`` is how a person, and
    the refresh script, finds out what is wrong, so it prints its whole
    report either way. The block then has no host, and
    ``llm_settings_error`` holds the message and hint ``analyze`` prints
    (:func:`_invalid_setting`), which name the variable and repeat no value
    apart from one the setting lists as a choice.

    The block is ``llm_host``, ``llm_family``, ``llm_hosts`` and
    ``llm_settings_error``. ``llm_hosts`` has one entry per host, in the
    order the stages first name them, with its ``stages``, the ``models``
    those stages resolve to (in the same order), ``ready`` (``None`` for not
    checked), ``missing`` (the variables that are unset, any one of which is
    enough) and ``note`` (what to do or why it was not checked, empty for a
    ready host). ``llm_settings_error`` is ``None`` when the settings load.
    """
    from pydantic import ValidationError

    from atif_analytics.application.analyze import STAGES, analyze_models, check_analyze_hosts
    from atif_analytics.infrastructure.settings import AnalyticsSettings

    try:
        settings = AnalyticsSettings()
        llm = settings.llm()
        models = analyze_models(settings, STAGES)
    except ValidationError as exc:
        err = _invalid_setting(exc)
        if err is None:
            raise
        return {
            "llm_host": None,
            "llm_family": None,
            "llm_hosts": [],
            "llm_settings_error": {"message": err.message, "hint": err.hint},
        }

    served: dict[str, list[dict[str, str]]] = {}
    for model in models:
        served.setdefault(model["host"], []).append(model)
    # Keyed by the host's name as a plain string, which is what a stage's model names.
    found: dict[str, Any] = {
        readiness.host: readiness
        for readiness in check_analyze_hosts(settings, STAGES, static_only=True)
    }
    hosts: list[dict[str, Any]] = []
    for host, its_models in served.items():
        readiness = found[host]
        hosts.append(
            {
                "host": host,
                "stages": [model["stage"] for model in its_models],
                "models": [model["model"] for model in its_models],
                "ready": readiness.ready if readiness.checked else None,
                "missing": list(readiness.missing),
                # The state is its own field, so the reason stands without the label.
                "note": readiness.hint.removeprefix("not checked: "),
            }
        )
    return {
        "llm_host": llm.llm_host,
        "llm_family": llm.llm_family,
        "llm_hosts": hosts,
        "llm_settings_error": None,
    }


def _host_lines(block: dict[str, Any]) -> list[str]:
    """``status``'s ``model host`` lines: one per host the ``analyze`` stages call.

    Each names the model every stage resolves to on that host, so a line is
    true of the stages as they are set: under the defaults Amazon Bedrock
    serves OpenAI's models to five stages and Claude Sonnet to review. Each
    says that a paid ``analyze`` run is what calls those models, because a
    host that is not ready stops that command and no other, and then whether
    the host has a credential and what to set when it has none. When a
    setting was refused there is no host to name, and the one line says which
    variable to fix.
    """
    refused = block["llm_settings_error"]
    if refused is not None:
        line = (
            f"model host:   not known  ({refused['message']}; {refused['hint']}; "
            "`atif-sql analyze` exits 64 on this setting)"
        )
        return [line]
    states = {True: "ready", False: "not ready", None: "not checked"}
    lines: list[str] = []
    for entry in block["llm_hosts"]:
        stages_of: dict[str, list[str]] = {}
        for stage, model in zip(entry["stages"], entry["models"], strict=True):
            stages_of.setdefault(model, []).append(stage)
        parts = [f"{model} for {', '.join(stages)}" for model, stages in stages_of.items()]
        parts.append("called only by a paid `atif-sql analyze --no-dry-run`")
        if entry["note"]:
            parts.append(entry["note"])
        if entry["ready"] is None:
            parts.append("that paid run makes the full check before it calls a model")
        lines.append(
            f"model host:   {entry['host']}  {states[entry['ready']]}  ({'; '.join(parts)})"
        )
    return lines


def _lake_surface(corpus_root: Path) -> dict[str, Any]:
    """Whether ``query`` will read this corpus from the lake, and the lake's vitals.

    ``state`` is ``ready`` (query reads the lake), ``absent``, ``stale``,
    ``extension_missing``, or ``corpus_missing`` (the lake does not hold this
    corpus yet; the next materialize loads it). ``pending`` counts this
    corpus's sessions waiting for a lake write.
    """
    from atif_corpus.application.materialize import read_sink_pending
    from atif_corpus.domain.layout import CorpusLayout
    from atif_duck.infrastructure.lake import LakeLayout, lake_status
    from atif_duck.infrastructure.lake_settings import LakeSettings

    state = lake_status(LakeLayout(LakeSettings().lake_root)).as_dict()
    registered = {c["corpus"]: c for c in state["corpora"]}
    mine = registered.get(corpus_root.name)
    if not state["present"]:
        name, note = "absent", "no lake; run `atif-sql lake rebuild`"
    elif not state["extension_installed"]:
        name, note = "extension_missing", "the ducklake extension is not installed"
    elif not state["schema_current"]:
        name, note = "stale", f"schema {', '.join(state['stale']) or state['error']}"
    elif mine is None or Path(mine["corpus_root"]).resolve() != corpus_root.resolve():
        name, note = "corpus_missing", "the lake does not hold this corpus"
    else:
        name, note = "ready", f"{mine['sessions']} sessions, last write {state['last_write']}"
    return {
        "state": name,
        "note": note,
        "root": state["root"],
        "schema": state["schema"],
        "snapshots": state["snapshots"],
        "data_files": state["data_files"],
        "last_write": state["last_write"],
        "sessions": mine["sessions"] if mine else 0,
        "pending": len(read_sink_pending(CorpusLayout(corpus_root=corpus_root).sink_pending_path)),
    }


def _emit_vector_probe(corpus_root: Path, fmt: OutputFormat) -> None:
    """``status --vector-probe``: time ``search``'s exact kNN over this corpus's store."""
    import duckdb

    from atif_cli.duck_errors import classify_duckdb_error
    from atif_cli.vector_probe import PROBE_K, probe_store
    from atif_embed.domain.errors import DomainError, LanceExtensionMissing

    store = _embed_settings(fmt, corpus_root).resolve_lance_uri(corpus_root)
    try:
        probe = probe_store(store, corpus=corpus_root.name)
    except LanceExtensionMissing as exc:
        err = ClassifiedError(
            kind="extension_missing",
            exit_code=EXIT_CODES["extension_missing"],
            message=f"the lance DuckDB extension is not installed, so the embeddings "
            f"store at {store} cannot be read",
            hint="run: atif-sql embed --install-extension (a one-time download)",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc
    except DomainError as exc:
        # A store the extension can't open is terminal, as it is for embed.
        kind = "terminal_state" if exc.terminal else "runtime_error"
        err = ClassifiedError(kind=kind, exit_code=EXIT_CODES[kind], message=str(exc))
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc
    except duckdb.Error as exc:
        err = classify_duckdb_error(exc)
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc
    if probe is None:
        err = ClassifiedError(
            kind="no_embeddings",
            exit_code=EXIT_CODES["no_embeddings"],
            message=f"no embeddings to scan at {store}",
            hint=f"embed first: {EMBED_HINT}",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code)
    if resolve_format(fmt) is OutputFormat.TABLE:
        print(
            f"vector probe: {probe.vector_rows:,} vectors, exact top-{PROBE_K} scan in "
            f"{probe.scan_s:.3f}s  ({probe.store})"
        )
    else:
        emit_json(probe.as_dict(), fmt)


def _dir_bytes(root: Path) -> int:
    """Total bytes of every file under ``root`` (0 if absent)."""
    if not root.is_dir():
        return 0
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


@app.command
def status(
    *,
    agent: str | None = None,
    source_root: Path | None = None,
    corpus_root: Path | None = None,
    quiesce_seconds: int | None = None,
    vector_probe: Annotated[bool, cyclopts.Parameter(name="--vector-probe")] = False,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Report corpus freshness: watermark age, counts, bytes, staleness.

    Read-only and fast. It scans the source transcripts' modification times and
    plans what a ``materialize`` pass would do right now, without converting
    anything, so the staleness summary is what that pass would do. No model is
    called.

    ## The report

    - ``staleness``: ``stale`` (sessions the next pass would convert),
      ``up_to_date``, ``live`` (still being written), ``generation_stale`` (the
      stale ones a converter upgrade made stale) and ``from_archive``.
    - ``retained``: sessions the corpus keeps whose source transcript is gone;
      ``from_archive`` of them would be converted again from their source
      archive. ``empty`` counts transcripts with nothing to convert.
    - ``layout``: how many sessions are still stored in the old layout (plain
      ``trajectory.json``, ``edges.jsonl`` and ``session_events.jsonl``, or
      per-session parquet files that nothing reads) and how many bytes that
      is. ``atif-sql corpus slim`` converts them.
    - ``vector search``: whether ``search`` and the ``semantic_search`` macro
      can reach an embeddings store: ``ready``, ``no_store`` (nothing is
      embedded yet; ``atif-sql embed --help`` says what a run costs),
      ``extension_missing`` (a store exists and DuckDB's lance extension is not
      installed: run ``atif-sql embed --install-extension``), or
      ``provider_undecided`` (the corpus holds stores from two or more paid
      embedding providers: name one with ``ATIF_SQL_EMBED_PROVIDER``).
      ``status`` reads DuckDB's local extension listing and installs nothing.
    - ``lake``: ``ready`` when ``query`` reads this corpus from the lake, else
      ``absent``, ``stale``, ``extension_missing`` or ``corpus_missing``. The
      JSON form adds ``pending``, the sessions of this corpus waiting for a lake
      write.
    - ``text search``: whether ``search`` and the ``search_text`` macro have a
      text index to rank: ``ready``, ``behind`` (the lake holds sessions the
      index has not taken yet; the next ``materialize`` catches it up),
      ``no_index`` (``atif-sql materialize`` builds it once a lake exists) or
      ``extension_missing`` (``atif-sql lake rebuild`` installs DuckDB's lance
      extension). The JSON form adds ``text_index``: the passage counts and the
      lake snapshot the index reflects.
    - ``model host``: the host a paid ``atif-sql analyze --no-dry-run`` would
      call (``ATIF_SQL_LLM_HOST``, ``bedrock`` unless set), the model each
      stage resolves to on it, and whether a credential for it is present:
      ``ready``, ``not ready`` with the variable to set, or ``not checked``
      with the reason. No other command calls these models, so ``not ready``
      stops that one command and nothing else. A stage whose model setting
      names another host adds a line for that host. The JSON form has
      ``llm_host``, ``llm_family`` and ``llm_hosts``, one entry per host with
      ``stages``, ``models`` (the model of each stage, in the same order),
      ``ready`` (null for not checked), ``missing`` (the variables that are
      unset; any one is enough) and ``note``. A model
      or analytics setting that ``analyze`` refuses with exit 64 does not stop
      ``status``: the line reads ``not known`` with the variable to fix, and
      the JSON form has the same message and hint in ``llm_settings_error``
      (null otherwise), with no host listed.

    The embedding side is in the JSON form as ``embed_provider``,
    ``embed_provider_installed``, ``embed_provider_ready`` (installed, and its
    API key set when it reads one) and ``embed_provider_missing_key``.

    ## What the host check costs

    The check reads whether a credential is present and never its value. It
    sends nothing to a model host, starts no program and opens no connection.
    For the OpenAI, Anthropic and Gemini APIs it reads one environment
    variable. For Amazon Bedrock it reads ``AWS_BEARER_TOKEN_BEDROCK``, then
    ``AWS_ACCESS_KEY_ID`` with ``AWS_SECRET_ACCESS_KEY``, then keys for the
    selected profile in the shared AWS credentials and config files. Any
    other source of AWS credentials (a role, IAM Identity Center, a
    profile's credential helper, an instance or container role) would mean
    running a program or calling a service, so ``status`` prints ``not
    checked`` with the reason and leaves it there. A real ``analyze`` run
    asks the whole AWS credential chain before it calls a model.

    The JSON form carries the resolved ``agent`` and both roots, so an
    unattended run can confirm which corpus it reported on.

    ## The vector probe

    ``--vector-probe`` prints a timing in place of the report: ``{corpus, store,
    vector_rows, scan_s}``. It runs the top-10 cosine scan ``search`` runs over
    the embeddings store, with a stored embedding as the query vector, so it
    calls no model and reaches no network. It reads every stored vector, so it
    costs what one ``search`` scan costs.

    ## Exit codes

    - 0: the report, or the timing, was printed
    - 2 ``no_embeddings``: ``--vector-probe`` found no store, or one with no
      rows
    - 64 ``invalid_input``: an ``--agent`` that names no agent, or an
      embedding setting the provider can't take
    - 70 ``runtime_error``: a DuckDB error during the probe's scan, classified
      as ``query`` classifies one
    - 78 ``extension_missing``: ``--vector-probe`` without the lance extension,
      which the probe never downloads; ``terminal_state``: the store holds a
      Lance dataset the extension can't open

    Parameters
    ----------
    agent
        Which agent's corpus to report on: ``claude-code`` or ``codex``.
        Default: ``ATIF_SQL_AGENT``, else ``claude-code``. Both roots resolve
        the way ``materialize`` resolves them.
    source_root
        The transcript root, in place of the default: ``ATIF_SQL_SOURCE_ROOT``,
        else the agent's own directory.
    corpus_root
        The corpus directory to report on, in place of the one ``--agent``
        selects.
    quiesce_seconds
        How long a transcript must have gone unwritten to count as ready to
        convert. Default: ``ATIF_SQL_QUIESCE_SECONDS``, else 300.
    vector_probe
        Time one exact vector scan of the embeddings store, and print that in
        place of the report.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    if vector_probe:
        settings = _corpus_settings(source_root, corpus_root, agent)
        _emit_vector_probe(settings.corpus_root, fmt)
        return

    import time

    from atif_cli.corpus import storage_layout
    from atif_converter.domain.schema_version import CONVERTER_SCHEMA_VERSION
    from atif_corpus.application.materialize import preview_pass, read_watermark
    from atif_corpus.domain.layout import CorpusLayout
    from atif_corpus.domain.source_layout import layout_for
    from atif_duck.domain.columnar import COLUMNAR_SCHEMA_VERSION

    settings = _corpus_settings(source_root, corpus_root, agent)
    layout = CorpusLayout(corpus_root=settings.corpus_root)
    quiesce = quiesce_seconds if quiesce_seconds is not None else settings.quiesce_seconds

    watermark = read_watermark(layout.watermark_path)
    # Planned as a default `materialize` would plan it.
    preview = preview_pass(
        source_root=settings.source_root,
        corpus_root=settings.corpus_root,
        converter_version=_version_of("atif-sql"),
        converter_schema=CONVERTER_SCHEMA_VERSION,
        quiesce_seconds=quiesce,
        source_layout=layout_for(settings.agent),
    )
    plan = preview.plan
    source_sessions = (*plan.to_materialize, *plan.up_to_date, *plan.skipped_live)
    # Read after the scan, like the pass's own "now".
    now_ns = time.time_ns()
    watermark_age_seconds: float | None = None
    if layout.watermark_path.exists():
        watermark_age_seconds = round((now_ns - layout.watermark_path.stat().st_mtime_ns) / 1e9, 1)
    materialized_dirs = (
        sorted(p.name for p in layout.sessions_dir.iterdir() if p.is_dir())
        if layout.sessions_dir.is_dir()
        else []
    )

    corpus_bytes = _dir_bytes(settings.corpus_root)
    staleness = {
        "stale": len(plan.to_materialize),
        "up_to_date": len(plan.up_to_date),
        "live": len(plan.skipped_live),
        "generation_stale": len(preview.generation_stale_session_ids),
        "from_archive": len(preview.archive_session_ids),
    }
    storage = storage_layout(settings.corpus_root)
    vector = _vector_surface(settings.corpus_root, fmt)
    lake_block = _lake_surface(settings.corpus_root)
    from atif_cli.text_index import text_search_surface

    text_block = text_search_surface(settings.corpus_root)
    host_block = _host_block()
    if resolve_format(fmt) is OutputFormat.TABLE:
        print(f"agent:        {settings.agent.value}")
        print(f"source root:  {settings.source_root}")
        print(f"corpus root:  {settings.corpus_root}")
        age = "never materialized" if watermark_age_seconds is None else f"{watermark_age_seconds}s"
        print(f"watermark:    {age} old  ({len(watermark)} entries)")
        print(
            f"sessions:     {len(source_sessions)} in source, {len(materialized_dirs)} materialized"
        )
        print(f"corpus bytes: {corpus_bytes:,}")
        print(
            f"staleness:    {staleness['stale']} stale "
            f"({staleness['generation_stale']} from a converter or schema change), "
            f"{staleness['up_to_date']} up-to-date, {staleness['live']} live"
        )
        print(
            f"retained:     {len(preview.retained_session_ids)} kept without a source "
            f"({staleness['from_archive']} to re-convert from archive), "
            f"{len(preview.empty_session_ids)} empty"
        )
        print(f"layout:       {storage.summary}")
        print(f"vector search: {vector['vector_search']}  ({vector['note']})")
        print(f"lake:         {lake_block['state']}  ({lake_block['note']})")
        print(f"text search:  {text_block['text_search']}  ({text_block['note']})")
        for line in _host_lines(host_block):
            print(line)
    else:
        emit_json(
            {
                "agent": settings.agent.value,
                "source_root": str(settings.source_root),
                "corpus_root": str(settings.corpus_root),
                "watermark_age_seconds": watermark_age_seconds,
                "watermark_entries": len(watermark),
                "source_sessions": len(source_sessions),
                "materialized_sessions": len(materialized_dirs),
                "corpus_bytes": corpus_bytes,
                "staleness": staleness,
                "retained_sessions": len(preview.retained_session_ids),
                "empty_sessions": len(preview.empty_session_ids),
                "converter_schema": CONVERTER_SCHEMA_VERSION,
                "columnar_schema": COLUMNAR_SCHEMA_VERSION,
                "layout": storage.as_dict(),
                "embed_provider": vector["embed_provider"],
                "embed_provider_installed": vector["embed_provider_installed"],
                "embed_provider_ready": vector["embed_provider_ready"],
                "embed_provider_missing_key": vector["embed_provider_missing_key"],
                "embeddings_store": vector["embeddings_store"],
                "lance_extension_installed": vector["lance_extension_installed"],
                "embeddings_store_present": vector["embeddings_store_present"],
                "vector_search": vector["vector_search"],
                "lake": lake_block,
                "text_search": text_block["text_search"],
                "text_index": text_block,
                **host_block,
            },
            fmt,
        )


#: A name that belongs to the lance extension or to an attached Lance store:
#: ``lance``, ``lance_<anything>`` and ``__lance<anything>``. Every function
#: the extension registers is one (``lance_fts``, ``lance_vector_search``,
#: ``lance_hybrid_search``, and the ``__lance_*`` scan and maintenance
#: functions, which compact a dataset, optimize its index and remove its old
#: versions from a ``SELECT``), and so are the catalogs the embeddings stores
#: attach as (``lance_store``, ``lance_store_<n>``). ``tests/
#: test_search_cli.py`` lists the functions a ``LOAD lance`` adds and fails on
#: one this does not match.
_LANCE_NAME = re.compile(r"(?:__)?lance(?:_.*)?|__lance.*")

#: Functions that run SQL, or resolve a table name, built at run time. A
#: statement that reached Lance through one would name nothing this gate can
#: read, so they are refused as calls. ``PREPARE`` and ``EXECUTE`` are refused
#: as statement kinds for the same reason.
_RUNTIME_SQL_FUNCTIONS: frozenset[str] = frozenset(
    {"query", "query_table", "json_execute_serialized_sql"}
)

#: What a table name holds when it is a Lance dataset named by its path: the
#: extension's replacement scan answers a name that ends this way.
_LANCE_PATH_MARK = ".lance"

#: What a refused statement is told to use instead.
_LANCE_REACH_HINT = (
    "query reads the text index through search_text(...) or hybrid_search(...) and the "
    "embeddings through semantic_search(...), hybrid_search(...) or message_embeddings, and by "
    "no other name: a lance function, an "
    "attached lance_store catalog, a Lance dataset named by its path, and SQL built at run "
    "time (query, query_table, json_execute_serialized_sql) are refused. `atif-sql schema` "
    "lists what there is"
)

_NAME_TOKENS: frozenset[str] = frozenset({"identifier", "keyword"})
_TABLE_NAME_KEYS: frozenset[str] = frozenset({"table_name", "schema_name", "catalog_name"})
_FUNCTION_NAME_KEYS: frozenset[str] = frozenset({"function_name"})


def _name(token: str) -> str:
    """An identifier token as DuckDB resolves it: unquoted, and folded to lower case."""
    text = token.strip()
    if text != '"' and text.startswith('"') and text.endswith('"'):
        text = text[1:-1].replace('""', '"')
    return text.casefold()


def _sql_tokens(sql: str) -> list[tuple[str, str]]:
    """``(kind, text)`` for each token of ``sql`` but its comments, by DuckDB's own tokenizer.

    The tokenizer is the one the parser uses, so a name spelled in upper
    case, in double quotes, across a line break or beside a comment is the
    same token here as it is to DuckDB.
    """
    import duckdb

    marks = duckdb.tokenize(sql)
    tokens: list[tuple[str, str]] = []
    for index, (start, kind) in enumerate(marks):
        end = marks[index + 1][0] if index + 1 < len(marks) else len(sql)
        label = str(kind).rpartition(".")[2]
        if label != "comment":
            tokens.append((label, sql[start:end].strip()))
    return tokens


#: The catalog's macros that read the lake's text index.
_TEXT_INDEX_MACROS: frozenset[str] = frozenset({"search_text", "hybrid_search"})


def _reads_text_index(sql: str) -> bool:
    """Whether ``sql`` names a macro that reads the text index (a comment or a string does not count)."""
    return any(
        kind in _NAME_TOKENS and _name(text) in _TEXT_INDEX_MACROS
        for kind, text in _sql_tokens(sql)
    )


def _refused_names(tokens: list[tuple[str, str]]) -> str | None:
    """The first lance name, or call of a run-time SQL function, among ``tokens``."""
    for index, (kind, text) in enumerate(tokens):
        if kind not in _NAME_TOKENS:
            continue
        name = _name(text)
        if _LANCE_NAME.fullmatch(name):
            return (
                f"names `{name}`, which belongs to the lance extension or an attached Lance store"
            )
        called = index + 1 < len(tokens) and tokens[index + 1][1].startswith("(")
        if called and name in _RUNTIME_SQL_FUNCTIONS:
            return f"calls `{name}`, which runs SQL built at run time"
    return None


def _tree_names(node: object, keys: frozenset[str], found: list[str]) -> list[str]:
    """Every string under one of ``keys`` in a serialized statement, depth first."""
    if isinstance(node, dict):
        for key, value in cast("dict[str, object]", node).items():
            if key in keys and isinstance(value, str) and value:
                found.append(value)
            _tree_names(value, keys, found)
    elif isinstance(node, list):
        for item in cast("list[object]", node):
            _tree_names(item, keys, found)
    return found


def _refused_in_select(con: Any, statement_sql: str) -> str | bool | None:
    """What a SELECT's parse tree names that the sandbox refuses; ``False`` when there is no tree.

    ``json_serialize_sql`` is DuckDB's own parse of the statement, with every
    table reference and function call in it wherever it is nested, so a
    string that is only a value (``WHERE message LIKE '%.lance%'``) is told
    from a string that is a table (``FROM '/x/passages.lance'``).
    """
    row = con.execute("SELECT json_serialize_sql(?)", [statement_sql]).fetchone()
    tree: object = json.loads(row[0]) if row else None
    if not isinstance(tree, dict) or cast("dict[str, object]", tree).get("error"):
        return False
    for name in _tree_names(tree, _FUNCTION_NAME_KEYS, []):
        folded = name.casefold()
        if _LANCE_NAME.fullmatch(folded):
            return f"calls `{folded}`, a lance function"
        if folded in _RUNTIME_SQL_FUNCTIONS:
            return f"calls `{folded}`, which runs SQL built at run time"
    for name in _tree_names(tree, _TABLE_NAME_KEYS, []):
        if _LANCE_PATH_MARK in name.casefold() or _LANCE_NAME.fullmatch(name.casefold()):
            return f"names the table `{name}`, a Lance dataset or store"
    return None


def _refused_lance_reach(con: Any, sql: str) -> str | None:
    """Why the sandbox refuses ``sql`` for the way it reaches Lance data, or ``None``.

    DuckDB's file allowlist does not bind the lance extension: once it is
    loaded, its functions and its replacement scan open any Lance dataset the
    user can, and several of the functions write. So the gate lets a
    statement reach Lance only through what registration created
    (``search_text``, ``semantic_search``, ``message_embeddings``), whose
    bodies name the datasets this corpus owns, and refuses:

    * a lance name anywhere in the statement (:data:`_LANCE_NAME`), read
      from DuckDB's own tokens, so case, quoting, comments and line breaks
      do not hide one;
    * a call of a function that runs SQL built at run time
      (:data:`_RUNTIME_SQL_FUNCTIONS`), which could name anything;
    * a table whose name holds ``.lance``. In a SELECT (``DESCRIBE`` and
      ``SUMMARIZE`` included) that is read from the parse tree, so a string
      that is only a value passes. Any other statement has no tree DuckDB
      will serialize, so there a string or a quoted name that holds
      ``.lance`` is refused wherever it stands. A table reference takes a
      plain string or a quoted name and nothing else (an escape string, a
      dollar-quoted one and two adjacent ones are syntax errors there), so
      the text of the token is the name.

    Runs after :func:`_refused_statement_kinds`, so ``sql`` parses.
    """
    refused = _refused_names(_sql_tokens(sql))
    if refused is not None:
        return refused
    for statement in con.extract_statements(sql):
        text = str(statement.query)
        in_tree: str | bool | None = False
        if str(statement.type.name) == "SELECT":
            in_tree = _refused_in_select(con, text)
        if in_tree is False:
            for kind, token in _sql_tokens(text):
                if kind in {"identifier", "string_const"} and _LANCE_PATH_MARK in token.casefold():
                    return (
                        "holds a name or a string with `.lance` and is not a plain SELECT, so "
                        "the string cannot be told from a Lance dataset named by its path"
                    )
        elif in_tree is not None:
            return str(in_tree)
    return None


# ---------------------------------------------------------------------------
# query
# ---------------------------------------------------------------------------


# The sandbox the docstring describes to a reader is built in two steps:
# `_configure_query_resources` (memory, threads and the private spill directory,
# before registration, which is what needs them) and `_harden_query_connection`
# (the allowlists and the configuration lock, after it). `_QUERY_STATEMENT_KINDS`
# and `_refuse_root` carry the reasons for the statement gate and the uid 0
# refusal, and SECURITY.md the accepted visibility of `duckdb_settings()`.
@app.command
def query(
    sql: str | None = None,
    /,
    *,
    examples_flag: Annotated[bool, cyclopts.Parameter(name="--examples")] = False,
    category: str | None = None,
    requires: str | None = None,
    agent: str | None = None,
    corpus_root: Path | None = None,
    all_corpora: bool = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    max_rows: int | None = None,
    max_cell_chars: int | None = None,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Run one SQL statement over the views and macros, and print the rows.

    The statement is DuckDB SQL over the catalog ``atif-sql schema`` lists. The
    rows come back as a table on a terminal and as a JSON array of row objects
    on a pipe. No model is called. ``atif-sql examples`` lists a tested
    statement for every view and macro, and ``--examples`` prints that listing
    from here, with the same ``--category`` and ``--requires`` filters.

    ## Where the rows come from

    The lake at ``ATIF_SQL_LAKE_ROOT``, when it exists, its schema is current
    and it holds the corpus ``--agent`` or ``--corpus-root`` selects. Nothing is
    loaded before the statement runs. ``--all-corpora`` reads every corpus the
    lake holds, and ``sessions.corpus`` tells them apart (the analytics views
    stay the selected corpus's, and ``message_embeddings`` spans every corpus's
    store unless ``ATIF_SQL_LANCE_URI`` pins one). Otherwise, or with
    ``--no-lake``, ``query`` prints a one-line warning that says why and reads
    the per-session files, which is slow on a large corpus.

    ## Output caps

    ``--max-rows N`` stops after N rows and ``--max-cell-chars N`` clips the
    middle out of any cell longer than N characters, leaving ``...[K chars
    clipped]...`` where the middle was. Neither is set by default;
    ``ATIF_SQL_QUERY_MAX_ROWS`` and ``ATIF_SQL_QUERY_MAX_CELL_CHARS`` set them
    once for a harness, and ``0`` on the flag lifts a cap the environment set. A
    result the caps did not touch is written exactly as it is without them. One
    that lost rows or characters says so on stdout: the table and CSV end with a
    ``truncated:`` line, and JSON writes ``{"truncated", "more_rows",
    "clipped_cells", "max_rows", "max_cell_chars", "columns", "rows"}`` in place
    of the bare array, so a bare array is always the whole result. ``--format
    json-envelope`` writes that object every time. The read stops one row past
    the cap, so ``more_rows`` says that more exist and never how many.

    ## What the sandbox refuses

    The statement can read the registered views and nothing else: no file
    outside them, no network, no extension install, and nothing under the corpus
    is writable.

    - ``COPY``, ``EXPORT``, ``ATTACH``, ``DETACH``, ``INSTALL``, ``LOAD``,
      ``PREPARE``, ``EXECUTE``, ``PRAGMA`` and a ``PIVOT`` without an ``IN``
      list are refused before anything runs (exit 70, ``sandbox_refused``).
      Print results on stdout in place of writing a file, and use
      ``pragma_table_info(...)``, ``DESCRIBE`` or ``SHOW`` in place of a
      ``PRAGMA``.
    - ``SET`` is refused for every option but ``TimeZone`` (exit 70).
    - Running as uid 0 is refused (exit 77) unless ``ATIF_SQL_ALLOW_ROOT=1`` is
      set, which logs a warning.
    - An embeddings store written by another provider than the selected one does
      not bind (exit 65).
    - Lance data is reached through ``search_text``, ``hybrid_search``,
      ``semantic_search`` and ``message_embeddings`` and by no other name. A
      statement is refused
      (exit 70) when it names a lance function (``lance_fts``,
      ``__lance_compact_files`` and the rest) or an attached ``lance_store``
      catalog, when it names a table that holds ``.lance`` (a dataset by its
      path), and when it calls ``query``, ``query_table`` or
      ``json_execute_serialized_sql``, which run SQL built at run time. In a
      statement that is not a plain ``SELECT``, a string that holds ``.lance``
      is refused wherever it stands. The extension's own statements (``CREATE
      INDEX ... ON '<path>'``, ``ALTER INDEX``, ``OPTIMIZE``, ``VACUUM LANCE``,
      ``SHOW INDEXES``) are refused like the rest.

    Memory and threads are sized to the host before anything is registered;
    ``ATIF_SQL_QUERY_MEMORY_LIMIT`` and ``ATIF_SQL_QUERY_THREADS`` override
    them. DuckDB's lance extension is loaded only when it is already installed:
    when a store exists and the extension does not, ``message_embeddings`` binds
    empty with a warning, and ``atif-sql status`` says so. ``search_text`` and
    ``hybrid_search`` read the text index only in a statement that calls one
    by name, and without an index, or without the extension, the call fails
    and names the free command that builds one (exit 2, ``no_text_index``).
    When the index is behind the lake the rows are still printed, after a
    warning on stderr. ``hybrid_search`` takes the query's vector as an
    argument: ``query`` embeds nothing, so it stays free.

    Two things the sandbox does not do. The lance rule above is this command's
    own check of the statement's names: DuckDB's file allowlist does not bind
    the lance extension, so nothing below that check stops a lance read or
    write. And ``duckdb_settings()`` shows the sandbox's own configuration,
    which names the corpus root and every session's files: ``query`` is not a
    privilege boundary (see SECURITY.md), so don't expose it to a caller who
    may not know the session ids.

    ## Examples

    ```sh
    atif-sql query 'SELECT count(*) FROM sessions'
    atif-sql query 'SELECT * FROM tool_rank(14)' --format json
    atif-sql query 'SELECT * FROM steps' --max-rows 50 --max-cell-chars 2000
    atif-sql query --examples --requires core
    atif-sql query --agent codex 'SELECT agent, count(*) FROM sessions GROUP BY 1'
    ```

    ## Exit codes

    - 0: the rows were printed
    - 2 ``no_text_index``: the statement calls ``search_text`` or
      ``hybrid_search`` and there is no text index to read, or no lance
      extension to read it with
    - 64 ``parse_error``: malformed SQL, or no SQL and no ``--examples``
    - 64 ``invalid_input``: an ``--agent`` that names no agent, a malformed
      ``ATIF_SQL_QUERY_MEMORY_LIMIT`` or ``ATIF_SQL_QUERY_THREADS``, an output
      cap that is negative or too small to hold the clip marker, or
      ``--all-corpora`` with ``--no-lake``
    - 65 ``catalog_error``: an unknown view, macro or column (``atif-sql
      schema`` lists them)
    - 65 ``embedding_mismatch``: the store was written by another provider
    - 65 ``sessions_refused``: the rows were printed, and without a lake at
      least one stored session could not be read and is in none of them
      (standard error names each)
    - 70 ``sandbox_refused``: a statement kind the sandbox never runs, or a
      statement that reaches Lance data by a name outside the catalog
    - 70 ``runtime_error``: everything else, such as an unmaterialized corpus or
      a read the sandbox refused
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``
    - 78 ``lake_unavailable``: ``--all-corpora`` without a usable lake

    Parameters
    ----------
    sql
        The statement to run, as one argument.
    examples_flag
        Print the ``atif-sql examples`` listing and run nothing.
    category
        With ``--examples``, keep one category: ``view``, ``table-macro``,
        ``scalar-macro`` or ``hop``.
    requires
        With ``--examples``, keep one requirement: ``core``, ``analytics``,
        ``vss`` or ``text``.
    agent
        Which agent's corpus to read: ``claude-code`` or ``codex``. Default:
        ``ATIF_SQL_AGENT``, else ``claude-code``. One corpus holds one agent,
        and ``--agent codex`` selects the corpus a Codex ``materialize`` wrote.
    corpus_root
        The corpus directory to read, in place of the one ``--agent`` selects.
    all_corpora
        Read every corpus the lake holds, in place of one; ``sessions.corpus``
        names each row's corpus. It needs the lake: exit 78 without a usable
        one, and 64 together with ``--no-lake``.
    lake
        Read from the lake when it holds the corpus (the default). ``--no-lake``
        reads the per-session files, which is slow on a large corpus.
    max_rows
        Stop after this many rows. Default: ``ATIF_SQL_QUERY_MAX_ROWS``, else no
        cap; ``0`` lifts a cap the environment set.
    max_cell_chars
        Clip the middle out of any cell longer than this many characters.
        Default: ``ATIF_SQL_QUERY_MAX_CELL_CHARS``, else no cap; ``0`` lifts a
        cap the environment set.
    fmt
        ``auto`` is a table on a terminal and JSON on a pipe. ``json-envelope``
        writes the object described under Output caps whether or not anything
        was cut.
    """
    if examples_flag:
        examples(category=category, requires=requires, fmt=fmt)
        return
    if sql is None:
        emit_error(
            ClassifiedError(
                kind="parse_error",
                exit_code=EXIT_CODES["parse_error"],
                message="no SQL given",
                hint="pass a statement (atif-sql query 'SELECT ...') or list "
                "tested templates with: atif-sql examples",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["parse_error"])

    _refuse_root("query", fmt)
    try:
        resources = _query_resources()
    except ValueError as exc:
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message=str(exc),
            hint=f"{QUERY_MEMORY_LIMIT_ENV} takes a size such as 6GB or 512MiB; "
            f"{QUERY_THREADS_ENV} takes a positive integer",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc
    try:
        caps = _query_output_caps(max_rows, max_cell_chars)
    except ValueError as exc:
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message=str(exc),
            hint=f"--max-rows and --max-cell-chars (env defaults {QUERY_MAX_ROWS_ENV} and "
            f"{QUERY_MAX_CELL_CHARS_ENV}) take 0 for no cap or a positive integer, and a "
            f"cell cap is at least {MIN_CELL_CHARS} characters",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc

    import duckdb

    from atif_cli.duck_errors import REGISTRATION_ERRORS, classify_registration_error
    from atif_cli.text_index import text_index_layout, warn_if_behind
    from atif_duck.infrastructure.registry import analytics_roots, register

    settings = _corpus_settings(None, corpus_root, agent)
    binding = _vector_binding(fmt, settings.corpus_root, all_corpora=all_corpora)
    if all_corpora and not lake:
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message="--all-corpora reads the lake, and --no-lake turns it off",
            hint="drop one of the two flags",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code)

    reads_text_index = _reads_text_index(sql)
    with _private_spill_dir() as spill_dir:
        con = duckdb.connect()
        lake_reader = None
        try:
            try:
                _configure_query_resources(con, resources, spill_dir)
                lake_reader = (
                    _attach_query_lake(con, settings.corpus_root, all_corpora=all_corpora, fmt=fmt)
                    if lake
                    else None
                )
                sources = register(
                    con,
                    settings.corpus_root,
                    lance_uri=binding.store,
                    expected_model=binding.model,
                    expected_dim=binding.dim,
                    lake=lake_reader,
                    lance_uris=_bound_stores(lake_reader, binding, "query"),
                    # Only a statement that names the macro pays for loading
                    # the lance extension. A name, not a mention: a comment or
                    # a string that says search_text loads nothing, and the
                    # gate below refuses SQL built at run time, so no
                    # statement can call it any other way.
                    text_index=text_index_layout() if reads_text_index else None,
                    stage_workers=_stage_workers(),
                    stage_worker_setup=worker_log_setup,
                    author_prefix_rules=_author_prefix_rules(),
                    stage_dir=spill_dir / "stage",
                )
                _harden_query_connection(
                    con,
                    corpus_root=settings.corpus_root,
                    spill_dir=spill_dir,
                    columnar_paths=sources.lazy_read_paths,
                    analytics_roots=analytics_roots(settings.corpus_root, lake_reader),
                )
                refused = _refused_statement_kinds(con, sql)
                if refused:
                    err = ClassifiedError(
                        kind="sandbox_refused",
                        exit_code=EXIT_CODES["sandbox_refused"],
                        message=f"the query sandbox does not run {', '.join(refused)} statements",
                        hint="query runs SELECT and in-memory DDL/DML only; COPY, EXPORT, "
                        "ATTACH, DETACH, INSTALL, LOAD, PREPARE and EXECUTE are refused "
                        "because they reach files or defer a statement past this check, an "
                        "extension's own statements (EXTENSION: lance's index and "
                        "maintenance statements over a dataset) because they write to it, and "
                        "PRAGMA and MULTI because the parser no longer says what they hold "
                        "(use pragma_table_info(...), DESCRIBE or SHOW for a PRAGMA, and an "
                        "explicit IN list for a PIVOT)",
                    )
                    emit_error(err, fmt)
                    raise SystemExit(err.exit_code)
                reach = _refused_lance_reach(con, sql)
                if reach is not None:
                    err = ClassifiedError(
                        kind="sandbox_refused",
                        exit_code=EXIT_CODES["sandbox_refused"],
                        message=f"the query sandbox does not run a statement that {reach}",
                        hint=_LANCE_REACH_HINT,
                    )
                    emit_error(err, fmt)
                    raise SystemExit(err.exit_code)
                if reads_text_index and lake_reader is not None:
                    warn_if_behind(con, "query")
                cursor = con.execute(sql)
            except REGISTRATION_ERRORS as exc:
                err = _per_session_memory_hint(classify_registration_error(exc), exc, lake_reader)
                emit_error(err, fmt)
                raise SystemExit(err.exit_code) from exc
            try:
                emit_cursor(cursor, fmt, caps)
            except REGISTRATION_ERRORS as exc:
                err = _per_session_memory_hint(classify_registration_error(exc), exc, lake_reader)
                emit_error(err, fmt)
                raise SystemExit(err.exit_code) from exc
            # The rows are printed; without a lake they can be short by a session.
            fail_if_sessions_refused("query", sources.unstaged_session_ids, fmt)
        finally:
            con.close()


#: The hint a query that ran out of memory on the per-session path carries.
PER_SESSION_MEMORY_HINT = (
    "this query read the per-session files because no usable lake holds the corpus, "
    "and that path holds the rows of every session it stages in memory; the lake answers "
    "it in bounded memory: run `atif-sql lake rebuild` (or `atif-sql materialize`), or raise "
    f"{QUERY_MEMORY_LIMIT_ENV}"
)


def _per_session_memory_hint(
    err: ClassifiedError, exc: Exception, lake_reader: object | None
) -> ClassifiedError:
    """Point an out-of-memory error on the per-session path at the lake.

    The per-session path loads the rows of every session it stages into the
    connection, so a large corpus can exceed the query cap where the lake,
    reading typed parquet, doesn't.
    """
    import dataclasses

    import duckdb

    if lake_reader is not None or not isinstance(exc, duckdb.OutOfMemoryException):
        return err
    return dataclasses.replace(err, hint=PER_SESSION_MEMORY_HINT)


def _embedding_stores(
    lake_reader: Any, embed_settings: EmbedSettings | None, command: str
) -> list[Path] | None:
    """Every lake corpus's embeddings store, for a connection scoped to all corpora.

    ``None`` (bind the selected corpus's store, as before) unless the lake
    reader spans every corpus and the stores follow the per-corpus layout;
    ``ATIF_SQL_LANCE_URI`` names one store for all of them, so there is
    nothing to join.

    One read uses one provider and variant, so a corpus whose vectors were
    written by another is left out. That is never silent: one warning names
    the corpora read and each one left out, with what its store holds and
    the variable that would read it.
    """
    if (
        embed_settings is None
        or lake_reader is None
        or lake_reader.corpus is not None
        or embed_settings.lance_uri is not None
    ):
        return None
    from loguru import logger

    from atif_duck.infrastructure.lake import LakeLayout, registered_corpora
    from atif_duck.infrastructure.lake_settings import LakeSettings
    from atif_embed.infrastructure.settings import store_holds_vectors

    corpora = registered_corpora(LakeLayout(LakeSettings().lake_root))
    stores: list[Path] = []
    read: list[str] = []
    left_out: list[str] = []
    for name in sorted(corpora):
        store = embed_settings.resolve_lance_uri(corpora[name].root)
        stores.append(store)
        if store_holds_vectors(store):
            read.append(name)
            continue
        others = embed_settings.stores_with_vectors(corpora[name].root)
        left_out.append(
            f"{name} ({_other_store_note(others[0])})" if others else f"{name} (nothing embedded)"
        )
    if left_out:
        using = embed_settings.embed_provider
        if using == "gemma":
            using = f"gemma ({embed_settings.gemma_variant})"
        logger.warning(
            "{} --all-corpora reads embeddings with the {} provider: read {}; left out {}",
            command,
            using,
            ", ".join(read) or "no corpus",
            "; ".join(left_out),
        )
    return stores or None


def _bound_stores(lake_reader: Any, binding: _VectorBinding, command: str) -> list[Path] | None:
    """The stores ``query`` binds in place of ``binding.store``, or ``None`` to bind that one.

    Every lake corpus's store under ``--all-corpora`` (:func:`_embedding_stores`).
    An empty list when the binding has no store, which binds
    ``message_embeddings`` empty: the corpus holds several paid providers'
    stores and nothing names one. One warning says so, because a vector
    query then finds nothing however much is embedded.
    """
    if binding.settings is None and binding.store is None:
        from loguru import logger

        logger.warning("{} binds no embeddings store: {}", command, binding.undecided)
        return []
    return _embedding_stores(lake_reader, binding.settings, command)


def _other_store_note(store: str) -> str:
    """Why a corpus is left out of an ``--all-corpora`` read, and the variable that reads it.

    ``store`` is the key of the store the corpus does hold vectors in (a key
    of atif-embed's ``STORE_DIRNAME``). The note comes from that store's
    provider row, so a provider added to the table has one: whose vectors
    they are, the setting that reads them, and, for a paid provider, what a
    search that embeds its query then costs and where.
    """
    from atif_embed.domain.provider_table import PROVIDERS, STORE_PROVIDER

    spec = PROVIDERS[STORE_PROVIDER[store]]
    if not spec.paid:
        variant = "q4" if store.endswith("-q4") else "fp32"
        return (
            f"its vectors are the local model's {variant} variant; "
            f"ATIF_SQL_EMBED_PROVIDER={spec.name} with ATIF_SQL_GEMMA_VARIANT={variant} reads it"
        )
    return (
        f"its vectors are {spec.label}'s; ATIF_SQL_EMBED_PROVIDER={spec.name} reads it, and each "
        f"search in a mode that embeds its query then pays for one embedding on {spec.host}"
    )


def _attach_query_lake(
    con: Any, corpus_root: Path, *, all_corpora: bool, fmt: OutputFormat, command: str = "query"
) -> Any:
    """Attach the lake for ``query``, or warn once and return ``None`` for the per-session path.

    The per-session path stages every session it reads from its stored
    document before the first row comes back, so the warning says what makes
    that fast.

    With ``all_corpora`` there is no per-session equivalent, so an unusable
    lake exits 78 instead. A corpus whose last pass left sessions pending
    for the lake still reads the lake, after a warning naming how many.
    """
    from loguru import logger

    from atif_corpus.application.materialize import read_sink_pending
    from atif_corpus.domain.layout import CorpusLayout
    from atif_duck.infrastructure.lake import LakeLayout, LakeReader, attach_lake_for_query
    from atif_duck.infrastructure.lake_settings import LakeSettings

    attached = attach_lake_for_query(
        con,
        LakeLayout(LakeSettings().lake_root),
        corpus_root=corpus_root,
        all_corpora=all_corpora,
    )
    if not isinstance(attached, LakeReader):
        if all_corpora:
            err = ClassifiedError(
                kind="lake_unavailable",
                exit_code=EXIT_CODES["lake_unavailable"],
                message=f"--all-corpora needs the lake: {attached.reason}",
                hint="run `atif-sql lake rebuild`",
            )
            emit_error(err, fmt)
            raise SystemExit(err.exit_code)
        logger.warning(
            "{}: {}; reading each session from its stored document instead, which a lake "
            "makes fast",
            command,
            attached.reason,
        )
        return None
    if attached.corpus is not None:
        pending = read_sink_pending(CorpusLayout(corpus_root=corpus_root).sink_pending_path)
        if pending:
            logger.warning(
                "{}: {} session(s) of this corpus are pending a lake write; "
                "their rows show the previous materialize until the next pass lands",
                command,
                len(pending),
            )
    return attached


def _named_corpus_root(
    selected: Path, corpus: str | None, *, explicit: bool, fmt: OutputFormat
) -> Path:
    """The root of the corpus named ``corpus``: the selected one, or one the lake holds.

    A step reference names its corpus by directory name. When that is the
    selected corpus (the default, ``--agent`` or ``--corpus-root``) nothing
    else is read. Otherwise the lake's own list of corpora maps the name to
    a root, unless a flag picked the corpus: then the two disagree and the
    caller has to say which one it means.
    """
    if corpus is None or selected.name == corpus:
        return selected
    held: dict[str, LakeCorpus] = {}
    if not explicit:
        from atif_duck.infrastructure.lake import LakeLayout, registered_corpora
        from atif_duck.infrastructure.lake_settings import LakeSettings

        held = registered_corpora(LakeLayout(LakeSettings().lake_root))
        if corpus in held:
            return held[corpus].root
    err = ClassifiedError(
        kind="invalid_input",
        exit_code=EXIT_CODES["invalid_input"],
        message=f"the reference names corpus {corpus!r}, and the selected corpus is "
        f"{selected.name!r}"
        + ("" if explicit else f" (the lake holds: {', '.join(sorted(held)) or 'none'})"),
        hint="point --corpus-root or --agent at the corpus the reference names, or drop the "
        "flag that selects another one",
    )
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


#: How many session ids a refused-sessions error lists.
_LISTED_REFUSED = 5


def fail_if_sessions_refused(command: str, refused: Sequence[str], fmt: OutputFormat) -> None:
    """Say which stored sessions a read without the lake left out, and exit as the lake does for them.

    Without a lake a command stages each session from its stored document.
    One whose document cannot be staged is in no relation of the connection,
    so a count is short by it and a read of it finds nothing. ``lake rebuild``
    names such a session and exits ``sessions_refused``; so does a command
    that read the per-session files, after it has printed what it could
    read. Returns when ``refused`` is empty.
    """
    if not refused:
        return
    listed = ", ".join(refused[:_LISTED_REFUSED])
    more = len(refused) - _LISTED_REFUSED
    err = ClassifiedError(
        kind="sessions_refused",
        exit_code=EXIT_CODES["sessions_refused"],
        message=(
            f"{command} read the per-session files, and {len(refused)} stored session(s) "
            f"could not be read and are in no row of the result: {listed}"
            + (f", and {more} more" if more > 0 else "")
        ),
        hint="each one's reason is in a WARNING line on standard error; `atif-sql lake "
        "rebuild` lists them too, and `atif-sql materialize --force` converts a session "
        "again from its source",
    )
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


@dataclass(frozen=True, slots=True)
class RegisteredConnection:
    """A DuckDB connection with the catalog registered, and the corpus it reads."""

    con: Any
    #: The corpus the views are scoped to (``sessions.corpus`` on every row),
    #: or ``None`` when they span every corpus the lake holds.
    corpus: str | None
    #: Whether the views read the lake (``False``: the per-session artifacts).
    from_lake: bool = False
    #: The stored sessions the connection could not stage and holds no row of.
    #: Empty over a lake. The command hands them to
    #: :func:`fail_if_sessions_refused` once it has printed its output.
    refused_session_ids: tuple[str, ...] = ()


def _stage_workers() -> int:
    """How many processes stage a corpus's sessions for a command that reads no lake."""
    from atif_duck.infrastructure.lake_settings import LakeSettings

    return LakeSettings().lake_stage_workers


def _author_prefix_rules() -> tuple[tuple[str, str], ...]:
    """The installation's own author rules (``ATIF_SQL_AUTHOR_PREFIX_RULES``), for a registration."""
    from atif_duck.infrastructure.lake_settings import LakeSettings

    return LakeSettings().author_prefix_rules


def _sessions_named(corpus_root: Path, session: str | None) -> list[str] | None:
    """The session directories whose name starts with ``session``; ``None`` for the whole corpus."""
    if session is None:
        return None
    sessions_dir = corpus_root / "sessions"
    if not sessions_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in sessions_dir.iterdir()
        if entry.is_dir() and entry.name.startswith(session)
    )


@contextmanager
def registered_connection(
    command: str,
    *,
    agent: str | None,
    corpus_root: Path | None,
    all_corpora: bool,
    lake: bool,
    fmt: OutputFormat,
    vss: bool = False,
    corpus: str | None = None,
    text_index: bool = False,
    session: str | None = None,
) -> Generator[RegisteredConnection]:
    """Open a sized connection over the corpus for a command that runs its own SQL.

    What ``query`` does before it runs a statement, minus what only caller
    SQL needs: the connection is sized to the host and spills into a private
    directory, extension auto-install is off, the lake is attached when it
    holds the corpus (else the per-session artifacts, after ``query``'s
    one-line warning), and the catalog is registered. The sandbox grants are
    skipped: the caller's statements are constants with bound parameters.

    ``vss`` binds the embeddings surface too. Off by default: a command that
    never reads ``message_embeddings`` shouldn't load the lance extension or
    fail on a store another provider wrote.

    ``corpus`` selects one corpus by name, which is how a step reference
    names it (:func:`_named_corpus_root`); it can't be combined with
    ``all_corpora``.

    ``text_index`` binds ``search_text`` over the lake's text index. Off by
    default for the same reason as ``vss``: it loads the lance extension.

    ``session`` is the one session the command reads, as the caller was given
    it (an id or a prefix of one). Without a lake the catalog is then bound
    over the sessions whose id starts with it and no other, so a command that
    names its session doesn't stage the corpus to read it.

    Every failure before the connection is handed over exits with its
    classified code; errors raised by the caller's own statements pass
    through for the caller to classify. The codes: 64 for
    ``--all-corpora`` with ``--no-lake`` or a malformed resource override, 77
    as root, 78 for ``--all-corpora`` without a usable lake, and the
    registration codes ``query`` uses.

    Without a lake, a stored session whose document cannot be staged is in no
    relation of the connection. That is never silent. A command that named
    its session exits 65 ``sessions_refused`` here, before anything is
    printed. Any other command gets the ids on the connection it is handed
    and passes them to :func:`fail_if_sessions_refused` after its output.
    """
    _refuse_root(command, fmt)
    if all_corpora and not lake:
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message="--all-corpora reads the lake, and --no-lake turns it off",
            hint="drop one of the two flags",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code)
    try:
        resources = _query_resources()
    except ValueError as exc:
        err = ClassifiedError(
            kind="invalid_input",
            exit_code=EXIT_CODES["invalid_input"],
            message=str(exc),
            hint=f"{QUERY_MEMORY_LIMIT_ENV} takes a size such as 6GB or 512MiB; "
            f"{QUERY_THREADS_ENV} takes a positive integer",
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc

    import duckdb

    from atif_cli.duck_errors import REGISTRATION_ERRORS, classify_registration_error
    from atif_cli.text_index import text_index_layout
    from atif_duck.infrastructure.registry import register

    text = text_index_layout() if text_index else None
    settings = _corpus_settings(None, corpus_root, agent)
    root = _named_corpus_root(
        settings.corpus_root,
        corpus,
        explicit=corpus_root is not None or agent is not None,
        fmt=fmt,
    )
    with _private_spill_dir() as spill_dir:
        con = duckdb.connect()
        try:
            lake_reader = None
            try:
                _configure_query_resources(con, resources, spill_dir)
                lake_reader = (
                    _attach_query_lake(con, root, all_corpora=all_corpora, fmt=fmt, command=command)
                    if lake
                    else None
                )
                staged = None if lake_reader is not None else _sessions_named(root, session)
                if vss:
                    binding = _vector_binding(fmt, root, all_corpora=all_corpora)
                    sources = register(
                        con,
                        root,
                        lance_uri=binding.store,
                        expected_model=binding.model,
                        expected_dim=binding.dim,
                        lake=lake_reader,
                        lance_uris=_bound_stores(lake_reader, binding, command),
                        text_index=text,
                        session_ids=staged,
                        stage_workers=_stage_workers(),
                        stage_worker_setup=worker_log_setup,
                        stage_dir=spill_dir / "stage",
                        author_prefix_rules=_author_prefix_rules(),
                    )
                else:
                    sources = register(
                        con,
                        root,
                        skip_vss=True,
                        lake=lake_reader,
                        text_index=text,
                        session_ids=staged,
                        stage_workers=_stage_workers(),
                        stage_worker_setup=worker_log_setup,
                        stage_dir=spill_dir / "stage",
                        author_prefix_rules=_author_prefix_rules(),
                    )
            except REGISTRATION_ERRORS as exc:
                err = _per_session_memory_hint(classify_registration_error(exc), exc, lake_reader)
                emit_error(err, fmt)
                raise SystemExit(err.exit_code) from exc
            refused = sources.unstaged_session_ids
            if session is not None:
                # The session the command was asked for is one of them: there is
                # nothing to print, and "no such session" would be untrue.
                fail_if_sessions_refused(command, refused, fmt)
            yield RegisteredConnection(
                con=con,
                corpus=None if all_corpora else root.name,
                from_lake=lake_reader is not None,
                refused_session_ids=refused,
            )
        finally:
            con.close()


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------


@app.command
def analyze(
    *,
    since_days: int | None = 30,
    limit: int | None = None,
    max_sessions: Annotated[int | None, cyclopts.Parameter(name="--max-sessions")] = None,
    max_cost_usd: Annotated[float | None, cyclopts.Parameter(name="--max-cost-usd")] = None,
    # `negative=""`: the flag's own name starts with `--no-`, and cyclopts would
    # otherwise add `--no-no-dry-run` as its negative.
    no_dry_run: Annotated[bool, cyclopts.Parameter(name="--no-dry-run", negative="")] = False,
    llm_only: bool = False,
    skip_classify: bool = False,
    skip_conflicts: bool = False,
    skip_friction: bool = False,
    skip_perceived: bool = False,
    narrate: Annotated[bool, cyclopts.Parameter(name="--narrate", negative="")] = False,
    review: Annotated[bool, cyclopts.Parameter(name="--review", negative="")] = False,
    corpus_root: Path | None = None,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Run the LLM analytics pipelines: classify, conflicts, friction, perceived, and narrate and review on request.

    A dry run unless ``--no-dry-run`` is given: it prints each stage's plan and
    a cost estimate, and calls no model. With ``--no-dry-run`` the stages call
    language models on the model host ``ATIF_SQL_LLM_HOST`` names, with the
    credential that host reads from your environment, and the account behind
    that credential is billed. A real run stops at 50 sessions per stage and at
    25 USD unless ``--max-sessions`` and ``--max-cost-usd`` (or their settings)
    say otherwise, and a run the dollar ceiling stopped reports
    ``budget_exhausted`` in its summary.

    ## The model host

    ``ATIF_SQL_LLM_HOST`` names who receives the calls of a real run and bills
    them:

    - ``bedrock`` (the default): Amazon Bedrock, with the AWS credentials in
      your environment or a Bedrock API key in ``AWS_BEARER_TOKEN_BEDROCK``.
      It serves the OpenAI and the Anthropic models.
    - ``openai``: the OpenAI API, with ``OPENAI_API_KEY``.
    - ``anthropic``: the Anthropic API, with ``ANTHROPIC_API_KEY``.
    - ``google``: the Gemini API, with ``GOOGLE_API_KEY`` or
      ``GEMINI_API_KEY``.

    Each stage calls a model of one size class, ``small``, ``medium``,
    ``large`` or ``xlarge`` (``ATIF_SQL_LLM_SIZE_<STAGE>``), unless
    ``ATIF_SQL_LLM_MODEL_<STAGE>`` names a model, as ``name`` or as
    ``host:name`` to send that one stage to another host. The summary's
    ``models`` lists the host and the model of every stage of the run, and each
    stage's dry-run plan carries its ``host`` beside its ``model``.

    A real run first checks that every host its stages call has a credential.
    A host without one stops the run with exit 78 before a session is read or
    a model is called, and the error names the host and the variable to set. A
    dry run makes no such check, since it calls nothing. ``atif-sql status``
    reports the same readiness.

    ``--skip-<stage>`` leaves one of the four default stages out, and
    ``--narrate`` and ``--review`` add the two stages that are off by default.
    The results land under the corpus's ``analytics/`` directory, where the
    analytics views read them (``atif-sql schema`` marks those views ``requires:
    analytics``). ``user_steps``, ``human_turns`` and ``session_outcomes`` are
    plain views and need no run.

    Session data comes from the lake when it holds the corpus (a session whose
    lake rows are not its current artifacts is read from its files), and from
    the per-session files otherwise, after one warning. The summary's
    ``session_source`` says which.

    ``analyze`` takes no ``--agent``: to analyze the Codex corpus, set
    ``ATIF_SQL_AGENT=codex`` or pass ``--corpus-root``.

    ## Exit codes

    - 0: the run, or the dry run, finished; the summary on stdout says what each
      stage did
    - 64 ``invalid_input``: a setting names a host, a model family or a model
      that does not exist, or one the selected host does not serve
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``
    - 78 ``host_not_ready``: with ``--no-dry-run``, a model host has no
      credential, which is checked before anything is called, or a host
      answered the run with a named misconfiguration (a refused key or
      permission, a model it does not have, a feature it does not support, a
      used-up quota). In the second case the rows finished before it are
      kept, and no later stage runs. A request rejected for any other reason
      is its one session's: the session is queued for retry and the run
      carries on

    Parameters
    ----------
    since_days
        Only sessions whose last step is within this many days.
    limit
        The most sessions each stage takes, newest first.
    max_sessions
        The session ceiling for each stage in one run, newest first. Default:
        ``ATIF_SQL_LLM_MAX_SESSIONS_PER_RUN``, else 50.
    max_cost_usd
        The dollar ceiling for one run across all stages, checked against what
        the run has spent so far. Default:
        ``ATIF_SQL_LLM_MAX_COST_USD_PER_RUN``, else 25.0. When it is crossed,
        the remaining work stops cleanly and the summary flags
        ``budget_exhausted``.
    no_dry_run
        Run the stages for real. This calls paid models on the model host;
        without it nothing is spent.
    llm_only
        Accepted and ignored: every stage is an LLM stage. It stays so that
        existing crontab lines and scripts still parse.
    skip_classify
        Leave the classify stage out.
    skip_conflicts
        Leave the conflicts stage out.
    skip_friction
        Leave the friction stage out.
    skip_perceived
        Leave the perceived stage out.
    narrate
        Also run the narrate stage: a plain-language account of each window of
        every session (``session_narration``) and a story per session
        (``session_stories``). It reads every session, one-shot jobs and audits
        included, and makes one model call per window, so it is off unless asked
        for.
    review
        Also run the review stage, after narrate: read each session's
        narrations, open the steps of the windows worth a closer look, and store
        where the agent fell short as expected-versus-actual findings
        (``session_findings``) whose quotes are checked against the steps they
        cite, plus one record per reviewed session (``session_reviews``). It
        reads every session kind but turn audits and needs the session narrated,
        so pass it with ``--narrate`` or after a narrate run. Off unless asked
        for.
    corpus_root
        The corpus directory, in place of the default: ``ATIF_SQL_CORPUS_ROOT``,
        else the corpus of the agent ``ATIF_SQL_AGENT`` names.
    lake
        Read session data from the lake (the default). ``--no-lake`` reads the
        per-session files.
    fmt
        The summary is one JSON document in every format. The flag sets how an
        error is printed: a line under ``table``, or under ``auto`` on a
        terminal, and JSON otherwise.
    """
    _refuse_root("analyze", fmt)
    # A no-op since the structural stages were cut (2026-09-27): every stage is an LLM stage.
    del llm_only

    from atif_analytics.application.analyze import (
        ProviderMisconfigured,
        analyze_models,
        run_analyze,
        selected_stages,
    )
    from atif_analytics.infrastructure.settings import AnalyticsSettings

    settings = AnalyticsSettings()
    if corpus_root is None:
        # Reuse the corpus-root resolution the other commands share so
        # ATIF_SQL_SOURCE_ROOT/-CORPUS_ROOT behave identically here.
        settings = settings.model_copy(
            update={"corpus_root": _corpus_settings(None, None).corpus_root}
        )
    else:
        settings = settings.model_copy(update={"corpus_root": corpus_root})
    # Budget ceilings: explicit flags beat env/defaults so the crontab line
    # carries the spend cap visibly (CONTRACT-V2 §Cost guards).
    if max_sessions is not None:
        settings = settings.model_copy(update={"llm_max_sessions_per_run": max_sessions})
    if max_cost_usd is not None:
        settings = settings.model_copy(update={"llm_max_cost_usd_per_run": max_cost_usd})

    stages = selected_stages(
        skip_classify=skip_classify,
        skip_conflicts=skip_conflicts,
        skip_friction=skip_friction,
        skip_perceived=skip_perceived,
        narrate=narrate,
        review=review,
    )
    if no_dry_run:
        # Before the lake is opened or a session is read: a host with no
        # credential would fail every call of its stages.
        _require_ready_hosts(settings, stages, fmt)

    source = _analyze_source(settings.corpus_root, lake=lake)
    try:
        summary = run_analyze(
            settings,
            since_days=since_days,
            limit=limit,
            dry_run=not no_dry_run,
            skip_classify=skip_classify,
            skip_conflicts=skip_conflicts,
            skip_friction=skip_friction,
            skip_perceived=skip_perceived,
            narrate=narrate,
            review=review,
            source=source,
        )
    except ProviderMisconfigured as exc:
        # A named misconfiguration (a refused key, a model the host does not
        # have, a used-up quota): no retry of this run can succeed, so it
        # exits as the missing credential does. The message is the adapter's
        # one line, which carries no credential value.
        err = ClassifiedError(
            kind="host_not_ready",
            exit_code=EXIT_CODES["host_not_ready"],
            message=f"the {exc.host} model host ended the run: {exc}",
            hint=exc.hint or None,
        )
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc
    finally:
        source.close()
    if hasattr(source, "from_files"):
        # The lake's source: how many sessions it staged from their files
        # instead, and whether a lake read failed mid-run.
        summary["sessions_read_from_files"] = len(source.from_files)
        summary["lake_read_failed"] = source.failed
    # Who receives each stage's calls, and which model: a dry run's reader sees
    # what a real run would bill, and a real run's record says who was billed.
    summary["models"] = analyze_models(settings, stages)
    emit_json(summary, fmt)


def _require_ready_hosts(settings: Any, stages: tuple[str, ...], fmt: OutputFormat) -> None:
    """Exit 78 unless a credential is confirmed for every model host ``stages`` call.

    The check is the full one. It reads the environment and, for Amazon
    Bedrock, asks the AWS SDK's credential chain, which can run a profile's
    credential helper and call AWS's token and metadata services. It calls no
    model, and the error names variables and never a value.

    "Not ready" has more than one cause, and the message says only what the
    report holds. A report that lists unset variables has no key in any of
    them. One that lists none says what is wrong in its hint: a key variable
    set to a value with whitespace at an end, which no HTTP client would
    send, or a check that was not made. For Amazon Bedrock the chain can come
    back empty because nothing is configured or because it stopped on an
    error, a passing one included (a token service that timed out), and only
    the hint tells which, by the class of the error. A run refused for a
    passing error is refused all the same: nothing was confirmed, and the
    next run asks again.

    Beyond that, presence is all the check can know: a key the host refuses
    surfaces from the first call as the same exit code.
    """
    from atif_analytics.application.analyze import check_analyze_hosts

    not_ready = [host for host in check_analyze_hosts(settings, stages) if not host.ready]
    if not not_ready:
        return
    lacking = "; ".join(f"{host.host} ({_credential_gap(host)})" for host in not_ready)
    # A host whose gap is its hint has said it already.
    advice = [f"for {host.host}, {host.hint}" for host in not_ready if host.missing]
    preview = (
        "A bare `atif-sql analyze` previews the run at no cost, and ATIF_SQL_LLM_HOST "
        "selects another host"
    )
    err = ClassifiedError(
        kind="host_not_ready",
        exit_code=EXIT_CODES["host_not_ready"],
        message=f"no credential could be confirmed for a model host this run calls: {lacking}. "
        "Nothing was read and no model was called",
        hint=f"{'; '.join(advice)}. {preview}" if advice else preview,
    )
    emit_error(err, fmt)
    raise SystemExit(err.exit_code)


def _credential_gap(host: Any) -> str:
    """Why no credential was confirmed for a host, in the words its report supports.

    ``host`` is one entry of ``check_analyze_hosts`` that is not ready.

    - No variable listed as missing: the hint is the whole account (a key
      variable that holds whitespace at an end, or a check that was not
      made), so the hint is the gap. "X is not set" is never built from an
      empty list.
    - Amazon Bedrock with its variable unset: the AWS credential chain was
      asked and gave no credentials. That is true whether it found none or
      stopped on an error, and the hint, which the caller prints beside the
      message, names the error's class and the ways to supply a credential.
      The gap does not say a variable is missing, because for a chain that
      stopped on a passing error none is.
    - A vendor's API: its key variables are unset, and nothing else could
      serve, so the gap names them.
    """
    if not host.missing:
        return str(host.hint)
    if host.host == "bedrock":
        return "the AWS credential chain gave no credentials"
    return f"{' or '.join(host.missing)} is not set"


def _analyze_source(corpus_root: Path, *, lake: bool) -> Any:
    """The session source ``analyze`` reads ``corpus_root`` through.

    The lake's when ``lake`` is set and the lake holds the corpus. Otherwise
    (``--no-lake``, or after a warning that says why the lake cannot serve
    it) the one that stages each session from its stored document. Both read
    through atif-duck: atif-analytics parses no stored document itself.
    """
    from loguru import logger

    from atif_cli.lake_sessions import LakeSessionSource, StagedSessionSource
    from atif_duck.infrastructure.lake import LakeLayout
    from atif_duck.infrastructure.lake_settings import LakeSettings

    lake_settings = LakeSettings()
    if lake:
        opened = LakeSessionSource.open(
            LakeLayout(lake_settings.lake_root),
            corpus_root,
            memory_limit_bytes=query_memory_limit_bytes(),
            stage_workers=lake_settings.lake_stage_workers,
            stage_worker_setup=worker_log_setup,
            author_rules=lake_settings.author_prefix_rules,
        )
        if isinstance(opened, LakeSessionSource):
            return opened
        logger.warning(
            "analyze: {}; reading each session from its stored document instead", opened.reason
        )
    return StagedSessionSource.open(
        corpus_root,
        memory_limit_bytes=query_memory_limit_bytes(),
        stage_workers=lake_settings.lake_stage_workers,
        stage_worker_setup=worker_log_setup,
        author_rules=lake_settings.author_prefix_rules,
    )


# ---------------------------------------------------------------------------
# embed
# ---------------------------------------------------------------------------


def _install_lance_extension(fmt: OutputFormat, *, quiet: bool = False) -> None:
    """``INSTALL lance; LOAD lance`` on a throwaway connection.

    A download, and no model call, so it lives behind ``embed``.
    With ``quiet`` (a real embed run) a failure is a warning rather than an
    exit: the backfill itself still runs, and ``status`` will keep saying
    the extension is missing until a later attempt succeeds. Without
    ``quiet`` (``--install-extension``) the result is emitted as JSON and a
    failure exits 70.
    """
    import duckdb

    from atif_cli.duck_errors import classify_duckdb_error
    from atif_duck.infrastructure.registry import install_lance_extension

    con = duckdb.connect()
    try:
        try:
            install_path = install_lance_extension(con)
        except duckdb.Error as exc:
            if quiet:
                from loguru import logger

                logger.warning(
                    "Could not install the lance DuckDB extension ({}); the embeddings store "
                    "can't be written or searched until `atif-sql embed --install-extension` "
                    "succeeds",
                    str(exc).splitlines()[0],
                )
                return
            err = classify_duckdb_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc
    finally:
        con.close()
    if not quiet:
        emit_json({"extension": "lance", "installed": True, "install_path": install_path}, fmt)


@app.command
def embed(
    *,
    limit: int | None = None,
    all_steps: Annotated[bool, cyclopts.Parameter(name="--all")] = False,
    dry_run: bool | None = None,
    install_extension: Annotated[bool, cyclopts.Parameter(name="--install-extension")] = False,
    prune_orphans: Annotated[bool, cyclopts.Parameter(name="--prune-orphans")] = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    corpus_root: Path | None = None,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Embed step messages so that ``search`` can rank them by meaning.

    Every step message of 32 characters or more, on the main chain or in a
    subagent, gets one vector, appended to a Lance store inside the corpus
    directory. ``search`` and the ``semantic_search`` macro read that store. A
    step already in the store is not embedded again.

    ## Cost

    Free under the ``gemma`` provider, which runs EmbeddingGemma 2 on this
    machine. It needs the ``local`` extra (``uv tool install
    'atif-sql[local]'``), and its first run downloads the model into
    ``~/.atif-sql/models``: 207 MB for the ``q4`` variant, 1,117 MB for
    ``fp32``.

    Paid under each of the other providers. Each step embedded is sent to a
    hosted model, and the account behind the credential is billed:

    - ``cohere``: Cohere Embed v4 on Amazon Bedrock
      (``global.cohere.embed-v4:0``), with the AWS credentials in your
      environment.
    - ``openai``: ``text-embedding-3-large`` on the OpenAI API, with
      ``OPENAI_API_KEY``.
    - ``google``: ``gemini-embedding-2`` on the Gemini API, with
      ``GOOGLE_API_KEY`` or ``GEMINI_API_KEY``.
    - ``cohere-api``: ``embed-v5.0-pro`` on the Cohere API, with
      ``CO_API_KEY``. It needs the ``cohere`` extra (``uv tool install
      'atif-sql[cohere]'``).

    ``ATIF_SQL_EMBED_PROVIDER`` names the provider. When it is unset, a corpus
    that already holds one paid provider's store keeps that provider and a
    corpus with no store gets ``gemma``, so a run is paid only where a store
    or the variable says so. An API key in the environment selects nothing. On
    a corpus that holds stores from two or more paid providers a run, dry or
    real, exits 78 until the variable names one. ``--dry-run`` needs no scope, spends nothing and
    prints the plan, the provider included. A real run needs an explicit
    scope, ``--limit N`` or ``--all``: a bare ``atif-sql embed`` exits 64, so a
    mistyped command can't start a full backfill.

    ## Stores

    Each provider writes a directory of its own under the corpus root, so
    switching providers never mixes two models' vectors: ``embeddings_lance``
    for ``cohere``, ``embeddings_lance_openai`` for ``openai``,
    ``embeddings_lance_google`` for ``google`` and
    ``embeddings_lance_cohere_api`` for ``cohere-api``. ``gemma`` writes
    ``embeddings_lance_gemma_q4`` under its ``q4`` variant and
    ``embeddings_lance_gemma`` under ``fp32``, whose vectors are not
    interchangeable. ``ATIF_SQL_GEMMA_VARIANT`` names the variant. When it
    is unset, a corpus that already holds the ``fp32`` store keeps ``fp32``
    and every other corpus gets ``q4``. Each store is stamped with its model
    and width, and ``search`` reads the store of the provider selected when
    it runs. ``embed`` takes no ``--agent``: for the Codex corpus, set
    ``ATIF_SQL_AGENT=codex`` or pass ``--corpus-root``.

    ## Which steps are read

    When the lake at ``ATIF_SQL_LAKE_ROOT`` holds this corpus, the steps to
    embed come from its ``steps`` table, and only the rows changed since the
    last complete run: the lake snapshot that run reached is kept in
    ``lake_watermark.json`` inside the store directory. A run cut short by
    ``--limit``, or one where any row failed to embed, leaves the watermark
    where it was. Without a usable lake, or with ``--no-lake``, the steps come
    from the per-session files. The dry-run plan's ``discovery`` says which path
    ran: ``corpus``, ``lake-full``, ``lake-incremental`` or ``lake-unchanged``.

    ## Orphans

    ``--prune-orphans`` counts the stored rows whose uuid is no step's primary
    uuid in the lake (sessions deleted before the corpus kept them, and steps
    that were keyed again). It is a dry run unless ``--no-dry-run`` is given
    too, and it never calls a model. It needs the lake, and it refuses to delete
    while any session of the corpus is waiting for a lake write, since those
    sessions' rows would look orphaned (exit 78 for both). Output: ``{pipeline,
    lake_snapshot, stored, lake_keys, orphans, deleted, dry_run,
    pending_sessions}``.

    ## The lance extension

    The store is written and read through DuckDB's lance extension, a 93 MB
    download from the extension repository that takes 317 MB on disk on Linux
    x86_64 (both vary by platform). ``query`` and ``search`` never
    install it. A real run here installs it first, and ``--install-extension``
    installs it and exits without calling a model or touching the store (output
    ``{"extension": "lance", "installed": true, "install_path": ...}``). A dry
    run never installs it, so a dry run over an existing store without the
    extension exits 78 and names ``--install-extension``. ``atif-sql status``
    reports whether it is present.

    ## Output

    A dry run prints the plan: ``{pipeline, discovery, candidates, batches,
    batch_size, concurrency, provider, model, dim, store, limit, dry_run}``. A
    real run prints ``{"pipeline": "embed", "rows_processed": N, "dry_run":
    false}``.

    ## Exit codes

    - 0: success
    - 64 ``invalid_input``: a real run with neither ``--limit`` nor ``--all``,
      or an embedding setting the provider can't take
    - 70 ``runtime_error``: a failure of the embedding provider, DuckDB or
      Lance that a later run may not meet (a hosted provider that is
      unreachable or out of quota, say); safe to retry
    - 78 ``terminal_state``: the store or its configuration needs an operator,
      so a retry can't succeed. A provider without its extra (``local`` for
      ``gemma``, ``cohere`` for ``cohere-api``) and a hosted provider whose
      API key is not set are two: the run stops before it downloads or writes
      anything, and the hint gives the install or the variable to set, and the
      other providers. A key or a model the provider refuses is a third, met
      on the first request
    - 78 ``lake_unavailable``: ``--prune-orphans`` without a usable lake, or a
      real prune while sessions wait for a lake write

    Parameters
    ----------
    limit
        The most steps to embed this run.
    all_steps
        Embed every step not yet in the store: the full backfill.
    dry_run
        Print the plan and embed nothing. With ``--prune-orphans``,
        ``--no-dry-run`` is what deletes.
    install_extension
        Install DuckDB's lance extension and exit. No model is called.
    prune_orphans
        Count the stored rows no lake step names and, with ``--no-dry-run``,
        delete them.
    lake
        Read the steps to embed from the lake when it holds the corpus (the
        default). ``--no-lake`` reads the per-session files.
    corpus_root
        The corpus directory, in place of the default: ``ATIF_SQL_CORPUS_ROOT``,
        else the corpus of the agent ``ATIF_SQL_AGENT`` names.
    fmt
        Every result is one JSON document in every format. The flag sets how an
        error is printed: a line under ``table``, or under ``auto`` on a
        terminal, and JSON otherwise.
    """
    if install_extension:
        _install_lance_extension(fmt)
        return
    if prune_orphans:
        _prune_orphans(corpus_root, dry_run=dry_run is not False, fmt=fmt)
        return

    import asyncio

    from atif_cli.embed_lake import lake_steps_port, staged_step_texts
    from atif_embed.application.embed import run_backfill
    from atif_embed.domain.errors import DomainError
    from atif_embed.infrastructure.corpus_text_rows import CorpusTextRows
    from atif_embed.infrastructure.providers import ensure_provider_installed

    dry_run = bool(dry_run)
    if not dry_run and limit is None and not all_steps:
        emit_error(
            ClassifiedError(
                kind="invalid_input",
                exit_code=EXIT_CODES["invalid_input"],
                message="a real embed run needs an explicit scope",
                hint="preview with --dry-run, then pass --limit N (bounded) or --all (full "
                f"backfill); {EMBED_COST}",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["invalid_input"])

    settings = _corpus_settings(None, corpus_root)
    embed_settings = _embed_settings(fmt, settings.corpus_root, install_extension=not dry_run)
    if not dry_run:
        # Before the lance extension's download: a machine without the local
        # provider's extra can't use what it would fetch.
        try:
            ensure_provider_installed(embed_settings)
        except DomainError as exc:
            err = _embed_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc
        _install_lance_extension(fmt, quiet=True)
    text_rows: Any = CorpusTextRows(staged_step_texts)
    if lake:
        from atif_embed.infrastructure.lake_text_rows import LAKE_WATERMARK_FILE, LakeTextRows

        text_rows = LakeTextRows(
            lake=lake_steps_port(),
            watermark_path=embed_settings.resolve_lance_uri(settings.corpus_root)
            / LAKE_WATERMARK_FILE,
            fallback=text_rows,
        )
    try:
        result = asyncio.run(
            run_backfill(
                corpus_root=settings.corpus_root,
                settings=embed_settings,
                text_rows=text_rows,
                limit=limit,
                dry_run=dry_run,
            )
        )
    except DomainError as exc:
        # Terminal vs transient decides the exit code: a terminal state
        # (provider mismatch, unhealable schema) needs an operator, and the
        # refresh lane suppresses retries on 78 instead of re-running an
        # identical failure every tick.
        err = _embed_error(exc)
        emit_error(err, fmt)
        raise SystemExit(err.exit_code) from exc
    if isinstance(result, dict):
        emit_json(result, fmt)
    else:
        emit_json({"pipeline": "embed", "rows_processed": result, "dry_run": False}, fmt)


def _prune_orphans(corpus_root: Path | None, *, dry_run: bool, fmt: OutputFormat) -> None:
    """``embed --prune-orphans``: count, and unless ``dry_run`` delete, the store's orphan rows."""
    from atif_cli.embed_lake import lake_steps_port
    from atif_corpus.application.materialize import read_sink_pending
    from atif_corpus.domain.layout import CorpusLayout
    from atif_embed.application.prune import prune_orphans
    from atif_embed.domain.errors import DomainError
    from atif_embed.infrastructure.lance_store import LanceVectorStore

    settings = _corpus_settings(None, corpus_root)
    embed_settings = _embed_settings(fmt, settings.corpus_root)
    lance_uri = embed_settings.resolve_lance_uri(settings.corpus_root)
    pending = read_sink_pending(CorpusLayout(corpus_root=settings.corpus_root).sink_pending_path)
    if pending and not dry_run:
        emit_error(
            ClassifiedError(
                kind="lake_unavailable",
                exit_code=EXIT_CODES["lake_unavailable"],
                message=f"{len(pending)} session(s) of this corpus are pending a lake write, "
                "so their stored rows would look orphaned",
                hint="let the next materialize pass land them, then prune again",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["lake_unavailable"])
    try:
        report = prune_orphans(
            settings.corpus_root,
            lake=lake_steps_port(),
            store=LanceVectorStore(
                lance_uri, dim=embed_settings.embedding_dim, install_extension=not dry_run
            ),
            dry_run=dry_run,
        )
    except DomainError as exc:
        # The store's own errors (a missing extension on a dry prune, a store
        # the extension can't open) get the same envelope as embed's.
        kind = "terminal_state" if exc.terminal else "runtime_error"
        emit_error(ClassifiedError(kind=kind, exit_code=EXIT_CODES[kind], message=str(exc)), fmt)
        raise SystemExit(EXIT_CODES[kind]) from exc
    if report is None:
        emit_error(
            ClassifiedError(
                kind="lake_unavailable",
                exit_code=EXIT_CODES["lake_unavailable"],
                message="--prune-orphans checks the store against the lake, and there is no "
                "usable lake for this corpus",
                hint="run `atif-sql lake rebuild`",
            ),
            fmt,
        )
        raise SystemExit(EXIT_CODES["lake_unavailable"])
    report["pending_sessions"] = len(pending)
    emit_json(report, fmt)


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------


# Two rankings and their fusion behind one command. `--mode lexical` (the
# default) is atif_cli.search_text: the `search_text` macro over the lake's
# text index, no model call. `--mode dense` is the body below: embed the query
# text with the selected provider, in the form that provider gives a query
# (Cohere's `search_query` input type, EmbeddingGemma's and Gemini's query
# prompt; OpenAI has none), run DuckDB's cosine kNN over the
# Lance-backed `message_embeddings` view (`register_vss` checks the store's
# provider before it binds, so a store written by another provider raises in
# place of returning scores that mean nothing), then join back to `steps` on
# `source_uuids[0]` and look up each hit's session kind in `session_outcomes`.
# `--mode hybrid` shares that body up to the embedded query, then runs the
# `hybrid_search` macro.
@app.command
def search(
    query_text: str,
    /,
    *,
    mode: SearchMode | None = None,
    k: Annotated[int, cyclopts.Parameter(name=["-k", "--k"])] = 10,
    surfaces: Annotated[str | None, cyclopts.Parameter(name="--in")] = None,
    session_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    kind: str | None = None,
    corpus_root: Path | None = None,
    all_corpora: bool = False,
    lake: Annotated[bool, cyclopts.Parameter(negative="--no-lake")] = True,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Find the steps that best match a query, ranked, with no model call by default.

    ``search`` ranks: it returns the ``-k`` steps whose text scores highest for
    ``QUERY_TEXT``, best first, each with a step reference that ``atif-sql
    read`` opens. Use it with a topic in your own words. ``find`` is the other
    finder: it looks for the words exactly as typed and returns every
    occurrence, so use ``find`` for an identifier, a path or an error string,
    and whenever you need every hit and not the best few.

    What it does, exactly: ranked full-text search with English stemming over
    passages of the corpus. ``--mode hybrid`` fuses that ranking with vector
    similarity by reciprocal rank. No mode has fuzzy or typo-tolerant
    matching, or phrase or boolean operators.

    ## What is free

    A search is free unless a mode that embeds the query, ``hybrid`` or
    ``dense``, runs on a corpus whose embedding provider is a paid one:
    ``cohere``, ``openai``, ``google`` or ``cohere-api``. Under ``gemma`` the
    query is embedded on this machine at no charge. The
    mode comes from ``--mode``, or from ``ATIF_SQL_SEARCH_MODE`` when the flag
    is absent, so check that variable before you call a plain ``search`` free:
    with ``hybrid`` or ``dense`` there, a search with no ``--mode`` embeds its
    query too. With neither set the mode is ``lexical``, which calls no model.

    ## Modes

    ``--mode lexical`` (the default) calls no model and costs nothing. It ranks
    by BM25 over the text index: passages of at most 2,000 characters cut from
    step messages, tool call arguments, and the opening and ending of each tool
    result. Words are stemmed, so ``migrate`` finds ``migrations``. A step that
    holds any of the words can match, and one that holds more of them, or rarer
    ones, ranks higher. There is no phrase, boolean or fuzzy matching: quotes
    and operators are ignored, and a misspelled word finds nothing. Stemming and
    stop words are English. A word is a run of letters and digits of at most
    255 characters, so a commit hash is one word, and text written without
    spaces between words (Chinese or Japanese, say) matches only as the whole
    run: use ``find`` for part of one.

    ``--mode dense`` ranks step messages by the cosine similarity of their
    embeddings to the query's. It embeds the query first, with the provider
    that embedded the corpus: under ``gemma`` on this machine at no charge,
    and under a paid provider with one call to that provider's model, billed
    to the account behind the credential (Cohere Embed v4 on Amazon Bedrock
    with your AWS credentials under ``cohere``; the OpenAI, Gemini or Cohere
    API with that vendor's API key under ``openai``, ``google`` or
    ``cohere-api``). A provider whose API key is not set stops the search
    with exit 78 before any request is made. It reads step messages only,
    and only the steps ``atif-sql embed`` has reached. It always returns its nearest steps, however far
    they are from the query: read ``sim`` before you trust one. One search
    uses one provider: under ``--all-corpora`` a corpus embedded by another is
    left out and named in a warning, and a mix of providers searches with the
    local one.

    ``--mode hybrid`` runs both rankings and fuses them by rank, the lexical
    one leading. It is good for a paraphrase: a question that shares few words
    with the message that answers it. A step the lexical ranking found keeps
    its place or moves up, by a few places, when its message is also close in
    meaning, and the lexical ranking's first step stays first. A step found by
    meaning alone comes after the lexical ranking's first 42, so it shows
    where few steps hold the words. It does not find an answer that shares no
    word with the question when many other steps hold the question's words
    (use ``--mode dense``), and it does not rank tool results or tool
    arguments by meaning: those are matched by their words only. The dense
    side is ``--mode dense``'s in every respect, provider, credentials, errors
    and exit codes, so under a paid provider it is one paid query embedding
    per search. Under the local provider a step counts as found by meaning
    only at a similarity of 0.76 or more, so a hybrid search can come back
    empty; no paid provider has such a floor, and a hybrid search there
    returns its nearest steps as ``dense`` does. ``ranking`` names the
    provider and the floor.

    ## Before the first search

    The ``lexical`` and ``hybrid`` modes read the text index under the lake.
    ``atif-sql lake rebuild`` creates the lake, installs DuckDB's lance
    extension when it is missing (93 MB to download and 317 MB on disk on
    Linux x86_64; it varies by platform), and builds the index; ``atif-sql
    materialize`` keeps it current after that. Neither calls a model. Without
    an index, or without the extension, those modes exit 2 (``no_text_index``)
    and the hint names what to run: without the extension that is ``find``,
    which works there, and ``atif-sql embed --install-extension`` followed by
    ``materialize``, which fetch the extension and build the index without
    rebuilding the lake. DuckDB publishes no build of the lance extension for
    macOS on Intel, Windows on ARM, or musl Linux; there, ``find`` is the
    search.

    The ``dense`` and ``hybrid`` modes need the embeddings store to hold rows.
    ``atif-sql embed --all --dry-run`` previews the run that fills it at no
    cost, and ``atif-sql embed --limit N`` or ``--all`` runs it, which is free
    under ``gemma`` and paid under each of the other providers (``atif-sql
    embed --help`` has the detail).
    With no store or an empty one, both exit 2 (``no_embeddings``) before the
    query is embedded.

    ## Scope

    ``--since``, ``--until``, ``--session-id`` and ``--kind`` narrow what is
    ranked, in every ranking of every mode: each is applied before the
    ranking, so a step that matches inside the scope is never dropped for one
    outside it. ``--in`` narrows the lexical ranking the same way, and
    ``--mode dense`` refuses it. The dense ranking reads step messages only,
    so a hybrid search with an ``--in`` that leaves ``message`` out has no
    dense side: it is the lexical ranking, embeds nothing, costs nothing, and
    ``ranking`` says so.

    Automated audits (``turn_audit`` sessions) are left out unless ``--kind``
    asks for them, in every mode, as ``find`` and ``sessions`` leave them out:
    an audit quotes the turn it reviews, so it repeats the text of real work
    and outranks it. ``--kind all`` searches every kind, ``--kind turn_audit``
    the audits alone, and ``--session-id`` searches that one session whatever
    its kind. The output says which kinds were left out.

    The text index returns passages and the lexical ranking wants steps:
    ``-k`` of them, or in a hybrid search the steps that ranking contributes
    (20, or two per step wanted). It asks for ten passages per step wanted,
    and when one long step fills that pool it asks again with four times as
    many, up to 25,600, until it has the steps it wants or nothing else
    matches. A search that stops at 25,600 with fewer steps than it wanted
    says so.

    The rows come from the lake when it holds this corpus, as for ``query``;
    otherwise, after a one-line warning or with ``--no-lake``, from the
    per-session files (the text index is read either way). ``--all-corpora``
    searches every corpus the lake holds and adds a ``corpus`` column. ``search``
    takes no ``--agent``: for the Codex corpus, set ``ATIF_SQL_AGENT=codex`` or
    pass ``--corpus-root``.

    ## Output

    One row per hit, best first. On a terminal the hits are a table, and a
    last line names what the search left out. On a pipe, or with ``--format
    json``, the output is one object, shaped as ``find``'s: ``query`` (the
    search as it ran: ``text``, ``mode``, ``since``, ``until``, ``session``,
    ``k``, ``in`` in every mode but ``dense``, ``kinds`` and
    ``excluded_kinds``), ``ranking``, ``more`` and ``hits``, an array of row
    objects. ``ranking`` says how the hits are ordered; for a search that
    embedded its query it begins with the mode and, in parentheses, the
    provider that ran and what it costs, such as ``hybrid (gemma, on this
    machine, free)`` or ``dense (cohere, on Amazon Bedrock, one paid query
    embedding)``, and the line under a table begins with the same words.
    ``kinds`` is the list ``--kind`` named, ``"all"``, or null when the
    default rule left out the kinds listed under ``excluded_kinds``. ``more``
    is true when the lexical ranking stopped at its largest candidate pool
    with fewer steps than it wanted. CSV is the rows alone. Hits that tie come
    in ``session_id`` order, then ``step_id`` (then ``corpus`` under
    ``--all-corpora``), so the same search over the same data lists them the
    same way every time.

    In lexical mode a row is ``session_id``, ``step_id``, ``ts`` (UTC),
    ``source``, ``matched_in`` (``message``, ``arguments`` or ``results``: where
    the step's best passage is), ``tool_name`` (for ``arguments``, null
    otherwise), ``score`` (it orders the hits of one search and is not
    comparable across searches), ``kind`` (the session's kind, null for a
    session with no main-chain step), ``snippet`` (about 200 characters of the
    best passage, placed by the longest query word it holds that is not a stop
    word, line breaks as spaces), ``corpus`` under ``--all-corpora``, and
    ``ref``.

    In hybrid mode a row has the same columns and two more: ``arms`` after
    ``source`` and ``sim`` after ``score``. ``arms`` lists the rankings that
    found the step: ``lexical`` (it holds the query's words), ``dense`` (its
    message is close in meaning), or both. It is an array in JSON and one
    cell in a table or CSV (``lexical+dense``). The dense ranking can find a
    step only by its message, and only if the step was embedded, so a
    ``lexical`` hit is not a weaker one for lacking ``dense``: its words may
    be in a tool result. A ``dense`` hit with no ``lexical`` shares none of
    the query's words: read its ``sim`` and the step before you rely on it.
    ``matched_in``, ``tool_name`` and ``score`` are null for a step the
    lexical ranking did not find, and ``sim`` (cosine similarity) is null for
    one the dense ranking did not. ``score`` and ``sim`` are not comparable
    with each other.

    In dense mode a row is ``uuid``, ``session_id``, ``snippet`` (the step's
    first 200 characters), ``sim`` (cosine similarity, from -1 to 1),
    ``corpus`` under ``--all-corpora``, then ``step_id``, ``ts``, ``source``,
    ``kind`` and ``ref``.

    ``ref`` is the step reference ``atif://<corpus>/<session>#<step>-<step>``:
    ``atif-sql read <ref>`` opens the hit, and ``atif-sql read <session_id>
    --around <step_id>`` shows what happened next to it. A snippet is a
    pointer: read the step before saying what happened.

    The lexical ranking is the ``search_text`` table macro for ``atif-sql
    query``, and the fusion is ``hybrid_search``, which takes the query's
    vector as an argument (see ``atif-sql examples --requires text`` and
    ``--requires text+vss``).

    ## Exit codes

    The ``dense`` and ``hybrid`` modes share every code that concerns the
    embeddings.

    - 0: success; no hits is success
    - 2 ``no_text_index``: ``lexical`` or ``hybrid`` mode with no text index,
      or without the lance extension to read it
    - 2 ``no_embeddings``: ``dense`` or ``hybrid`` mode with no embeddings
      store, or an empty one
    - 64 ``invalid_input``: no query text, ``-k`` below 1, an unknown ``--in``
      or ``--kind`` value, ``--in`` with ``--mode dense``,
      ``--all-corpora`` with ``--no-lake``, a ``--since`` or ``--until`` it
      can't read, or an ``ATIF_SQL_SEARCH_MODE`` that names no mode; all are
      checked before anything is opened or embedded
    - 65 ``embedding_mismatch``: ``dense`` or ``hybrid`` mode, and the store
      was written by another provider
    - 70 ``runtime_error``: a DuckDB error, or in ``dense`` or ``hybrid`` mode
      a query embedding that failed
    - 77 ``root_refused``: running as uid 0 without ``ATIF_SQL_ALLOW_ROOT=1``
    - 78 ``extension_missing``: ``dense`` or ``hybrid`` mode, a store exists
      and DuckDB's lance extension is not installed; run ``atif-sql embed
      --install-extension``
    - 78 ``lake_unavailable``: ``--all-corpora`` without a usable lake
    - 78 ``terminal_state``: ``dense`` or ``hybrid`` mode, and the embedding
      provider can't run as it is configured (its extra is not installed, a
      hosted provider's API key is not set or is refused, or the corpus holds
      stores from two or more paid providers and ``ATIF_SQL_EMBED_PROVIDER``
      names none), or the store holds a Lance dataset the extension can't
      open. A key that is not set is found before any request is made

    Parameters
    ----------
    query_text
        The text to search for, as one argument.
    mode
        How to rank: ``lexical`` (BM25 over the text index, no model call),
        ``hybrid`` (the lexical ranking fused with the dense one; embeds the
        query, which is paid under every provider but ``gemma``) or ``dense``
        (cosine similarity over embeddings; embeds the query, at the same
        cost). Default: ``ATIF_SQL_SEARCH_MODE``, else ``lexical``.
    k
        How many hits to return; at most 100 in the lexical and hybrid modes.
    surfaces
        Where the lexical ranking looks, separated by commas: ``message``,
        ``arguments``, ``results``. Default: all three. Not with ``--mode
        dense``.
    session_id
        Search the steps of this one session only: its full id.
    since
        Only steps at or after this time: a span back from now (90m, 12h, 30d,
        2w), an ISO date or timestamp (UTC unless it carries an offset; a bare
        date is its midnight), or ``all``. The forms ``find`` and ``sessions``
        take. Default: no bound.
    until
        Only steps before this time, in the same forms, so one day is ``--since
        2026-08-20 --until 2026-08-21``.
    kind
        Only sessions of these kinds: ``interactive``, ``one_shot_job`` or
        ``turn_audit``, several separated by commas, or ``all``. Default: every
        kind but ``turn_audit``, and every kind with ``--session-id``. Each hit
        carries its ``kind``.
    corpus_root
        The corpus directory, in place of the default: ``ATIF_SQL_CORPUS_ROOT``,
        else the corpus of the agent ``ATIF_SQL_AGENT`` names.
    all_corpora
        Search every corpus the lake holds, in place of one. It needs the lake:
        exit 78 without a usable one, and 64 together with ``--no-lake``.
    lake
        Read from the lake when it holds the corpus (the default). ``--no-lake``
        reads the per-session files, which is slow on a large corpus.
    fmt
        ``auto`` is a table on a terminal and one JSON object on a pipe.
    """
    from atif_cli.search_text import (
        build_request,
        default_kinds,
        emit_hits,
        hybrid_rows,
        no_text_index,
        ranking_text,
        reads_messages,
        resolve_mode,
        run_lexical,
    )

    _refuse_root("search", fmt)

    def refuse(message: str, hint: str | None = None) -> SystemExit:
        err = ClassifiedError(
            kind="invalid_input", exit_code=EXIT_CODES["invalid_input"], message=message, hint=hint
        )
        emit_error(err, fmt)
        return SystemExit(err.exit_code)

    if all_corpora and not lake:
        problem = "--all-corpora reads the lake, and --no-lake turns it off"
        raise refuse(problem, "drop one of the two flags")
    try:
        mode = resolve_mode(mode)
        since_ts, until_ts = parse_window(since, until, now=utc_now())
        kinds = default_kinds(kind, session_id)
        # Every mode: nothing is opened, and no query is embedded, for a
        # request that can't run.
        request = build_request(
            query_text,
            k=k,
            surfaces=surfaces,
            since=since_ts,
            until=until_ts,
            session=session_id,
            kinds=kinds,
            mode=mode,
        )
    except ScopeError as exc:
        raise refuse(str(exc), "atif-sql search --help lists every flag") from exc
    # A hybrid search whose `--in` leaves out messages has no dense ranking
    # to fuse: it is the lexical one, and it embeds nothing.
    if mode is SearchMode.LEXICAL or (mode is SearchMode.HYBRID and not reads_messages(request)):
        run_lexical(
            request,
            corpus_root=corpus_root,
            all_corpora=all_corpora,
            lake=lake,
            fmt=fmt,
        )
        return

    import duckdb

    from atif_cli.duck_errors import (
        REGISTRATION_ERRORS,
        classify_duckdb_error,
        classify_registration_error,
    )
    from atif_cli.text_index import text_index_layout, warn_if_behind
    from atif_duck.infrastructure.registry import (
        lance_extension_installed,
        lance_store_unreadable,
        register,
    )
    from atif_duck.infrastructure.text_search import unavailable
    from atif_embed.application.embed import embed_query
    from atif_embed.domain.errors import DomainError
    from atif_embed.infrastructure.providers import hybrid_sim_floor

    # `dense` and `hybrid` from here: both embed the query with the corpus's
    # provider, so they share the store checks, the credentials and the exit
    # codes. `hybrid` also reads the text index and fuses the two rankings.
    hybrid = mode is SearchMode.HYBRID
    text_index = text_index_layout() if hybrid else None
    settings = _corpus_settings(None, corpus_root)
    embed_settings = _embed_settings(fmt, settings.corpus_root, all_corpora=all_corpora)
    _require_provider_key(embed_settings, fmt)
    expected_model, expected_dim = embed_settings.expected_embedding_identity()
    lance_uri = embed_settings.resolve_lance_uri(settings.corpus_root)

    con = duckdb.connect(":memory:")
    try:
        try:
            lake_reader = (
                _attach_query_lake(
                    con, settings.corpus_root, all_corpora=all_corpora, fmt=fmt, command="search"
                )
                if lake
                else None
            )
            stores = _embedding_stores(lake_reader, embed_settings, "search")
            sources = register(
                con,
                settings.corpus_root,
                lance_uri=lance_uri,
                expected_model=expected_model,
                expected_dim=expected_dim,
                lake=lake_reader,
                lance_uris=stores,
                text_index=text_index,
                author_prefix_rules=_author_prefix_rules(),
            )
        except REGISTRATION_ERRORS as exc:
            err = classify_registration_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc

        if any(uri.is_dir() for uri in stores or [lance_uri]) and not lance_extension_installed(
            con
        ):
            emit_error(
                ClassifiedError(
                    kind="extension_missing",
                    exit_code=EXIT_CODES["extension_missing"],
                    message="the lance DuckDB extension is not installed, so the embeddings "
                    f"store at {lance_uri} cannot be read",
                    hint="run: atif-sql embed --install-extension (a one-time download)",
                ),
                fmt,
            )
            raise SystemExit(EXIT_CODES["extension_missing"])

        row = con.execute("SELECT count(*) FROM message_embeddings").fetchone()
        if not row or int(row[0]) == 0:
            # No rows can also mean a store the extension can't open, which
            # binds as an empty one; embedding into it can't fix that.
            unreadable = [uri for uri in stores or [lance_uri] if lance_store_unreadable(con, uri)]
            if unreadable:
                emit_error(
                    ClassifiedError(
                        kind="terminal_state",
                        exit_code=EXIT_CODES["terminal_state"],
                        message=f"the embeddings store at {unreadable[0]} holds a Lance dataset "
                        "the lance extension can't open; its newest manifest may be damaged "
                        "or partly written",
                        hint="restore the store from a backup, or move it aside and embed "
                        f"again: {EMBED_HINT}",
                    ),
                    fmt,
                )
                raise SystemExit(EXIT_CODES["terminal_state"])
            emit_error(
                ClassifiedError(
                    kind="no_embeddings",
                    exit_code=EXIT_CODES["no_embeddings"],
                    message="No embeddings yet.",
                    hint=f"embed first: {EMBED_HINT}",
                ),
                fmt,
            )
            raise SystemExit(EXIT_CODES["no_embeddings"])

        if hybrid:
            # After the store checks, so a corpus with nothing embedded says
            # so first, as `dense` does; and before the query is embedded, so
            # a search that cannot run costs nothing.
            refusal = unavailable(con, text_index)
            if refusal is not None:
                err = no_text_index(refusal.message, refusal.hint)
                emit_error(err, fmt)
                raise SystemExit(err.exit_code)
        try:
            qv = embed_query(query_text, settings=embed_settings)
        except DomainError as exc:
            err = _embed_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc
        pool = None
        floor = hybrid_sim_floor(embed_settings) if hybrid else None
        try:
            if hybrid:
                if lake_reader is not None:
                    warn_if_behind(con, "search")
                columns, rows, pool = hybrid_rows(
                    con,
                    request,
                    qv,
                    floor=floor,
                    with_corpus=all_corpora,
                    corpus=settings.corpus_root.name,
                )
            else:
                columns, rows = search_rows(
                    con,
                    qv,
                    k=request.k,
                    session_id=session_id,
                    with_corpus=all_corpora,
                    since=since_ts,
                    until=until_ts,
                    kinds=kinds,
                    corpus=settings.corpus_root.name,
                )
        except duckdb.Error as exc:
            err = classify_duckdb_error(exc)
            emit_error(err, fmt)
            raise SystemExit(err.exit_code) from exc
        ranking = ranking_text(mode, provider=embed_settings.embed_provider, floor=floor)
        emit_hits(request, columns, rows, fmt, ranking=ranking, pool=pool)
        fail_if_sessions_refused("search", sources.unstaged_session_ids, fmt)
    finally:
        con.close()


#: ``search``'s kNN, one text per shape. Rank by cosine similarity
#: descending: ORDER BY array_cosine_distance (== 1 - sim) ASC with a LIMIT,
#: which DuckDB runs as an exact top-k over a full scan of the Lance table
#: (EXPLAIN shows a ``Lance Table Scan`` with ``Lance Limit: none`` under the
#: join and a ``Top N`` above it; no vector index is read).
#: Cosine is the only correct metric here, not a speed choice: the raw
#: int8-cast-to-float document vectors have magnitudes in the thousands while
#: the query vector is unit-normalized, so array_distance (L2) would give wrong
#: ranks. ``{dim}`` is filled with ``int(len(vector))``; the other placeholders
#: take constants from :func:`search_rows`.
#:
#: Similarity alone is not a total order: a step a resumed session repeats
#: carries the first session's uuid, so both steps join one vector, and steps
#: with the same text share a similarity too. The keys after the distance
#: (session id, step id, and the corpus when the statement returns one) name
#: one hit each, so hits that tie come back in that order on every run
#: instead of in whichever order the join produced them.
#:
#: The step columns after ``sim`` open with their comma: ``sim`` then stays the
#: last thing on its line, which is the line ``atif_cli.vector_probe`` shares
#: (``tests/test_vector_probe.py`` compares the two statements line by line).
_SEARCH_SQL = """
    WITH qv AS (SELECT CAST(? AS FLOAT[{dim}]) AS v)
    SELECT me.uuid                                                     AS uuid,
           s.session_id                                                AS session_id,
           substr(s.message, 1, 200)                                   AS snippet,
           array_cosine_similarity(me.embedding, (SELECT v FROM qv))   AS sim{corpus}
         , s.step_id                                                   AS step_id
         , s.ts                                                        AS ts
         , s.source                                                    AS source
    FROM message_embeddings me
    JOIN steps s
      ON json_extract_string(s.source_uuids, '$[0]') = me.uuid{corpus_join}
    {filters}
    ORDER BY array_cosine_distance(me.embedding, (SELECT v FROM qv)) ASC
           , s.session_id ASC, s.step_id ASC{corpus_order}
    LIMIT ?
"""

#: ``search``'s kind filters (param: the kinds as one list). Either one works
#: out every session's kind before the top-k, which is a pass over ``steps``.
_SEARCH_KIND_ONLY = (
    "s.session_id IN (SELECT session_id FROM session_outcomes"
    " WHERE list_contains(CAST(? AS VARCHAR[]), kind))"
)
_SEARCH_KIND_EXCLUDED = (
    "s.session_id NOT IN (SELECT session_id FROM session_outcomes"
    " WHERE list_contains(CAST(? AS VARCHAR[]), kind))"
)

#: The kind of each session a page of hits came from (param: the session ids
#: as one list). The list is bound, so the filter reaches the scan of ``steps``
#: under the view's aggregate and only those sessions are read.
HIT_KINDS_SQL = """
    SELECT session_id, kind
      FROM session_outcomes
     WHERE list_contains(CAST(? AS VARCHAR[]), session_id)
"""


def search_rows(
    con: Any,
    query_vector: list[float],
    *,
    k: int,
    session_id: str | None = None,
    with_corpus: bool = False,
    since: datetime | None = None,
    until: datetime | None = None,
    kinds: KindScope | None = None,
    corpus: str | None = None,
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run ``search``'s kNN on a registered connection; return ``(columns, rows)``.

    Separate from the command so the same statement runs over a query vector
    the caller already has (the tests' fixed vectors; no model call).

    ``since`` and ``until`` bound the step's time (naive UTC, ``since``
    inclusive, ``until`` exclusive) and ``kinds`` its session's kind
    (:func:`atif_cli.scope.kind_scope`); all three narrow the candidates
    BEFORE the top-k, so ``k`` hits come back when that many match. Rows are
    in rank order: highest similarity first, and hits that tie by session id,
    then step id, then corpus (the keys :data:`_SEARCH_SQL` sorts by). Each
    row ends with ``step_id``, ``ts`` (``...Z`` text), ``source``,
    ``kind`` and ``ref``, the step reference ``atif-sql read`` accepts. The
    reference names the row's ``corpus`` column when ``with_corpus`` says the
    statement returns one, else ``corpus`` (``None`` leaves ``ref`` NULL).
    """
    filters: list[str] = []
    params: list[object] = [query_vector]
    for clause, value in (
        ("s.session_id = ?", session_id),
        ("s.ts >= CAST(? AS TIMESTAMP)", since),
        ("s.ts < CAST(? AS TIMESTAMP)", until),
        (_SEARCH_KIND_ONLY, None if kinds is None or kinds.only is None else list(kinds.only)),
        (
            _SEARCH_KIND_EXCLUDED,
            list(kinds.excluded) if kinds is not None and kinds.excluded else None,
        ),
    ):
        if value is not None:
            filters.append(clause)
            params.append(value)
    params.append(k)
    sql = _SEARCH_SQL.format(
        dim=len(query_vector),
        corpus=",\n           c.corpus                                                    AS corpus"
        if with_corpus
        else "",
        corpus_join="\n    JOIN sessions c ON c.session_id = s.session_id" if with_corpus else "",
        corpus_order=", c.corpus ASC" if with_corpus else "",
        filters=("WHERE " + "\n      AND ".join(filters)) if filters else "",
    )
    cursor = con.execute(sql, params)
    columns = [d[0] for d in cursor.description or ()]
    hits = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
    hit_kinds: dict[str, str] = {}
    if hits:
        session_ids = sorted({str(hit["session_id"]) for hit in hits})
        hit_kinds = dict(con.execute(HIT_KINDS_SQL, [session_ids]).fetchall())
    rows: list[tuple[Any, ...]] = []
    for hit in hits:
        hit_corpus = hit["corpus"] if with_corpus else corpus
        hit["ts"] = format_ts(hit["ts"])
        hit["kind"] = hit_kinds.get(str(hit["session_id"]))
        hit["ref"] = (
            None
            if hit_corpus is None
            else format_ref(str(hit_corpus), str(hit["session_id"]), hit["step_id"], hit["step_id"])
        )
        rows.append(tuple(hit.values()))
    return [*columns, "kind", "ref"], rows


# ---------------------------------------------------------------------------
# examples
# ---------------------------------------------------------------------------

#: Header line stamped onto the examples output. Honest by construction:
#: packages/atif-duck/tests/test_examples.py executes every one of these
#: statements against the fixture corpus, so a release with a broken example
#: cannot ship.
_EXAMPLES_NOTE = "test-executed against this version"


# Built by atif_duck.domain.examples from the static catalog, never written per
# object, and each one is run by atif-duck's test suite. No DuckDB import and
# no connection: lean at import, like `schema`.
@app.command
def examples(
    *,
    category: str | None = None,
    requires: str | None = None,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """List tested example queries for every view and macro.

    One runnable statement per view and macro, built from the catalog and run by
    the test suite against a fixture corpus, so each one runs as printed on this
    version. It opens no corpus and calls no model. ``atif-sql query
    --examples`` prints the same listing.

    ## Output

    On a terminal, a listing grouped by what each example requires (``core``,
    ``analytics``, ``vss``, ``text``). On a pipe or with ``--format json``: ``{"note":
    ..., "examples": [{name, sql, description, requires, category}, ...]}``.

    ## Exit codes

    - 0: the listing was printed
    - 64 ``invalid_input``: an unknown ``--category`` or ``--requires`` value

    Parameters
    ----------
    category
        Keep one category: ``view``, ``table-macro``, ``scalar-macro`` or
        ``hop``. A hop reads a row of one object as steps: a keyword hit, a
        ranked hit or a story, then the ``transcript`` of the steps it points
        at.
    requires
        Keep what one requirement covers: ``core`` (any corpus), ``analytics``
        (after ``atif-sql analyze``), ``vss`` (after ``atif-sql embed``) or
        ``text`` (the text index ``atif-sql materialize`` keeps under a lake).
    fmt
        ``auto`` is a listing on a terminal and JSON on a pipe.
    """
    from atif_duck.domain.examples import (
        CATEGORY_VALUES,
        REQUIRES_VALUES,
        build_examples,
    )

    for flag, value, allowed in (
        ("--category", category, CATEGORY_VALUES),
        ("--requires", requires, REQUIRES_VALUES),
    ):
        if value is not None and value not in allowed:
            emit_error(
                ClassifiedError(
                    kind="invalid_input",
                    exit_code=EXIT_CODES["invalid_input"],
                    message=f"unknown {flag} value: {value!r}",
                    hint=f"one of: {', '.join(allowed)}",
                ),
                fmt,
            )
            raise SystemExit(EXIT_CODES["invalid_input"])

    selected = [
        example
        for example in build_examples()
        if (category is None or example.category == category)
        and (requires is None or example.requires == requires)
    ]

    if resolve_format(fmt) is OutputFormat.TABLE:
        print(f"# {len(selected)} examples — {_EXAMPLES_NOTE}")
        for group in REQUIRES_VALUES:
            grouped = [e for e in selected if e.requires == group]
            if not grouped:
                continue
            print(f"\n[{group}]")
            width = max(len(e.name) for e in grouped)
            for example in grouped:
                print(f"  {example.name:<{width}}  {example.sql}")
                print(f"  {'':<{width}}  # {example.description}")
        return
    emit_json(
        {
            "note": _EXAMPLES_NOTE,
            "examples": [
                {
                    "name": e.name,
                    "sql": e.sql,
                    "description": e.description,
                    "requires": e.requires,
                    "category": e.category,
                }
                for e in selected
            ],
        },
        fmt,
    )


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


# Answers from the static dicts of atif_duck.domain.catalog (VIEW_SCHEMA and
# MACRO_SIGNATURES, then their ANALYTICS_ twins) with no DuckDB import, no
# connection and no view registration, so it answers in under 50 ms by
# construction. atif-duck's drift tests hold those dicts to the real DDL.
@app.command
def schema(
    *,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """List every view (with columns) and every macro signature, with what each requires.

    The catalog to write ``query`` statements from: each view with its columns
    and types, and each macro with its parameters. It is read from the static
    catalog, so it opens no corpus and no DuckDB connection, and calls no model.

    Each object carries ``requires``: ``core`` binds on any corpus,
    ``analytics`` once ``atif-sql analyze`` has written its results, ``vss``
    once ``atif-sql embed`` has built the store, ``text`` once ``atif-sql
    materialize`` has built the text index under a lake. A macro's optional
    parameters are listed after its required ones as ``name := NULL``, and are
    passed by name. The output ends by naming the two commands that go further:
    ``examples`` for a tested statement per object, and ``describe`` for one
    view's row count and sample rows.

    Parameters
    ----------
    fmt
        ``auto`` is a listing on a terminal and JSON on a pipe.
    """
    from atif_duck.domain.catalog import (
        ANALYTICS_MACRO_SIGNATURES,
        ANALYTICS_VIEW_SCHEMA,
        MACRO_OPTIONAL_PARAMS,
        MACRO_SIGNATURES,
        VIEW_SCHEMA,
    )
    from atif_duck.domain.examples import object_requires

    views = {**VIEW_SCHEMA, **ANALYTICS_VIEW_SCHEMA}
    macros = {**MACRO_SIGNATURES, **ANALYTICS_MACRO_SIGNATURES}
    examples_hint = "tested example queries: atif-sql examples (or: atif-sql query --examples)"
    describe_hint = (
        "row count, time range and two sample rows of one view: atif-sql describe <view>"
    )
    if resolve_format(fmt) is OutputFormat.TABLE:
        for name, cols in views.items():
            print(f"\n{name} ({len(cols)} cols, requires: {object_requires(name)})")
            for col, col_type in cols:
                print(f"  {col:<28} {col_type}")
        print(f"\nMacros ({len(macros)})")
        for macro, params in macros.items():
            optional = [f"{name} := NULL" for name in MACRO_OPTIONAL_PARAMS.get(macro, ())]
            call = f"{macro}({', '.join([*params, *optional])})"
            print(f"  {call:<44} requires: {object_requires(macro)}")
        print(f"\n{examples_hint}")
        print(describe_hint)
        return
    emit_json(
        {
            "views": {
                name: [{"column": c, "type": t} for c, t in cols] for name, cols in views.items()
            },
            "view_requires": {name: object_requires(name) for name in views},
            "macros": [
                {
                    "name": n,
                    "params": list(p),
                    "optional_params": list(MACRO_OPTIONAL_PARAMS.get(n, ())),
                    "requires": object_requires(n),
                }
                for n, p in macros.items()
            ],
            "examples_hint": examples_hint,
            "describe_hint": describe_hint,
        },
        fmt,
    )


#: Env var selecting the stderr log level. `logger.remove()` below drops the
#: default handler, and with it the `LOGURU_LEVEL` that would have
#: parameterized it, so this is the ONE knob reaching the workspace's INFO and
#: DEBUG surface — measured 2026-08-28 over `packages/*/src`, 110 `logger.info`
#: and 41 `logger.debug` sites that are otherwise unreachable through the CLI.
#: Named to the pydantic-settings prefix every other setting uses.
LOG_LEVEL_ENV: str = "ATIF_SQL_LOG_LEVEL"
DEFAULT_LOG_LEVEL: str = "WARNING"


def _stderr_log_level() -> str:
    """The level :func:`main` gives its stderr sink, read from the environment.

    Upper-cased, and an unset or blank value reads as the default rather than
    as a request for level ``""``.
    """
    return os.environ.get(LOG_LEVEL_ENV, DEFAULT_LOG_LEVEL).strip().upper() or DEFAULT_LOG_LEVEL


#: A refused value at least this long is cut from a reason wherever it appears,
#: quoted or not. Shorter ones are cut only where they are quoted: "1" or "a"
#: is also part of the words around it.
_BARE_VALUE_CHARS = 8


def _without_value(reason: str, value: object) -> str:
    """``reason`` with the refused value taken out of it.

    pydantic's own reasons say what a field takes and never repeat what it was
    given. A validator of ours can (``no model named 'x'``), so the value is
    cut from the reason in both spellings such a message uses: quoted, and
    bare when it is long enough that it cannot be a word of the sentence.
    """
    if not isinstance(value, str) or not value:
        return reason
    cleaned = reason.replace(repr(value), "that name")
    if len(value) >= _BARE_VALUE_CHARS:
        cleaned = cleaned.replace(value, "that value")
    return cleaned


def _listed_choices(owner: type[Any], loc: Sequence[object]) -> frozenset[str]:
    """The words the type of the settings field at ``loc`` lists as its choices.

    A field typed as a ``Literal`` takes one of a few published words:
    ``ATIF_SQL_LLM_FAMILY`` is ``openai``, ``anthropic`` or ``google``. A
    refused value that is one of them holds no secret, and the reason can
    need the same word for something else: ``anthropic`` is a family and also
    a host that serves it. Any other field, and a location that names no one
    field, lists nothing.
    """
    import typing

    if len(loc) != 1:
        return frozenset()
    field = owner.model_fields.get(str(loc[0]))
    if field is None:
        return frozenset()
    choices: set[str] = set()
    pending: list[object] = [field.annotation]
    while pending:
        annotation = pending.pop()
        arguments = typing.get_args(annotation)
        if typing.get_origin(annotation) is typing.Literal:
            choices.update(word for word in arguments if isinstance(word, str))
        else:
            # A union or an optional: its members are looked at in turn.
            pending.extend(arguments)
    return frozenset(choices)


def _length_note(value: str) -> str:
    """How long a refused value is, which is all of it a message gives."""
    count = len(value)
    return f" (the value given has {count} character{'' if count == 1 else 's'})"


def _invalid_setting(exc: Exception) -> ClassifiedError | None:
    """``exc`` as an ``invalid_input`` error when it is a settings class refusing a value.

    Every settings class is a pydantic-settings model over the ``ATIF_SQL_``
    prefix, built inside the command bodies from the environment and a
    ``.env`` file in the working directory. A value one of them refuses
    (``ATIF_SQL_AGENT=bogus``) raises pydantic's ``ValidationError``, whose
    title is the class name and whose locations are field names, so the
    message names the variable and says what it takes. It exits 64 like every
    other malformed setting (``ATIF_SQL_QUERY_MEMORY_LIMIT``), and never 78,
    which tells an unattended lane to stop retrying until an operator changes
    the store. Any other exception, a ``ValidationError`` of a model that is
    not a settings class included, is not this function's to explain:
    ``None``.

    The message never repeats a value the field does not list as a choice
    (:func:`_listed_choices`). A variable can hold a secret by mistake (two
    swapped lines in ``.env``), and the refresh script appends this line to a
    log file on every tick. The length is given in its place, which is enough
    to tell an empty value from a pasted one.

    pydantic is imported here, on the error path only, so ``main`` keeps the
    lean import graph.
    """
    from pydantic import ValidationError
    from pydantic_settings import BaseSettings

    if not isinstance(exc, ValidationError):
        return None
    owner = next((cls for cls in BaseSettings.__subclasses__() if cls.__name__ == exc.title), None)
    if owner is None:
        return None
    prefix = str(owner.model_config.get("env_prefix") or "")
    problems: list[str] = []
    for error in exc.errors():
        value = error["input"]
        reason = str(error["msg"]).removeprefix("Value error, ")
        # A value the field lists as a choice is public and stays; any other
        # is cut, since it can be a secret set in the wrong variable.
        if not (isinstance(value, str) and value in _listed_choices(owner, error["loc"])):
            reason = _without_value(reason, value)
        field = "_".join(str(part) for part in error["loc"])
        if not field:
            # A rule over several fields: its reason names the variables itself.
            problems.append(reason)
            continue
        given = _length_note(value) if isinstance(value, str) else ""
        problems.append(f"{prefix}{field}".upper() + f": {reason}{given}")
    return ClassifiedError(
        kind="invalid_input",
        exit_code=EXIT_CODES["invalid_input"],
        message=f"invalid setting {'; '.join(problems)}",
        hint="fix or unset the variable, in the environment or in a .env file "
        "in the working directory",
    )


def _argv_format(argv: Sequence[str]) -> OutputFormat:
    """The ``--format`` a command line names, for an error raised before a command reads it.

    ``main`` reports an invalid setting itself, so it reads the flag the way
    the command would have: ``--format X`` or ``--format=X``, the last one
    given. ``text`` is ``read``'s name for readable lines. Anything else it
    can't place is ``auto``, a line on a terminal and JSON on a pipe.
    """
    value = ""
    for index, word in enumerate(argv):
        if word == "--format" and index + 1 < len(argv):
            value = argv[index + 1]
        elif word.startswith("--format="):
            value = word.partition("=")[2]
    if value == "text":
        return OutputFormat.TABLE
    try:
        return OutputFormat(value)
    except ValueError:
        return OutputFormat.AUTO


def main() -> None:
    """Console-script entry point.

    Default stderr stays quiet for routine reads: loguru's default DEBUG sink
    is replaced with WARNING-and-up, so a piped read emits data on stdout and
    nothing on stderr unless something is actually wrong. Set
    :data:`LOG_LEVEL_ENV` to widen it.

    An unknown level falls back to WARNING and says so, rather than replacing
    the caller's command with a loguru traceback — a bad log level is not a
    reason to refuse to run.

    A usage error cyclopts refuses (an unknown option, a missing or uncoercible
    value) exits ``EXIT_CODES["invalid_input"]`` (64) after cyclopts prints its
    error panel, never cyclopts' own 2, which the table gives to ``empty_session``.

    A setting a settings class refuses exits 64 too, with one line naming the
    variable (:func:`_invalid_setting`) in place of pydantic's traceback, in
    the ``--format`` the command line asked for.

    Neither message repeats the value of a variable, apart from a value that
    is one of the choices its setting lists: a setting can hold a secret by
    mistake, and under the refresh schedule stderr is a log file.
    """
    from loguru import logger

    level = _stderr_log_level()
    logger.remove()
    try:
        logger.add(sys.stderr, level=level)
    except ValueError:
        logger.add(sys.stderr, level=DEFAULT_LOG_LEVEL)
        logger.warning(
            "{} is not a loguru level{}; using {}",
            LOG_LEVEL_ENV,
            _length_note(level),
            DEFAULT_LOG_LEVEL,
        )
    try:
        app(sys.argv[1:], exit_on_error=False)
    except cyclopts.CycloptsError:
        # cyclopts 5 exits 2 on a usage error (unknown option, missing or uncoercible
        # value), and EXIT_CODES gives 2 to empty_session and no_embeddings. A malformed
        # flag is invalid_input. cyclopts has already printed its error panel.
        raise SystemExit(EXIT_CODES["invalid_input"]) from None
    except Exception as exc:
        err = _invalid_setting(exc)
        if err is None:
            raise
        emit_error(err, _argv_format(sys.argv[1:]))
        raise SystemExit(err.exit_code) from None


__all__ = [
    "EXIT_CODES",
    "ClassifiedError",
    "RegisteredConnection",
    "analyze",
    "app",
    "convert",
    "embed",
    "examples",
    "fail_if_sessions_refused",
    "find",
    "main",
    "materialize",
    "query",
    "read",
    "registered_connection",
    "schema",
    "search",
    "status",
]
