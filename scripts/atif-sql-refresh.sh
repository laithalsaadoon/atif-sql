#!/usr/bin/env bash
# Keep atif-sql's materialized corpora + analytics caches fresh (cron; one lane per plane).
#
# Two lanes, one per plane:
#
#   materialize  */10  Zero-cost CPU: scan -> plan -> convert -> write through
#                      `atif-sql materialize`. Incremental by watermark +
#                      quiescence, so the steady-state tick converts only the
#                      sessions that moved. Embedding PIGGYBACKS here (decision
#                      record): after each materialize pass the lane runs
#                      `atif-sql embed --limit 500` per corpus — free under the
#                      local provider, and under Cohere on Bedrock 500 steps cost
#                      fractions of a cent (the other paid providers are not
#                      measured), the
#                      anti-join means a steady-state tick embeds only what
#                      just materialized, and riding the same lane means no
#                      third crontab line / lock / failure mode. A dedicated
#                      */30 lane was considered and rejected: it buys nothing
#                      but drift between corpus and embeddings. The explicit
#                      --limit keeps any one tick bounded even after a bulk
#                      re-materialize; the backlog clears across ticks.
#                      With a lake, embed's discovery reads the lake's steps
#                      changed since its last complete pass instead of every
#                      session's trajectory.json (`atif-sql embed --help`).
#   llm          10:20 `atif-sql analyze --no-dry-run --llm-only` — REAL SPEND
#                      (classify/conflicts/friction/perceived on the model host
#                      ATIF_SQL_LLM_HOST names: Amazon Bedrock unless it is set).
#                      Deliberate and nightly. Guarded: see below.
#   compact      03:40 `atif-sql lake compact --memory-limit 2GiB` — zero-cost lake maintenance:
#                      merges small files, rewrites delete-heavy ones, expires
#                      old snapshots, removes unreferenced files. Nightly,
#                      because every materialize pass adds files. It runs
#                      once per tick, not per corpus (one lake holds them all).
#                      See THE COMPACT LANE below. Then, per corpus, it times
#                      one exact vector scan: see THE VECTOR PROBE below.
#
# THE STRUCTURAL LANE WAS REMOVED 2026-09-27 with the cluster/terms/community
# stages it ran. `structural` (and `struct`) is still ACCEPTED: it logs one
# "lane removed" line and exits 0 before any memory cap, lock or CLI probe, so
# a :17 crontab line nobody has deleted yet stays quiet instead of failing
# hourly. Delete that line; the mode can go once no crontab carries it.
#
# THE ANALYTICS GUARD. The CLI the resolution order below lands on can predate
# the `analyze` subcommand (an older `~/.local/bin/atif-sql` wins over the
# workspace venv). The llm lane therefore probes `atif-sql --help` first
# and, when `analyze` is absent, log "analytics not yet installed, skipping"
# and exit 0 — an armed crontab line is a no-op against a CLI that cannot serve
# it, not an hourly error. The selftest
# (scripts/atif-sql-refresh-selftest.sh) pins this guard by actually running
# this script against a shimmed CLI with and without `analyze`.
#
# EVERY HELP PROBE READS THE WHOLE HELP. The absence guards (analyze, embed,
# lake, Codex's --agent twice, the probe's --vector-probe) ask the CLI's
# --help whether a command or flag exists. Piped straight into `grep -q`
# under pipefail, grep exits at the first match, the CLI's next write meets a
# closed pipe, the CLI exits nonzero, and the guard reads "absent" with the
# thing right there. `status --help | grep -q -- --agent` did that 20 times
# in 20 against the real CLI (2026-11-03), so the llm lane's Codex status dump
# skipped every night. Each guard captures the help into a variable and greps
# a here-string instead, and the selftest's shims print help long enough to
# fail the piped shape.
#
# ONE LOCK PER MODE — load-bearing. The lock file name carries $MODE, so a slow
# materialize run can never starve the nightly llm tick. Two runs of the SAME
# mode must not overlap (two writers to one corpus/watermark is corruption),
# which is what the per-mode lock preserves. flock is NONBLOCKING: a busy lane
# means SKIP this tick, never queue behind it.
#
# THE LOG ROTATES ITSELF. Every lane appends to one log,
# $RUN_DIR/atif-sql-refresh.log, and nothing else trims it. Once a lane holds
# its own lock it checks the log's size. Past ATIF_SQL_REFRESH_LOG_MAX_SIZE
# (default 10M: a byte count, or one with a K, M or G suffix in powers of
# 1024; `off` never rotates) it shifts .log.1 to .log.2 and so on, renames the
# log to .log.1, and keeps the newest ATIF_SQL_REFRESH_LOG_KEEP rotated files
# (default 3, at most 999). The rules, each with its reason:
#   * A rotated file is the log's name, a dot, and a number from 1 to 999
#     with no leading zero. Rotation deletes and shifts only those names, and
#     `atif-sql cron status` reads only those. A neighbor under any other
#     name (a copy set aside as .log.bak.7 or .log.20261209) is the
#     operator's file and is never touched.
#   * Rotation takes its own lock (atif-sql-refresh-rotate.lock), nonblocking
#     like the lane locks. Lanes of different modes run side by side, and two
#     of them shifting the same files would rename one's fresh .log.1 over the
#     other's. A lane that finds the lock busy leaves the rotation to its
#     holder. The winner measures the log again under the lock, so a lane
#     that measured the old log can't rotate the new one.
#   * It renames, and never copies or truncates, so no lane loses a line. A
#     CLI call another lane started before the rename keeps appending through
#     the descriptor it holds, and those lines land in the renamed file; each
#     `log` call opens the log by name and lands in the new one.
#   * `atif-sql cron status` and the vector probe's median read the rotated
#     files with the live one, oldest first, so a lane whose last run sits in
#     .log.1 still reports it. The file that falls off the end (past KEEP) is
#     the only history either loses.
#   * A malformed size or count refuses the lane (exit 64, FATAL in the log),
#     the same as a malformed memory budget. So does a size of 0 or one of
#     more than nine digits. A limit of nothing would rotate on every tick,
#     because the rotation notice alone is over it, and KEEP+1 ticks later
#     the whole history would be gone; `off` is the spelling for no limit.
#     Nine digits keep the largest size inside 64-bit arithmetic. A limit
#     smaller than what one tick writes rotates on every tick the same way.
#
# COST POSTURE (CONTRACT-V2 §Cost guards): `analyze` defaults dry_run=true;
# `--no-dry-run` appears exactly ONCE in this file's executable code, in the
# llm lane, and the selftest counts it.
#
# ONE OR MORE CORPORA PER TICK. The primary Claude config root is
# ${CLAUDE_CONFIG_DIR:-$HOME/.claude}. Extra roots come from
# ATIF_SQL_EXTRA_CONFIG_DIRS, a colon-separated list of config-dir paths: an
# group of automated agents gets its own isolated config root so a run cannot mutate the
# operator's live session state, and each such root is its own corpus.
#
# THE CODEX PASS (materialize lane only). Codex CLI keeps its own transcripts
# at ${CODEX_HOME:-$HOME/.codex}/sessions, which no CLAUDE_CONFIG_DIR names, so
# it is not one of the corpora above: it is one extra materialize pass with
# `--agent codex`, run after them, with ATIF_SQL_SOURCE_ROOT UNEXPORTED so the
# flag's own default root wins. Guards, all of them exit-0 skips:
#   * no ${CODEX_HOME:-$HOME/.codex}/sessions -> nothing to materialize;
#   * a CLI whose `materialize --help` lacks `--agent` -> the resolved CLI
#     predates Codex support (log "codex not yet supported, skipping"), the same
#     shape as the analyze/embed absence guards;
#   * ATIF_SQL_CORPUS_ROOT set in the environment -> that pinned root belongs to
#     the Claude corpus, and one corpus holds ONE agent (docs/CONTRACT.md), so
#     writing Codex sessions into it would corrupt the corpus. Set
#     ATIF_SQL_CODEX_CORPUS_ROOT to say where Codex should go instead. A
#     CODEX_CORPUS_ROOT that itself points at a Claude corpus is caught one
#     layer down: materialize reads the corpus's own meta.agent and exits 78
#     rather than deleting the other agent's sessions as ghosts.
# A PERMANENT CODEX SKIP IS AN OPERATOR SIGNAL, not a steady state: the resolved
# CLI (see CLI RESOLUTION below) can be an older `uv tool install` that predates
# `--agent`, and then every tick logs "codex not yet supported" forever while the
# Codex corpus quietly ages. If that line repeats, reinstall the tool
# (`uv tool install --force atif-sql`) rather than reading it as normal.
#
# Embedding does NOT piggyback on the Codex pass: `atif-sql embed` takes no
# --agent, so it would need the Codex corpus root threaded in explicitly. That
# is a deliberate deferral, not an oversight — the Codex corpus stays fresh, and
# semantic search over it stays a follow-up.
#
# atif-corpus resolves its source root from ATIF_SQL_SOURCE_ROOT
# (= <config-dir>/projects), BUT its default corpus-root slug derives from
# CLAUDE_CONFIG_DIR — setting only ATIF_SQL_SOURCE_ROOT points one corpus's
# source at another root's transcripts while the corpus root still slugs the
# primary default (verified live 2026-08-23: two corpora collapse onto one
# slug). So each tick exports BOTH
# CLAUDE_CONFIG_DIR=<config-dir> and ATIF_SQL_SOURCE_ROOT=<config-dir>/projects,
# keeping source_root and the corpus slug coherent per corpus.
#
# CLI RESOLUTION (decided + documented): $ATIF_SQL_CLI override (the selftest's
# shim hook) -> ~/.local/bin/atif-sql (a `uv tool install`, when one is
# present) -> <this repo>/.venv/bin/atif-sql (the workspace venv, present by
# construction after `uv sync --all-packages`). The venv console script IS the
# "uv-run fallback from the repo" without `uv run`'s implicit-sync side effect,
# which an unattended cron must not trigger.
#
# Arm with ONE user-crontab line per lane (`atif-sql cron install` prints this
# block; check `crontab -l` first — no tool writes the crontab silently):
#   */10 * * * * <repo>/scripts/atif-sql-refresh.sh materialize >> <repo>/scripts/.run/atif-sql-refresh.cron.log 2>&1   # Claude Code corpora + the Codex pass
#   20  10 * * * <repo>/scripts/atif-sql-refresh.sh llm         >> <repo>/scripts/.run/atif-sql-refresh.cron.log 2>&1
#   40   3 * * * <repo>/scripts/atif-sql-refresh.sh compact     >> <repo>/scripts/.run/atif-sql-refresh.cron.log 2>&1
#
# THE COMPACT LANE takes its own lock like every lane, and then the
# MATERIALIZE lane's lock too, waiting up to
# ATIF_SQL_REFRESH_COMPACT_WAIT_SECONDS (default 1800) for a running
# materialize tick to finish. Holding it keeps every materialize tick (the lake's
# only writer) out while compact runs: a tick that fires meanwhile logs a skip
# and the next one catches up. The CLI's own writer lock would serialize the
# two anyway; the lane lock keeps a materialize tick from waiting inside it
# for the whole compaction. A materialize tick still running after the wait
# means compact skips this night (logged), never that it runs beside a writer.
# A CLI without `lake` (it predates the lake) skips with one line, the same
# shape as the analyze and embed absence guards.
#
# THE VECTOR PROBE runs in the compact lane after compaction, once per corpus
# above. `search --mode dense` reads no vector index: it ranks every stored vector, so what
# it pays grows with the store. `atif-sql status --vector-probe` times that
# same exact scan with no model call, and the lane logs one line per corpus:
# `vector-probe <corpus>: rows=<vectors> scan_s=<seconds>`. The rules, each
# with its reason:
#   * It runs whether compaction ran, skipped or failed. The store isn't the
#     lake, and a missed night is a missing sample. When compaction ran, the
#     lane still holds the materialize lock, so no embed tick appends to the
#     store mid-scan.
#   * When the median scan_s of the corpus's last 7 probe lines in this log
#     passes 2.0 s, the lane also logs a TRIP line. At 2.0 s the scan becomes
#     the largest part of a `search --mode dense`, so that's the point where routing it
#     through a Lance vector index (lance_vector_search) pays off. It's the median of
#     7 so one cold-cache or contended night can't trip it, and with fewer
#     than 7 lines there's no median yet. The lines are matched by corpus
#     name, so renumbering ATIF_SQL_EXTRA_CONFIG_DIRS mixes two stores' history.
#   * A failing probe logs a WARN line and never changes the lane's exit
#     code: it's a measurement, and the exit reports the lake's maintenance.
#   * A corpus with no embeddings store (exit 2) logs one skip line. A CLI
#     whose `status` lacks `--vector-probe` (it predates the probe) skips with
#     one line, the same shape as the other absence guards.
#
# CREDENTIALS UNDER CRON. Cron starts a lane with a bare environment, so a
# credential exported in a login shell never reaches it. Two files stand in,
# both read at run time, after the lane is inside its memory scope:
#   * ATIF_SQL_BEDROCK_TOKEN_FILE: one Bedrock API key, for a lane that calls
#     Amazon Bedrock (without it the AWS credential chain serves, an instance
#     role for one).
#   * ATIF_SQL_API_KEYS_FILE (default ~/.atif-sql/api-keys.env): the vendors'
#     own API keys, for a lane whose model host or embedding provider is a
#     vendor's API. One NAME=value line per key. The rules, each with its
#     reason:
#       - The file is PARSED, never sourced. A sourced file runs whatever it
#         holds with this user's rights; here a line is a name and a value
#         and nothing in it is evaluated.
#       - Only OPENAI_API_KEY, ANTHROPIC_API_KEY, GOOGLE_API_KEY,
#         GEMINI_API_KEY and CO_API_KEY are taken. Any other line is counted
#         and reported by its line number alone, so a file that also holds
#         PATH or LD_PRELOAD cannot change what a lane runs, and a line that
#         is a pasted key with no name never reaches the log.
#       - The file must be a regular file this user owns, with no permission
#         for group or others (chmod 600). One that anybody else can read is
#         not read, and the lane says so once per tick: the key in it should
#         be taken as already seen.
#       - A value is what follows the first `=`, minus the whitespace around
#         it. One that opens with a quote runs to the next quote of the same
#         kind, and a comment may follow it. One with no quotes is taken
#         whole. A line whose value cannot be read as one key (a comment
#         after an unquoted value, a quote never closed, other text after
#         the closing quote) loads nothing and is reported by its number:
#         a guess would hand a vendor part of a comment as a key, and the
#         lane would then stop on the refusal. An empty value exports
#         nothing: an SDK takes "" for a key and fails on it.
#       - A UTF-8 byte-order mark before the first line is dropped, and the
#         file is read as bytes whatever the locale.
#       - No file at the default path says nothing. A file that
#         ATIF_SQL_API_KEYS_FILE names and that is not there is reported
#         once per tick.
#       - A name the file sets replaces an inherited one, as the token file's
#         does, so a rotated key is the one the next tick uses. A name it does
#         not set keeps whatever the environment holds.
#       - No value is ever written to the log, and shell tracing is turned
#         off around both reads and around the hand-over to a command, so
#         `bash -x` on this script prints no key.
#       - A key goes to `embed`, `analyze --no-dry-run` and `status` and to
#         no other command (see THE KEYS ARE HELD HERE). The compact lane
#         calls no model and is given no key, inherited ones included.
#   Which host and which provider a lane calls are not secrets: set
#   ATIF_SQL_LLM_HOST and ATIF_SQL_EMBED_PROVIDER on crontab lines of their
#   own above the lanes. A key never goes on a crontab line, which
#   `crontab -l` prints.
#
# scripts/atif-sql-refresh-selftest.sh asserts this file's flags against the
# installed CLI's --help; run it after every atif-sql upgrade.
set -uo pipefail

# Env hygiene: cron's env is minimal, but this script is ALSO run by hand
# during an incident from a shell carrying who-knows-what. Pin the identity
# trio ONCE, from the invoking environment, so every lane and every corpus in
# this tick resolves the same $HOME. ATIF_SQL_HOME / ATIF_SQL_USER override it
# for a cron context that must read a different account's transcripts than the
# one the crontab belongs to. PATH covers coreutils + util-linux flock only.
ATIF_SQL_HOME="${ATIF_SQL_HOME:-${HOME:-}}"
[ -n "$ATIF_SQL_HOME" ] || ATIF_SQL_HOME="$(getent passwd "$(id -u)" | cut -d: -f6)"
[ -n "$ATIF_SQL_HOME" ] || { echo "FATAL: cannot resolve a home directory — set ATIF_SQL_HOME" >&2; exit 1; }
export HOME="$ATIF_SQL_HOME"
export USER="${ATIF_SQL_USER:-$(id -un)}"
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

# AWS_PROFILE must NOT reach a Bedrock call: an inherited profile name with no
# matching entry in ~/.aws/config makes botocore raise FileNotFoundError at
# credential resolution, killing the lane before it reaches Bedrock at all.
# Unattended runs that call Bedrock authenticate from the bearer token below
# or from the default credential chain, never from a named profile.
unset AWS_PROFILE AWS_DEFAULT_PROFILE

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$SCRIPT_DIR")"
RUN_DIR="${ATIF_SQL_REFRESH_RUN_DIR:-$SCRIPT_DIR/.run}"
mkdir -p "$RUN_DIR"
LOG="$RUN_DIR/atif-sql-refresh.log"
log() { echo "$(date -Is) $*" >> "$LOG"; }

# Normalize the mode BEFORE it names a lock file, so two spellings of one lane
# cannot take two different locks and run concurrently. The lane is a required
# argument — an unarmed default would let a typo'd crontab line silently run
# the wrong plane.
case "${1:-}" in
  materialize|mat)   MODE=materialize ;;
  llm|--llm)         MODE=llm ;;
  compact|lake-compact) MODE=compact ;;
  structural|struct)
    # Removed lane (see header): one line, exit 0, nothing else runs.
    log "[structural] lane removed 2026-09-27 (cluster/terms/community cut); delete the :17 crontab line"
    exit 0 ;;
  *) log "FATAL: unknown mode '${1:-}' (expected: materialize | llm | compact)"; exit 64 ;;
esac

# MEMORY CAP PER LANE. Each lane re-execs itself ONCE inside a transient
# systemd user scope with a hard MemoryMax (and no swap), so a lane that
# outgrows its budget is ended inside its own cgroup instead of pushing the
# shared user slice to its limit. On 2026-09-25 01:43Z the user slice hit
# its 110 GiB MemoryMax with the (since removed) structural lane holding
# 6.5 GB and a materialize tick running; the kernel's OOM choice landed in an
# unrelated service and took it down. The re-exec happens BEFORE the lane lock is taken,
# so the capped copy owns the lock and the single-flight rules below are
# unchanged. ATIF_SQL_REFRESH_MEMORY_MAX_<LANE> overrides a lane's budget
# (any systemd size, e.g. 16G); `off` runs uncapped. With no reachable user
# manager the lane runs uncapped and logs that it did.
#
# Budgets are measured peaks plus headroom (2026-09-25, 236k-embedding primary
# corpus). materialize is
# set by its embed piggyback, not by materialize: DuckDB sizes memory_limit to
# 80% of the scope's MemoryMax, and reading the corpus's 907 MB session needs
# a limit between 16 and 20 GiB — MemoryMax=20G failed with OutOfMemory, 24G
# passed. llm parses that same session in ~1.8 GB. Lower materialize only
# after the embed pass stops re-reading unchanged sessions.
#
# compact gets an EXPLICIT DuckDB budget as well as the scope: `lake compact
# --memory-limit` (default 2GiB, the lake writer's own ceiling; override with
# ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT). Left to size itself from the host,
# a cgroup full of page cache once sized it at the floor and the merge ran
# out of memory. Merging a lake that a full re-conversion left in thousands of
# small files peaked just above that budget in RSS, so the 4G scope is the
# budget plus DuckDB's own overhead plus headroom.
case "$MODE" in
  materialize) mem_max_default=24G ;;
  llm)         mem_max_default=8G ;;
  compact)     mem_max_default=4G ;;
esac
COMPACT_MEMORY_LIMIT="${ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT:-2GiB}"
if [ "$MODE" = compact ] && ! [[ "$COMPACT_MEMORY_LIMIT" =~ ^[0-9]+(MiB|GiB|MB|GB)$ ]]; then
  log "FATAL: ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT='$COMPACT_MEMORY_LIMIT' is not a size like 2GiB"
  exit 64
fi
mem_max_var="ATIF_SQL_REFRESH_MEMORY_MAX_${MODE^^}"
MEM_MAX="${!mem_max_var:-$mem_max_default}"
# A malformed budget would make systemd-run refuse AFTER the exec, leaving the
# only trace in cron's stderr — refuse it here, in the lane log, instead.
if ! [[ "$MEM_MAX" =~ ^([0-9]+[KMGT]?|off)$ ]]; then
  log "FATAL: $mem_max_var='$MEM_MAX' is not a size like 12G (or 'off')"
  exit 64
fi
if [ -n "${ATIF_SQL_REFRESH_IN_SCOPE:-}" ]; then
  log "[$MODE] capped: MemoryMax=$MEM_MAX, no swap, in $(sed -n 's|^0::.*/||p' /proc/self/cgroup)"
elif [ "$MEM_MAX" != off ]; then
  # cron exports neither variable; `systemd-run --user` needs the user bus.
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
  manager_state="$(systemctl --user is-system-running 2>/dev/null)"
  if command -v systemd-run >/dev/null 2>&1 && case "$manager_state" in ""|offline|unknown) false ;; *) true ;; esac; then
    export ATIF_SQL_REFRESH_IN_SCOPE=1
    exec systemd-run --user --scope --quiet --collect --unit "atif-sql-refresh-$MODE-$$" \
      -p MemoryMax="$MEM_MAX" -p MemorySwapMax=0 \
      "$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")" "$MODE"
  fi
  log "[$MODE] no systemd user manager (state '${manager_state:-none}') — running WITHOUT the $MEM_MAX memory cap"
fi

# The rotated Bedrock bearer token, read at RUN TIME from
# $ATIF_SQL_BEDROCK_TOKEN_FILE and never frozen: rotation rewrites the file's
# contents under a live crontab. Export only when non-empty — botocore treats
# "" as a real broken credential and skips the default chain entirely. With
# no token file, credentials resolve from the default chain (instance role,
# SSO cache), and the llm lane may say so: see THE MISSING-TOKEN WARNING,
# below the analytics guard, where the CLI can be asked which host it calls.
#
# Shell tracing is off from here to the end of the key file's read (see
# CREDENTIALS UNDER CRON): a traced shell prints each command with its
# values expanded, and both reads handle a credential.
case "$-" in *x*) xtrace_was_on=1; set +x ;; *) xtrace_was_on=0 ;; esac
TOKEN_FILE="${ATIF_SQL_BEDROCK_TOKEN_FILE:-$HOME/.cache/bedrock-keys/current.token}"
bedrock_token_loaded=0
if [ -s "$TOKEN_FILE" ]; then
  AWS_BEARER_TOKEN_BEDROCK="$(cat "$TOKEN_FILE")"
  export AWS_BEARER_TOKEN_BEDROCK
  bedrock_token_loaded=1
fi

# THE API KEYS FILE (see CREDENTIALS UNDER CRON). No file at the default path
# is the ordinary state of an install that calls Amazon Bedrock or no model
# at all, and says nothing. A path ATIF_SQL_API_KEYS_FILE names is one
# somebody expects keys from, so its absence is reported.
API_KEYS_FILE="${ATIF_SQL_API_KEYS_FILE:-$HOME/.atif-sql/api-keys.env}"

# THE KEYS ARE HELD HERE AND HANDED TO THE COMMANDS THAT USE ONE. API_KEYS
# maps each of the five names to its value: the keys file's, else the one the
# lane inherited. The names are then taken out of this shell's environment,
# so a command gets a key only through with_api_keys:
#   * `embed` and `analyze --no-dry-run`, which can call a paid model;
#   * `status`, which calls no model and reports whether each key is present
#     (the embed marker's cause and the status dump in the log read that).
# `materialize`, the Codex pass, every --help probe and the whole compact
# lane are started without one: they call no model, and a key a command
# never holds is one it cannot leak into a log or a crash report.
API_KEY_NAMES=(OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY GEMINI_API_KEY CO_API_KEY)
declare -A API_KEYS=()
for key_name in "${API_KEY_NAMES[@]}"; do
  if [ -n "${!key_name:-}" ]; then API_KEYS[$key_name]="${!key_name}"; fi
  unset "$key_name"
done
unset key_name

with_api_keys() {
  # Run "$@" with the held keys in its environment. A subshell, so the
  # exports end with the command, and untraced, so `bash -x` prints no value.
  # The keys travel in the environment and never as arguments.
  (
    set +x
    for key_name in "${!API_KEYS[@]}"; do
      export "$key_name=${API_KEYS[$key_name]}"
    done
    exec "$@"
  )
}

load_api_keys() {
  # The file is read as bytes in every locale: a UTF-8 locale would refuse a
  # line that holds a byte sequence it cannot decode, and the byte-order mark
  # below is three bytes whatever the locale calls them.
  local LC_ALL=C
  if [ ! -e "$API_KEYS_FILE" ]; then
    if [ -n "${ATIF_SQL_API_KEYS_FILE:-}" ]; then
      log "WARN: ATIF_SQL_API_KEYS_FILE names $API_KEYS_FILE, which is not there (or sits in a directory this user cannot search): no API key loaded from it"
    fi
    return 0
  fi
  if [ ! -f "$API_KEYS_FILE" ] || [ ! -r "$API_KEYS_FILE" ]; then
    log "WARN: $API_KEYS_FILE is not a regular file this user can read — no API key loaded from it"
    return 0
  fi
  if [ ! -O "$API_KEYS_FILE" ]; then
    log "WARN: $API_KEYS_FILE belongs to another user — no API key loaded from it"
    return 0
  fi
  local mode
  mode="$(stat -L -c %a "$API_KEYS_FILE" 2>/dev/null)"
  if [ -z "$mode" ]; then
    # Nothing is known about who can read the file, so nothing is claimed.
    log "WARN: the mode of $API_KEYS_FILE could not be read (\`stat -L -c %a\` failed), so who else can read the file is unknown: no API key loaded from it"
    return 0
  fi
  if ! [[ "$mode" =~ ^[0-7]?[0-7]00$ ]]; then
    log "WARN: $API_KEYS_FILE has mode $mode, which lets group or others at it — no API key loaded from it (chmod 600 it, and replace any key it holds)"
    return 0
  fi
  local line name value quote rest number=0 ignored="" unclear=""
  while IFS= read -r line || [ -n "$line" ]; do
    number=$((number + 1))
    # A UTF-8 byte-order mark, which some editors write before the first
    # line, is not part of the first name.
    if [ "$number" -eq 1 ]; then line="${line#$'\xef\xbb\xbf'}"; fi
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#.*)?$ ]] && continue
    if ! [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=(.*)$ ]]; then
      ignored="$ignored $number"
      continue
    fi
    name="${BASH_REMATCH[2]}"
    value="${BASH_REMATCH[3]}"
    case "$name" in
      OPENAI_API_KEY|ANTHROPIC_API_KEY|GOOGLE_API_KEY|GEMINI_API_KEY|CO_API_KEY) ;;
      *) ignored="$ignored $number"; continue ;;
    esac
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    case "$value" in
      \"*|\'*)
        # A quoted value runs to the next quote of the same kind. What
        # follows that may be nothing or a comment. A quote that is never
        # closed, or other text after the closing one, is no one value.
        quote="${value:0:1}"
        rest="${value:1}"
        if [[ "$rest" != *"$quote"* ]] || ! [[ "${rest#*"$quote"}" =~ ^[[:space:]]*(#.*)?$ ]]; then
          unclear="$unclear $number"
          continue
        fi
        value="${rest%%"$quote"*}"
        ;;
      *)
        # Unquoted, a `#` after whitespace is a comment to a shell and part
        # of the value to a parser that takes the line whole. Neither guess
        # is safe with a credential, so the line loads nothing.
        if [[ "$value" =~ [[:space:]]# ]]; then
          unclear="$unclear $number"
          continue
        fi
        ;;
    esac
    [ -n "$value" ] || continue
    API_KEYS[$name]="$value"
  done < "$API_KEYS_FILE"
  if [ -n "$ignored" ]; then
    log "WARN: $API_KEYS_FILE: ignored line(s)$ignored — each line is NAME=value, and NAME one of OPENAI_API_KEY, ANTHROPIC_API_KEY, GOOGLE_API_KEY, GEMINI_API_KEY, CO_API_KEY"
  fi
  if [ -n "$unclear" ]; then
    log "WARN: $API_KEYS_FILE: line(s)$unclear not loaded: the value has a comment after it and no quotes around it, or a quote that is never closed, or text after its closing quote that is not a comment. Write NAME=\"value\", and put a comment after the closing quote or on a line of its own"
  fi
}
if [ "$MODE" != compact ]; then
  load_api_keys
fi

# WHAT AN EMBED FAILURE CAN DEPEND ON BESIDE THE STORE AND THE PROVIDER (see
# TERMINAL vs TRANSIENT below): the keys file, the embedding model and the
# vector width. Each is recorded as a state that differs when the thing
# changes and never as the thing:
#   * the keys file by its modification time and size, read with stat and
#     never from its content, so a replaced key is seen though a refused key
#     and a good one are both "present";
#   * ATIF_SQL_EMBED_MODEL_ID and ATIF_SQL_OUTPUT_DIMENSION by a checksum and
#     length of the value, because the CLI never repeats a setting's value in
#     the lane log (a variable can hold a secret by mistake) and the marker's
#     cause is logged when it clears.
# Read here, where tracing is off, because a traced shell would print the
# values as it hashed them.
setting_state() {
  # $1 = a variable's name. "-" when it is unset or empty.
  if [ -z "${!1:-}" ]; then
    printf -- '-\n'
  else
    printf '%s' "${!1}" | cksum | tr ' ' '/'
  fi
}
API_KEYS_STATE="$(stat -L -c '%.9Y %s' "$API_KEYS_FILE" 2>/dev/null)"
EMBED_SETTINGS_STATE="keys file ${API_KEYS_STATE:-absent}; model $(setting_state ATIF_SQL_EMBED_MODEL_ID); width $(setting_state ATIF_SQL_OUTPUT_DIMENSION)"
if [ "$xtrace_was_on" = 1 ]; then set -x; fi

# CORPUS ROOTS, in tick order: the primary root first, then every
# ATIF_SQL_EXTRA_CONFIG_DIRS entry. Resolved once, before any lane runs — see
# the header for why each corpus exports both CLAUDE_CONFIG_DIR and
# ATIF_SQL_SOURCE_ROOT.
PRIMARY_CONFIG_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
CORPUS_NAMES=(primary)
CORPUS_DIRS=("$PRIMARY_CONFIG_DIR")
if [ -n "${ATIF_SQL_EXTRA_CONFIG_DIRS:-}" ]; then
  IFS=: read -r -a extra_config_dirs <<< "$ATIF_SQL_EXTRA_CONFIG_DIRS"
  for i in "${!extra_config_dirs[@]}"; do
    [ -n "${extra_config_dirs[$i]}" ] || continue
    CORPUS_NAMES+=("extra$((i + 1))")
    CORPUS_DIRS+=("${extra_config_dirs[$i]}")
  done
fi

# A config root can sit on a nofail mount; a cron run firing before it lands
# must not half-refresh against a missing tree.
[ -d "$PRIMARY_CONFIG_DIR" ] || { log "FATAL: $PRIMARY_CONFIG_DIR not present"; exit 1; }

# CLI resolution — see the header for the decision record.
if [ -n "${ATIF_SQL_CLI:-}" ]; then
  ATIF_SQL="$ATIF_SQL_CLI"
elif [ -x "$HOME/.local/bin/atif-sql" ]; then
  ATIF_SQL="$HOME/.local/bin/atif-sql"
else
  ATIF_SQL="$ROOT/.venv/bin/atif-sql"
fi
[ -x "$ATIF_SQL" ] || { log "FATAL: $ATIF_SQL not executable (run \`uv sync --all-packages\` in $ROOT)"; exit 1; }

# SINGLE-FLIGHT PER MODE. flock with a nonblocking guard: a still-running run
# of THIS mode means SKIP this tick, not queue behind it. A different mode is
# free to proceed — see the header.
LOCK="$RUN_DIR/atif-sql-refresh-$MODE.lock"
PIDFILE="$RUN_DIR/atif-sql-refresh-$MODE.pid"
exec 9>"$LOCK"
if ! flock -n 9; then
  log "skip[$MODE]: a $MODE run is already going (pid $(cat "$PIDFILE" 2>/dev/null || echo '?'))"
  exit 0
fi
echo $$ > "$PIDFILE"

# LOG ROTATION (see header). Once per tick, by a lane that holds its own lock,
# before any CLI call of this tick opens the log. fd 7 holds the rotation lock
# for the renames only and is closed before anything else runs, so no CLI call
# can inherit it.
LOG_MAX_SIZE="${ATIF_SQL_REFRESH_LOG_MAX_SIZE:-10M}"
LOG_KEEP="${ATIF_SQL_REFRESH_LOG_KEEP:-3}"
if ! [[ "$LOG_MAX_SIZE" =~ ^([1-9][0-9]{0,8}[KMG]?|off)$ ]]; then
  log "FATAL: ATIF_SQL_REFRESH_LOG_MAX_SIZE='$LOG_MAX_SIZE' is not a size like 10M: 1 to 9 digits, the first not 0, then K, M or G if wanted (or 'off' to never rotate)"
  exit 64
fi
# What names a rotated file: the suffix after "$LOG." (see header). KEEP is
# held to the same shape, so every file rotation makes is one it recognizes.
ROTATED_SUFFIX_RE='^[1-9][0-9]{0,2}$'
if ! [[ "$LOG_KEEP" =~ $ROTATED_SUFFIX_RE ]]; then
  log "FATAL: ATIF_SQL_REFRESH_LOG_KEEP='$LOG_KEEP' is not a count from 1 to 999"
  exit 64
fi

log_over_limit() {
  # True when the live log holds more than $1 bytes. A log another lane
  # renamed away this instant has no size and is not over any limit.
  local size
  size="$({ wc -c < "$LOG"; } 2>/dev/null)"
  [ -n "$size" ] && [ "$size" -gt "$1" ]
}

rotate_log() {
  [ "$LOG_MAX_SIZE" != off ] || return 0
  local max_bytes n old
  n="${LOG_MAX_SIZE%[KMG]}"
  case "$LOG_MAX_SIZE" in
    *K) max_bytes=$((n * 1024)) ;;
    *M) max_bytes=$((n * 1024 * 1024)) ;;
    *G) max_bytes=$((n * 1024 * 1024 * 1024)) ;;
    *)  max_bytes=$((n)) ;;
  esac
  log_over_limit "$max_bytes" || return 0
  exec 7>"$RUN_DIR/atif-sql-refresh-rotate.lock"
  if flock -n 7 && log_over_limit "$max_bytes"; then
    # Drop what the shift below would push past KEEP (and anything a larger
    # KEEP left behind), then shift oldest first so no rename lands on a file
    # that is still wanted. The whole suffix after "$LOG." has to be a
    # rotation number: the text after the last dot would also match a copy
    # someone set aside as .log.bak.7.
    for old in "$LOG".*; do
      n="${old#"$LOG".}"
      if [[ "$n" =~ $ROTATED_SUFFIX_RE ]] && [ "$n" -ge "$LOG_KEEP" ]; then rm -f "$old"; fi
    done
    for ((n = LOG_KEEP - 1; n >= 1; n--)); do
      if [ -f "$LOG.$n" ]; then mv -f "$LOG.$n" "$LOG.$((n + 1))"; fi
    done
    mv -f "$LOG" "$LOG.1"
    log "log rotated past $LOG_MAX_SIZE: earlier lines are in $LOG.1 (keeping $LOG_KEEP rotated files)"
  fi
  exec 7>&-
}
rotate_log

retained_log() {
  # Every line rotation has kept, oldest first: the rotated files from the
  # highest suffix down, then the live log.
  local n
  for ((n = LOG_KEEP; n >= 1; n--)); do
    if [ -f "$LOG.$n" ]; then cat "$LOG.$n"; fi
  done
  if [ -f "$LOG" ]; then cat "$LOG"; fi
}

# THE LANE LOCK IS HELD BY THE OPEN DESCRIPTOR, NOT BY THIS PID, so every
# `atif-sql` call below closes fd 9 (`9>&-`). A descendant that inherits it
# keeps the lane locked for as long as the descendant lives — a lane that
# stops doing work while every log line still reads like a clean single-flight.
# The parent keeps its own fd 9, so single-flight is unaffected.

# THE COMPACT LANE (see header): lake-wide, so it runs once and exits here,
# before the per-corpus loop. fd 8 holds the materialize lane's lock for the
# whole run; every CLI call closes it (`8>&-`) like fd 9.
run_compact() {
  local top_help
  top_help="$("$ATIF_SQL" --help 2>/dev/null 8>&- 9>&-)"
  if ! grep -qw lake <<< "$top_help"; then
    log "[compact] lake not yet installed, skipping"
    return 0
  fi
  local wait_seconds="${ATIF_SQL_REFRESH_COMPACT_WAIT_SECONDS:-1800}"
  exec 8>"$RUN_DIR/atif-sql-refresh-materialize.lock"
  if ! flock -w "$wait_seconds" 8; then
    log "skip[compact]: a materialize run held its lock for over ${wait_seconds}s; compact waits for tomorrow"
    return 0
  fi
  if ! "$ATIF_SQL" lake compact --memory-limit "$COMPACT_MEMORY_LIMIT" --format json >> "$LOG" 2>&1 8>&- 9>&-; then
    log "[compact] lake compact FAILED (see above)"
    return 1
  fi
  log "[compact] lake compact ok"
}

# THE VECTOR PROBE (see header). The threshold and window live here, once,
# because the TRIP line quotes both.
VECTOR_PROBE_TRIP_S=2.0
VECTOR_PROBE_NIGHTS=7

vector_probe_median() {
  # Median scan_s of the last VECTOR_PROBE_NIGHTS probe lines for corpus $1,
  # or nothing while fewer exist. Only `rows=` lines are samples: TRIP and
  # WARN lines carry no timing of their own. It reads the rotated files too,
  # or each rotation would leave the tripwire without a median for a week.
  local values
  values="$(retained_log | grep -F "vector-probe $1: rows=" \
    | sed -n 's/.* scan_s=\([0-9][0-9.]*\)$/\1/p' | tail -n "$VECTOR_PROBE_NIGHTS")"
  [ "$(printf '%s\n' "$values" | grep -c .)" -eq "$VECTOR_PROBE_NIGHTS" ] || return 0
  printf '%s\n' "$values" | sort -g | sed -n "$(((VECTOR_PROBE_NIGHTS + 1) / 2))p"
}

run_vector_probes() {
  # Never fails: every outcome is a log line, and the caller ignores the status.
  # The help is read whole first (see EVERY HELP PROBE READS THE WHOLE HELP).
  local status_help
  status_help="$("$ATIF_SQL" status --help 2>/dev/null 8>&- 9>&-)"
  if ! grep -q -- '--vector-probe' <<< "$status_help"; then
    log "[compact] vector-probe not yet installed, skipping"
    return 0
  fi
  local i name config_dir out rc rows scan_s median
  for i in "${!CORPUS_NAMES[@]}"; do
    name="${CORPUS_NAMES[$i]}"
    config_dir="${CORPUS_DIRS[$i]}"
    [ -d "$config_dir/projects" ] || continue
    rc=0
    out="$(CLAUDE_CONFIG_DIR="$config_dir" ATIF_SQL_SOURCE_ROOT="$config_dir/projects" \
      "$ATIF_SQL" status --vector-probe --format json 2>>"$LOG" 8>&- 9>&-)" || rc=$?
    if [ "$rc" -eq 2 ]; then
      log "vector-probe $name: no embeddings store, skipped"
      continue
    fi
    rows="$(printf '%s\n' "$out" | sed -n 's/.*"vector_rows": *\([0-9][0-9]*\).*/\1/p' | head -n 1)"
    scan_s="$(printf '%s\n' "$out" | sed -n 's/.*"scan_s": *\([0-9][0-9.]*\).*/\1/p' | head -n 1)"
    if [ "$rc" -ne 0 ] || [ -z "$rows" ] || [ -z "$scan_s" ]; then
      log "WARN: vector-probe $name: probe failed (exit $rc, see above); the lane's exit is unchanged"
      continue
    fi
    log "vector-probe $name: rows=$rows scan_s=$scan_s"
    median="$(vector_probe_median "$name")"
    if [ -n "$median" ] && awk -v m="$median" -v t="$VECTOR_PROBE_TRIP_S" 'BEGIN { exit !(m > t) }'; then
      log "vector-probe $name: TRIP median_${VECTOR_PROBE_NIGHTS}=$median (exact scan over ${VECTOR_PROBE_TRIP_S} s; route search through a vector index)"
    fi
  done
  return 0
}

if [ "$MODE" = compact ]; then
  overall=0
  run_compact || overall=1
  run_vector_probes
  log "refresh complete (mode=$MODE, exit=$overall)"
  exit "$overall"
fi

# THE ANALYTICS GUARD (see header). Probed once — the subcommand's existence
# does not vary per corpus.
if [ "$MODE" != materialize ]; then
  top_help="$("$ATIF_SQL" --help 2>/dev/null 9>&-)"
  if ! grep -qw analyze <<< "$top_help"; then
    log "[$MODE] analytics not yet installed, skipping"
    exit 0
  fi
fi

# THE MISSING-TOKEN WARNING. With no token file, a call to Amazon Bedrock
# uses what the AWS credential chain finds. Whether the llm lane calls Amazon
# Bedrock at all is the CLI's to say: it reads ATIF_SQL_LLM_HOST and each
# stage's model setting from the environment and from a .env file in the
# working directory, and this script sees only the first. So the lane asks
# `atif-sql status`, which lists the hosts the analyze stages resolve to,
# and warns when Amazon Bedrock is one of them. A status report that names
# no model host at all comes from a CLI older than the choice of host, whose
# analyze calls Amazon Bedrock and nothing else, so that warns too. When
# status prints no report the host is unknown and the lane says nothing:
# analyze reports a host with no credential itself, as exit 78. status is
# given no key here: it is asked which host, not whether a key is present.
if [ "$MODE" = llm ] && [ "$bedrock_token_loaded" = 0 ]; then
  host_report="$("$ATIF_SQL" status --format json 2>/dev/null 9>&-)"
  if grep -q '"host": *"bedrock"' <<< "$host_report"; then
    log "WARN: no Bedrock token at $TOKEN_FILE, and \`atif-sql status\` lists Amazon Bedrock as a model host of the analyze stages: a call to it uses what the AWS credential chain finds, and fails if that is nothing"
  elif grep -q '"corpus_root": *"' <<< "$host_report" && ! grep -q '"llm_hosts"' <<< "$host_report"; then
    log "WARN: no Bedrock token at $TOKEN_FILE, and this CLI's analyze calls Amazon Bedrock and no other host: a call uses what the AWS credential chain finds, and fails if that is nothing"
  fi
fi

# TERMINAL vs TRANSIENT embed failures. `atif-sql embed` exits 78 (EX_CONFIG)
# when the store or its config needs an OPERATOR — a state no retry can clear.
# Retrying those anyway is how the 2026-08-24 schema-stale condition burned
# 400+ identical 10-minute ticks over 3 days with zero escalation. On 78 this
# lane logs ONE loud TERMINAL line, drops a marker, and skips embed for that
# corpus until something the failure can depend on changes:
#   * the store's files (an rm -rf, a rebuild, a restore: any operator touch);
#   * the store's path, the provider in force, whether that provider's
#     libraries are installed, or whether it is ready to call (libraries and,
#     for a vendor's API, its key). The local provider without its `local`
#     extra and a vendor API with no key both exit 78 with no store on disk at
#     all, so nothing about a store can ever tell the lane that the extra has
#     since been installed or the key supplied;
#   * the keys file, the embedding model or the vector width, as
#     EMBED_SETTINGS_STATE holds them. A key the vendor refuses, a model it
#     does not have and a width the model cannot emit all exit 78 while the
#     provider reads as ready, so readiness cannot tell the lane that the
#     key was replaced or the setting corrected. Only the lane's own
#     environment is read for the two settings: one corrected in a `.env`
#     file the CLI reads is not seen here, and the store or the marker has
#     to be touched for the lane to try again.
# Every other nonzero exit stays transient: next tick retries.

embed_status_json() {
  # `atif-sql status` is read-only and fast, and it answers under the SAME
  # CLAUDE_CONFIG_DIR/ATIF_SQL_SOURCE_ROOT exports this tick runs under. Its
  # stderr goes to the file $1, which the caller logs when no report came.
  with_api_keys "$ATIF_SQL" status --format json 2>"$1" 9>&-
}

embed_store_dir() {
  # Resolve the corpus's Lance store directory the same way atif-embed does:
  # the ATIF_SQL_LANCE_URI override, else the directory of the provider in
  # force under the corpus root, which `atif-sql status` reports as
  # embeddings_store (embeddings_lance for Cohere on Bedrock;
  # embeddings_lance_gemma_q4 or embeddings_lance_gemma for EmbeddingGemma 2, by
  # variant; a directory of its own for each vendor API). $1 is the status
  # JSON. A status without embeddings_store (an older CLI) falls back to
  # embeddings_lance, the one store such a CLI writes.
  if [ -n "${ATIF_SQL_LANCE_URI:-}" ]; then
    printf '%s\n' "$ATIF_SQL_LANCE_URI"
    return
  fi
  local status_json="$1" store corpus_root
  store="$(printf '%s\n' "$status_json" \
    | sed -n 's/.*"embeddings_store": *"\([^"]*\)".*/\1/p' | head -n 1)"
  if [ -n "$store" ]; then
    printf '%s\n' "$store"
    return
  fi
  corpus_root="$(printf '%s\n' "$status_json" \
    | sed -n 's/.*"corpus_root": *"\([^"]*\)".*/\1/p' | head -n 1)"
  [ -n "$corpus_root" ] && printf '%s/embeddings_lance\n' "$corpus_root"
}

embed_cause_state() {
  # The provider in force, whether its libraries are installed, and whether it
  # is ready to call (installed, and its API key set where it reads one), as
  # status reports them ("gemma false false", "openai true false",
  # "cohere true true"), then EMBED_SETTINGS_STATE. $1 is the status JSON. A
  # CLI whose status lacks the third reports two ("gemma false"), and one
  # that reports none is written "provider not reported". The line is never
  # empty, so every marker this lane writes has a cause to compare.
  local status_json="$1" provider installed ready provider_state
  provider="$(printf '%s\n' "$status_json" \
    | sed -n 's/.*"embed_provider": *"\([^"]*\)".*/\1/p' | head -n 1)"
  installed="$(printf '%s\n' "$status_json" \
    | sed -n 's/.*"embed_provider_installed": *\(true\|false\).*/\1/p' | head -n 1)"
  ready="$(printf '%s\n' "$status_json" \
    | sed -n 's/.*"embed_provider_ready": *\(true\|false\).*/\1/p' | head -n 1)"
  provider_state="provider not reported"
  [ -n "$provider$installed" ] && provider_state="$provider $installed${ready:+ $ready}"
  printf '%s; %s\n' "$provider_state" "$EMBED_SETTINGS_STATE"
}

store_mtime() {
  # Newest mtime of anything under the store (the dir itself included), or
  # "absent", which is a VALID state that differs from any recorded number, so
  # deleting the store clears the marker. It has to look inside: an operator who
  # repairs a store in place (a manifest copied back from a backup into
  # embeddings.lance/_versions) changes only nested files, and the store dir's
  # own mtime moves only when an entry directly under it is added or removed.
  local newest
  newest="$(find "$1" -printf '%T@\n' 2>/dev/null | sort -n | tail -n 1)"
  printf '%s\n' "${newest:-absent}"
}

run_embed_piggyback() {
  # Bounded --limit 500 per tick, anti-joined against the Lance store so
  # steady state embeds only what just landed. An embed failure never fails
  # the lane — the corpus write already succeeded.
  local name="$1"
  local marker="$RUN_DIR/atif-sql-embed-terminal-$name.marker"
  local status_json status_rc=0 store_dir cause
  local status_err="$RUN_DIR/atif-sql-status-$name.stderr"
  status_json="$(embed_status_json "$status_err")" || status_rc=$?
  # NO REPORT, NO EMBED THIS TICK. Every CLI's status report names the corpus
  # root, so output without it is no report: status failed (a setting it
  # refuses exits 64 with nothing on stdout) or printed something else.
  # Without the report the store and the provider in force are unknown. A
  # marker compared against nothing would clear, and one written from
  # nothing would record no cause for a later tick to differ from, so the
  # marker is neither read nor written and the next tick looks again.
  if ! grep -q '"corpus_root": *"' <<< "$status_json"; then
    cat "$status_err" >> "$LOG" 2>/dev/null
    log "$name: embed skipped this tick: \`atif-sql status\` printed no report (exit $status_rc), so the store and the provider in force are unknown; any terminal marker is left as it is"
    return 0
  fi
  store_dir="$(embed_store_dir "$status_json")"
  cause="$(embed_cause_state "$status_json")"

  if [ -f "$marker" ]; then
    # Marker lines: store path, store mtime, reason, cause state. A marker
    # written before the fourth line existed keys on the mtime alone. One
    # whose fourth line predates EMBED_SETTINGS_STATE differs from today's
    # cause and so clears once, which costs one embed attempt.
    local recorded_store recorded_mtime recorded_reason recorded_cause current_mtime
    recorded_store="$(sed -n '1p' "$marker")"
    recorded_mtime="$(sed -n '2p' "$marker")"
    recorded_reason="$(sed -n '3p' "$marker")"
    recorded_cause="$(sed -n '4p' "$marker")"
    current_mtime="$(store_mtime "$store_dir")"
    if [ "$current_mtime" != "$recorded_mtime" ]; then
      log "$name: terminal marker cleared (store mtime changed at $store_dir) — resuming embed"
      rm -f "$marker"
    elif [ -n "$recorded_cause" ] && { [ "$cause" != "$recorded_cause" ] || [ "$store_dir" != "$recorded_store" ]; }; then
      log "$name: terminal marker cleared (the provider, its install or readiness, the keys file, the embedding model or width, or the store path changed: '$recorded_cause' at $recorded_store -> '$cause' at $store_dir); resuming embed"
      rm -f "$marker"
    else
      log "$name: embed suppressed (terminal condition persists: $recorded_reason; it clears when the store at $store_dir, the provider in force, its install or readiness, the keys file, or the embedding model or width changes)"
      return 0
    fi
  fi

  local embed_err="$RUN_DIR/atif-sql-embed-$name.stderr"
  local rc=0
  with_api_keys "$ATIF_SQL" embed --limit 500 --format json >> "$LOG" 2>"$embed_err" 9>&- || rc=$?
  cat "$embed_err" >> "$LOG" 2>/dev/null
  if [ "$rc" -eq 0 ]; then
    log "$name: embed ok"
  elif [ "$rc" -eq 78 ]; then
    local reason
    reason="$(sed -n 's/.*"message": *"\([^"]*\)".*/\1/p' "$embed_err" | head -n 1 | cut -c1-200)"
    [ -n "$reason" ] || reason="exit 78 with no parseable error envelope"
    printf '%s\n%s\n%s\n%s\n' "$store_dir" "$(store_mtime "$store_dir")" "$reason" "$cause" > "$marker"
    log "TERMINAL: embed for $name requires operator action ($reason); suppressing retries until the store, the provider in force, its install or readiness, the keys file, or the embedding model or width changes"
  else
    log "$name: embed FAILED (exit $rc, non-fatal; next tick retries)"
  fi
}

run_materialize() {
  # Incremental + zero-cost: watermark and quiescence bound the work, so the
  # */10 cadence converts only what moved since the last tick.
  local name="$1"
  if ! "$ATIF_SQL" materialize --format json >> "$LOG" 2>&1 9>&-; then
    log "$name: materialize FAILED (see above)"
    return 1
  fi
  log "$name: materialize ok"

  # Embed piggyback (see header). Guarded like analyze: an atif-sql without
  # `embed` skips quietly. Terminal-exit handling lives in run_embed_piggyback.
  local top_help
  top_help="$("$ATIF_SQL" --help 2>/dev/null 9>&-)"
  if grep -qw embed <<< "$top_help"; then
    run_embed_piggyback "$name"
  else
    log "$name: embed not yet installed, skipping"
  fi
}

run_llm() {
  # `--no-dry-run` is what makes analyze actually spend, so it appears exactly
  # here, in the lane a human scheduled deliberately, and nowhere else in this
  # file's executable code (the selftest counts it).
  #
  # THE BUDGET CEILING IS VISIBLE IN THIS LINE on purpose: --max-sessions and
  # --max-cost-usd are hard per-run caps enforced inside run_analyze (session
  # cap per pipeline newest-first; dollar cap against running actual usage).
  # Policy since 2026-09-04: no cap and no skipped
  # lanes. Both flags stay on the line because the selftest asserts them, set
  # to values the corpus cannot reach; the previous 50 / 25.0 skipped the
  # friction and perceived lanes on five consecutive nights.
  #
  # `--llm-only` is a no-op on a CLI from 2026-09-27 on (every stage is an
  # LLM stage), but an older installed CLI still has structural stages and
  # needs it to keep them out of this lane. Drop it once no host runs a CLI
  # that predates the cut.
  #
  # EXIT 78 IS AN OPERATOR SIGNAL: a model host the run calls has no
  # credential, or answered with a named misconfiguration (a refused key or
  # permission, a model it does not have, a used-up quota). The lane runs
  # once a day, so it keeps trying and says TERMINAL each time until someone
  # acts.
  local name="$1" rc=0
  with_api_keys "$ATIF_SQL" analyze --no-dry-run --llm-only --max-sessions 1000000 --max-cost-usd 1000000 >> "$LOG" 2>&1 9>&- || rc=$?
  if [ "$rc" -eq 78 ]; then
    log "TERMINAL: LLM refresh for $name requires operator action (exit 78, see above): a model host has no credential or rejected the run"
    return 1
  elif [ "$rc" -ne 0 ]; then
    log "$name: LLM refresh FAILED (see above)"
    return 1
  fi
  log "$name: LLM refresh ok (spent)"
}

run_codex_materialize() {
  # One extra materialize pass over the Codex CLI transcript root. See the
  # header for every guard below and why embed does not ride along.
  local name=codex
  local codex_sessions="${CODEX_HOME:-$HOME/.codex}/sessions"

  if [ ! -d "$codex_sessions" ]; then
    log "$name: $codex_sessions absent — skip"
    return 0
  fi
  local materialize_help
  materialize_help="$("$ATIF_SQL" materialize --help 2>/dev/null 9>&-)"
  if ! grep -q -- '--agent' <<< "$materialize_help"; then
    log "$name: codex not yet supported by $ATIF_SQL, skipping"
    return 0
  fi

  local codex_corpus_root="${ATIF_SQL_CODEX_CORPUS_ROOT:-}"
  if [ -z "$codex_corpus_root" ] && [ -n "${ATIF_SQL_CORPUS_ROOT:-}" ]; then
    log "$name: ATIF_SQL_CORPUS_ROOT is pinned to the Claude corpus and one corpus holds one agent — set ATIF_SQL_CODEX_CORPUS_ROOT to materialize Codex, skipping"
    return 0
  fi

  # A SUBSHELL, so unexporting the per-corpus roots cannot leak into the status
  # dump or a later lane: with ATIF_SQL_SOURCE_ROOT still exported, --agent
  # codex would scan the Claude transcripts.
  (
    unset ATIF_SQL_SOURCE_ROOT CLAUDE_CONFIG_DIR
    if [ -n "$codex_corpus_root" ]; then
      export ATIF_SQL_CORPUS_ROOT="$codex_corpus_root"
    else
      unset ATIF_SQL_CORPUS_ROOT
    fi
    "$ATIF_SQL" materialize --agent codex --format json >> "$LOG" 2>&1 9>&-
  ) || { log "$name: materialize FAILED (see above)"; return 1; }
  log "$name: materialize ok"
}

overall=0
for i in "${!CORPUS_NAMES[@]}"; do
  name="${CORPUS_NAMES[$i]}"
  config_dir="${CORPUS_DIRS[$i]}"
  if [ ! -d "$config_dir/projects" ]; then
    log "$name: $config_dir/projects absent — skip"
    continue
  fi
  export CLAUDE_CONFIG_DIR="$config_dir"
  export ATIF_SQL_SOURCE_ROOT="$config_dir/projects"

  case "$MODE" in
    materialize) run_materialize "$name" || overall=1 ;;
    llm)         run_llm "$name" || overall=1 ;;
  esac
done

if [ "$MODE" = materialize ]; then
  run_codex_materialize || overall=1
fi

# Report what the corpora now look like, so the log answers "is it fresh?"
# without a second command. `atif-sql status` is read-only and fast (a scan +
# a pure re-plan, no conversion), so it is cheap enough to dump per corpus.
# Only the non-materialize lanes bother — the */10 lane would drown the log.
if [ "$MODE" != materialize ]; then
  for i in "${!CORPUS_NAMES[@]}"; do
    name="${CORPUS_NAMES[$i]}"
    config_dir="${CORPUS_DIRS[$i]}"
    [ -d "$config_dir/projects" ] || continue
    log "--- corpus status: $name ---"
    CLAUDE_CONFIG_DIR="$config_dir" ATIF_SQL_SOURCE_ROOT="$config_dir/projects" \
      with_api_keys "$ATIF_SQL" status --format json >> "$LOG" 2>&1 9>&- || true
  done

  # The Codex corpus too, or the log's answer to "is it fresh?" silently
  # excludes the one corpus that has no lane of its own to report it. Same
  # guards as the pass, and the same unexported roots.
  codex_status_help=""
  if [ -d "${CODEX_HOME:-$HOME/.codex}/sessions" ]; then
    codex_status_help="$("$ATIF_SQL" status --help 2>/dev/null 9>&-)"
  fi
  if grep -q -- '--agent' <<< "$codex_status_help"; then
    log "--- corpus status: codex ---"
    (
      unset ATIF_SQL_SOURCE_ROOT CLAUDE_CONFIG_DIR
      [ -n "${ATIF_SQL_CODEX_CORPUS_ROOT:-}" ] \
        && export ATIF_SQL_CORPUS_ROOT="$ATIF_SQL_CODEX_CORPUS_ROOT" \
        || unset ATIF_SQL_CORPUS_ROOT
      with_api_keys "$ATIF_SQL" status --agent codex --format json >> "$LOG" 2>&1 9>&-
    ) || true
  fi
fi

log "refresh complete (mode=$MODE, exit=$overall)"
exit "$overall"
