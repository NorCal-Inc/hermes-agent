#!/usr/bin/env bash
# deploy-drift-check-selftest.sh
#
# Regression coverage for the verdict fix in deploy-drift-check.sh (health
# finding t_a9ef4620 / fingerprint 7350d7ecd2f30810): a git inspection
# failure (dubious ownership, fetch failure) must produce verdict UNVERIFIED,
# never CLEAN (fail-closed) and never DRIFT (never conflated with confirmed
# divergence).
#
# Uses DRIFT_SERVICES / DRIFT_HEARTBEAT to point the checker at fabricated
# repos instead of the production inventory -- never touches any real
# service checkout. GIT_TEST_ASSUME_DIFFERENT_OWNER=1 makes git itself emit
# the real "dubious ownership" fatal error (git's own test-only hook for
# this, no root/chown required), so case 2 reproduces the actual failure
# mode rather than a stubbed approximation.
#
# Exits 0 and prints PASS for each case, or exits 1 on the first failure.

set -uo pipefail

SCRIPT="$(dirname "$0")/deploy-drift-check.sh"
WORK="$(mktemp -d)"
export DRIFT_STATE_DIR="$WORK/state"; mkdir -p "$DRIFT_STATE_DIR"; export DRIFT_FETCH_FAIL_STREAK=1 DRIFT_FETCH_FAIL_MIN_AGE=0; export DRIFT_SSH22_TRIES=4 DRIFT_SSH22_NOSLEEP=1  # t_4116fd46 a18: bound retry sleeps (case5 needs >=3)
trap 'rm -rf "$WORK"' EXIT

fail() { echo "FAIL: $1" >&2; exit 1; }

_git() { git -c user.email=t@t -c user.name=t -c init.defaultBranch=main -C "$1" "${@:2}"; }

# ---------------------------------------------------------------------------
# Case 1: clean, synchronized repo -> CLEAN, silent stdout, exit 0
# ---------------------------------------------------------------------------
repo1="$WORK/case1-repo"
mkdir -p "$repo1"
_git "$repo1" init -q
echo a > "$repo1/a.txt"
_git "$repo1" add a.txt
_git "$repo1" commit -q -m one
_git "$repo1" update-ref refs/remotes/origin/main HEAD
# origin is the repo itself acting as its own remote: `git fetch origin main`
# resolves via the configured remote URL, so wire one up pointing at a bare
# clone that matches current HEAD exactly.
bare1="$WORK/case1-bare.git"
git clone -q --bare "$repo1" "$bare1"
_git "$repo1" remote add origin "$bare1"

out="$(DRIFT_SERVICES="case1:$repo1:main" \
      DRIFT_HEARTBEAT="$WORK/case1.json" \
      bash "$SCRIPT")"
rc=$?
verdict="$(python3 -c "import json;print(json.load(open('$WORK/case1.json'))['verdict'])")"
[ "$verdict" = "CLEAN" ] || fail "case1: expected verdict CLEAN, got $verdict"
[ -z "$out" ] || fail "case1: expected silent stdout on clean, got: $out"
[ "$rc" -eq 0 ] || fail "case1: expected exit 0, got $rc"
echo "PASS: case1 clean synchronized repo -> CLEAN"

# ---------------------------------------------------------------------------
# Case 2: dubious ownership / inspection failure -> UNVERIFIED, never DRIFT,
# never CLEAN
# ---------------------------------------------------------------------------
repo2="$WORK/case2-repo"
mkdir -p "$repo2"
_git "$repo2" init -q
echo a > "$repo2/a.txt"
_git "$repo2" add a.txt
_git "$repo2" commit -q -m one
_git "$repo2" update-ref refs/remotes/origin/main HEAD
bare2="$WORK/case2-bare.git"
git clone -q --bare "$repo2" "$bare2"
_git "$repo2" remote add origin "$bare2"

out="$(DRIFT_SERVICES="case2:$repo2:main" \
      DRIFT_HEARTBEAT="$WORK/case2.json" \
      GIT_TEST_ASSUME_DIFFERENT_OWNER=1 \
      bash "$SCRIPT")"
rc=$?
verdict="$(python3 -c "import json;print(json.load(open('$WORK/case2.json'))['verdict'])")"
[ "$verdict" = "UNVERIFIED" ] || fail "case2: expected verdict UNVERIFIED, got $verdict"
case "$out" in
  *"[PERMISSION]"*) : ;;
  *) fail "case2: expected a [PERMISSION] line in the report, got: $out" ;;
esac
case "$out" in
  *"[DRIFT]"*|*"[UNPUSHED]"*|*"[DIRTY]"*) fail "case2: inspection failure must never read as confirmed drift, got: $out" ;;
esac
[ "$rc" -eq 0 ] || fail "case2: expected exit 0 (default, non-strict), got $rc"
# DRIFT_STRICT_EXIT must still separate "did it run" from "what did it find":
# an inspection failure is a finding, so strict mode exits 1 -- but the
# heartbeat verdict must remain UNVERIFIED, not DRIFT.
DRIFT_SERVICES="case2:$repo2:main" \
  DRIFT_HEARTBEAT="$WORK/case2-strict.json" \
  GIT_TEST_ASSUME_DIFFERENT_OWNER=1 \
  DRIFT_STRICT_EXIT=1 \
  bash "$SCRIPT" >/dev/null
rc=$?
[ "$rc" -eq 1 ] || fail "case2: expected DRIFT_STRICT_EXIT to exit 1 on inspection failure, got $rc"
verdict="$(python3 -c "import json;print(json.load(open('$WORK/case2-strict.json'))['verdict'])")"
[ "$verdict" = "UNVERIFIED" ] || fail "case2 strict: expected verdict UNVERIFIED, got $verdict"
echo "PASS: dubious-ownership inspection failure -> UNVERIFIED, distinct from DRIFT"

# ---------------------------------------------------------------------------
# Case 3: real ahead/behind divergence -> DRIFT
# ---------------------------------------------------------------------------
repo3="$WORK/case3-repo"
mkdir -p "$repo3"
_git "$repo3" init -q
echo a > "$repo3/a.txt"
_git "$repo3" add a.txt
_git "$repo3" commit -q -m one
bare3="$WORK/case3-bare.git"
git clone -q --bare "$repo3" "$bare3"
_git "$repo3" remote add origin "$bare3"
# Advance the bare "origin" past local HEAD so the checkout is genuinely
# behind -- a real divergence, not an inspection failure.
clone3="$WORK/case3-clone"
git clone -q "$bare3" "$clone3"
echo b > "$clone3/b.txt"
_git "$clone3" add b.txt
_git "$clone3" commit -q -m two
_git "$clone3" push -q origin HEAD:main

out="$(DRIFT_SERVICES="case3:$repo3:main" \
      DRIFT_HEARTBEAT="$WORK/case3.json" \
      bash "$SCRIPT")"
rc=$?
verdict="$(python3 -c "import json;print(json.load(open('$WORK/case3.json'))['verdict'])")"
[ "$verdict" = "DRIFT" ] || fail "case3: expected verdict DRIFT, got $verdict"
case "$out" in
  *"[DRIFT]"*) : ;;
  *) fail "case3: expected a [DRIFT] line in the report, got: $out" ;;
esac
[ "$rc" -eq 0 ] || fail "case3: expected exit 0 (default, non-strict), got $rc"
echo "PASS: real ahead/behind divergence -> DRIFT"

# ---------------------------------------------------------------------------
# Case 4: debounce + recovery + reset. With DRIFT_FETCH_FAIL_STREAK=2 a single
# permission failure is logged and counted but not alerted (silent); the next
# successful run removes the streak counter and records last-ok, verdict CLEAN.
# ---------------------------------------------------------------------------
repo4="$WORK/case4-repo"
mkdir -p "$repo4"
_git "$repo4" init -q
echo a > "$repo4/a.txt"
_git "$repo4" add a.txt
_git "$repo4" commit -q -m one
bare4="$WORK/case4-bare.git"
git clone -q --bare "$repo4" "$bare4"
_git "$repo4" remote add origin "$bare4"
key="$(printf '%s' "${repo4#$HOME/}" | tr -c 'A-Za-z0-9._-' '_')"
sf="$DRIFT_STATE_DIR/fail-streak/$key"
out="$(DRIFT_SERVICES="case4:$repo4:main" DRIFT_HEARTBEAT="$WORK/case4.json" DRIFT_FETCH_FAIL_STREAK=2 GIT_TEST_ASSUME_DIFFERENT_OWNER=1 bash "$SCRIPT")"
[ -z "$out" ] || fail "case4: first failure must be debounced (silent), got: $out"
[ "$(cut -d" " -f1 "$sf" 2>/dev/null)" = "1" ] || fail "case4: expected streak counter 1 after first failure"
out="$(DRIFT_SERVICES="case4:$repo4:main" DRIFT_HEARTBEAT="$WORK/case4.json" DRIFT_FETCH_FAIL_STREAK=2 bash "$SCRIPT")"
[ -z "$out" ] || fail "case4: recovery run must be silent, got: $out"
[ ! -e "$sf" ] || fail "case4: successful fetch must reset the streak counter"
[ -f "$DRIFT_STATE_DIR/last-ok/$key" ] || fail "case4: successful fetch must record last-ok"
verdict="$(python3 -c "import json;print(json.load(open('$WORK/case4.json'))['verdict'])")"
[ "$verdict" = "CLEAN" ] || fail "case4: expected CLEAN after recovery, got $verdict"
# Case 4b (t_468049f3 attempt 9): back-to-back failing runs reach the streak count but must stay
# silent until failures span DRIFT_FETCH_FAIL_MIN_AGE; once aged, the alert fires.
for _i in 1 2; do
  out="$(DRIFT_SERVICES="case4:$repo4:main" DRIFT_HEARTBEAT="$WORK/case4.json" DRIFT_FETCH_FAIL_STREAK=2 DRIFT_FETCH_FAIL_MIN_AGE=600 GIT_TEST_ASSUME_DIFFERENT_OWNER=1 bash "$SCRIPT")"
  [ -z "$out" ] || fail "case4b: rapid repeated failures must stay silent inside the min-age window, got: $out"
done
echo "3 $(( $(date +%s) - 700 ))" > "$sf"
out="$(DRIFT_SERVICES="case4:$repo4:main" DRIFT_HEARTBEAT="$WORK/case4.json" DRIFT_FETCH_FAIL_STREAK=2 DRIFT_FETCH_FAIL_MIN_AGE=600 GIT_TEST_ASSUME_DIFFERENT_OWNER=1 bash "$SCRIPT")"
[ -n "$out" ] || fail "case4b: failures older than min-age must alert"
printf '%s\n' "$out" | grep -Eq '^\[(PERMISSION|FETCH FAILED)\] case4 ' || fail "case4b: alert must be a [PERMISSION]/[FETCH FAILED] line naming case4, got: $out"
rm -f "$sf"
echo "PASS: debounce, recovery and streak reset"
echo "PASS: time-floor debounce (rapid reruns silent, aged streak alerts)"

# ---------------------------------------------------------------------------
# Case 5: the ORIGINAL alert cause -- GitHub SSH answering "Permission denied
# (publickey)" on some connections. A stub ssh (GIT_SSH_COMMAND) rejects the first
# two connections with that exact message, then serves the local bare repo. The
# in-run retry must absorb it: silent, CLEAN, route logged as ssh22-after-retry r22>=1.
# ---------------------------------------------------------------------------
repo5="$WORK/case5-repo"
mkdir -p "$repo5"
_git "$repo5" init -q
echo a > "$repo5/a.txt"
_git "$repo5" add a.txt
_git "$repo5" commit -q -m one
bare5="$WORK/case5-bare.git"
git clone -q --bare "$repo5" "$bare5"
_git "$repo5" remote add origin "git@github-stub:case5.git"
stub="$WORK/stub-ssh.sh"; cnt="$WORK/stub-count"; echo 0 > "$cnt"
cat > "$stub" <<STUB
#!/bin/bash
n=\$(( \$(cat "$cnt") + 1 )); echo \$n > "$cnt"
if [ \$n -le 2 ]; then
  echo "git@github.com: Permission denied (publickey)." >&2
  echo "fatal: Could not read from remote repository." >&2
  exit 128
fi
exec git-upload-pack "$bare5"
STUB
chmod +x "$stub"
out="$(GIT_SSH_COMMAND="$stub" DRIFT_SERVICES="case5:$repo5:main" DRIFT_HEARTBEAT="$WORK/case5.json" DRIFT_FETCH_FAIL_STREAK=1 bash "$SCRIPT")"
[ "$(cat "$cnt")" -ge 3 ] || fail "case5: stub ssh was not exercised past the rejections (count=$(cat "$cnt"))"
[ -z "$out" ] || fail "case5: transient publickey rejection must be absorbed silently, got: $out"
verdict="$(python3 -c "import json;print(json.load(open('$WORK/case5.json'))['verdict'])")"
[ "$verdict" = "CLEAN" ] || fail "case5: expected CLEAN after publickey retry, got $verdict"
grep -q 'route=ssh22-after-retry.*r22=[1-9]' "$DRIFT_STATE_DIR/fetch-outcomes.log" || fail "case5: expected route=ssh22-after-retry r22>=1 in fetch-outcomes.log"
echo "PASS: transient SSH publickey rejection absorbed by retry"

echo "ALL PASS"
