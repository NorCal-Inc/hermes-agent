#!/usr/bin/env bash
# norcal-swap-guard-selftest -- exercise the shipped decision logic of norcal-swap-guard
# without touching the host's swap, and replay real journal readings through it.
#
# Why (Kanban t_46314d83): the guard's "recycle deferred" branch was unreachable in
# the ample-memory case, so ample memory went straight to a blocking multi-GB swapoff.
# This harness proves, against the same script that runs from systemd:
#   1. high swap with no measured pressure defers, and never recycles;
#   2. a real pressure escalation still fires end to end (emitter, latch, ack);
#   3. hysteresis allows at most one recycle per hour;
#   4. every recycle recorded in the journal would now be a defer.
#
# Usage: norcal-swap-guard-selftest.sh [path-to-norcal-swap-guard.sh] [journal-dump]
# Exit 0 = every case passed. No sudo needed except the optional --drill case.
set -uo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
GUARD=${1:-$HERE/norcal-swap-guard.sh}
JOURNAL=${2:-}
WORK=$(mktemp -d "${TMPDIR:-/tmp}/swapguard-selftest.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
OPS_BASE=$WORK/ops
mkdir -p "$OPS_BASE/pending" "$OPS_BASE/resolved" "$OPS_BASE/failed"
STUB=$WORK/stub-emitter.sh
cat > "$STUB" <<'STUB'
#!/usr/bin/env bash
# Stand-in for ~/.hermes/scripts/hermes-ops-event.py: records the call, then files the
# event as already resolved so the guard's acknowledgement loop sees a healthy supervisor.
set -euo pipefail
base=${SELFTEST_OPS_BASE:?}
printf '%s\n' "$*" >> "${SELFTEST_CALLS:?}"
name="evt-$(date +%s%N).json"
printf '{"kind":"service_unhealthy"}\n' > "$base/pending/$name"
printf '{"kind":"service_unhealthy","resolved":true}\n' > "$base/resolved/$name"
printf '%s\n' "$base/pending/$name"
STUB
chmod +x "$STUB"
export SELFTEST_OPS_BASE=$OPS_BASE
CALLS=$WORK/emitter-calls
export SELFTEST_CALLS=$CALLS
: > "$CALLS"

pass=0; fail=0
SW_TOTAL=4000000 SW_USED=0 SW_AVAIL=0 SW_PSI=0 SW_NOW=1797320000
STATE=$WORK/state

run_guard() {  # run_guard <state-dir> [extra guard args...]
  local state=$1; shift
  mkdir -p "$state"
  NORCAL_SWAP_GUARD_STATE_DIR=$state \
  NORCAL_SWAP_GUARD_EMITTER=$STUB \
  NORCAL_SWAP_GUARD_OPS_BASE=$OPS_BASE \
  NORCAL_SWAP_GUARD_SWAP_TOTAL_KB=$SW_TOTAL \
  NORCAL_SWAP_GUARD_SWAP_USED_KB=$SW_USED \
  NORCAL_SWAP_GUARD_MEM_AVAILABLE_KB=$SW_AVAIL \
  NORCAL_SWAP_GUARD_PSI_SOME_AVG60=$SW_PSI \
  NORCAL_SWAP_GUARD_NOW=$SW_NOW \
  timeout 60 "$GUARD" --self-test "$@" 2>&1
}

check() {  # check <case-name> <want> <got>
  if [[ "$2" == "$3" ]]; then
    printf 'PASS  %-58s %s\n' "$1" "$3"
    pass=$((pass + 1))
  else
    printf 'FAIL  %-58s want=%s got=%s\n' "$1" "$2" "$3"
    fail=$((fail + 1))
  fi
}

count_calls() { wc -l < "$CALLS" | tr -d ' '; }

verdict_of() { sed -n 's/^info decision=\([a-z_]*\) reason=\(.*\)$/\1:\2/p' <<<"$1" | tail -1; }

decision_of() { printf '%s' "${1%%:*}"; }

case_defer() {  # case_defer <name> <total> <used> <avail> <psi>
  STATE=$WORK/state-$1; rm -rf "$STATE"
  SW_TOTAL=$2 SW_USED=$3 SW_AVAIL=$4 SW_PSI=$5
  local out rc v
  out=$(run_guard "$STATE"); rc=$?
  v=$(verdict_of "$out")
  check "$1: verdict" "defer:no_measured_pressure" "$v"
  check "$1: exit" 0 "$rc"
  check "$1: no recycle stamp" absent "$( [[ -f $STATE/norcal-swap-guard.last-recycle ]] && echo present || echo absent )"
  check "$1: no event emitted" absent "$( [[ -s $STATE/norcal-swap-guard.escalated ]] && echo present || echo absent )"
}

printf '== guard under test: %s\n' "$GUARD"
bash -n "$GUARD"; check "syntax (bash -n)" 0 "$?"

# --- 1. high swap, ample memory: the live 2026-12-15 shape -----------------------
case_defer ample-95pct 4000000 3800000 9437184 0      # 95 % swap, 9 GiB free, PSI 0
case_defer ample-100pct 4000000 4000000 12205692 2    # 100 % swap, 11.6 GiB free, PSI 2
case_defer ample-cold-psilow 4000000 2940000 9662724 1

# --- 2. pressure alone is enough, with reserve, to recycle ----------------------
STATE=$WORK/state-psi; rm -rf "$STATE"
SW_TOTAL=4000000 SW_USED=3800000 SW_AVAIL=9437184 SW_PSI=12
out=$(run_guard "$STATE"); rc=$?
check "psi-pressure+reserve: verdict" "recycle:would_recycle" "$(verdict_of "$out")"
check "psi-pressure+reserve: exit" 0 "$rc"
check "psi-pressure+reserve: recycles only in self-test" absent \
  "$( [[ -f $STATE/norcal-swap-guard.last-recycle ]] && echo present || echo absent )"

# --- 3. hysteresis: at most one recycle per hour --------------------------------
STATE=$WORK/state-hyst; rm -rf "$STATE"; mkdir -p "$STATE"
printf '%s\n' "$((SW_NOW - 120))" > "$STATE/norcal-swap-guard.last-recycle"
SW_TOTAL=4000000 SW_USED=3800000 SW_AVAIL=9437184 SW_PSI=12
out=$(run_guard "$STATE"); rc=$?
check "hysteresis 2min ago: verdict" "defer:hysteresis" "$(verdict_of "$out")"
check "hysteresis 2min ago: exit" 0 "$rc"
printf '%s\n' "$((SW_NOW - 3700))" > "$STATE/norcal-swap-guard.last-recycle"
out=$(run_guard "$STATE"); rc=$?
check "hysteresis 62min ago: verdict" "recycle:would_recycle" "$(verdict_of "$out")"

# --- 4. real pressure escalation still fires (emitter, latch, ack) --------------
STATE=$WORK/state-esc; rm -rf "$STATE"
# Low memory pressure: MemAvailable 800 MiB, 95 % swap -- recycle is unsafe here.
SW_TOTAL=4000000 SW_USED=3800000 SW_AVAIL=819200 SW_PSI=3
before=$(count_calls)
out=$(run_guard "$STATE"); rc=$?
check "escalation: verdict" "escalate:acknowledged" "$(verdict_of "$out")"
check "escalation: exit" 0 "$rc"
check "escalation: emitter called once" "$((before + 1))" "$(count_calls)"
check "escalation: latch written" present \
  "$( [[ -s $STATE/norcal-swap-guard.escalated ]] && echo present || echo absent )"
check "escalation: never recycled" absent \
  "$( [[ -f $STATE/norcal-swap-guard.last-recycle ]] && echo present || echo absent )"
before=$(count_calls)
out=$(run_guard "$STATE"); rc=$?
check "escalation latched: no re-emit" "escalate:already_latched" "$(verdict_of "$out")"
check "escalation latched: emitter unchanged" "$before" "$(count_calls)"

# --- 5. below threshold: idle and the episode latch is cleared ------------------
STATE=$WORK/state-idle; rm -rf "$STATE"; mkdir -p "$STATE"
printf 'evt-old.json\n' > "$STATE/norcal-swap-guard.escalated"
SW_TOTAL=4000000 SW_USED=1600000 SW_AVAIL=9437184 SW_PSI=0
out=$(run_guard "$STATE"); rc=$?
check "below 60pct: verdict" "idle:swap_below_60pct" "$(verdict_of "$out")"
check "below 60pct: latch cleared" absent \
  "$( [[ -f $STATE/norcal-swap-guard.escalated ]] && echo present || echo absent )"

# --- 6. replay real journal readings through the shipped logic ------------------
if [[ -n "$JOURNAL" && -r "$JOURNAL" ]]; then
  replay_dir=$WORK/replay; rm -rf "$replay_dir"; mkdir -p "$replay_dir"
  now=1797320000
  samples=0; old_recycles=0; new_recycles=0; deferred=0; escalated=0
  while read -r line; do
    pct=$(sed -n 's/.*swap=\([0-9]\+\)%.*/\1/p' <<<"$line")
    used=$(sed -n 's/.*used_kb=\([0-9]\+\).*/\1/p' <<<"$line")
    avail=$(sed -n 's/.*mem_available_kb=\([0-9]\+\).*/\1/p' <<<"$line")
    psi=$(sed -n 's/.*psi_some_avg60=\([0-9]\+\).*/\1/p' <<<"$line")
    [[ -n "$pct" && -n "$used" && -n "$avail" ]] || continue
    samples=$((samples + 1))
    # What the previous revision would have done: swapoff whenever the reserve test
    # passed, pressure or not.
    if (( pct >= 60 && avail > used + 1536 * 1024 )); then old_recycles=$((old_recycles + 1)); fi
    SW_TOTAL=4000000 SW_USED=$((pct * 40000)) SW_AVAIL=$avail SW_PSI=$psi SW_NOW=$now
    rm -rf "$replay_dir"; mkdir -p "$replay_dir"
    v=$(verdict_of "$(run_guard "$replay_dir")")
    case "${v%%:*}" in
      recycle) new_recycles=$((new_recycles + 1)) ;;
      defer) deferred=$((deferred + 1)) ;;
      escalate) escalated=$((escalated + 1)) ;;
    esac
  done < <(grep -E 'swap=[0-9]+% used_kb=[0-9]+ mem_available_kb=[0-9]+' "$JOURNAL" || true)
  printf 'REPLAY %s samples from %s\n' "$samples" "$JOURNAL"
  printf 'REPLAY previous logic: %s would recycle | new logic: %s recycle, %s defer, %s escalate\n' \
    "$old_recycles" "$new_recycles" "$deferred" "$escalated"
  check "replay: samples found" yes "$( (( samples > 0 )) && echo yes || echo no )"
  check "replay: new logic never recycles without pressure" 0 "$new_recycles"
else
  printf 'SKIP  replay (no journal dump given)\n'
fi

printf '\n== %s passed, %s failed\n' "$pass" "$fail"
(( fail == 0 ))
