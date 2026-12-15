#!/usr/bin/env bash
# norcal-swap-guard -- reclaim /swapfile only when the host is genuinely short of memory.
#
# History (Kanban t_46314d83, 2026-12-15). The previous revision ran a blocking
# `swapoff /swapfile && swapon /swapfile` whenever swap was >= 60 % and there was
# room to do it safely -- i.e. precisely when there was NO memory pressure. Its
# "recycle deferred, no escalation" branch was nested inside
# `if (( mem_avail <= needed ))`, so it could only be reached after the safety
# reserve test had already failed: unreachable in the ample-memory case the header
# comment described, and ample memory went straight to a multi-GB swapoff. Measured
# on 2026-12-15: 7 recycles in 96 minutes, every one at PSI some avg60 0-2 with
# MemAvailable 6.3-10.8 GB, each blocking the host 1.5-2.0 minutes. Gateway workers
# lost their owner socket inside those I/O windows ("Gateway connection failed").
# High swap with ample MemAvailable and no stalls is cold anonymous pages, not a
# fault (Erika adjudication t_00082e87; the invariant now needs the same conjunct).
#
# Decision table, evaluated every 5 minutes:
#
#   swap < THRESHOLD_PCT                 -> idle; episode over, escalation latch cleared
#   no measured memory pressure          -> log + defer. No swapoff, no escalation.
#   pressure AND reserve insufficient    -> governed escalation. Never swapoff.
#   pressure AND reserve sufficient      -> recycle, at most once per
#                                           MIN_RECYCLE_INTERVAL_S (hysteresis).
#
# "Measured pressure" is the pressure conjunct the health controller's
# swap_used_over invariant uses (D1): PSI `some avg60` >= PSI_SOME_AVG60_MAX, or a
# MemAvailable shortage. Both sides share PSI_SOME_AVG60_MAX = 10 and this 1 GiB
# floor; the controller additionally flags below its configured
# resource_thresholds.mem_available_mib_min (1536 MiB on this host), so it warns
# slightly earlier than the guard escalates. Keep the two numbers in step: the
# guard must never be the more permissive one about a *recycle*.
#
# Test hooks (never active in production: the systemd unit passes no arguments):
#   --dry-run       decide and log, never swapoff/swapon, never emit an event
#   --self-test     take readings and paths from NORCAL_SWAP_GUARD_* env vars so the
#                   shipped decision logic can be exercised without touching the host;
#                   real recycling still needs --allow-recycle
#   --allow-recycle with --self-test: let a self-test actually swapoff/swapon
#                   (used only by the induced-pressure drill on a disposable file)
set -euo pipefail

SWAP_DEV="/swapfile"
THRESHOLD_PCT=60
RESERVE_KB=$((1536*1024))
# Real-pressure gates: escalate only when the box is actually short of memory.
# High swap with ample MemAvailable and no stalls is just cold pages, not unhealthy.
LOW_MEM_KB=$((1024*1024))
CRITICAL_SWAP_PCT=90
PSI_SOME_AVG60_MAX=10
# Hysteresis: a recycle is a 1.5-2.0 minute write-heavy stall, so at most one per hour.
MIN_RECYCLE_INTERVAL_S=$((60*60))

DRY_RUN=0
SELF_TEST=0
ALLOW_RECYCLE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --self-test) SELF_TEST=1 ;;
    --allow-recycle) ALLOW_RECYCLE=1 ;;
    -h|--help) sed -n '2,45p' "$0"; exit 0 ;;
    *) printf 'norcal-swap-guard: unknown argument: %s\n' "$arg" >&2; exit 64 ;;
  esac
done
if (( ALLOW_RECYCLE )) && (( ! SELF_TEST )); then
  printf 'norcal-swap-guard: --allow-recycle requires --self-test\n' >&2
  exit 64
fi

if (( SELF_TEST )); then
  RUN_DIR=${NORCAL_SWAP_GUARD_STATE_DIR:?self-test needs NORCAL_SWAP_GUARD_STATE_DIR}
  EMITTER=${NORCAL_SWAP_GUARD_EMITTER:?self-test needs NORCAL_SWAP_GUARD_EMITTER}
  OPS_BASE=${NORCAL_SWAP_GUARD_OPS_BASE:?self-test needs NORCAL_SWAP_GUARD_OPS_BASE}
  # A drill on a disposable swap file must never touch the real one.
  SWAP_DEV=${NORCAL_SWAP_GUARD_SWAP_DEV:-$SWAP_DEV}
else
  RUN_DIR=/run
  EMITTER=/home/chris/.hermes/scripts/hermes-ops-event.py
  OPS_BASE=/home/chris/.hermes/state/ops-supervisor
fi
LOCK=$RUN_DIR/norcal-swap-guard.lock
ESCALATION_LATCH=$RUN_DIR/norcal-swap-guard.escalated
RECYCLE_STAMP=$RUN_DIR/norcal-swap-guard.last-recycle

log() {  # log <facility.priority> <message...>
  local prio="$1"; shift
  if (( SELF_TEST )); then
    printf '%s %s\n' "${prio##*.}" "$*"
  else
    logger -p "$prio" -t norcal-swap-guard -- "$*"
  fi
}

# One machine-readable verdict per run, next to the human line: journalctl -t
# norcal-swap-guard | grep decision= is the audit trail for "never recycled
# without pressure" and "at most one recycle per hour".
decision() {  # decision <verdict> <reason>
  log user.info "decision=${1} reason=${2}"
}

emit_event() {  # emit_event <detail>; prints the event path, fails like the emitter
  local detail="$1"
  if (( SELF_TEST )); then
    "$EMITTER" --kind service_unhealthy --source norcal-swap-guard --owner claude \
      --severity high --detail "$detail"
  else
    runuser -u chris -- /usr/bin/python3 "$EMITTER" --kind service_unhealthy \
      --source norcal-swap-guard --owner claude --severity high --detail "$detail"
  fi
}

exec 9>"$LOCK"
flock -n 9 || exit 0

if (( SELF_TEST )); then
  swap_total=${NORCAL_SWAP_GUARD_SWAP_TOTAL_KB:?self-test needs NORCAL_SWAP_GUARD_SWAP_TOTAL_KB}
  swap_used=${NORCAL_SWAP_GUARD_SWAP_USED_KB:?self-test needs NORCAL_SWAP_GUARD_SWAP_USED_KB}
  mem_avail=${NORCAL_SWAP_GUARD_MEM_AVAILABLE_KB:?self-test needs NORCAL_SWAP_GUARD_MEM_AVAILABLE_KB}
  psi=${NORCAL_SWAP_GUARD_PSI_SOME_AVG60:?self-test needs NORCAL_SWAP_GUARD_PSI_SOME_AVG60}
  now=${NORCAL_SWAP_GUARD_NOW:-$(date +%s)}
else
  read -r swap_total swap_used < <(awk '/^SwapTotal:/ {t=$2} /^SwapFree:/ {f=$2} END {print t, t-f}' /proc/meminfo)
  mem_avail=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  psi=$(awk '/^some/ {split($3,a,"="); printf "%d", a[2]}' /proc/pressure/memory 2>/dev/null || echo 0)
  psi=${psi:-0}
  now=$(date +%s)
fi

if (( swap_total <= 0 )); then exit 0; fi
pct=$(( swap_used * 100 / swap_total ))
log user.info "swap=${pct}% used_kb=${swap_used} mem_available_kb=${mem_avail} psi_some_avg60=${psi}"

if (( pct < THRESHOLD_PCT )); then
  rm -f "$ESCALATION_LATCH"
  decision idle "swap_below_${THRESHOLD_PCT}pct"
  exit 0
fi

needed=$(( swap_used + RESERVE_KB ))
defer_ceiling=$(( swap_used + 2 * RESERVE_KB ))

pressure=0
pressure_reasons=""
if (( psi >= PSI_SOME_AVG60_MAX )); then
  pressure=1
  pressure_reasons="psi_some_avg60=${psi}"
fi
if (( mem_avail < LOW_MEM_KB )); then
  pressure=1
  pressure_reasons="${pressure_reasons:+${pressure_reasons},}mem_available_kb=${mem_avail}<${LOW_MEM_KB}"
fi

# 1. No measured pressure. Cold anonymous pages sitting in swap are not a fault and
#    a swapoff buys nothing here -- it only turns them into a blocking read storm.
if (( pressure == 0 )); then
  log user.info "swap high (${pct}%, critical ${CRITICAL_SWAP_PCT}%) but no measured memory pressure (MemAvailable ${mem_avail}KB vs swap_used+2*reserve ${defer_ceiling}KB, psi ${psi} < ${PSI_SOME_AVG60_MAX}): recycle deferred, no escalation"
  decision defer "no_measured_pressure"
  exit 0
fi

log user.warning "swap high (${pct}%) with measured memory pressure (${pressure_reasons}); MemAvailable ${mem_avail}KB, required_for_safe_recycle_kb=${needed}"

# 2. Pressure present but not enough headroom to pull the swapped pages back in:
#    never swapoff, escalate to governance instead.
if (( mem_avail <= needed )); then
  detail="swap=${pct}% used_kb=${swap_used} mem_available_kb=${mem_avail} psi_some_avg60=${psi} required_for_safe_recycle_kb=${needed}; real memory pressure, local recycle skipped by safety reserve"
  log user.warning "swap high (${pct}%) with memory pressure: MemAvailable ${mem_avail}KB, psi ${psi}; recycle skipped"
  if [[ -e "$ESCALATION_LATCH" ]]; then
    log user.info "governed escalation already acknowledged for current high-swap episode"
    decision escalate "already_latched"
    exit 0
  fi
  if (( DRY_RUN )); then
    log user.info "dry-run: would emit governed escalation: ${detail}"
    decision escalate "would_emit"
    exit 0
  fi
  if [[ ! -x "$EMITTER" ]]; then
    log user.err "governed escalation failed: emitter missing or not executable: $EMITTER"
    exit 2
  fi
  event_path=$(emit_event "$detail") || {
    log user.err "governed escalation failed: emitter returned nonzero"
    exit 2
  }
  event_name=$(basename "$event_path")
  for _ in $(seq 1 10); do
    if [[ -f "$OPS_BASE/resolved/$event_name" ]]; then
      printf '%s\n' "$event_name" > "$ESCALATION_LATCH"
      log user.info "governed escalation acknowledged: $event_name"
      decision escalate "acknowledged"
      exit 0
    fi
    if [[ -f "$OPS_BASE/failed/$event_name" ]]; then
      log user.err "governed escalation rejected: $event_name moved to failed queue"
      exit 2
    fi
    sleep 1
  done
  log user.err "governed escalation timed out awaiting supervisor acknowledgement: $event_name"
  exit 2
fi

# 3. Real pressure and enough reserve to recycle safely -- the only case that may
#    swapoff. Hysteresis keeps it to one blocking recycle per hour.
last_recycle=0
if [[ -r "$RECYCLE_STAMP" ]]; then
  last_recycle=$(cat "$RECYCLE_STAMP" 2>/dev/null || echo 0)
fi
last_recycle=${last_recycle:-0}
if (( last_recycle > 0 && now - last_recycle < MIN_RECYCLE_INTERVAL_S )); then
  log user.warning "pressure present (${pressure_reasons}) and reserve sufficient, but the last recycle was $(( now - last_recycle ))s ago (< ${MIN_RECYCLE_INTERVAL_S}s): recycle deferred by hysteresis"
  decision defer "hysteresis"
  exit 0
fi
if (( DRY_RUN )); then
  log user.info "dry-run: would recycle ${SWAP_DEV} (swap ${pct}%, pressure ${pressure_reasons}, MemAvailable ${mem_avail}KB > required ${needed}KB)"
  decision recycle "would_recycle"
  exit 0
fi
if (( SELF_TEST )) && (( ! ALLOW_RECYCLE )); then
  log user.info "self-test: would recycle ${SWAP_DEV} (swap ${pct}%, pressure ${pressure_reasons}, MemAvailable ${mem_avail}KB > required ${needed}KB)"
  decision recycle "would_recycle"
  exit 0
fi
log user.info "recycling ${SWAP_DEV}: swap high (${pct}%) with measured memory pressure (${pressure_reasons}) and memory reserve is sufficient"
if swapoff "$SWAP_DEV"; then
  if ! swapon "$SWAP_DEV"; then
    log user.err "CRITICAL: swapon ${SWAP_DEV} failed after recycle"
    exit 1
  fi
  printf '%s\n' "$now" > "$RECYCLE_STAMP"
  rm -f "$ESCALATION_LATCH"
  log user.info "recycle complete"
  decision recycle "recycle_complete"
else
  log user.warning "swapoff ${SWAP_DEV} failed; swap left in place"
  swapon "$SWAP_DEV" 2>/dev/null || true
  decision recycle_failed "swapoff_failed"
fi
