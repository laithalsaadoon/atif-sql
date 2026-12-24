#!/usr/bin/env bash
# Guard for scripts/atif-sql-refresh.sh: assert its lane invocations still match
# the atif-sql CLI, that the cheap paths really are cheap, and that the
# analytics-absent guard actually fires.
#
# What it asserts:
#
#   (a) every flag a lane passes is accepted by the CURRENT CLI's --help — or,
#       for a subcommand the resolved CLI may not carry (`analyze`, `embed`),
#       the documented absence guard covers the lane;
#   (b) `--no-dry-run` appears exactly once in comment-stripped executable
#       code (CONTRACT-V2 §Cost guards: only the llm lane spends);
#   (c) every corpus config dir this host is configured for resolves and stats
#       — RESOLVED the way the refresh script resolves it, never grepped as a
#       literal, because a typo'd path must fail here rather than become a
#       silent no-op tick;
#   (d) single-flight is nonblocking AND per lane (the lock name carries
#       $MODE — one shared lock lets a slow lane starve the paid one);
#   (e) the analytics-absent guard REALLY exits 0: run the refresh script
#       against a PATH-shim atif-sql whose --help lacks `analyze`, then again
#       against one that has it, and assert both behaviors. A guard that was
#       never seen firing is hope, not a guard;
#   (e2) the removed `structural` lane exits 0 with its one "lane removed"
#       line and touches nothing: no analyze call, no lock, no memory scope;
#   (f2) a terminal exit with no store behind it (the local provider without
#       its extra) is suppressed until the provider in force or its install
#       changes, and resumes with no store on disk; an unchanged provider and
#       install keep the suppression;
#   (f3) a vendor API with no key is terminal once, and supplying the key
#       lifts the suppression with nothing else changed;
#   (f4) a tick whose `status` prints no report skips embed with one line
#       and leaves the marker as it was, so the next working tick can still
#       see what changed;
#   (f5) a key the vendor refuses is terminal once, and replacing it in the
#       keys file lifts the suppression though the provider reads as ready
#       throughout; so does a changed embedding model or width, whose values
#       stay out of the log and the marker;
#   (g) the Codex pass's own guards fire AND stand down: skipped against a CLI
#       with no `--agent`, run against one that has it, and refused when
#       ATIF_SQL_CORPUS_ROOT is pinned to the Claude corpus;
#   (h) every lane runs under a real per-lane memory cap (read back from the
#       cgroup the CLI actually ran in), `off` opts out, a malformed budget
#       refuses the lane;
#   (i) the compact lane runs `lake compact` once, with an explicit DuckDB
#       budget under its own 4G scope,
#       WHILE holding the materialize lane's lock (read back from inside the
#       shim), skips when a materialize run outlasts the wait, and skips
#       quietly against a CLI without `lake`;
#   (j) the compact lane's vector probe logs one line per corpus, TRIPs on the
#       median of a corpus's own last 7 probe lines (and not on one slow night,
#       a short history, or another corpus's lines), turns a failing probe
#       into a WARN line without touching the exit code, runs when compaction
#       is skipped, and skips with one line against a CLI without the flag;
#   (k) the lane log rotates past its size limit and not before, in every
#       spelling of the limit (bytes, K, M, G, the default), keeps the
#       configured number of rotated files in age order and deletes no
#       neighbor under another name, refuses a limit of 0 or one too large to
#       compute, frees the rotation lock before any CLI call, leaves rotation
#       to the holder of a busy rotation lock, loses no line of a CLI call
#       that is writing while another lane rotates, rotates once when two
#       lanes race (a lane that gets the rotation lock late measures again),
#       and the vector probe's median reads across the rotated files;
#   (l) the API keys file reaches a lane that can call a paid model and no
#       other, and inside it the commands that call a model or report on a
#       key and no other: the five known names go to `analyze`, `embed` and
#       `status` and nothing else in the file does, `materialize` gets none,
#       the file is parsed and never run, a file that group or others can get
#       at is not read, a name the file sets replaces an inherited one, an
#       exit 78 from analyze logs TERMINAL, and no key value appears in the
#       lane log or in a `bash -x` trace of the script. A comment after a
#       value, a byte-order mark, a named file that is missing and a mode
#       that cannot be read each have a case. The missing-token warning
#       follows what `status` says the model host is. Every key below is
#       made up.
#
# Run by hand after an atif-sql upgrade, or wire into a nightly.
# Exits the FAILURE COUNT (0 = green).
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$SCRIPT_DIR")"
SCRIPT="$SCRIPT_DIR/atif-sql-refresh.sh"

# Same resolution order as the refresh script itself.
if [ -n "${ATIF_SQL_CLI:-}" ]; then
  ATIF_SQL="$ATIF_SQL_CLI"
elif [ -x "$HOME/.local/bin/atif-sql" ]; then
  ATIF_SQL="$HOME/.local/bin/atif-sql"
else
  ATIF_SQL="$ROOT/.venv/bin/atif-sql"
fi

fails=0
note() { printf '%s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*"; fails=$((fails + 1)); }
ok()   { printf 'ok    %s\n' "$*"; }

[ -f "$SCRIPT" ] || { fail "refresh script missing at $SCRIPT"; exit 1; }
[ -x "$ATIF_SQL" ] || { note "SKIP: $ATIF_SQL not executable (run \`uv sync --all-packages\`)"; exit 0; }

top_help="$("$ATIF_SQL" --help 2>&1)"

# ---------------------------------------------------------------------------
# (a) Every lane invocation's flags must be accepted by the current CLI.
#     Lane lines have the shape: "$ATIF_SQL" <subcommand> --flag ...
#     A renamed flag would otherwise make cyclopts reject the whole invocation
#     on every tick, which shows up only as a growing log nobody reads.
# ---------------------------------------------------------------------------
while IFS=' ' read -r subcommand flags; do
  if printf '%s' "$top_help" | grep -qw -- "$subcommand"; then
    sub_help="$("$ATIF_SQL" "$subcommand" --help 2>&1)"
    for flag in $flags; do
      if printf '%s' "$sub_help" | grep -qE -- "$flag\b"; then
        ok "$subcommand accepts $flag"
      elif [ "$flag" = --agent ] && grep -q 'codex not yet supported' "$SCRIPT"; then
        # --agent is allowed to be absent — but ONLY because the script probes
        # for it and skips the Codex pass when it is missing.
        ok "$subcommand lacks --agent but the refresh script carries the codex absence guard"
      elif [ "$flag" = --vector-probe ] && grep -q 'vector-probe not yet installed, skipping' "$SCRIPT"; then
        # The same rule for the compact lane's probe: absent only because the
        # lane checks `status --help` first and skips.
        ok "$subcommand lacks --vector-probe but the compact lane carries the probe absence guard"
      else
        fail "$subcommand no longer accepts $flag (passed by the refresh script)"
      fi
    done
    [ -n "$flags" ] || ok "$subcommand exists (no flags passed)"
  elif [ "$subcommand" = analyze ]; then
    # analyze is allowed to be absent — but ONLY because the script guards it.
    if grep -q 'analytics not yet installed, skipping' "$SCRIPT"; then
      ok "analyze absent from CLI but the refresh script carries the absence guard"
    else
      fail "analyze absent from CLI and the refresh script has NO absence guard"
    fi
  elif [ "$subcommand" = lake ]; then
    # lake is allowed to be absent — but ONLY because the compact lane guards it.
    if grep -q 'lake not yet installed, skipping' "$SCRIPT"; then
      ok "lake absent from CLI but the refresh script carries the absence guard"
    else
      fail "lake absent from CLI and the refresh script has NO absence guard"
    fi
  elif [ "$subcommand" = embed ]; then
    # embed is allowed to be absent — but ONLY because the script guards it.
    if grep -q 'embed not yet installed, skipping' "$SCRIPT"; then
      ok "embed absent from CLI but the refresh script carries the absence guard"
    else
      fail "embed absent from CLI and the refresh script has NO absence guard"
    fi
  else
    fail "subcommand '$subcommand' is invoked by the refresh script but missing from the CLI"
  fi
done < <(
  # shellcheck disable=SC2016  # deliberate: grepping the SCRIPT for the literal text `"$ATIF_SQL"`, not expanding it here
  grep -oE '"\$ATIF_SQL" [a-z][a-z-]*( --[a-z-]+( [a-z0-9.]+)?)*' "$SCRIPT" \
    | sed 's/^"\$ATIF_SQL" //' \
    | awk '{ line=$1; for (i=2; i<=NF; i++) if ($i ~ /^--/ && $i != "--help") line=line " " $i; print line }' \
    | sort -u
)

# ---------------------------------------------------------------------------
# (b) --no-dry-run exactly once in EXECUTABLE code (comments stripped first —
#     the header EXPLAINS the rule and must not trip the count).
# ---------------------------------------------------------------------------
count="$(grep -v '^[[:space:]]*#' "$SCRIPT" | grep -c -- '--no-dry-run' || true)"
if [ "$count" = "1" ]; then
  ok "--no-dry-run appears exactly once in executable code (the llm lane)"
else
  fail "--no-dry-run appears $count times in executable code — only the llm lane may spend"
fi

# ---------------------------------------------------------------------------
# (b2) The llm lane must carry BOTH budget-ceiling flags on the same line as
#      --no-dry-run: an unattended spend without a visible cap in the crontab
#      chain is the exact failure mode the ceilings exist to prevent.
# ---------------------------------------------------------------------------
llm_line="$(grep -v '^[[:space:]]*#' "$SCRIPT" | grep -- '--no-dry-run' || true)"
for budget_flag in --max-sessions --max-cost-usd; do
  if printf '%s' "$llm_line" | grep -q -- "$budget_flag"; then
    ok "llm lane carries $budget_flag (budget ceiling visible in the cron chain)"
  else
    fail "llm lane is missing $budget_flag — the nightly spend has no visible ceiling"
  fi
done

# ---------------------------------------------------------------------------
# (b3) The embed piggyback must be BOUNDED: every executable `embed`
#      invocation carries --limit (a bare embed is a full backfill — the CLI
#      refuses it, and this pins the cron from ever asking).
# ---------------------------------------------------------------------------
# shellcheck disable=SC2016  # deliberate: grepping the SCRIPT for the literal text `"$ATIF_SQL" embed`
embed_lines="$(grep -v '^[[:space:]]*#' "$SCRIPT" | grep -- '"\$ATIF_SQL" embed' || true)"
if [ -z "$embed_lines" ]; then
  fail "no embed invocation in the refresh script — the VSS store never refreshes"
elif printf '%s\n' "$embed_lines" | grep -qv -- '--limit'; then
  fail "an embed invocation lacks --limit — an unbounded backfill in an unattended lane"
else
  ok "every embed invocation is bounded with --limit"
fi

# ---------------------------------------------------------------------------
# (c) Every corpus this host is configured for must be tickable: each path is
#     RESOLVED exactly as the refresh script resolves it — the primary root
#     plus every ATIF_SQL_EXTRA_CONFIG_DIRS entry — never grepped as a literal,
#     so a typo'd path fails here instead of becoming a silent skip.
# ---------------------------------------------------------------------------
config_dirs=("${CLAUDE_CONFIG_DIR:-$HOME/.claude}")
if [ -n "${ATIF_SQL_EXTRA_CONFIG_DIRS:-}" ]; then
  IFS=: read -r -a extra_config_dirs <<< "$ATIF_SQL_EXTRA_CONFIG_DIRS"
  for dir in "${extra_config_dirs[@]}"; do
    [ -n "$dir" ] && config_dirs+=("$dir")
  done
fi
if [ "${#config_dirs[@]}" -lt 1 ]; then
  fail "no corpus config dir resolved — the refresh script would have nothing to tick"
else
  for dir in "${config_dirs[@]}"; do
    if [ -d "$dir/projects" ]; then
      ok "corpus source root exists: $dir/projects"
    else
      fail "corpus source root does NOT exist (the script would silently skip it): $dir/projects"
    fi
  done
fi

# ---------------------------------------------------------------------------
# (d) Single-flight: nonblocking flock, and the lock is PER LANE.
# ---------------------------------------------------------------------------
if grep -q 'flock -n' "$SCRIPT"; then
  ok "single-flight lock present (nonblocking)"
else
  fail "no nonblocking flock — a busy lane would queue ticks instead of skipping"
fi
# shellcheck disable=SC2016  # deliberate: asserting the literal text `-$MODE.lock` exists in the SCRIPT
if grep -q -- '-\$MODE\.lock' "$SCRIPT"; then
  ok "lock file name carries \$MODE (one lock per lane)"
else
  fail "lock name does not carry \$MODE — one shared lock lets a slow lane starve the llm lane"
fi

# ---------------------------------------------------------------------------
# (e) THE GUARD MUST FIRE. Simulate an atif-sql WITHOUT `analyze` via a PATH
#     shim and run the real refresh script against it: the llm lane must exit
#     0 and log the documented skip line. Then simulate one WITH `analyze` and
#     assert the lane actually invokes it — proving the guard can both fire
#     and stand down. Every analyze below hits a shim, never a model host, and
#     the token file and the keys file point nowhere so no credential reaches a
#     shim's environment.
# ---------------------------------------------------------------------------
shim_root="$(mktemp -d)"
trap 'rm -rf "$shim_root"' EXIT
export ATIF_SQL_BEDROCK_TOKEN_FILE="$shim_root/no-token"
# The same for the vendors' API keys: an empty keys file, and none inherited.
# The file exists because a named keys file that is missing is warned about,
# and the cases that count log lines want no line they did not cause.
export ATIF_SQL_API_KEYS_FILE="$shim_root/no-keys"
( umask 077; : > "$ATIF_SQL_API_KEYS_FILE" )
unset OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY GEMINI_API_KEY CO_API_KEY

# EVERY SHIM'S --help RUNS LONG. Each shim's --help (top level, `materialize`,
# `status`) prints this after its commands and flags, as the real CLI's help
# runs on past them. 3,000 lines is past a pipe buffer, so a guard that pipes
# the help into `grep -q` under pipefail leaves the shim a closed pipe when
# grep stops at the match, and reads "absent" with the thing present, the way
# the real CLI made it do (see the refresh script's header). Every guard below
# runs against help this long. Spliced into each unquoted heredoc as text.
# shellcheck disable=SC2016  # deliberate: the loop is shim code, expanded when the shim runs
LONG_HELP='for _ in $(seq 1 3000); do echo "  more of a long --help, after every command and flag"; done'

make_shim() {
  # $1 = shim dir, $2 = "with" | "without" (analyze in --help)
  local dir="$1" mode="$2"
  mkdir -p "$dir"
  cat > "$dir/atif-sql" <<SHIM
#!/usr/bin/env bash
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema$([ "$mode" = with ] && echo '  analyze')"
    $LONG_HELP
    ;;
  analyze) echo "analyze \$*" >> "$dir/calls.log" ;;
  *) exit 0 ;;
esac
SHIM
  chmod +x "$dir/atif-sql"
}

# Without analyze: the guard must fire (exit 0 + skip line), and the shim must
# never see an `analyze` call.
make_shim "$shim_root/without" without
run_dir="$shim_root/without-run"
PATH="$shim_root/without:$PATH" \
  ATIF_SQL_CLI="$shim_root/without/atif-sql" \
  ATIF_SQL_REFRESH_RUN_DIR="$run_dir" \
  bash "$SCRIPT" llm
rc=$?
if [ "$rc" = 0 ] && grep -q 'analytics not yet installed, skipping' "$run_dir/atif-sql-refresh.log" 2>/dev/null; then
  ok "absence guard fires: llm lane exits 0 and logs the skip when analyze is missing"
else
  fail "absence guard did NOT fire cleanly (exit=$rc; expected 0 + logged skip line)"
fi
if [ -e "$shim_root/without/calls.log" ]; then
  fail "llm lane invoked analyze despite the CLI not advertising it"
else
  ok "llm lane never invoked the missing analyze subcommand"
fi

# With analyze: the guard must stand down and the lane must do real work.
make_shim "$shim_root/with" with
run_dir="$shim_root/with-run"
PATH="$shim_root/with:$PATH" \
  ATIF_SQL_CLI="$shim_root/with/atif-sql" \
  ATIF_SQL_REFRESH_RUN_DIR="$run_dir" \
  bash "$SCRIPT" llm
rc=$?
if [ "$rc" = 0 ] && grep -q -- 'analyze --no-dry-run' "$shim_root/with/calls.log" 2>/dev/null; then
  ok "guard stands down: llm lane invokes analyze --no-dry-run when present"
else
  fail "llm lane did not invoke analyze when the CLI advertises it (exit=$rc)"
fi

# (e2) The removed structural lane, both spellings, against the shim that HAS
# analyze: exit 0, the one removal line, and nothing else — no analyze call,
# no lock file, no "capped" scope line.
for spelling in structural struct; do
  rm -f "$shim_root/with/calls.log"
  run_dir="$shim_root/removed-$spelling-run"
  ATIF_SQL_CLI="$shim_root/with/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$run_dir" \
    bash "$SCRIPT" "$spelling"
  rc=$?
  lines="$(wc -l < "$run_dir/atif-sql-refresh.log" 2>/dev/null || echo 0)"
  if [ "$rc" = 0 ] && [ "$lines" = 1 ] \
     && grep -q '\[structural\] lane removed 2026-09-27' "$run_dir/atif-sql-refresh.log" \
     && [ ! -e "$shim_root/with/calls.log" ] \
     && ! ls "$run_dir"/*.lock >/dev/null 2>&1; then
    ok "removed lane: '$spelling' exits 0 with one 'lane removed' line and runs nothing"
  else
    fail "removed lane: '$spelling' exit=$rc log_lines=$lines (want 0, 1 removal line, no analyze call, no lock)"
  fi
done

# ---------------------------------------------------------------------------
# (f) TERMINAL EXIT SUPPRESSION MUST FIRE. Shim an atif-sql whose `embed`
#     exits 78 (terminal_state: operator action required) and run the
#     materialize lane three times:
#       tick 1: embed is attempted, the lane logs the TERMINAL line ONCE per
#               corpus and drops a marker;
#       tick 2: embed is NOT re-attempted (suppressed) — no new TERMINAL line;
#       tick 3 (after the store dir's mtime changes): the marker clears and
#               embed is attempted again;
#       tick 4: suppressed again;
#       tick 5 (after only a NESTED file changes, as when an operator copies a
#               manifest back into embeddings.lance/_versions): the marker
#               clears, because the store dir's own mtime never moves for that.
#     A suppression that was never seen firing — or never seen CLEARING — is
#     hope, not a guard.
# ---------------------------------------------------------------------------
term_dir="$shim_root/terminal"
mkdir -p "$term_dir"
cat > "$term_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  embed"
    echo "  --limit --format"
    $LONG_HELP
    ;;
  materialize) echo '{"materialize": "ok"}' ;;
  status) echo "{\"corpus_root\": \"$term_dir/corpus\"}" ;;
  embed)
    echo "embed \$*" >> "$term_dir/calls.log"
    echo '{"error": {"kind": "terminal_state", "message": "store requires operator action", "hint": null}}' >&2
    exit 78
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$term_dir/atif-sql"

term_run_dir="$shim_root/terminal-run"
run_materialize_tick() {
  PATH="$term_dir:$PATH" \
    ATIF_SQL_CLI="$term_dir/atif-sql" \
    ATIF_SQL_REFRESH_RUN_DIR="$term_run_dir" \
    bash "$SCRIPT" materialize
}

# Tick 1: terminal exit → exactly one TERMINAL log line per attempted corpus,
# and one embed call per attempted corpus.
run_materialize_tick
calls_after_1="$(grep -c '^embed' "$term_dir/calls.log" 2>/dev/null)" || calls_after_1=0
terminal_lines="$(grep -c 'TERMINAL: embed for' "$term_run_dir/atif-sql-refresh.log" 2>/dev/null)" || terminal_lines=0
if [ "$calls_after_1" -ge 1 ] && [ "$terminal_lines" = "$calls_after_1" ]; then
  ok "terminal exit 78 logs TERMINAL exactly once per embed attempt ($terminal_lines)"
else
  fail "expected one TERMINAL line per embed attempt, got $terminal_lines lines for $calls_after_1 calls"
fi

# Tick 2: suppression — no new embed calls, no new TERMINAL lines, a
# suppressed line instead.
run_materialize_tick
calls_after_2="$(grep -c '^embed' "$term_dir/calls.log" 2>/dev/null)" || calls_after_2=0
terminal_lines_2="$(grep -c 'TERMINAL: embed for' "$term_run_dir/atif-sql-refresh.log" 2>/dev/null)" || terminal_lines_2=0
if [ "$calls_after_2" = "$calls_after_1" ] && [ "$terminal_lines_2" = "$terminal_lines" ] \
   && grep -q 'embed suppressed' "$term_run_dir/atif-sql-refresh.log"; then
  ok "suppression holds: no embed retry, no repeat TERMINAL line while the condition persists"
else
  fail "suppression did not hold (calls $calls_after_1 -> $calls_after_2, TERMINAL $terminal_lines -> $terminal_lines_2)"
fi

# Tick 3: clearance — the store dir's mtime changes (the operator acted), so
# the marker clears and embed is attempted again.
mkdir -p "$term_dir/corpus/embeddings_lance/embeddings.lance/_versions"
echo damaged > "$term_dir/corpus/embeddings_lance/embeddings.lance/_versions/1.manifest"
run_materialize_tick
calls_after_3="$(grep -c '^embed' "$term_dir/calls.log" 2>/dev/null)" || calls_after_3=0
if [ "$calls_after_3" -gt "$calls_after_2" ] \
   && grep -q 'terminal marker cleared' "$term_run_dir/atif-sql-refresh.log"; then
  ok "clearance works: store mtime change lifts the suppression and embed retries"
else
  fail "store mtime change did not lift the suppression (calls $calls_after_2 -> $calls_after_3)"
fi

# Tick 4: the shim's embed failed again on tick 3, so the marker is back and
# this tick is suppressed.
run_materialize_tick
calls_after_4="$(grep -c '^embed' "$term_dir/calls.log" 2>/dev/null)" || calls_after_4=0
if [ "$calls_after_4" = "$calls_after_3" ]; then
  ok "suppression returns after a second terminal exit"
else
  fail "a second terminal exit was not suppressed (calls $calls_after_3 -> $calls_after_4)"
fi

# Tick 5: an in-place repair changes only a nested file. The store dir's own
# mtime must stay put (or this case would not test the nested path), and the
# marker must still clear.
store_dir_before="$(stat -c %Y "$term_dir/corpus/embeddings_lance")"
manifest="$term_dir/corpus/embeddings_lance/embeddings.lance/_versions/1.manifest"
echo repaired > "$manifest"
touch -d "@$(( $(date +%s) + 5 ))" "$manifest"
store_dir_after="$(stat -c %Y "$term_dir/corpus/embeddings_lance")"
run_materialize_tick
calls_after_5="$(grep -c '^embed' "$term_dir/calls.log" 2>/dev/null)" || calls_after_5=0
if [ "$store_dir_before" = "$store_dir_after" ] && [ "$calls_after_5" -gt "$calls_after_4" ]; then
  ok "clearance works for an in-place repair: a nested file change lifts the suppression"
else
  fail "an in-place repair did not lift the suppression (store dir mtime $store_dir_before -> $store_dir_after, calls $calls_after_4 -> $calls_after_5)"
fi

# (f2) A TERMINAL EXIT WITH NO STORE BEHIND IT MUST CLEAR ITSELF. The local
#      provider without its `local` extra exits 78 before any store exists,
#      so the store's mtime stays "absent" for good. The shim's `status`
#      reports the provider and whether its libraries are installed, and its
#      `embed` exits 78 until the file standing for the extra exists:
#        tick 1: TERMINAL once, marker written;
#        tick 2: nothing changed, so embed is NOT attempted;
#        tick 3 (the extra is installed): the marker clears and embed runs;
#        tick 4: embed runs again, since tick 3 succeeded.
#      A second shim keeps a Cohere machine's case: provider and install never
#      change, so the suppression holds exactly as in (f).
extra_dir="$shim_root/extra"
mkdir -p "$extra_dir"
cat > "$extra_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
installed=false
[ -e "$extra_dir/extra-installed" ] && installed=true
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  embed"
    echo "  --limit --format"
    $LONG_HELP
    ;;
  materialize) echo '{"materialize": "ok"}' ;;
  status)
    echo "{"
    echo "  \"corpus_root\": \"$extra_dir/corpus\","
    echo "  \"embed_provider\": \"\${SHIM_PROVIDER:-gemma}\","
    echo "  \"embed_provider_installed\": \$installed,"
    echo "  \"embeddings_store\": \"$extra_dir/corpus/embeddings_lance_gemma_q4\""
    echo "}"
    ;;
  embed)
    echo "embed \$*" >> "$extra_dir/calls.log"
    if [ "\$installed" = false ] || [ -n "\${SHIM_ALWAYS_TERMINAL:-}" ]; then
      echo '{"error": {"kind": "terminal_state", "message": "the gemma embedding provider needs onnxruntime, which is not installed", "hint": "install the local extra"}}' >&2
      exit 78
    fi
    echo '{"pipeline": "embed", "rows_processed": 0, "dry_run": false}'
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$extra_dir/atif-sql"

run_extra_tick() {
  PATH="$extra_dir:$PATH" \
    ATIF_SQL_CLI="$extra_dir/atif-sql" \
    ATIF_SQL_REFRESH_RUN_DIR="$1" \
    bash "$SCRIPT" materialize
}
extra_calls() { grep -c '^embed' "$extra_dir/calls.log" 2>/dev/null || true; }

extra_run="$shim_root/extra-run"
run_extra_tick "$extra_run"
extra_1="$(extra_calls)"; extra_1="${extra_1:-0}"
run_extra_tick "$extra_run"
extra_2="$(extra_calls)"; extra_2="${extra_2:-0}"
if [ "$extra_1" -ge 1 ] && [ "$extra_2" = "$extra_1" ] \
   && grep -q 'TERMINAL: embed for' "$extra_run/atif-sql-refresh.log" \
   && grep -q 'embed suppressed (terminal condition persists: the gemma embedding provider needs' "$extra_run/atif-sql-refresh.log"; then
  ok "a missing extra is terminal once, and the suppressed line carries its reason"
else
  fail "missing extra: expected one attempt then suppression (calls $extra_1 -> $extra_2)"
fi
touch "$extra_dir/extra-installed"
run_extra_tick "$extra_run"
extra_3="$(extra_calls)"; extra_3="${extra_3:-0}"
run_extra_tick "$extra_run"
extra_4="$(extra_calls)"; extra_4="${extra_4:-0}"
if [ "$extra_3" -gt "$extra_2" ] && [ "$extra_4" -gt "$extra_3" ] \
   && grep -q "terminal marker cleared (the provider, its install or readiness, the keys file, the embedding model or width, or the store path changed: 'gemma false; keys file " "$extra_run/atif-sql-refresh.log" \
   && [ ! -e "$extra_run"/atif-sql-embed-terminal-*.marker ]; then
  ok "installing the extra clears the marker with no store on disk, and embed resumes"
else
  fail "installing the extra did not resume embed (calls $extra_2 -> $extra_3 -> $extra_4)"
fi

# A Cohere machine: the cause state never changes, so only the store can clear it.
rm -f "$extra_dir/calls.log"
cohere_run="$shim_root/extra-cohere-run"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 run_extra_tick "$cohere_run"
cohere_1="$(extra_calls)"; cohere_1="${cohere_1:-0}"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 run_extra_tick "$cohere_run"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 run_extra_tick "$cohere_run"
cohere_3="$(extra_calls)"; cohere_3="${cohere_3:-0}"
if [ "$cohere_1" -ge 1 ] && [ "$cohere_3" = "$cohere_1" ]; then
  ok "an unchanged provider and install keep the suppression, as a store-keyed marker did"
else
  fail "suppression did not hold with an unchanged cause state (calls $cohere_1 -> $cohere_3)"
fi
# Naming the other provider is the hint's second way out, and it must lift the marker too.
SHIM_PROVIDER=gemma SHIM_ALWAYS_TERMINAL=1 run_extra_tick "$cohere_run"
cohere_4="$(extra_calls)"; cohere_4="${cohere_4:-0}"
if [ "$cohere_4" -gt "$cohere_3" ]; then
  ok "a changed provider lifts the suppression"
else
  fail "a changed provider did not lift the suppression (calls $cohere_3 -> $cohere_4)"
fi

# (f3) A VENDOR API WITH NO KEY MUST CLEAR ITSELF TOO. `embed` under a provider
#      that reads an API key exits 78 before any store exists when the key is
#      not set, and its libraries are installed all along, so neither the store
#      nor the install can tell the lane that the key has since been supplied.
#      The shim's `status` reports `embed_provider_ready` from a file standing
#      for the key, as the CLI reports it from the environment:
#        tick 1: TERMINAL once, marker written with the cause "openai true false";
#        tick 2: nothing changed, so embed is NOT attempted;
#        tick 3 (the key is supplied): the marker clears and embed runs.
key_dir="$shim_root/key"
mkdir -p "$key_dir"
cat > "$key_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
ready=false
[ -e "$key_dir/key-supplied" ] && ready=true
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  embed"
    echo "  --limit --format"
    $LONG_HELP
    ;;
  materialize) echo '{"materialize": "ok"}' ;;
  status)
    echo "{"
    echo "  \"corpus_root\": \"$key_dir/corpus\","
    echo "  \"embed_provider\": \"openai\","
    echo "  \"embed_provider_installed\": true,"
    echo "  \"embed_provider_ready\": \$ready,"
    echo "  \"embeddings_store\": \"$key_dir/corpus/embeddings_lance_openai\""
    echo "}"
    ;;
  embed)
    echo "embed \$*" >> "$key_dir/calls.log"
    if [ "\$ready" = false ]; then
      echo '{"error": {"kind": "terminal_state", "message": "the openai embedding provider needs an API key for the OpenAI API, and OPENAI_API_KEY is not set", "hint": "set OPENAI_API_KEY"}}' >&2
      exit 78
    fi
    echo '{"pipeline": "embed", "rows_processed": 0, "dry_run": false}'
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$key_dir/atif-sql"
run_key_tick() {
  PATH="$key_dir:$PATH" ATIF_SQL_CLI="$key_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$key_dir/run" \
    bash "$SCRIPT" materialize
}
key_calls() { grep -c '^embed' "$key_dir/calls.log" 2>/dev/null || true; }
run_key_tick
key_1="$(key_calls)"; key_1="${key_1:-0}"
run_key_tick
key_2="$(key_calls)"; key_2="${key_2:-0}"
touch "$key_dir/key-supplied"
run_key_tick
key_3="$(key_calls)"; key_3="${key_3:-0}"
if [ "$key_1" -ge 1 ] && [ "$key_2" = "$key_1" ] && [ "$key_3" -gt "$key_2" ] \
   && grep -q "terminal marker cleared (the provider, its install or readiness, the keys file, the embedding model or width, or the store path changed: 'openai true false; keys file " "$key_dir/run/atif-sql-refresh.log"; then
  ok "a vendor API with no key is terminal once, and supplying the key resumes embed"
else
  fail "missing API key: expected one attempt, a suppressed tick, then a retry once the key is there (calls $key_1 -> $key_2 -> $key_3)"
fi

# (f4) A TICK WHOSE `status` PRINTS NO REPORT MUST LEAVE THE MARKER ALONE. The
#      lane reads the store, the provider and its readiness from `atif-sql
#      status --format json`. A `status` that fails (a setting it refuses)
#      prints nothing on stdout, and a marker rewritten from nothing would
#      record no cause, which nothing could ever differ from again. The shim's
#      `status` exits 64 with an error and no report while a file says so:
#        tick 1: no key, so TERMINAL once and a marker;
#        tick 2 (status fails): embed is NOT attempted, one skip line, and the
#                marker is byte for byte what tick 1 wrote;
#        tick 3 (status works again and the key is supplied): embed runs.
blind_dir="$shim_root/blind"
mkdir -p "$blind_dir"
cat > "$blind_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
ready=false
[ -e "$blind_dir/key-supplied" ] && ready=true
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  embed"
    echo "  --limit --format"
    $LONG_HELP
    ;;
  materialize) echo '{"materialize": "ok"}' ;;
  status)
    if [ -e "$blind_dir/status-fails" ]; then
      echo '{"error": {"kind": "invalid_input", "message": "invalid setting ATIF_SQL_EMBEDDING_TYPE: not a type", "hint": null}}' >&2
      exit 64
    fi
    echo "{"
    echo "  \"corpus_root\": \"$blind_dir/corpus\","
    echo "  \"embed_provider\": \"openai\","
    echo "  \"embed_provider_installed\": true,"
    echo "  \"embed_provider_ready\": \$ready,"
    echo "  \"embeddings_store\": \"$blind_dir/corpus/embeddings_lance_openai\""
    echo "}"
    ;;
  embed)
    echo "embed \$*" >> "$blind_dir/calls.log"
    if [ "\$ready" = false ]; then
      echo '{"error": {"kind": "terminal_state", "message": "the openai embedding provider needs an API key for the OpenAI API, and OPENAI_API_KEY is not set", "hint": "set OPENAI_API_KEY"}}' >&2
      exit 78
    fi
    echo '{"pipeline": "embed", "rows_processed": 0, "dry_run": false}'
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$blind_dir/atif-sql"
run_blind_tick() {
  PATH="$blind_dir:$PATH" ATIF_SQL_CLI="$blind_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$blind_dir/run" \
    bash "$SCRIPT" materialize
}
blind_calls() { grep -c '^embed' "$blind_dir/calls.log" 2>/dev/null || true; }
blind_log="$blind_dir/run/atif-sql-refresh.log"
run_blind_tick
blind_1="$(blind_calls)"; blind_1="${blind_1:-0}"
blind_marker="$blind_dir/run/atif-sql-embed-terminal-primary.marker"
cp "$blind_marker" "$blind_dir/marker-after-tick-1" 2>/dev/null
touch "$blind_dir/status-fails"
run_blind_tick; blind_rc=$?
blind_2="$(blind_calls)"; blind_2="${blind_2:-0}"
if [ "$blind_rc" = 0 ] && [ "$blind_1" -ge 1 ] && [ "$blind_2" = "$blind_1" ] \
   && cmp -s "$blind_marker" "$blind_dir/marker-after-tick-1" \
   && [ -n "$(sed -n '4p' "$blind_marker")" ] \
   && [ "$(grep -c 'primary: embed skipped this tick: .atif-sql status. printed no report (exit 64)' "$blind_log")" = 1 ] \
   && grep -q 'invalid setting ATIF_SQL_EMBEDDING_TYPE' "$blind_log"; then
  ok "a status that prints no report skips embed for the tick with one line, and the marker is untouched"
else
  fail "a failing status: embed calls $blind_1 -> $blind_2 (want no new call), lane exit=$blind_rc, marker cause now '$(sed -n '4p' "$blind_marker" 2>/dev/null)', skip lines: $(grep -c 'embed skipped this tick' "$blind_log" 2>/dev/null)"
fi
rm -f "$blind_dir/status-fails"
touch "$blind_dir/key-supplied"
run_blind_tick
blind_3="$(blind_calls)"; blind_3="${blind_3:-0}"
if [ "$blind_3" -gt "$blind_2" ] && grep -q 'primary: embed ok' "$blind_log"; then
  ok "once status reports again and the key is there, the marker clears and embed resumes"
else
  fail "after a failing status tick, a supplied key did not resume embed (calls $blind_2 -> $blind_3)"
fi

# (f5) A REFUSED KEY MUST CLEAR ITSELF ONCE THE KEY IS REPLACED. A key the
#      vendor refuses is as present as one it takes, so `status` reports the
#      provider ready before and after the correction and the store never
#      existed. What changes is the keys file, so its modification time and
#      size are part of what the marker records. The shim's `status` reports
#      ready whenever the variable is set, and its `embed` exits 78 with the
#      CLI's "rejected the API key" error unless the key is the one that works:
#        tick 1 (a key the vendor refuses): TERMINAL once, marker written;
#        tick 2: nothing changed, so embed is NOT attempted;
#        tick 3 (the key is replaced in the keys file): the marker clears and
#                embed runs.
#      Both keys are made up, and neither may appear in the log or the marker.
refused_dir="$shim_root/refused"
mkdir -p "$refused_dir"
cat > "$refused_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
ready=false
[ -n "\${OPENAI_API_KEY:-}" ] && ready=true
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  embed"
    echo "  --limit --format"
    $LONG_HELP
    ;;
  materialize) echo '{"materialize": "ok"}' ;;
  status)
    echo "{"
    echo "  \"corpus_root\": \"$refused_dir/corpus\","
    echo "  \"embed_provider\": \"openai\","
    echo "  \"embed_provider_installed\": true,"
    echo "  \"embed_provider_ready\": \$ready,"
    echo "  \"embeddings_store\": \"$refused_dir/corpus/embeddings_lance_openai\""
    echo "}"
    ;;
  embed)
    echo "embed \$*" >> "$refused_dir/calls.log"
    if [ "\${OPENAI_API_KEY:-}" != made-up-key-that-works-0008 ]; then
      echo '{"error": {"kind": "terminal_state", "message": "api.openai.com rejected the API key of the openai embedding provider (HTTP 401)", "hint": "check the key in OPENAI_API_KEY"}}' >&2
      exit 78
    fi
    echo '{"pipeline": "embed", "rows_processed": 3, "dry_run": false}'
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$refused_dir/atif-sql"
run_refused_tick() {
  PATH="$refused_dir:$PATH" ATIF_SQL_CLI="$refused_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$refused_dir/run" \
    ATIF_SQL_API_KEYS_FILE="$refused_dir/api-keys.env" bash "$SCRIPT" materialize
}
refused_calls() { grep -c '^embed' "$refused_dir/calls.log" 2>/dev/null || true; }
refused_log="$refused_dir/run/atif-sql-refresh.log"
( umask 077; echo 'OPENAI_API_KEY=made-up-key-the-vendor-refuses-0007' > "$refused_dir/api-keys.env" )
run_refused_tick
refused_1="$(refused_calls)"; refused_1="${refused_1:-0}"
run_refused_tick
refused_2="$(refused_calls)"; refused_2="${refused_2:-0}"
( umask 077; echo 'OPENAI_API_KEY=made-up-key-that-works-0008' > "$refused_dir/api-keys.env" )
run_refused_tick
refused_3="$(refused_calls)"; refused_3="${refused_3:-0}"
if [ "$refused_1" = 1 ] && [ "$refused_2" = 1 ] && [ "$refused_3" = 2 ] \
   && grep -q 'TERMINAL: embed for primary requires operator action (api.openai.com rejected the API key' "$refused_log" \
   && grep -q 'primary: terminal marker cleared' "$refused_log" && grep -q 'primary: embed ok' "$refused_log" \
   && [ ! -e "$refused_dir/run/atif-sql-embed-terminal-primary.marker" ]; then
  ok "a refused key is terminal once, and replacing it in the keys file resumes embed"
else
  fail "refused key: expected one attempt, a suppressed tick, then a retry once the key is replaced (calls $refused_1 -> $refused_2 -> $refused_3)"
fi
if ! grep -qF -e 'made-up-key-the-vendor-refuses-0007' -e 'made-up-key-that-works-0008' "$refused_log" "$refused_dir"/run/*.stderr 2>/dev/null; then
  ok "neither key reaches the lane log across the refusal and the correction"
else
  fail "a key value reached the lane log or a stderr capture"
fi

# The model and the width are part of the cause too: a model the vendor does
# not have, or a width it cannot emit under that model, exits 78 with a store
# and a readiness that never change. Naming another model, and then another
# width, each lift the suppression once. Their values are settings, and the
# CLI never repeats a setting's value in this log, so neither does the lane.
rm -f "$extra_dir/calls.log"
model_run="$shim_root/extra-model-run"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 ATIF_SQL_EMBED_MODEL_ID=made-up-model-a run_extra_tick "$model_run"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 ATIF_SQL_EMBED_MODEL_ID=made-up-model-a run_extra_tick "$model_run"
model_2="$(extra_calls)"; model_2="${model_2:-0}"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 ATIF_SQL_EMBED_MODEL_ID=made-up-model-b run_extra_tick "$model_run"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 ATIF_SQL_EMBED_MODEL_ID=made-up-model-b run_extra_tick "$model_run"
model_4="$(extra_calls)"; model_4="${model_4:-0}"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 ATIF_SQL_EMBED_MODEL_ID=made-up-model-b ATIF_SQL_OUTPUT_DIMENSION=256 run_extra_tick "$model_run"
SHIM_PROVIDER=cohere SHIM_ALWAYS_TERMINAL=1 ATIF_SQL_EMBED_MODEL_ID=made-up-model-b ATIF_SQL_OUTPUT_DIMENSION=256 run_extra_tick "$model_run"
model_6="$(extra_calls)"; model_6="${model_6:-0}"
if [ "$model_2" = 1 ] && [ "$model_4" = 2 ] && [ "$model_6" = 3 ]; then
  ok "a changed ATIF_SQL_EMBED_MODEL_ID, and then a changed ATIF_SQL_OUTPUT_DIMENSION, each lift the suppression once"
else
  fail "model and width: expected embed attempts 1, 2, 3 after ticks 2, 4, 6, got $model_2, $model_4, $model_6"
fi
if ! grep -q 'made-up-model' "$model_run/atif-sql-refresh.log" "$model_run"/*.marker 2>/dev/null; then
  ok "the marker and the log record that the model setting changed, and not its value"
else
  fail "the value of ATIF_SQL_EMBED_MODEL_ID was written to the lane log or the marker"
fi

# ---------------------------------------------------------------------------
# (g) THE CODEX GUARD MUST FIRE, AND STAND DOWN. The materialize lane runs one
#     extra pass with `--agent codex`, and the resolved CLI can predate that
#     flag. Shim an atif-sql whose `materialize --help` lacks `--agent` and
#     assert the lane logs the documented skip and never passes the flag; then
#     shim one that advertises it and assert the pass actually runs.
# ---------------------------------------------------------------------------
codex_home="$shim_root/codex-home"
mkdir -p "$codex_home/sessions"

make_codex_shim() {
  # $1 = shim dir, $2 = "with" | "without" (--agent in `materialize --help`)
  local dir="$1" mode="$2"
  mkdir -p "$dir"
  cat > "$dir/atif-sql" <<SHIM
#!/usr/bin/env bash
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  analyze"
    $LONG_HELP
    ;;
  materialize)
    if [ "\${2:-}" = --help ]; then
      echo "Usage: atif-sql materialize [OPTIONS]"
      echo "  --force --quiesce-seconds --source-root --corpus-root --sessions --format$([ "$mode" = with ] && echo ' --agent')"
      $LONG_HELP
    else
      echo "materialize \$*" >> "$dir/calls.log"
      echo '{"materialize": "ok"}'
    fi
    ;;
  status)
    if [ "\${2:-}" = --help ]; then
      echo "Usage: atif-sql status [OPTIONS]"
      echo "  --source-root --corpus-root --quiesce-seconds --format$([ "$mode" = with ] && echo ' --agent')"
      $LONG_HELP
    else
      echo "status \$*" >> "$dir/calls.log"
      echo '{"status": "ok"}'
    fi
    ;;
  analyze) echo "analyze \$*" >> "$dir/calls.log" ;;
  *) exit 0 ;;
esac
SHIM
  chmod +x "$dir/atif-sql"
}

run_codex_tick() {
  # $1 = shim dir
  PATH="$1:$PATH" \
    ATIF_SQL_CLI="$1/atif-sql" \
    ATIF_SQL_REFRESH_RUN_DIR="$1-run" \
    CODEX_HOME="$codex_home" \
    bash "$SCRIPT" materialize
}

make_codex_shim "$shim_root/codex-without" without
run_codex_tick "$shim_root/codex-without"
rc=$?
if [ "$rc" = 0 ] \
   && grep -q 'codex not yet supported' "$shim_root/codex-without-run/atif-sql-refresh.log" 2>/dev/null \
   && ! grep -q -- '--agent' "$shim_root/codex-without/calls.log" 2>/dev/null; then
  ok "codex guard fires: the pass is skipped and --agent is never passed to a CLI without it"
else
  fail "codex guard did NOT fire cleanly (exit=$rc; expected 0, a logged skip, and no --agent call)"
fi

make_codex_shim "$shim_root/codex-with" with
run_codex_tick "$shim_root/codex-with"
rc=$?
if [ "$rc" = 0 ] && grep -q -- 'materialize --agent codex' "$shim_root/codex-with/calls.log" 2>/dev/null; then
  ok "codex guard stands down: the lane runs materialize --agent codex when the CLI carries the flag"
else
  fail "the codex pass did not run against a CLI advertising --agent (exit=$rc)"
fi

# The freshness dump must cover the Codex corpus too, or the log answers "is it
# fresh?" for every corpus except the one with no lane of its own.
PATH="$shim_root/codex-with:$PATH" \
  ATIF_SQL_CLI="$shim_root/codex-with/atif-sql" \
  ATIF_SQL_REFRESH_RUN_DIR="$shim_root/codex-status-run" \
  CODEX_HOME="$codex_home" \
  bash "$SCRIPT" llm
if grep -q 'corpus status: codex' "$shim_root/codex-status-run/atif-sql-refresh.log" 2>/dev/null \
   && grep -q -- 'status --agent codex' "$shim_root/codex-with/calls.log" 2>/dev/null; then
  ok "the freshness dump reports the Codex corpus"
else
  fail "no Codex corpus status in the freshness dump — its staleness would go unreported"
fi

# A pinned ATIF_SQL_CORPUS_ROOT belongs to the Claude corpus, and one corpus
# holds one agent — the pass must refuse rather than mix agents in it.
ATIF_SQL_CORPUS_ROOT="$shim_root/pinned-corpus" run_codex_tick "$shim_root/codex-with" >/dev/null
if grep -q 'set ATIF_SQL_CODEX_CORPUS_ROOT' "$shim_root/codex-with-run/atif-sql-refresh.log" 2>/dev/null; then
  ok "codex pass refuses a corpus root pinned to the Claude corpus"
else
  fail "codex pass did not refuse a pinned ATIF_SQL_CORPUS_ROOT — two agents could land in one corpus"
fi

# ---------------------------------------------------------------------------
# (h) THE MEMORY CAP MUST BE REAL. The shim's `analyze` records the cgroup it
#     actually runs in and that cgroup's memory.max / memory.swap.max, read
#     while the scope is alive. Default: a per-lane atif-sql-refresh-* scope
#     capped at the llm lane's 8G with no swap. `off`: no such scope. Malformed: exit 64,
#     FATAL in the lane log, analyze never called. Needs a user manager; the
#     cap is what keeps a lane's growth inside its own cgroup, so a host without one fails here.
# ---------------------------------------------------------------------------
cap_dir="$shim_root/cap"
mkdir -p "$cap_dir"
cat > "$cap_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
case "\${1:-}" in
  --help) echo "Usage: atif-sql COMMAND"; echo "  materialize  status  query  schema  analyze"; $LONG_HELP ;;
  analyze)
    cg="\$(sed -n 's/^0:://p' /proc/self/cgroup)"
    echo "\$cg \$(cat "/sys/fs/cgroup\$cg/memory.max") \$(cat "/sys/fs/cgroup\$cg/memory.swap.max")" >> "$cap_dir/calls.log"
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$cap_dir/atif-sql"
run_cap_tick() {
  rm -f "$cap_dir/calls.log"
  ATIF_SQL_CLI="$cap_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$cap_dir/run" \
    ATIF_SQL_EXTRA_CONFIG_DIRS='' bash "$SCRIPT" llm
}

run_cap_tick; rc=$?
read -r cap_cg cap_max cap_swap < <(head -n 1 "$cap_dir/calls.log" 2>/dev/null)
if [ "$rc" = 0 ] && [[ "${cap_cg:-}" == */atif-sql-refresh-llm-*.scope ]] \
   && [ "${cap_max:-}" = $((8 * 1024 * 1024 * 1024)) ] && [ "${cap_swap:-}" = 0 ]; then
  ok "memory cap: llm lane ran in ${cap_cg##*/} with memory.max=8G, swap 0"
else
  fail "memory cap missing: exit=$rc cgroup='${cap_cg:-}' memory.max='${cap_max:-}' swap.max='${cap_swap:-}' (want atif-sql-refresh-llm-*.scope, $((8 * 1024 * 1024 * 1024)), 0)"
fi

ATIF_SQL_REFRESH_MEMORY_MAX_LLM=off run_cap_tick; rc=$?
read -r cap_cg _ < <(head -n 1 "$cap_dir/calls.log" 2>/dev/null)
if [ "$rc" = 0 ] && [ -n "${cap_cg:-}" ] && [[ "$cap_cg" != *atif-sql-refresh-* ]]; then
  ok "memory cap: 'off' runs the lane uncapped"
else
  fail "memory cap: 'off' did not run the lane outside a refresh scope (exit=$rc cgroup='${cap_cg:-}')"
fi

ATIF_SQL_REFRESH_MEMORY_MAX_LLM=12GiB run_cap_tick; rc=$?
if [ "$rc" = 64 ] && [ ! -e "$cap_dir/calls.log" ] \
   && grep -q "FATAL: ATIF_SQL_REFRESH_MEMORY_MAX_LLM='12GiB'" "$cap_dir/run/atif-sql-refresh.log"; then
  ok "memory cap: a malformed budget refuses the lane (exit 64, FATAL logged)"
else
  fail "memory cap: malformed budget was not refused (exit=$rc; want 64, FATAL line, no analyze call)"
fi

# ---------------------------------------------------------------------------
# (i) THE COMPACT LANE. The shim's `lake compact` probes the materialize lane's
#     lock with its own nonblocking flock (it inherits no descriptor: the lane
#     closes fd 8 and 9 for every CLI call), and records the answer plus its
#     cgroup and memory.max. The lane must run compact once, holding that
#     lock, in an atif-sql-refresh-compact-* scope capped at 4G. Then: a held
#     materialize lock that outlasts the wait makes it skip, and a CLI without
#     `lake` makes it skip without a call.
# ---------------------------------------------------------------------------
if printf '%s' "$top_help" | grep -qw lake; then
  compact_help="$("$ATIF_SQL" lake compact --help 2>&1)"
  for flag in --memory-limit --format; do
    if printf '%s' "$compact_help" | grep -qE -- "$flag\b"; then
      ok "lake compact accepts $flag"
    else
      fail "lake compact no longer accepts $flag (passed by the compact lane)"
    fi
  done
fi

make_compact_shim() {
  # $1 = shim dir, $2 = "with" | "without" (lake in --help), $3 = "with" |
  # "without" (--vector-probe in `status --help`, default with). The probe's
  # answer for a corpus is <dir>/probe-<config dir basename>.json and .rc; a
  # corpus with no answer file exits 2, as a corpus with no store does.
  local dir="$1" mode="$2" probe="${3:-with}"
  mkdir -p "$dir"
  cat > "$dir/atif-sql" <<SHIM
#!/usr/bin/env bash
case "\${1:-}" in
  --help) echo "Usage: atif-sql COMMAND"; echo "  materialize  status  query  schema  embed$([ "$mode" = with ] && echo '  lake')"; $LONG_HELP ;;
  status)
    if [ "\${2:-}" = --help ]; then
      echo "Usage: atif-sql status [OPTIONS]"
      echo "  --agent --source-root --corpus-root --format$([ "$probe" = with ] && echo ' --vector-probe')"
      $LONG_HELP
      exit 0
    fi
    corpus="\$(basename "\${CLAUDE_CONFIG_DIR:-none}")"
    echo "\$* \$corpus" >> "$dir/probe.log"
    [ -f "$dir/probe-\$corpus.json" ] || exit 2
    cat "$dir/probe-\$corpus.json"
    exit "\$(cat "$dir/probe-\$corpus.rc" 2>/dev/null || echo 0)"
    ;;
  lake)
    lock="\$ATIF_SQL_REFRESH_RUN_DIR/atif-sql-refresh-materialize.lock"
    if flock -n "\$lock" true; then held=free; else held=held; fi
    cg="\$(sed -n 's/^0:://p' /proc/self/cgroup)"
    echo "\$* \$held \$cg \$(cat "/sys/fs/cgroup\$cg/memory.max" 2>/dev/null)" >> "$dir/calls.log"
    ;;
  *) echo "\$*" >> "$dir/other.log" ;;
esac
SHIM
  chmod +x "$dir/atif-sql"
}

compact_dir="$shim_root/compact"
make_compact_shim "$compact_dir" with
ATIF_SQL_CLI="$compact_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$compact_dir/run" \
  ATIF_SQL_EXTRA_CONFIG_DIRS='' bash "$SCRIPT" compact
rc=$?
read -r c_sub c_verb c_mflag c_budget c_flag c_fmt c_held c_cg c_max < <(head -n 1 "$compact_dir/calls.log" 2>/dev/null)
c_calls="$(wc -l < "$compact_dir/calls.log" 2>/dev/null || echo 0)"
c_argv="${c_sub:-} ${c_verb:-} ${c_mflag:-} ${c_budget:-} ${c_flag:-} ${c_fmt:-}"
if [ "$rc" = 0 ] && [ "$c_calls" = 1 ] && [ "$c_argv" = "lake compact --memory-limit 2GiB --format json" ] \
   && grep -q '\[compact\] lake compact ok' "$compact_dir/run/atif-sql-refresh.log"; then
  ok "compact lane: runs \`lake compact --memory-limit 2GiB --format json\` exactly once"
else
  fail "compact lane: exit=$rc calls=$c_calls argv='$c_argv' (want 0, one lake compact call with an explicit budget, ok line)"
fi
if [[ "${c_budget:-}" =~ ^([0-9]+)GiB$ ]] && [ -n "${c_max:-}" ] && [ "${c_max:-}" != max ] \
   && [ $((BASH_REMATCH[1] * 1024 * 1024 * 1024)) -lt "$c_max" ]; then
  ok "compact lane: the DuckDB budget (${c_budget}) sits under the scope's memory.max"
else
  fail "compact lane: budget '${c_budget:-}' is not a GiB size under memory.max '${c_max:-}'"
fi
if [ "${c_held:-}" = held ]; then
  ok "compact lane: the materialize lock is held while compact runs"
else
  fail "compact lane: the materialize lock was '${c_held:-unknown}' during compact (want held) — a materialize tick could write the lake mid-compaction"
fi
if [[ "${c_cg:-}" == */atif-sql-refresh-compact-*.scope ]] && [ "${c_max:-}" = $((4 * 1024 * 1024 * 1024)) ]; then
  ok "compact lane: ran in ${c_cg##*/} with memory.max=4G"
else
  fail "compact lane: memory cap missing (cgroup='${c_cg:-}' memory.max='${c_max:-}'; want atif-sql-refresh-compact-*.scope, $((4 * 1024 * 1024 * 1024)))"
fi
if [ ! -e "$compact_dir/other.log" ]; then
  ok "compact lane: no materialize, embed or analyze call"
else
  fail "compact lane: made other CLI calls: $(tr '\n' ';' < "$compact_dir/other.log")"
fi

# A materialize run holding its lock past the wait: compact must skip, not queue forever or run beside it.
rm -f "$compact_dir/calls.log"
mkdir -p "$compact_dir/run"
flock "$compact_dir/run/atif-sql-refresh-materialize.lock" sleep 5 &
holder=$!
sleep 0.5
ATIF_SQL_CLI="$compact_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$compact_dir/run" \
  ATIF_SQL_REFRESH_COMPACT_WAIT_SECONDS=1 ATIF_SQL_EXTRA_CONFIG_DIRS='' bash "$SCRIPT" compact
rc=$?
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
if [ "$rc" = 0 ] && [ ! -e "$compact_dir/calls.log" ] \
   && grep -q 'skip\[compact\]: a materialize run held its lock' "$compact_dir/run/atif-sql-refresh.log"; then
  ok "compact lane: skips (exit 0, logged) while a materialize run holds its lock past the wait"
else
  fail "compact lane: ran or failed beside a held materialize lock (exit=$rc)"
fi

ATIF_SQL_CLI="$compact_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$compact_dir/bad-budget-run" \
  ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT=lots ATIF_SQL_EXTRA_CONFIG_DIRS='' bash "$SCRIPT" compact
rc=$?
if [ "$rc" = 64 ] && grep -q "FATAL: ATIF_SQL_REFRESH_COMPACT_MEMORY_LIMIT='lots'" "$compact_dir/bad-budget-run/atif-sql-refresh.log"; then
  ok "compact lane: a malformed DuckDB budget refuses the lane (exit 64, FATAL logged)"
else
  fail "compact lane: malformed budget was not refused (exit=$rc)"
fi

make_compact_shim "$shim_root/compact-without" without
ATIF_SQL_CLI="$shim_root/compact-without/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$shim_root/compact-without/run" \
  ATIF_SQL_EXTRA_CONFIG_DIRS='' bash "$SCRIPT" compact
rc=$?
if [ "$rc" = 0 ] && [ ! -e "$shim_root/compact-without/calls.log" ] \
   && grep -q 'lake not yet installed, skipping' "$shim_root/compact-without/run/atif-sql-refresh.log"; then
  ok "compact lane: a CLI without \`lake\` skips with one line"
else
  fail "compact lane: absence guard did not fire (exit=$rc)"
fi

# ---------------------------------------------------------------------------
# (j) THE VECTOR PROBE. Two corpora (two config dirs, each with projects/),
#     one compact shim whose `status --vector-probe` answers from a file per
#     corpus, and lane logs seeded with earlier nights. Each run asserts on
#     the lines it appended. The seeded history is chosen so a wrong median
#     changes the outcome: reading the other corpus's lines, or only the
#     newest one, gives a different TRIP line or none.
# ---------------------------------------------------------------------------
probe_dir="$shim_root/probe"
make_compact_shim "$probe_dir" with
probe_cfg_a="$shim_root/probe-cfg/claude-a"   # the lane's "primary"
probe_cfg_b="$shim_root/probe-cfg/claude-b"   # the lane's "extra1"
mkdir -p "$probe_cfg_a/projects" "$probe_cfg_b/projects"

probe_answer() {
  # $1 = config dir basename, $2 = rows, $3 = scan_s ("" for no output), $4 = exit code
  rm -f "$probe_dir/probe-$1.json" "$probe_dir/probe-$1.rc"
  [ "$2" = none ] && return 0
  if [ -n "$3" ]; then
    printf '{\n  "corpus": "%s",\n  "store": "/stores/%s/embeddings_lance",\n  "vector_rows": %s,\n  "scan_s": %s\n}\n' \
      "$1" "$1" "$2" "$3" > "$probe_dir/probe-$1.json"
  else
    : > "$probe_dir/probe-$1.json"
  fi
  echo "$4" > "$probe_dir/probe-$1.rc"
}

seed_probe_line() {
  # $1 = run dir, $2 = lane corpus name, $3 = scan_s
  mkdir -p "$1"
  echo "2026-11-01T03:41:00+00:00 vector-probe $2: rows=1000 scan_s=$3" >> "$1/atif-sql-refresh.log"
}

run_probe_tick() {
  # $1 = run dir. Prints the lines this run appended to the lane log.
  local before
  mkdir -p "$1"
  before="$(wc -l < "$1/atif-sql-refresh.log" 2>/dev/null || echo 0)"
  rm -f "$probe_dir/probe.log"
  CLAUDE_CONFIG_DIR="$probe_cfg_a" ATIF_SQL_EXTRA_CONFIG_DIRS="$probe_cfg_b" \
    ATIF_SQL_CLI="$probe_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$1" \
    bash "$SCRIPT" compact
  probe_rc=$?
  tail -n "+$((before + 1))" "$1/atif-sql-refresh.log" > "$1/appended.log"
}

# Run A: primary's last 7 are 2.5 2.6 0.5 2.7 2.8 0.4 and tonight's 2.9, so
# the median is 2.6 and it TRIPs. extra1's are six nights at 0.5 and tonight's
# 0.6: no TRIP. The two histories are interleaved, as the real log interleaves
# them, with an old TRIP line and a WARN line that must not count as samples.
run_a="$shim_root/probe-run-a"
for pair in "2.5 0.5" "2.6 0.5" "0.5 0.5" "2.7 0.5" "2.8 0.5" "0.4 0.5"; do
  read -r a b <<< "$pair"
  seed_probe_line "$run_a" primary "$a"
  seed_probe_line "$run_a" extra1 "$b"
done
echo "2026-11-01T03:41:01+00:00 vector-probe extra1: TRIP median_7=9.9 (exact scan over 2.0 s; route search through a vector index)" >> "$run_a/atif-sql-refresh.log"
echo "2026-11-01T03:41:02+00:00 WARN: vector-probe primary: probe failed (exit 70, see above); the lane's exit is unchanged" >> "$run_a/atif-sql-refresh.log"
probe_answer claude-a 150659 2.9 0
probe_answer claude-b 1200 0.6 0
run_probe_tick "$run_a"
if [ "$probe_rc" = 0 ] \
   && grep -q 'vector-probe primary: rows=150659 scan_s=2.9$' "$run_a/appended.log" \
   && grep -q 'vector-probe extra1: rows=1200 scan_s=0.6$' "$run_a/appended.log" \
   && grep -qx 'status --vector-probe --format json claude-a' "$probe_dir/probe.log" \
   && grep -qx 'status --vector-probe --format json claude-b' "$probe_dir/probe.log"; then
  ok "vector probe: one rows/scan_s line per corpus, from \`status --vector-probe --format json\`"
else
  fail "vector probe: per-corpus lines or calls missing (exit=$probe_rc): $(tr '\n' ';' < "$run_a/appended.log")"
fi
if grep -q 'vector-probe primary: TRIP median_7=2.6 (exact scan over 2.0 s; route search through a vector index)$' "$run_a/appended.log" \
   && ! grep -q 'vector-probe extra1: TRIP' "$run_a/appended.log"; then
  ok "vector probe: TRIPs on the median of the corpus's own last 7 lines (primary 2.6), not on extra1's"
else
  fail "vector probe: wrong TRIP lines (want primary median_7=2.6 and no extra1 TRIP): $(grep TRIP "$run_a/appended.log" | tr '\n' ';')"
fi

# Run B: six fast nights and one slow one stay under the line, and a probe
# that fails (exit 70, no output) is a WARN that leaves the lane's exit at 0.
run_b="$shim_root/probe-run-b"
for _ in 1 2 3 4 5 6; do seed_probe_line "$run_b" primary 0.5; done
probe_answer claude-a 150659 9.0 0
probe_answer claude-b 1200 "" 70
run_probe_tick "$run_b"
if [ "$probe_rc" = 0 ] \
   && grep -q 'vector-probe primary: rows=150659 scan_s=9.0$' "$run_b/appended.log" \
   && ! grep -q 'TRIP' "$run_b/appended.log"; then
  ok "vector probe: one slow night among seven doesn't TRIP"
else
  fail "vector probe: a single slow night tripped or went unlogged (exit=$probe_rc): $(tr '\n' ';' < "$run_b/appended.log")"
fi
if grep -q 'WARN: vector-probe extra1: probe failed (exit 70' "$run_b/appended.log" \
   && ! grep -q 'vector-probe extra1: rows=' "$run_b/appended.log" \
   && grep -q 'refresh complete (mode=compact, exit=0)' "$run_b/appended.log"; then
  ok "vector probe: a failing probe logs a WARN line and the lane still exits 0"
else
  fail "vector probe: a failing probe changed the exit or logged no WARN (exit=$probe_rc)"
fi

# Run C: compaction skipped (the materialize lock outlasts the wait), a short
# history, and a corpus with no store. The probe still runs. Five slow nights
# plus tonight's are 6 samples, all over the line, and 6 is not 7, so there's
# no median yet and no TRIP. The storeless corpus is one skip line.
run_c="$shim_root/probe-run-c"
mkdir -p "$run_c"
for _ in 1 2 3 4 5; do seed_probe_line "$run_c" primary 3.0; done
probe_answer claude-a 150659 5.0 0
probe_answer claude-b none "" 0
flock "$run_c/atif-sql-refresh-materialize.lock" sleep 5 &
holder=$!
sleep 0.5
ATIF_SQL_REFRESH_COMPACT_WAIT_SECONDS=1 run_probe_tick "$run_c"
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
if [ "$probe_rc" = 0 ] \
   && grep -q 'skip\[compact\]: a materialize run held its lock' "$run_c/appended.log" \
   && grep -q 'vector-probe primary: rows=150659 scan_s=5.0$' "$run_c/appended.log" \
   && ! grep -q 'TRIP' "$run_c/appended.log" \
   && grep -q 'vector-probe extra1: no embeddings store, skipped$' "$run_c/appended.log"; then
  ok "vector probe: runs when compaction skips, needs 7 lines before a TRIP, and skips a storeless corpus"
else
  fail "vector probe: skipped-compaction / short-history / no-store run went wrong (exit=$probe_rc): $(tr '\n' ';' < "$run_c/appended.log")"
fi

# Run D: a CLI whose `status --help` lacks --vector-probe skips with one line.
make_compact_shim "$shim_root/probe-without" with without
CLAUDE_CONFIG_DIR="$probe_cfg_a" ATIF_SQL_EXTRA_CONFIG_DIRS="$probe_cfg_b" \
  ATIF_SQL_CLI="$shim_root/probe-without/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$shim_root/probe-without/run" \
  bash "$SCRIPT" compact
rc=$?
if [ "$rc" = 0 ] && [ ! -e "$shim_root/probe-without/probe.log" ] \
   && grep -q '\[compact\] vector-probe not yet installed, skipping' "$shim_root/probe-without/run/atif-sql-refresh.log"; then
  ok "vector probe: a CLI without --vector-probe skips with one line"
else
  fail "vector probe: absence guard did not fire (exit=$rc)"
fi

# ---------------------------------------------------------------------------
# (k) LOG ROTATION. Every run here names its own config dir (a corpus root
#     with projects/, from (j)), so the lanes do real ticks on any host. The
#     shim's `analyze` is a CLI call that is still writing when another lane
#     rotates: it prints a line, waits for a file, and prints another. The
#     limit is 4K against seeded logs of about 5K, far more than one tick
#     writes, so a second rotation in a run can only be the bug under test.
#     Asked to, every call of the shim also records whether it could take the
#     rotation lock itself, which it can only when the lane has let go of it.
# ---------------------------------------------------------------------------
rot_dir="$shim_root/rotate"
mkdir -p "$rot_dir"
cat > "$rot_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
if [ -n "\${ROTATE_SHIM_LOCK_PROBE:-}" ]; then
  if flock -n "\$ATIF_SQL_REFRESH_RUN_DIR/atif-sql-refresh-rotate.lock" true; then echo free; else echo held; fi >> "\$ROTATE_SHIM_LOCK_PROBE"
fi
case "\${1:-}" in
  --help) echo "Usage: atif-sql COMMAND"; echo "  materialize  status  query  schema  analyze"; $LONG_HELP ;;
  analyze)
    echo "held-open before"
    if [ -n "\${ROTATE_SHIM_WAIT_FOR:-}" ]; then
      for _ in \$(seq 1 100); do [ -e "\$ROTATE_SHIM_WAIT_FOR" ] && break; sleep 0.1; done
    fi
    echo "held-open after"
    ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$rot_dir/atif-sql"

run_rotate_tick() {
  # $1 = run dir, $2 = lane. The rotation settings come from the caller.
  ATIF_SQL_CLI="$rot_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$1" \
    CLAUDE_CONFIG_DIR="$probe_cfg_a" ATIF_SQL_EXTRA_CONFIG_DIRS='' \
    CODEX_HOME="$shim_root/no-codex" bash "$SCRIPT" "$2"
}

seed_rotation_log() {
  # $1 = run dir, $2 = marker. Appends 120 lines (about 5K) carrying the marker.
  local i
  mkdir -p "$1"
  for i in $(seq 1 120); do
    echo "2026-11-01T00:00:00+00:00 seeded $2 line $i"
  done >> "$1/atif-sql-refresh.log"
}

seeded_lines() {
  # $1 = file, $2 = marker. How many of the marker's seeded lines the file holds.
  local n
  n="$(grep -c "seeded $2 line" "$1" 2>/dev/null)" || n=0
  printf '%s\n' "$n"
}

# Under the default limit (10M) a 5K log stays where it is.
rot_run="$shim_root/rotate-run"
rot_log="$rot_run/atif-sql-refresh.log"
seed_rotation_log "$rot_run" gen-a
run_rotate_tick "$rot_run" materialize; rc=$?
if [ "$rc" = 0 ] && [ ! -e "$rot_log.1" ] && [ "$(seeded_lines "$rot_log" gen-a)" = 120 ]; then
  ok "log rotation: a log under the default limit is left alone"
else
  fail "log rotation: a 5K log rotated under the default 10M limit, or the lane failed (exit=$rc)"
fi

# Past the limit: every earlier line moves to .1, and the tick's own lines
# (the rotation notice, the completion) open the new log.
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_run" materialize; rc=$?
if [ "$rc" = 0 ] && [ "$(seeded_lines "$rot_log.1" gen-a)" = 120 ] && [ "$(seeded_lines "$rot_log" gen-a)" = 0 ] \
   && grep -q "log rotated past 4K: earlier lines are in $rot_log.1 (keeping 3 rotated files)" "$rot_log" \
   && grep -q 'refresh complete (mode=materialize, exit=0)' "$rot_log" \
   && [ ! -e "$rot_log.2" ]; then
  ok "log rotation: past the limit the log moves to .1 whole and the tick continues in a new log"
else
  fail "log rotation: no clean rotation at 4K (exit=$rc, .1 holds $(seeded_lines "$rot_log.1" gen-a) of 120 seeded lines, live holds $(seeded_lines "$rot_log" gen-a))"
fi

# THE LANE LETS GO OF THE ROTATION LOCK BEFORE ANY CLI CALL. The lock lives on
# a descriptor, and a CLI call that inherited it would hold rotation off for
# every lane until that call (an llm run, a descendant that outlives it)
# ended. Each call of the shim in a tick that rotates tries the lock itself.
rot_free="$shim_root/rotate-free-run"
seed_rotation_log "$rot_free" gen-a
ROTATE_SHIM_LOCK_PROBE="$rot_free/lock-probe.log" ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K \
  run_rotate_tick "$rot_free" materialize; rc=$?
if [ "$rc" = 0 ] && [ -e "$rot_free/atif-sql-refresh.log.1" ] \
   && grep -qx free "$rot_free/lock-probe.log" 2>/dev/null \
   && ! grep -qx held "$rot_free/lock-probe.log"; then
  ok "log rotation: the rotation lock is free again before the tick's first CLI call"
else
  fail "log rotation: a CLI call of a rotating tick found the rotation lock held, or the tick did not rotate (exit=$rc, probes: $(tr '\n' ' ' < "$rot_free/lock-probe.log" 2>/dev/null))"
fi

# KEEP=2 over two more rotations: .1 is always the newest generation, .2 the
# one before, and nothing older survives, including a file a larger KEEP left
# behind. A neighbor that is not a rotation is not touched, whatever its last
# dot is followed by: a rotated file is the log's name plus one number from 1
# to 999, and these are copies someone set aside.
echo stray > "$rot_log.7"
rot_neighbors=(bak bak.7 v0.8 2026.12.09 20261209 before-upgrade.5 07 1.bak)
for neighbor in "${rot_neighbors[@]}"; do echo mine > "$rot_log.$neighbor"; done
seed_rotation_log "$rot_run" gen-b
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K ATIF_SQL_REFRESH_LOG_KEEP=2 run_rotate_tick "$rot_run" materialize
keep_first="$(seeded_lines "$rot_log.1" gen-b)/$(seeded_lines "$rot_log.2" gen-a)"
seed_rotation_log "$rot_run" gen-c
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K ATIF_SQL_REFRESH_LOG_KEEP=2 run_rotate_tick "$rot_run" materialize
keep_second="$(seeded_lines "$rot_log.1" gen-c)/$(seeded_lines "$rot_log.2" gen-b)"
if [ "$keep_first" = 120/120 ] && [ "$keep_second" = 120/120 ] \
   && [ ! -e "$rot_log.3" ] && [ ! -e "$rot_log.7" ] \
   && ! grep -q 'seeded gen-a' "$rot_log" "$rot_log.1" "$rot_log.2"; then
  ok "log rotation: KEEP=2 keeps the two newest generations in age order and drops the rest"
else
  fail "log rotation: KEEP=2 kept the wrong files (.1/.2 after one rotation $keep_first, after two $keep_second; want 120/120 each, no .3, no .7)"
fi
neighbors_gone=''
for neighbor in "${rot_neighbors[@]}"; do
  [ "$(cat "$rot_log.$neighbor" 2>/dev/null)" = mine ] || neighbors_gone="$neighbors_gone .$neighbor"
done
if [ -z "$neighbors_gone" ]; then
  ok "log rotation: neighbors that are not rotated files survive two rotations untouched"
else
  fail "log rotation: rotation deleted or replaced neighbors that are not rotated files:$neighbors_gone"
fi

# EVERY SPELLING OF THE LIMIT MEASURES IN ITS OWN UNIT. Each case is a log of
# an exact size (a sparse file, so 1G costs no disk) and one tick: a byte or
# more past the limit rotates, and a size just under it, far above the next
# smaller unit, does not. The under sizes leave room for the line or two a
# tick logs before it measures.
size_bad=''
size_case() {
  # $1 = limit ('' for the default), $2 = log size in bytes, $3 = yes | no (rotates)
  local dir="$shim_root/rotate-size-run" rotated=no rc
  rm -rf "$dir"; mkdir -p "$dir"
  truncate -s "$2" "$dir/atif-sql-refresh.log"
  if [ -n "$1" ]; then
    ATIF_SQL_REFRESH_LOG_MAX_SIZE="$1" run_rotate_tick "$dir" materialize; rc=$?
  else
    run_rotate_tick "$dir" materialize; rc=$?
  fi
  [ -e "$dir/atif-sql-refresh.log.1" ] && rotated=yes
  if [ "$rc" != 0 ] || [ "$rotated" != "$3" ]; then
    size_bad="$size_bad [limit=${1:-default} size=$2 rotated=$rotated exit=$rc want=$3]"
  fi
  rm -rf "$dir"
}
size_case 5000 5001 yes
size_case 5000 4000 no
size_case 4K 4097 yes
size_case 4K 3000 no
size_case 1M 1048577 yes
size_case 1M 1024000 no
size_case 1G 1073741825 yes
size_case 1G 1048576000 no
size_case '' 10485761 yes
size_case '' 10240000 no
# The largest size the script accepts still computes: it does not wrap.
size_case 999999999G 5001 no
if [ -z "$size_bad" ]; then
  ok "log rotation: a byte count, K, M, G and the default 10M each rotate past their own size and not under it"
else
  fail "log rotation: a limit was measured in the wrong unit:$size_bad"
fi

# `off` never rotates; a malformed size or count refuses the lane.
rot_off="$shim_root/rotate-off-run"
seed_rotation_log "$rot_off" gen-a
ATIF_SQL_REFRESH_LOG_MAX_SIZE=off run_rotate_tick "$rot_off" materialize; rc=$?
if [ "$rc" = 0 ] && [ ! -e "$rot_off/atif-sql-refresh.log.1" ]; then
  ok "log rotation: 'off' leaves a log of any size alone"
else
  fail "log rotation: 'off' still rotated, or the lane failed (exit=$rc)"
fi
ATIF_SQL_REFRESH_LOG_MAX_SIZE=10MB run_rotate_tick "$rot_off" materialize; rc=$?
if [ "$rc" = 64 ] && grep -q "FATAL: ATIF_SQL_REFRESH_LOG_MAX_SIZE='10MB'" "$rot_off/atif-sql-refresh.log"; then
  ok "log rotation: a malformed size refuses the lane (exit 64, FATAL logged)"
else
  fail "log rotation: a malformed size was not refused (exit=$rc)"
fi
ATIF_SQL_REFRESH_LOG_KEEP=0 run_rotate_tick "$rot_off" materialize; rc=$?
if [ "$rc" = 64 ] && grep -q "FATAL: ATIF_SQL_REFRESH_LOG_KEEP='0'" "$rot_off/atif-sql-refresh.log"; then
  ok "log rotation: a malformed count refuses the lane (exit 64, FATAL logged)"
else
  fail "log rotation: a malformed count was not refused (exit=$rc)"
fi

# A limit that would rotate on every tick is refused, not obeyed: 0 (the
# rotation notice alone is over it, so a few ticks would push every earlier
# line past KEEP), and a size too large for 64-bit arithmetic, which wraps
# negative and reads as 0. Neither tick may rotate the log it finds.
rot_zero="$shim_root/rotate-zero-run"
seed_rotation_log "$rot_zero" gen-a
zero_bad=''
for size in 0 0K 8589934592G; do
  ATIF_SQL_REFRESH_LOG_MAX_SIZE="$size" run_rotate_tick "$rot_zero" materialize; rc=$?
  if [ "$rc" != 64 ] || [ -e "$rot_zero/atif-sql-refresh.log.1" ] \
     || ! grep -q "FATAL: ATIF_SQL_REFRESH_LOG_MAX_SIZE='$size'" "$rot_zero/atif-sql-refresh.log"; then
    zero_bad="$zero_bad [$size exit=$rc]"
  fi
done
if [ -z "$zero_bad" ] && [ "$(seeded_lines "$rot_zero/atif-sql-refresh.log" gen-a)" = 120 ]; then
  ok "log rotation: a limit of 0 or one past 64-bit arithmetic refuses the lane and rotates nothing"
else
  fail "log rotation: a limit that rotates on every tick was accepted:$zero_bad"
fi

# A busy rotation lock: the lane runs its tick and leaves the files alone.
# With the lock free again, the next tick rotates. `flock -o` keeps the lock
# out of the sleep it runs, so killing the holder frees it at once.
rot_busy="$shim_root/rotate-busy-run"
seed_rotation_log "$rot_busy" gen-a
flock -o "$rot_busy/atif-sql-refresh-rotate.lock" sleep 5 &
holder=$!
sleep 0.5
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_busy" materialize; rc=$?
busy_rotated=no; [ -e "$rot_busy/atif-sql-refresh.log.1" ] && busy_rotated=yes
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_busy" materialize
if [ "$rc" = 0 ] && [ "$busy_rotated" = no ] \
   && [ "$(seeded_lines "$rot_busy/atif-sql-refresh.log.1" gen-a)" = 120 ] \
   && [ "$(grep -c 'refresh complete (mode=materialize, exit=0)' "$rot_busy/atif-sql-refresh.log.1")" = 1 ]; then
  ok "log rotation: a busy rotation lock is left to its holder, and the next tick rotates"
else
  fail "log rotation: busy-lock tick exit=$rc rotated=$busy_rotated (want 0, no), or the next tick did not rotate"
fi

# NO LINE IS LOST. The llm lane's analyze call opens the log, writes, and
# waits. The log then passes the limit and a materialize tick rotates it.
# The call's later line must follow the file it opened into .1, both lanes'
# completions must be in the new log, and every seeded line must still exist.
rot_held="$shim_root/rotate-held-run"
mkdir -p "$rot_held"
ROTATE_SHIM_WAIT_FOR="$rot_held/go" ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_held" llm &
llm_tick=$!
for _ in $(seq 1 100); do
  grep -q 'held-open before' "$rot_held/atif-sql-refresh.log" 2>/dev/null && break
  sleep 0.1
done
seed_rotation_log "$rot_held" gen-a
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_held" materialize; rc=$?
touch "$rot_held/go"
wait "$llm_tick"; llm_rc=$?
held_log="$rot_held/atif-sql-refresh.log"
if [ "$rc" = 0 ] && [ "$llm_rc" = 0 ] \
   && grep -q 'held-open before' "$held_log.1" && grep -q 'held-open after' "$held_log.1" \
   && [ "$(cat "$held_log.1" "$held_log" | grep -c 'held-open')" = 2 ] \
   && [ "$(seeded_lines "$held_log.1" gen-a)" = 120 ] \
   && grep -q 'refresh complete (mode=materialize, exit=0)' "$held_log" \
   && grep -q 'refresh complete (mode=llm, exit=0)' "$held_log" \
   && [ ! -e "$held_log.2" ]; then
  ok "log rotation: a CLI call writing across a rotation loses no line (its output follows the file into .1)"
else
  fail "log rotation: lines lost or misplaced across a rotation (materialize exit=$rc, llm exit=$llm_rc, held-open lines $(cat "$held_log.1" "$held_log" 2>/dev/null | grep -c 'held-open') of 2)"
fi

# TWO LANES RACE. Both start over a log past the limit. Whichever order they
# reach the rotation lock in, the log rotates once: one .1 holding every
# seeded line, no .2, one rotation notice.
race_bad=0
for round in 1 2 3 4 5 6 7 8; do
  rot_race="$shim_root/rotate-race-run-$round"
  seed_rotation_log "$rot_race" gen-a
  ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_race" materialize &
  race_a=$!
  ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_race" llm &
  race_b=$!
  wait "$race_a"; rc_a=$?
  wait "$race_b"; rc_b=$?
  race_log="$rot_race/atif-sql-refresh.log"
  if [ "$rc_a" != 0 ] || [ "$rc_b" != 0 ] || [ -e "$race_log.2" ] \
     || [ "$(seeded_lines "$race_log.1" gen-a)" != 120 ] \
     || [ "$(cat "$race_log.1" "$race_log" 2>/dev/null | grep -c 'log rotated past')" != 1 ] \
     || [ "$(cat "$race_log.1" "$race_log" 2>/dev/null | grep -c 'refresh complete')" != 2 ]; then
    race_bad=$((race_bad + 1))
  fi
done
if [ "$race_bad" = 0 ]; then
  ok "log rotation: two lanes racing over one oversized log rotate it exactly once (8 rounds)"
else
  fail "log rotation: $race_bad of 8 racing rounds rotated twice, lost seeded lines, or lost a completion"
fi

# THE LOSER MEASURES AGAIN. The racing rounds above rarely land in the one
# order that matters: a lane measures the log as too large, another lane
# rotates it, and only then does the first lane get the rotation lock. Here
# that order is forced. The llm lane runs with a home whose ~/.local/bin (the
# first entry of the PATH the refresh script pins) holds a stand-in `flock`
# that makes the rotation lock request wait for a file, then runs the real
# one. While it waits, a materialize tick rotates. Released, the llm lane
# holds the lock over a new, small log and must leave it alone.
real_flock="$(command -v flock)"
slow_home="$shim_root/slow-flock-home"
mkdir -p "$slow_home/.local/bin"
cat > "$slow_home/.local/bin/flock" <<SHIM
#!/usr/bin/env bash
if [ "\$*" = "-n 7" ] && [ -n "\${ROTATE_SHIM_FLOCK_WAIT_FOR:-}" ]; then
  touch "\$ROTATE_SHIM_FLOCK_WAIT_FOR.waiting"
  for _ in \$(seq 1 100); do [ -e "\$ROTATE_SHIM_FLOCK_WAIT_FOR" ] && break; sleep 0.1; done
fi
exec "$real_flock" "\$@"
SHIM
chmod +x "$slow_home/.local/bin/flock"
rot_late="$shim_root/rotate-late-run"
late_log="$rot_late/atif-sql-refresh.log"
seed_rotation_log "$rot_late" gen-a
ATIF_SQL_HOME="$slow_home" ROTATE_SHIM_FLOCK_WAIT_FOR="$rot_late/go" \
  ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_late" llm &
late_tick=$!
for _ in $(seq 1 100); do [ -e "$rot_late/go.waiting" ] && break; sleep 0.1; done
late_waited=no; [ -e "$rot_late/go.waiting" ] && late_waited=yes
ATIF_SQL_REFRESH_LOG_MAX_SIZE=4K run_rotate_tick "$rot_late" materialize; rc=$?
touch "$rot_late/go"
wait "$late_tick"; late_rc=$?
if [ "$late_waited" = yes ] && [ "$rc" = 0 ] && [ "$late_rc" = 0 ] && [ ! -e "$late_log.2" ] \
   && [ "$(seeded_lines "$late_log.1" gen-a)" = 120 ] \
   && [ "$(cat "$late_log.1" "$late_log" 2>/dev/null | grep -c 'log rotated past')" = 1 ] \
   && grep -q 'refresh complete (mode=llm, exit=0)' "$late_log"; then
  ok "log rotation: a lane that measured the old log and got the lock late leaves the new log alone"
else
  fail "log rotation: late lock holder rotated again or never waited (waited=$late_waited, materialize exit=$rc, llm exit=$late_rc, rotations $(cat "$late_log.1" "$late_log" 2>/dev/null | grep -c 'log rotated past') of 1)"
fi

# The vector probe's median reads across the rotation. .2 holds seven fast
# nights, .1 six slow ones, and tonight is slow: the last 7 samples are the
# slow ones, so it TRIPs at 3.0. Reading only the live log finds one sample
# and no median; reading .1 before .2 finds the fast nights and no TRIP.
run_e="$shim_root/probe-run-e"
mkdir -p "$run_e"
for _ in 1 2 3 4 5 6 7; do seed_probe_line "$run_e" primary 0.1; done
mv "$run_e/atif-sql-refresh.log" "$run_e/atif-sql-refresh.log.2"
for _ in 1 2 3 4 5 6; do seed_probe_line "$run_e" primary 3.0; done
mv "$run_e/atif-sql-refresh.log" "$run_e/atif-sql-refresh.log.1"
: > "$run_e/atif-sql-refresh.log"
probe_answer claude-a 150659 2.9 0
probe_answer claude-b none "" 0
run_probe_tick "$run_e"
if [ "$probe_rc" = 0 ] \
   && grep -q 'vector-probe primary: TRIP median_7=3.0 (exact scan over 2.0 s; route search through a vector index)$' "$run_e/appended.log"; then
  ok "vector probe: the median reads the rotated files, oldest first, with the live log"
else
  fail "vector probe: no TRIP at median_7=3.0 across a rotation (exit=$probe_rc): $(grep 'vector-probe primary' "$run_e/appended.log" | tr '\n' ';')"
fi

# ---------------------------------------------------------------------------
# (l) THE API KEYS FILE. The shim never prints a value: for each variable it
#     records `match` (the made-up value this test wrote), `other` (set to
#     something else) or `unset`, and the test reads those words. The values
#     are made up and name no real account.
# ---------------------------------------------------------------------------
keys_dir="$shim_root/keys"
mkdir -p "$keys_dir"
# What each known name should arrive as. The Gemini value keeps a `#` and an
# inner quote, and the Cohere one inner spaces, to show a value is taken whole.
declare -A made_up=(
  [OPENAI_API_KEY]="made-up-openai-0001"
  [ANTHROPIC_API_KEY]="made-up-anthropic-0002"
  [GOOGLE_API_KEY]="made-up-google-0003"
  [GEMINI_API_KEY]="made-up-gemini#0004'x"
  [CO_API_KEY]="made-up cohere 0005"
)
cat > "$keys_dir/atif-sql" <<SHIM
#!/usr/bin/env bash
record() {
  # \$1 = the command; one line: the command, then NAME=match|other|unset per variable.
  local line="\$1" name
  for name in OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_API_KEY GEMINI_API_KEY CO_API_KEY NOT_A_KEY LD_PRELOAD; do
    if [ -z "\${!name+x}" ]; then line="\$line \$name=unset"
    elif [ "\${!name}" = "\$(cat "$keys_dir/expect-\$name" 2>/dev/null)" ]; then line="\$line \$name=match"
    else line="\$line \$name=other"
    fi
  done
  echo "\$line" >> "$keys_dir/calls.log"
}
case "\${1:-}" in
  --help)
    echo "Usage: atif-sql COMMAND"
    echo "  materialize  status  query  schema  analyze  embed  lake"
    echo "  --limit --format"
    $LONG_HELP
    ;;
  status)
    [ "\${2:-}" = --help ] && exit 0
    record status
    # SHIM_LLM_HOST: unset is a CLI whose status names no model host (one
    # from before the hosts), "none" is a status that fails, and anything
    # else is the one host status reports for the analyze stages.
    case "\${SHIM_LLM_HOST:-}" in
      "") echo '{"corpus_root": "$keys_dir/corpus"}' ;;
      none) echo '{"error": {"kind": "invalid_input", "message": "invalid setting", "hint": null}}' >&2; exit 64 ;;
      *)
        echo "{"
        echo "  \"corpus_root\": \"$keys_dir/corpus\","
        echo "  \"llm_host\": \"\$SHIM_LLM_HOST\","
        echo "  \"llm_hosts\": ["
        echo "    {"
        echo "      \"host\": \"\$SHIM_LLM_HOST\","
        echo "      \"stages\": [\"classify\"],"
        echo "      \"ready\": false"
        echo "    }"
        echo "  ]"
        echo "}"
        ;;
    esac
    ;;
  materialize) record materialize; echo '{"materialize": "ok"}' ;;
  analyze) record analyze; exit "\${SHIM_ANALYZE_EXIT:-0}" ;;
  embed) record embed ;;
  lake) record lake ;;
  *) exit 0 ;;
esac
SHIM
chmod +x "$keys_dir/atif-sql"
for name in "${!made_up[@]}"; do printf '%s' "${made_up[$name]}" > "$keys_dir/expect-$name"; done

run_keys_tick() {
  # $1 = lane, $2 = run dir; extra environment comes from the caller's prefix.
  rm -f "$keys_dir/calls.log"
  ATIF_SQL_CLI="$keys_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$2" ATIF_SQL_EXTRA_CONFIG_DIRS='' \
    ATIF_SQL_API_KEYS_FILE="$keys_dir/api-keys.env" bash "$SCRIPT" "$1"
}
keys_seen() {
  # The NAME=word pairs the shim recorded for command $1, first call.
  grep -m 1 "^$1 " "$keys_dir/calls.log" 2>/dev/null | cut -d' ' -f2-
}
no_value_in() {
  # True when none of the made-up values appears in the files given.
  local name
  for name in "${!made_up[@]}"; do
    if grep -qF -- "${made_up[$name]}" "$@" 2>/dev/null; then return 1; fi
  done
  return 0
}

# Every form a line may take, beside lines that must be ignored: a name that
# is not a key, a setting that would change what the lane runs, a line with no
# name, and a value that would run a command if the file were sourced.
(
  umask 077
  {
    echo "# keys for the scheduled lanes"
    echo ""
    echo "OPENAI_API_KEY=${made_up[OPENAI_API_KEY]}"
    echo "export ANTHROPIC_API_KEY=\"${made_up[ANTHROPIC_API_KEY]}\""
    echo "  GOOGLE_API_KEY = '${made_up[GOOGLE_API_KEY]}'  "
    printf 'GEMINI_API_KEY=%s\r\n' "${made_up[GEMINI_API_KEY]}"
    echo "CO_API_KEY=${made_up[CO_API_KEY]}"
    echo "NOT_A_KEY=1"
    echo "LD_PRELOAD=/tmp/evil.so"
    echo "just-a-pasted-secret-with-no-name"
    echo "PATH=\$(touch $keys_dir/ran-a-command)"
  } > "$keys_dir/api-keys.env"
)
all_match="OPENAI_API_KEY=match ANTHROPIC_API_KEY=match GOOGLE_API_KEY=match GEMINI_API_KEY=match CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset"
none_set="OPENAI_API_KEY=unset ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=unset NOT_A_KEY=unset LD_PRELOAD=unset"

run_keys_tick llm "$keys_dir/run-llm"; rc=$?
keys_log="$keys_dir/run-llm/atif-sql-refresh.log"
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$all_match" ] && [ ! -e "$keys_dir/ran-a-command" ]; then
  ok "keys file: the llm lane's analyze gets the five known keys, whole, and nothing else from the file"
else
  fail "keys file: llm lane exit=$rc saw '$(keys_seen analyze)' (want '$all_match'; command run from the file: $([ -e "$keys_dir/ran-a-command" ] && echo yes || echo no))"
fi
# The lane's first `status` is the one that asks which host a stage calls
# (there is no token file here). Every `status` report a lane asks for is
# given the keys, so that what it says of a key is the same each time.
if [ "$(keys_seen status)" = "$all_match" ]; then
  ok "keys file: the llm lane's status reports are given the keys they report on"
else
  fail "keys file: the llm lane's first status saw '$(keys_seen status)' (want the five keys)"
fi
if grep -q "WARN: $keys_dir/api-keys.env: ignored line(s) 8 9 10 11 " "$keys_log" && no_value_in "$keys_log" \
   && ! grep -q 'just-a-pasted-secret' "$keys_log"; then
  ok "keys file: ignored lines are reported by number, and no value or line text reaches the log"
else
  fail "keys file: the log should name ignored lines 8 9 10 11 and hold no value: $(grep -c 'ignored line' "$keys_log" 2>/dev/null) ignored-line notice(s)"
fi

run_keys_tick materialize "$keys_dir/run-mat"; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen embed)" = "$all_match" ]; then
  ok "keys file: the materialize lane's embed gets the keys"
else
  fail "keys file: materialize lane exit=$rc saw '$(keys_seen embed)'"
fi
# In the same tick: `materialize` converts files and calls no model, so it is
# given no key; `status` calls none either and is given them, because it
# reports whether each is present and the lane reads that report.
if [ "$(keys_seen materialize)" = "$none_set" ] && [ "$(keys_seen status)" = "$all_match" ]; then
  ok "keys file: materialize, which calls no model, is given no key, and status sees them to report on them"
else
  fail "keys file: in the materialize lane, materialize saw '$(keys_seen materialize)' (want every name unset) and status saw '$(keys_seen status)' (want the five keys)"
fi

run_keys_tick compact "$keys_dir/run-compact"; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen lake)" = "$none_set" ]; then
  ok "keys file: the compact lane, which calls no model, is given no key"
else
  fail "keys file: compact lane exit=$rc saw '$(keys_seen lake)' (want every name unset)"
fi

# A name the file sets replaces an inherited one; a name it leaves out keeps
# what the environment holds.
(
  umask 077
  echo "OPENAI_API_KEY=${made_up[OPENAI_API_KEY]}" > "$keys_dir/api-keys.env"
)
OPENAI_API_KEY=inherited-openai CO_API_KEY="${made_up[CO_API_KEY]}" run_keys_tick llm "$keys_dir/run-inherit"
if [ "$(keys_seen analyze)" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: its value replaces an inherited one, and a name it leaves out keeps the inherited value"
else
  fail "keys file: precedence wrong, saw '$(keys_seen analyze)'"
fi
# A key the lane inherits is held back the same way as one from the file: the
# commands that call no model and report on none do not get it, in any lane.
OPENAI_API_KEY=inherited-openai CO_API_KEY="${made_up[CO_API_KEY]}" run_keys_tick materialize "$keys_dir/run-inherit-mat"
inherited_materialize="$(keys_seen materialize)"
inherited_embed="$(keys_seen embed)"
OPENAI_API_KEY=inherited-openai CO_API_KEY="${made_up[CO_API_KEY]}" run_keys_tick compact "$keys_dir/run-inherit-compact"
if [ "$inherited_materialize" = "$none_set" ] && [ "$(keys_seen lake)" = "$none_set" ] \
   && [ "$inherited_embed" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: an inherited key reaches embed and is kept from materialize and from the compact lane"
else
  fail "keys file: an inherited key went where no model is called (materialize saw '$inherited_materialize', lake compact saw '$(keys_seen lake)', embed saw '$inherited_embed')"
fi

# A file group or others can get at is not read, and the lane says why once.
for open_mode in 640 604 644 660; do
  chmod "$open_mode" "$keys_dir/api-keys.env"
  run_keys_tick llm "$keys_dir/run-mode-$open_mode"; rc=$?
  if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$none_set" ] \
     && [ "$(grep -c "WARN: $keys_dir/api-keys.env has mode $open_mode" "$keys_dir/run-mode-$open_mode/atif-sql-refresh.log")" = 1 ]; then
    ok "keys file: mode $open_mode is refused with one WARN line and no key is exported"
  else
    fail "keys file: mode $open_mode was read or not reported (exit=$rc, saw '$(keys_seen analyze)')"
  fi
done
chmod 400 "$keys_dir/api-keys.env"
run_keys_tick llm "$keys_dir/run-mode-400"
if [ "$(keys_seen analyze)" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=unset NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: a read-only file of the user's own (mode 400) is read"
else
  fail "keys file: mode 400 was not read, saw '$(keys_seen analyze)'"
fi

# A comment after a value. A quoted value ends at its closing quote, so the
# quoted part is the key and a comment after it is dropped. After an unquoted
# value a `#` cannot be told from part of the key, and text after a closing
# quote that is no comment, or a quote never closed, is no one value either:
# those lines load nothing and are reported by number, never by text. The
# file left by the case above is read-only, so it is removed and not rewritten.
rm -f "$keys_dir/api-keys.env"
(
  umask 077
  {
    echo "OPENAI_API_KEY=\"${made_up[OPENAI_API_KEY]}\" # the key the lanes use"
    echo "ANTHROPIC_API_KEY=${made_up[ANTHROPIC_API_KEY]} # pasted with a comment"
    echo "GOOGLE_API_KEY=\"${made_up[GOOGLE_API_KEY]}\"and-more"
    echo "GEMINI_API_KEY=\"made-up-gemini-with-no-closing-quote"
    echo "CO_API_KEY='${made_up[CO_API_KEY]}'  #c"
  } > "$keys_dir/api-keys.env"
)
run_keys_tick llm "$keys_dir/run-comments"; rc=$?
keys_log="$keys_dir/run-comments/atif-sql-refresh.log"
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: a quoted value is taken up to its closing quote, and a line that is no one value loads nothing"
else
  fail "keys file: comments after values, saw '$(keys_seen analyze)' (lane exit=$rc)"
fi
if [ "$(grep -c "WARN: $keys_dir/api-keys.env: line(s) 2 3 4 not loaded" "$keys_log")" = 1 ] && no_value_in "$keys_log" \
   && ! grep -q -e 'pasted with a comment' -e 'and-more' -e 'no-closing-quote' "$keys_log"; then
  ok "keys file: the lines that load nothing are reported once, by number, with no text from the file"
else
  fail "keys file: lines 2 3 4 should be reported as not loaded, by number alone: $(grep -c 'not loaded' "$keys_log" 2>/dev/null) such notice(s)"
fi

# A UTF-8 byte-order mark before the first line, as some editors write one,
# is not part of the first name. Under a byte locale and a UTF-8 one.
(
  umask 077
  printf '\xef\xbb\xbfOPENAI_API_KEY=%s\nCO_API_KEY=%s\n' "${made_up[OPENAI_API_KEY]}" "${made_up[CO_API_KEY]}" > "$keys_dir/api-keys.env"
)
for locale in C C.UTF-8; do
  LC_ALL="$locale" run_keys_tick llm "$keys_dir/run-bom-$locale"; rc=$?
  if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset" ] \
     && ! grep -q 'api-keys.env' "$keys_dir/run-bom-$locale/atif-sql-refresh.log"; then
    ok "keys file: a byte-order mark before line 1 is dropped and the line is read (LC_ALL=$locale)"
  else
    fail "keys file: a byte-order mark cost line 1 under LC_ALL=$locale, saw '$(keys_seen analyze)'"
  fi
done

# A keys file that ATIF_SQL_API_KEYS_FILE names and that is not there is
# reported once: someone set the variable and expects keys from it.
rm -f "$keys_dir/api-keys.env"
run_keys_tick llm "$keys_dir/run-absent"; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$none_set" ] \
   && [ "$(grep -c "WARN: ATIF_SQL_API_KEYS_FILE names $keys_dir/api-keys.env, which is not there" "$keys_dir/run-absent/atif-sql-refresh.log")" = 1 ]; then
  ok "keys file: a named file that is missing is reported once and the lane runs"
else
  fail "keys file: a named file that is missing was not reported once (exit=$rc, $(grep -c 'api-keys.env' "$keys_dir/run-absent/atif-sql-refresh.log" 2>/dev/null) line(s) name it)"
fi

# No file at the default path is the ordinary state: the lane runs, and says
# nothing about keys. The home directory is a scratch one, so the default
# path is under it and no real ~/.atif-sql is looked at.
mkdir -p "$keys_dir/home/.claude/projects"
rm -f "$keys_dir/calls.log"
env -u ATIF_SQL_API_KEYS_FILE ATIF_SQL_HOME="$keys_dir/home" ATIF_SQL_CLI="$keys_dir/atif-sql" \
  ATIF_SQL_REFRESH_RUN_DIR="$keys_dir/run-default-absent" ATIF_SQL_EXTRA_CONFIG_DIRS='' bash "$SCRIPT" llm; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$none_set" ] \
   && ! grep -q -e 'api-keys.env' -e 'API_KEYS_FILE' "$keys_dir/run-default-absent/atif-sql-refresh.log"; then
  ok "keys file: no file at the default path is silent and the lane runs"
else
  fail "keys file: a missing default file changed the lane (exit=$rc) or was reported"
fi

# A VALUE IS NEVER EVALUATED, ON A KNOWN NAME EITHER. The line that would run
# a command in the first case above sits on a name the lane ignores, so a
# parser that evaluated the values it keeps would pass it. These sit on names
# it keeps: a command substitution, a backquoted one, and a value that closes
# a quote and starts a command. Each must arrive as the text it is, and no
# canary file may appear.
rm -f "$keys_dir/api-keys.env"
(
  umask 077
  {
    echo "OPENAI_API_KEY=\$(touch $keys_dir/canary-substitution)"
    echo "ANTHROPIC_API_KEY=\`touch $keys_dir/canary-backquote\`"
    echo "CO_API_KEY=x\"; touch $keys_dir/canary-quote; echo \"y"
  } > "$keys_dir/api-keys.env"
)
printf '%s' "\$(touch $keys_dir/canary-substitution)" > "$keys_dir/expect-OPENAI_API_KEY"
printf '%s' "\`touch $keys_dir/canary-backquote\`" > "$keys_dir/expect-ANTHROPIC_API_KEY"
printf '%s' "x\"; touch $keys_dir/canary-quote; echo \"y" > "$keys_dir/expect-CO_API_KEY"
run_keys_tick llm "$keys_dir/run-inert"; rc=$?
inert_seen="$(keys_seen analyze)"
for name in OPENAI_API_KEY ANTHROPIC_API_KEY CO_API_KEY; do printf '%s' "${made_up[$name]}" > "$keys_dir/expect-$name"; done
canaries="$(find "$keys_dir" -maxdepth 1 -name 'canary-*' -printf '%f ')"
if [ "$rc" = 0 ] && [ -z "$canaries" ] \
   && [ "$inert_seen" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=match GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: a value on a known name that holds a command arrives as text, and nothing in it runs"
else
  fail "keys file: a value was evaluated or changed (lane exit=$rc, saw '$inert_seen', canaries: ${canaries:-none})"
fi
rm -f "$keys_dir"/canary-*

# An empty value exports nothing: not an empty variable, which an SDK takes
# for a key, and not in place of a value the lane inherited.
rm -f "$keys_dir/api-keys.env"
(
  umask 077
  {
    echo "OPENAI_API_KEY="
    echo "ANTHROPIC_API_KEY=\"\""
    echo "GOOGLE_API_KEY=   "
    echo "CO_API_KEY=''"
  } > "$keys_dir/api-keys.env"
)
CO_API_KEY="${made_up[CO_API_KEY]}" run_keys_tick llm "$keys_dir/run-empty"; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "OPENAI_API_KEY=unset ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=match NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: an empty value exports nothing and leaves an inherited value in place"
else
  fail "keys file: an empty value was exported or replaced an inherited one, saw '$(keys_seen analyze)'"
fi

# Only a regular file this user can read is read. A FIFO under the name would
# hold the lane for good on its first read, so the run has a time limit and no
# memory scope (the limit then ends the lane itself). A file whose owner has
# no read permission is reported the same way and is not opened. A link to a
# file that is the user's alone is that file, and is read.
rm -f "$keys_dir/api-keys.env"
mkfifo -m 600 "$keys_dir/api-keys.env"
rm -f "$keys_dir/calls.log"
ATIF_SQL_CLI="$keys_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$keys_dir/run-fifo" ATIF_SQL_EXTRA_CONFIG_DIRS='' \
  ATIF_SQL_API_KEYS_FILE="$keys_dir/api-keys.env" ATIF_SQL_REFRESH_MEMORY_MAX_LLM=off timeout 30 bash "$SCRIPT" llm; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$none_set" ] \
   && [ "$(grep -c "WARN: $keys_dir/api-keys.env is not a regular file" "$keys_dir/run-fifo/atif-sql-refresh.log")" = 1 ]; then
  ok "keys file: a FIFO under the name is reported, not opened, and does not hold the lane"
else
  fail "keys file: a FIFO under the name held the lane or was not reported (exit=$rc, 124 is the time limit)"
fi
rm -f "$keys_dir/api-keys.env"
( umask 077; echo "OPENAI_API_KEY=${made_up[OPENAI_API_KEY]}" > "$keys_dir/api-keys.env" )
chmod 200 "$keys_dir/api-keys.env"
run_keys_tick llm "$keys_dir/run-unreadable"; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$none_set" ] \
   && [ "$(grep -c "WARN: $keys_dir/api-keys.env is not a regular file this user can read" "$keys_dir/run-unreadable/atif-sql-refresh.log")" = 1 ]; then
  ok "keys file: a file its owner cannot read is reported and not opened"
else
  fail "keys file: a file its owner cannot read was not reported (exit=$rc, saw '$(keys_seen analyze)')"
fi
rm -f "$keys_dir/api-keys.env"
( umask 077; echo "OPENAI_API_KEY=${made_up[OPENAI_API_KEY]}" > "$keys_dir/linked-keys.env" )
ln -s "$keys_dir/linked-keys.env" "$keys_dir/api-keys.env"
run_keys_tick llm "$keys_dir/run-link"; rc=$?
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "OPENAI_API_KEY=match ANTHROPIC_API_KEY=unset GOOGLE_API_KEY=unset GEMINI_API_KEY=unset CO_API_KEY=unset NOT_A_KEY=unset LD_PRELOAD=unset" ]; then
  ok "keys file: a link to a file that is the user's alone is read, by the mode of the file it names"
else
  fail "keys file: a link to a mode 600 file was not read, saw '$(keys_seen analyze)'"
fi
rm -f "$keys_dir/api-keys.env" "$keys_dir/linked-keys.env"

# A `stat` that fails (one with no -c, say) leaves the mode unknown. The file
# is not read, and the line says the mode could not be read, which is what
# happened, and not that group or others can get at the file. The failing
# `stat` is first on the PATH the script builds from its home directory.
mkdir -p "$keys_dir/stat-home/.claude/projects" "$keys_dir/stat-home/.local/bin"
printf '#!/bin/sh\necho "stat: illegal option -- c" >&2\nexit 1\n' > "$keys_dir/stat-home/.local/bin/stat"
chmod 755 "$keys_dir/stat-home/.local/bin/stat"
( umask 077; echo "OPENAI_API_KEY=${made_up[OPENAI_API_KEY]}" > "$keys_dir/api-keys.env" )
ATIF_SQL_HOME="$keys_dir/stat-home" run_keys_tick llm "$keys_dir/run-stat"; rc=$?
rm -f "$keys_dir/api-keys.env"
if [ "$rc" = 0 ] && [ "$(keys_seen analyze)" = "$none_set" ] \
   && [ "$(grep -c "WARN: the mode of $keys_dir/api-keys.env could not be read" "$keys_dir/run-stat/atif-sql-refresh.log")" = 1 ] \
   && ! grep -q 'lets group or others at it' "$keys_dir/run-stat/atif-sql-refresh.log"; then
  ok "keys file: a mode that cannot be read is reported as that, and no key is exported"
else
  fail "keys file: a failing stat was reported wrongly or the file was read (exit=$rc, saw '$(keys_seen analyze)')"
fi

# A directory under the name is not a file to read.
mkdir "$keys_dir/api-keys.env"
run_keys_tick llm "$keys_dir/run-dir"; rc=$?
if [ "$rc" = 0 ] && grep -q "WARN: $keys_dir/api-keys.env is not a regular file" "$keys_dir/run-dir/atif-sql-refresh.log"; then
  ok "keys file: a directory under the name is reported and not read"
else
  fail "keys file: a directory under the name was not reported (exit=$rc)"
fi
rmdir "$keys_dir/api-keys.env"

# `bash -x` prints every command with its values expanded. The trace of a lane
# run in this shell (no memory scope, so nothing is re-executed untraced) must
# hold no key, and the same goes for the Bedrock token. The trace has to show
# tracing switched off before the reads and back on after them, or an empty
# trace would pass.
(
  umask 077
  for name in "${!made_up[@]}"; do echo "$name=${made_up[$name]}"; done > "$keys_dir/api-keys.env"
  printf '%s' "made-up-bedrock-token-0006" > "$keys_dir/bedrock.token"
)
rm -f "$keys_dir/calls.log"
ATIF_SQL_CLI="$keys_dir/atif-sql" ATIF_SQL_REFRESH_RUN_DIR="$keys_dir/run-trace" ATIF_SQL_EXTRA_CONFIG_DIRS='' \
  ATIF_SQL_API_KEYS_FILE="$keys_dir/api-keys.env" ATIF_SQL_BEDROCK_TOKEN_FILE="$keys_dir/bedrock.token" \
  ATIF_SQL_REFRESH_MEMORY_MAX_LLM=off bash -x "$SCRIPT" llm > "$keys_dir/trace.out" 2> "$keys_dir/trace.err"
if [ "$(keys_seen analyze)" = "$all_match" ] \
   && grep -q '^+ set +x$' "$keys_dir/trace.err" && grep -q '^+ PRIMARY_CONFIG_DIR=' "$keys_dir/trace.err" \
   && no_value_in "$keys_dir/trace.err" "$keys_dir/trace.out" "$keys_dir/run-trace/atif-sql-refresh.log" \
   && ! grep -qF 'made-up-bedrock-token-0006' "$keys_dir/trace.err" "$keys_dir/trace.out" "$keys_dir/run-trace/atif-sql-refresh.log"; then
  ok "keys file: a \`bash -x\` trace of the lane holds no API key and no Bedrock token"
else
  fail "keys file: a traced lane printed a credential, or the trace does not span the reads (saw '$(keys_seen analyze)')"
fi

# Exit 78 from analyze is the operator's to act on, and the lane says so.
SHIM_ANALYZE_EXIT=78 run_keys_tick llm "$keys_dir/run-78"; rc=$?
if [ "$rc" = 1 ] && grep -q 'TERMINAL: LLM refresh for primary requires operator action (exit 78' "$keys_dir/run-78/atif-sql-refresh.log"; then
  ok "llm lane: exit 78 from analyze logs TERMINAL and fails the lane"
else
  fail "llm lane: exit 78 from analyze was not reported as TERMINAL (lane exit=$rc)"
fi
SHIM_ANALYZE_EXIT=70 run_keys_tick llm "$keys_dir/run-70"; rc=$?
if [ "$rc" = 1 ] && grep -q 'primary: LLM refresh FAILED' "$keys_dir/run-70/atif-sql-refresh.log" \
   && ! grep -q 'TERMINAL' "$keys_dir/run-70/atif-sql-refresh.log"; then
  ok "llm lane: any other failing exit stays a plain FAILED line"
else
  fail "llm lane: exit 70 from analyze was reported wrongly (lane exit=$rc)"
fi

# THE MISSING-TOKEN WARNING speaks only when the CLI says a stage of analyze
# is set to call Amazon Bedrock. The lane's own environment cannot say: the
# CLI also reads a .env file, so a host set there is one the script never
# sees. `status` is the CLI's own account of the host, and the shim's is set
# by SHIM_LLM_HOST. No token file exists in any of these runs.
token_warning='WARN: no Bedrock token at '
SHIM_LLM_HOST=bedrock run_keys_tick llm "$keys_dir/run-token-bedrock"
SHIM_LLM_HOST=openai run_keys_tick llm "$keys_dir/run-token-openai"; openai_rc=$?
openai_seen="$(keys_seen analyze)"
SHIM_LLM_HOST=none run_keys_tick llm "$keys_dir/run-token-unknown"; unknown_rc=$?
run_keys_tick llm "$keys_dir/run-token-older-cli"
if [ "$(grep -c "$token_warning" "$keys_dir/run-token-bedrock/atif-sql-refresh.log")" = 1 ] \
   && [ "$(grep -c "$token_warning" "$keys_dir/run-token-older-cli/atif-sql-refresh.log")" = 1 ]; then
  ok "token warning: logged once when status names Amazon Bedrock as a model host, and for a CLI from before the hosts"
else
  fail "token warning: expected one line under the bedrock host and one for an older CLI, got $(grep -c "$token_warning" "$keys_dir/run-token-bedrock/atif-sql-refresh.log") and $(grep -c "$token_warning" "$keys_dir/run-token-older-cli/atif-sql-refresh.log")"
fi
if [ "$openai_rc" = 0 ] && [ -n "$openai_seen" ] && [ "$unknown_rc" = 0 ] \
   && ! grep -q "$token_warning" "$keys_dir/run-token-openai/atif-sql-refresh.log" \
   && ! grep -q "$token_warning" "$keys_dir/run-token-unknown/atif-sql-refresh.log"; then
  ok "token warning: silent when status names another host, and when status cannot say"
else
  fail "token warning: logged though no stage calls Amazon Bedrock ($(grep -c "$token_warning" "$keys_dir/run-token-openai/atif-sql-refresh.log") line(s) under the openai host) or though the host is unknown ($(grep -c "$token_warning" "$keys_dir/run-token-unknown/atif-sql-refresh.log") line(s))"
fi
# With a token file there is nothing to warn about, and status is not asked.
( umask 077; printf '%s' "made-up-bedrock-token-0006" > "$keys_dir/bedrock.token" )
SHIM_LLM_HOST=bedrock ATIF_SQL_BEDROCK_TOKEN_FILE="$keys_dir/bedrock.token" run_keys_tick llm "$keys_dir/run-token-present"
if ! grep -q "$token_warning" "$keys_dir/run-token-present/atif-sql-refresh.log"; then
  ok "token warning: silent when the token file holds a token"
else
  fail "token warning: logged though the token file holds a token"
fi

printf '\n%s\n' "selftest: $fails failure(s)"
exit "$fails"
