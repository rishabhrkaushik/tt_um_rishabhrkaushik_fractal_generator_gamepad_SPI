#!/usr/bin/env bash
# Harden the design and append a sectioned report to logs/harden.log.
# Usage: PDK=sky130A ./harden.sh
set -uo pipefail

cd "$(dirname "$(readlink -f "$0")")"

PDK="${PDK:-sky130A}"
LOG_DIR="logs"
LOG_FILE="$LOG_DIR/harden.log"
TT="./tt/tt_tool.py"

mkdir -p "$LOG_DIR"
[ -f "$LOG_FILE" ] || touch "$LOG_FILE"

TIMESTAMP="$(date '+%Y-%m-%d %H:%M:%S %Z')"

log() { printf '%s\n' "$*" >>"$LOG_FILE"; }

# Run a command, appending its output to the log and the shell.
run() {
  "$@" 2>&1 | tee -a "$LOG_FILE"
  return "${PIPESTATUS[0]}"
}

section() {
  log ""
  log "--- $* ---"
  printf '\n=== %s ===\n' "$*"
}

log ""
log "============================================================"
log "HARDEN RUN: $TIMESTAMP (PDK: $PDK)"
log "============================================================"
printf 'Harden run %s (PDK: %s), logging to %s\n' "$TIMESTAMP" "$PDK" "$LOG_FILE"

# Git state
log ""
log "--- Git state ---"
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  log "Commit:  $(git rev-parse HEAD 2>/dev/null || echo '<no commits>')"
  log "Message: $(git log -1 --pretty=%s 2>/dev/null || echo '<none>')"
  log "Branch:  $(git rev-parse --abbrev-ref HEAD 2>/dev/null)"
  log "Uncommitted files:"
  UNCOMMITTED="$(git status --porcelain)"
  if [ -n "$UNCOMMITTED" ]; then
    printf '%s\n' "$UNCOMMITTED" | sed 's/^/  /' >>"$LOG_FILE"
  else
    log "  (none)"
  fi
else
  log "Not a git repository"
fi

# Harden
section "Hardening"
STATUS=0
run "$TT" --pdk "$PDK" --create-user-config &&
  run "$TT" --pdk "$PDK" --harden &&
  run "$TT" --pdk "$PDK" --print-warnings || STATUS=$?

if [ "$STATUS" -ne 0 ]; then
  log ""
  log "HARDEN FAILED (exit code $STATUS)"
  echo "Hardening failed (exit code $STATUS); see $LOG_FILE" >&2
  exit "$STATUS"
fi

# Summaries
section "Cell summary (count per standard-cell type)"
run "$TT" --pdk "$PDK" --print-cell-summary

section "Cell categories"
run "$TT" --pdk "$PDK" --print-cell-category

section "Placement utilization and wire length"
run "$TT" --pdk "$PDK" --print-stats

log ""
log "HARDEN COMPLETED: $(date '+%Y-%m-%d %H:%M:%S %Z')"
printf '\nHardening complete. Log: %s\n' "$LOG_FILE"
