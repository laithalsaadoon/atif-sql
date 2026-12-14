# SPDX-License-Identifier: Apache-2.0

"""The ``atif-sql cron`` subcommand group: install (print-only) + status.

Companion surface for ``scripts/atif-sql-refresh.sh``. Two commands:

* ``cron install`` prints the crontab block for the lanes and NEVER
  writes the crontab (CONTRACT-V2 §Cron: "no silent crontab writes") — the
  human pastes it after checking ``crontab -l``.
* ``cron status`` reports, per lane: whether the flock is currently held
  (and by which pid), the last completed run parsed from the refresh log,
  and the last skip. Plus the log tail. It finds the script from the
  crontab's own lane lines (read with ``crontab -l``, never written), and
  reads the log together with the files the script rotated it into.

Lean by construction: stdlib + cyclopts only, no atif_* imports beyond
:mod:`atif_cli.output` — this module loads eagerly with ``atif_cli.app``
(sub-apps must exist at registration time) and therefore sits on the fast
path pinned by the lean-import test.

The log/lock/crontab parsing is pure (:func:`parse_last_runs`,
:func:`scripts_in_crontab`; :func:`lock_state` takes injected probe results)
so the unit tests never need a live cron.
"""

from __future__ import annotations

import os
import re
import shlex
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, NoReturn

import cyclopts

from atif_cli.errors import EXIT_CODES
from atif_cli.output import OutputFormat, emit_json, resolve_format

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

cron_app = cyclopts.App(
    name="cron",
    help="Print the crontab lines that keep the corpus current, and report on their runs.",
)

#: The lanes and their crontab schedules — the single source the
#: ``install`` block is rendered from. Cadence rationale lives in the
#: refresh script's header (materialize is the cheap incremental lane; llm
#: is the one that spends; compact is the nightly lake maintenance).
LANES: tuple[tuple[str, str], ...] = (
    ("materialize", "*/10 * * * *"),
    ("llm", "20 10 * * *"),
    ("compact", "40 3 * * *"),
)

#: What the refresh script runs, after ``atif-sql``, in the two lanes that call
#: a paid model. ``cron install`` prints them, and ``tests/test_cron.py`` holds
#: each to the script's own line, so the printed cost note can't drift from
#: what the schedule does.
EMBED_LANE_COMMAND = "embed --limit 500"
LLM_LANE_COMMAND = "analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000"

#: Lanes cut from the refresh script, with the date. The script still accepts
#: each name and exits 0 with a one-line "lane removed" log, so a crontab
#: line nobody deleted yet stays quiet; ``cron install`` names them so the
#: human deletes the line.
REMOVED_LANES: tuple[tuple[str, str], ...] = (("structural", "2026-09-27"),)

#: The other spellings of a lane the refresh script accepts as its argument,
#: each with the lane it runs. A crontab line that uses one arms that lane.
LANE_ALIASES: dict[str, str] = {
    "mat": "materialize",
    "--llm": "llm",
    "lake-compact": "compact",
}

#: The variable that names the file the refresh script reads API keys from,
#: and the path it reads when the variable is unset. Cron starts a lane with
#: a bare environment, so a key exported in a shell never reaches it.
API_KEYS_FILE_ENV = "ATIF_SQL_API_KEYS_FILE"
API_KEYS_FILE_DEFAULT = "~/.atif-sql/api-keys.env"

#: The key variables the refresh script accepts from that file: the model
#: hosts' (``openai``, ``anthropic``, ``google``) and the hosted embedding
#: providers' (``openai``, ``google``, ``cohere-api``). ``tests/test_cron.py``
#: holds the list to the script's own and to the two packages' tables.
API_KEY_VARIABLES: tuple[str, ...] = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "CO_API_KEY",
)

#: File name of the refresh script. A crontab line is a lane line when a word
#: with this base name is followed by a lane name.
REFRESH_SCRIPT_NAME = "atif-sql-refresh.sh"

#: The variable the refresh script reads its run directory from, in place of
#: the ``.run/`` beside it.
RUN_DIR_ENV = "ATIF_SQL_REFRESH_RUN_DIR"

#: File name of the lane log in the run directory. The script rotates it to
#: ``<name>.1`` (the newest rotated file) through ``<name>.<keep>``.
REFRESH_LOG_NAME = "atif-sql-refresh.log"
#: What follows ``<name>.`` in a rotated file: a number from 1 to 999 with no
#: leading zero, the same rule the script deletes and shifts by. A copy set
#: aside as ``<name>.20261209`` or ``<name>.07`` is not one.
_ROTATED_SUFFIX_RE = re.compile(r"[1-9][0-9]{0,2}")

#: The characters the shell reads as operators between words.
_SHELL_OPERATOR_CHARS = "();<>|&"

#: ``date -Is`` prefix on every refresh-log line (fixed-offset ISO-8601).
_TS = r"(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})"
_COMPLETE_RE = re.compile(_TS + r" refresh complete \(mode=(?P<mode>[a-z]+), exit=(?P<exit>\d+)\)")
_SKIP_RE = re.compile(_TS + r" skip\[(?P<mode>[a-z]+)\]:")


@dataclass(frozen=True, slots=True)
class LaneRun:
    """One parsed lane event: the run's ISO timestamp plus its exit code."""

    timestamp: str
    exit_code: int


@dataclass(frozen=True, slots=True)
class LaneStatus:
    """Everything ``cron status`` reports for one lane."""

    lane: str
    schedule: str
    lock_held: bool
    holder_pid: int | None
    last_complete: LaneRun | None
    last_skip: str | None


def crontab_block(script: Path, log: Path) -> str:
    """Render the crontab block for ``script`` logging to ``log``.

    Pure. One line per lane, schedules from :data:`LANES`, stdout+stderr
    appended to the cron-side log (the script keeps its own structured log
    under ``scripts/.run/`` regardless).
    """
    width = max(len(schedule) for _, schedule in LANES)
    lines = [f"{schedule:<{width}} {script} {lane} >> {log} 2>&1" for lane, schedule in LANES]
    return "\n".join(lines)


def cost_note() -> str:
    """The comment lines ``cron install`` prints above the crontab block: what each lane spends.

    Pure. The block is what a reader copies into a crontab, so the cost sits
    in it: which lanes call a paid model and whose, the command each runs,
    and that the ``analyze`` ceilings on the ``llm`` line are set above what a
    corpus reaches and so bound nothing.
    """
    return "\n".join(
        (
            "#",
            "# Cost: two of these lanes can call a paid model, unattended.",
            "#   materialize  After each pass over a Claude Code corpus it runs",
            f"#                `atif-sql {EMBED_LANE_COMMAND}`",
            "#                (free under the local provider, gemma, once",
            "#                `uv tool install 'atif-sql[local]'` has run; paid under each",
            "#                of the others: cohere on Amazon Bedrock, openai on the OpenAI",
            "#                API, google on the Gemini API, cohere-api on the Cohere API).",
            "#   llm          Once a day, for each Claude Code corpus, it runs",
            f"#                `atif-sql {LLM_LANE_COMMAND}`,",
            "#                which calls paid models on the host ATIF_SQL_LLM_HOST names:",
            "#                bedrock (Amazon Bedrock, the default), openai, anthropic or",
            "#                google. Both ceilings are far above what a corpus reaches, so",
            "#                neither bounds what this lane spends.",
            "#   compact      Calls no model.",
            "#",
        )
    )


def credentials_note() -> str:
    """The comment lines ``cron install`` prints about credentials: how a lane gets one.

    Pure. Cron starts a job with a bare environment, so the note says where
    each kind of credential comes from under it, and that a key belongs in
    the keys file and never on a crontab line, which ``crontab -l`` prints.
    """
    names = ", ".join(API_KEY_VARIABLES)
    return "\n".join(
        (
            "# Credentials: cron starts a lane with a bare environment, so a credential",
            "# exported in your shell does not reach it. A lane that calls no paid model",
            "# needs none.",
            "#   Amazon Bedrock  The AWS credential chain (an instance role, for one), or a",
            "#                   Bedrock API key in the file ATIF_SQL_BEDROCK_TOKEN_FILE names.",
            "#   An API key      One NAME=value line per key in the file",
            f"#                   {API_KEYS_FILE_ENV} names (default {API_KEYS_FILE_DEFAULT}),",
            "#                   which must be yours alone (chmod 600). The names it takes:",
            f"#                   {names}.",
            "#                   Never put a key on a crontab line: `crontab -l` prints it.",
            "#   The selection   ATIF_SQL_LLM_HOST and ATIF_SQL_EMBED_PROVIDER are not secrets.",
            "#                   Set each on a line of its own above the lanes, such as",
            "#                   ATIF_SQL_LLM_HOST=openai, when you want other than the default.",
            "#",
        )
    )


def parse_last_runs(lines: Iterable[str]) -> dict[str, dict[str, LaneRun | str]]:
    """Extract per-lane last-completion and last-skip events from log lines.

    Pure. Later lines win (the log is append-only, so iteration order IS
    chronological order). Returns ``{lane: {"complete": LaneRun, "skip": ts}}``
    with keys present only when the event was seen.
    """
    out: dict[str, dict[str, LaneRun | str]] = {}
    for line in lines:
        if match := _COMPLETE_RE.match(line):
            out.setdefault(match["mode"], {})["complete"] = LaneRun(
                timestamp=match["ts"], exit_code=int(match["exit"])
            )
        elif match := _SKIP_RE.match(line):
            out.setdefault(match["mode"], {})["skip"] = match["ts"]
    return out


def log_files(run_dir: Path) -> list[Path]:
    """List the refresh log's files in ``run_dir``, oldest first.

    The rotated files in descending suffix order (the script shifts
    ``.1`` to ``.2`` on each rotation, so a higher number is older), then the
    live log. Files that are absent are left out; a missing ``run_dir`` is an
    empty list.
    """
    prefix = REFRESH_LOG_NAME + "."
    rotated: list[tuple[int, Path]] = []
    for path in run_dir.glob(prefix + "*"):
        suffix = path.name.removeprefix(prefix)
        if _ROTATED_SUFFIX_RE.fullmatch(suffix):
            rotated.append((int(suffix), path))
    files = [path for _, path in sorted(rotated, reverse=True)]
    live = run_dir / REFRESH_LOG_NAME
    if live.is_file():
        files.append(live)
    return files


def _log_lines(files: Iterable[Path]) -> Iterator[str]:
    """Yield every line of ``files`` in order, without its newline.

    Reads one line at a time, so memory stays flat however much log the
    rotation keeps. Lane output lands in the log verbatim, so undecodable
    bytes are replaced rather than raised. A file the script rotated away
    between the listing and the read is skipped.
    """
    for path in files:
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        with handle:
            for line in handle:
                yield line.rstrip("\n")


def scripts_in_crontab(crontab: str, *, home: Path) -> list[Path]:
    """Extract the refresh scripts the lane lines of a crontab listing run.

    Pure. A lane line is any uncommented line in which a word whose base
    name is :data:`REFRESH_SCRIPT_NAME` is followed by a lane from
    :data:`LANES` or one of its :data:`LANE_ALIASES`, wherever on the line
    it sits (after the schedule, an environment assignment, a wrapper such
    as ``nice``, or inside a command quoted for ``bash -c``). The lane ends
    where the shell ends the word, so ``materialize>>log`` and
    ``materialize;`` are lanes too. Returns each distinct path once, in line
    order. ``~/`` and ``$HOME/`` resolve under ``home``; a relative path
    resolves under the directory a ``cd`` earlier on the line names, else
    under ``home``, where cron starts a job.
    """
    spellings = frozenset({lane for lane, _ in LANES} | set(LANE_ALIASES))
    found: list[Path] = []
    for line in crontab.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for path in _lane_scripts(line, spellings, home=home, cwd=home):
            if path not in found:
                found.append(path)
    return found


def _lane_scripts(
    command: str, spellings: frozenset[str], *, home: Path, cwd: Path
) -> Iterator[Path]:
    """Yield the script of each lane invocation in one shell command line.

    ``cwd`` is where a relative path resolves; it moves with each ``cd`` the
    line runs before the script. A quoted word that holds several words is
    a command of its own (``bash -lc '<script> <lane>'``) and is read as one.
    """
    words = _shell_words(command)
    for index, word in enumerate(words):
        following = words[index + 1] if index + 1 < len(words) else ""
        if word == "cd":
            # A bare `cd` goes home, as does one followed by an operator.
            names_a_directory = following[:1] not in {"", *_SHELL_OPERATOR_CHARS}
            cwd = _crontab_path(following, home=home, cwd=cwd) if names_a_directory else home
        elif Path(word).name == REFRESH_SCRIPT_NAME and following in spellings:
            yield _crontab_path(word, home=home, cwd=cwd)
        elif len(word.split()) > 1:
            yield from _lane_scripts(word, spellings, home=home, cwd=cwd)


def _shell_words(command: str) -> list[str]:
    """Split a command line into words as the shell would, operators apart.

    ``>>``, ``;``, ``&&`` and the like come back as words of their own, so a
    lane name written against one (``materialize>>log``) is still the lane.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_OPERATOR_CHARS)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        # A quote the shell would read differently (an apostrophe in a
        # trailing comment): unquoted words are still good.
        return re.sub(f"([{re.escape(_SHELL_OPERATOR_CHARS)}]+)", r" \1 ", command).split()


def _crontab_path(word: str, *, home: Path, cwd: Path) -> Path:
    """Resolve one crontab word naming a path the way cron's shell would."""
    if word in {"~", "$HOME", "${HOME}"}:
        return home
    for prefix in ("~/", "$HOME/", "${HOME}/"):
        if word.startswith(prefix):
            return home / word.removeprefix(prefix)
    return cwd / word  # an absolute ``word`` replaces ``cwd``


def _distinct_script_dirs(scripts: Iterable[Path]) -> list[Path]:
    """Keep the first spelling of each script that sits in a distinct directory.

    The directory, not the file, is what tells two armed scripts apart: the
    lanes keep their locks and log beside the script they were started as.
    One checkout reached through a symlink and through its real path, or
    with a ``..`` in one spelling, is one script.
    """
    distinct: list[Path] = []
    for script in scripts:
        if not any(script.parent.samefile(seen.parent) for seen in distinct):
            distinct.append(script)
    return distinct


def _run_dir(script: Path) -> Path:
    """Return the directory the lanes of ``script`` keep their locks and log in.

    Resolved the way the script resolves it: :data:`RUN_DIR_ENV` from this
    process's environment when set, else ``.run/`` beside the script. An
    assignment to that variable inside the crontab is not read.
    """
    override = os.environ.get(RUN_DIR_ENV)
    return Path(override) if override else script.parent / ".run"


def _read_crontab() -> str | None:
    """Return the invoking user's crontab listing, or ``None`` without one.

    Read-only (``crontab -l``). ``None`` covers every way there is nothing
    to read: no ``crontab`` binary on PATH, a user with no crontab (exit 1),
    a host that denies the user cron, or a listing that does not come back
    in ten seconds.
    """
    import shutil
    import subprocess

    crontab = shutil.which("crontab")
    if crontab is None:
        return None
    try:
        listing = subprocess.run(  # noqa: S603 - argv is the resolved crontab binary plus a literal flag
            [crontab, "-l"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return listing.stdout if listing.returncode == 0 else None


def lock_state(*, probe_acquired: bool, pidfile_text: str | None) -> tuple[bool, int | None]:
    """Classify one lane's lock: ``(held, holder_pid)``.

    Pure — the caller injects the nonblocking-flock probe result and the
    pidfile's text. ``probe_acquired=True`` means WE got the lock, so no run
    holds it. The pid is reported only for a held lock; a stale pidfile next
    to a free lock is normal (the last run's pid, not a holder).
    """
    if probe_acquired:
        return (False, None)
    pid: int | None = None
    if pidfile_text is not None:
        stripped = pidfile_text.strip()
        if stripped.isdigit():
            pid = int(stripped)
    return (True, pid)


def _probe_lock(lock_path: Path) -> bool:
    """Try to acquire ``lock_path`` nonblocking; True = acquired (lane idle).

    The kernel drops the flock when the fd closes, so a successful probe
    perturbs nothing. An absent lock file means no run ever started — also
    "acquired" for classification purposes.
    """
    import fcntl

    if not lock_path.exists():
        return True
    with lock_path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
        return True


def _scripts_dir() -> Path | None:
    """Locate ``scripts/atif-sql-refresh.sh`` by walking up from this file.

    Works for the editable install this workspace runs (site-packages paths
    resolve back into ``packages/atif-cli/src``). Returns ``None`` when the
    tree isn't reachable, as under ``uv tool install``: ``cron install`` then
    requires the explicit ``--script`` flag, and ``cron status`` requires it
    only when the crontab names no script either.
    """
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "scripts" / REFRESH_SCRIPT_NAME
        if candidate.is_file():
            return candidate.parent
    return None


def _resolve_script(script: Path | None, *, armed: bool = False) -> Path:
    """Resolve the refresh-script path from the flag or by discovery.

    Order: the flag; with ``armed``, the script the user's crontab runs the
    lanes from; then the checkout this CLI is installed from. Exits
    ``invalid_input`` when none names a script, or when the crontab runs
    lanes from scripts in more than one directory.
    """
    if script is not None:
        return script
    if armed:
        crontab = _read_crontab()
        scripts = scripts_in_crontab(crontab, home=Path.home()) if crontab else []
        # A line left behind for a deleted checkout names no script to report on.
        scripts = _distinct_script_dirs(path for path in scripts if path.is_file())
        if len(scripts) > 1:
            _exit_invalid_input(
                "the crontab runs lanes from more than one refresh script "
                f"({', '.join(str(path) for path in scripts)}); pass --script to pick one"
            )
        if scripts:
            return scripts[0]
    scripts_dir = _scripts_dir()
    if scripts_dir is None:
        where = (
            "from the crontab's lane lines or from this install" if armed else "from this install"
        )
        _exit_invalid_input(
            f"cannot locate scripts/{REFRESH_SCRIPT_NAME} {where}; pass --script explicitly"
        )
    return scripts_dir / REFRESH_SCRIPT_NAME


def _exit_invalid_input(message: str) -> NoReturn:
    """Print ``message`` to stderr and exit with the ``invalid_input`` code."""
    import sys

    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(EXIT_CODES["invalid_input"])


# docs/CONTRACT-V2.md §Cron: no silent crontab writes. This prints, and a person pastes.
@cron_app.command
def install(*, script: Path | None = None) -> None:
    """Print the crontab lines for the refresh schedule; it never writes your crontab.

    The lines run ``atif-sql-refresh.sh`` in three lanes: ``materialize`` every
    10 minutes, ``llm`` once a day, and ``compact`` once a night. Check
    ``crontab -l`` for lines already there, then paste these with ``crontab
    -e``.

    Two of the lanes can call a paid model, unattended. ``materialize`` embeds
    new steps after each pass, which is free under the local embedding
    provider and paid under each of the others. ``llm`` runs ``atif-sql analyze
    --no-dry-run`` on the model host ``ATIF_SQL_LLM_HOST`` names (Amazon Bedrock
    unless it is set), with its session and dollar ceilings set far above what
    a corpus reaches. The comment lines printed above the crontab lines say
    what each lane runs.

    Cron starts a lane with a bare environment. A lane that calls Amazon
    Bedrock uses the AWS credential chain, or a Bedrock API key from the file
    ``ATIF_SQL_BEDROCK_TOKEN_FILE`` names. A lane that calls a vendor's own API
    reads that vendor's key from the file ``ATIF_SQL_API_KEYS_FILE`` names
    (default ``~/.atif-sql/api-keys.env``): one ``NAME=value`` line per key,
    in a file only you can read. The printed comments list the key names and
    say where the host and provider selection goes.

    ## Exit codes

    - 0: the lines were printed
    - 64 ``invalid_input``: the script can't be found from this install, and
      ``--script`` was not given

    Parameters
    ----------
    script
        The path to ``atif-sql-refresh.sh``. Default: the script in the
        repository this CLI is installed from, when it is an editable install.
    """
    resolved = _resolve_script(script)
    log = resolved.parent / ".run" / "atif-sql-refresh.cron.log"
    print("# atif-sql refresh lanes: paste into `crontab -e` (check `crontab -l` first)")
    print(cost_note())
    print(credentials_note())
    for lane, removed_on in REMOVED_LANES:
        print(f"# the {lane} lane was removed {removed_on}: delete any `{lane}` line")
    print(crontab_block(resolved, log))


@cron_app.command
def status(
    *,
    script: Path | None = None,
    tail: int = 10,
    fmt: Annotated[OutputFormat, cyclopts.Parameter(name="--format")] = OutputFormat.AUTO,
) -> None:
    """Report each scheduled lane: whether it is running now, its last run, and its last skip.

    Read-only. For each lane of the refresh schedule it reports whether the
    lane's lock is held and by which process and, from the refresh log, the last
    completed run with its exit code and the last skipped tick. The log's last
    lines follow. The lock is probed without blocking, so a running lane is not
    disturbed, and the crontab is only listed.

    ## Exit codes

    - 0: the report was printed
    - 64 ``invalid_input``: no script can be found, or the crontab runs lanes
      from scripts in more than one directory; pass ``--script``

    Parameters
    ----------
    script
        The path to ``atif-sql-refresh.sh``. The locks and the log are in the
        ``.run/`` directory beside it, or in the directory
        ``ATIF_SQL_REFRESH_RUN_DIR`` names in this command's environment.
        Default: the script your crontab runs the lanes from, else the one in
        the repository this CLI is installed from.
    tail
        How many trailing log lines to include; 0 leaves them out. The lines
        continue into the rotated files when the live log is shorter.
    fmt
        ``auto`` is human lines on a terminal and JSON on a pipe.
    """
    resolved = _resolve_script(script, armed=True)
    run_dir = _run_dir(resolved)
    log_path = run_dir / REFRESH_LOG_NAME
    # One pass, oldest file first, feeds both readers: "later lines win"
    # holds across a rotation, and the tail is whatever came last.
    tail_lines: deque[str] = deque(maxlen=max(tail, 0))

    def remembering_tail(lines: Iterable[str]) -> Iterator[str]:
        for line in lines:
            tail_lines.append(line)
            yield line

    runs = parse_last_runs(remembering_tail(_log_lines(log_files(run_dir))))

    lanes: list[LaneStatus] = []
    for lane, schedule in LANES:
        pidfile = run_dir / f"atif-sql-refresh-{lane}.pid"
        held, pid = lock_state(
            probe_acquired=_probe_lock(run_dir / f"atif-sql-refresh-{lane}.lock"),
            pidfile_text=pidfile.read_text() if pidfile.is_file() else None,
        )
        lane_runs = runs.get(lane, {})
        complete = lane_runs.get("complete")
        skip = lane_runs.get("skip")
        lanes.append(
            LaneStatus(
                lane=lane,
                schedule=schedule,
                lock_held=held,
                holder_pid=pid,
                last_complete=complete if isinstance(complete, LaneRun) else None,
                last_skip=skip if isinstance(skip, str) else None,
            )
        )

    if resolve_format(fmt) is OutputFormat.TABLE:
        for lane_status in lanes:
            lock = (
                f"RUNNING (pid {lane_status.holder_pid or '?'})"
                if lane_status.lock_held
                else "idle"
            )
            last = (
                f"{lane_status.last_complete.timestamp} exit={lane_status.last_complete.exit_code}"
                if lane_status.last_complete
                else "never"
            )
            print(f"{lane_status.lane:<12} [{lane_status.schedule:<12}] {lock:<20} last: {last}")
            if lane_status.last_skip:
                print(f"{'':<12} last skip: {lane_status.last_skip}")
        if tail_lines:
            print(f"\n--- last {len(tail_lines)} log lines ({log_path}) ---")
            for line in tail_lines:
                print(line)
        return
    emit_json(
        {
            "log": str(log_path),
            "lanes": [
                {
                    "lane": s.lane,
                    "schedule": s.schedule,
                    "lock_held": s.lock_held,
                    "holder_pid": s.holder_pid,
                    "last_complete": (
                        {"timestamp": s.last_complete.timestamp, "exit": s.last_complete.exit_code}
                        if s.last_complete
                        else None
                    ),
                    "last_skip": s.last_skip,
                }
                for s in lanes
            ],
            "tail": list(tail_lines),
        },
        fmt,
    )


__all__ = [
    "API_KEYS_FILE_DEFAULT",
    "API_KEYS_FILE_ENV",
    "API_KEY_VARIABLES",
    "EMBED_LANE_COMMAND",
    "LANES",
    "LANE_ALIASES",
    "LLM_LANE_COMMAND",
    "REFRESH_LOG_NAME",
    "REFRESH_SCRIPT_NAME",
    "REMOVED_LANES",
    "LaneRun",
    "LaneStatus",
    "cost_note",
    "credentials_note",
    "cron_app",
    "crontab_block",
    "install",
    "lock_state",
    "log_files",
    "parse_last_runs",
    "scripts_in_crontab",
    "status",
]
