#!/usr/bin/env bash
# deploy-drift-check.sh
#
# Catches the exact failure class found 2026-08-20: a live systemd service
# running from a git checkout that has silently fallen behind its own
# origin/<branch> -- sometimes by months -- with no symptom until someone
# happens to exercise the specific code path that's missing.
#
# This script is the fix: it checks EVERY known service-backing git
# checkout against its remote, every run, and reports drift plainly.
# No LLM, no judgment call -- pure git commands, deterministic output.
# Intended to run under cron via the `cronjob` tool with no_agent=True
# (see the paired cron job), so it costs no tokens and can't be skipped
# by an agent forgetting to check.
#
# EXIT CONTRACT (2026-08-20): the exit code answers "did this check RUN",
# not "what did it find". Exiting 1 on findings made the scheduler record a
# correctly-working watchdog as 'Execution: failed / 2 failures in a row' --
# and a watchdog that reads as broken gets ignored, which is the cry-wolf
# failure this job exists to prevent. Findings travel in stdout, which is what
# a no_agent cron job delivers. DRIFT_STRICT_EXIT=1 restores exit-1-on-drift.
# stdout is designed to be silent (empty) when everything is clean, per
# the project's monitor convention: silence = nothing to report, output
# = something needs a look.
#
# VERDICT CONTRACT (2026-09-17, health finding t_a9ef4620 / fingerprint
# 7350d7ecd2f30810): a git command that fails to RUN (fetch/rev-list/status
# erroring out -- e.g. "dubious ownership" when the checkout is owned by a
# different account than the one running this check) is NOT evidence of
# divergence. It means the state is unknown. Before this fix, any such
# failure fell into the same DRIFT_FOUND flag as real ahead/behind/dirty
# findings, so a permission error and a genuinely out-of-sync checkout wrote
# the identical "DRIFT" verdict to the heartbeat -- indistinguishable to any
# consumer, including the system health controller, which escalated a
# permission hiccup as if it were confirmed repository divergence. The
# heartbeat verdict is now three-valued: CLEAN (verified, nothing to report),
# DRIFT (a git command ran and found real ahead/behind/dirty/missing/
# mismatch), or UNVERIFIED (a git command failed to answer the question at
# all -- fail closed, but distinctly, never silently reported as CLEAN and
# never conflated with confirmed DRIFT).

set -uo pipefail

# t_7a0c8340 attempt 32 (2026-11-04): ROOT-CAUSE RECORD. The SSH publickey rejections (16/30 at 04:29Z) were a GitHub-side window, not a
# local key/config fault: ssh config offers exactly one key (IdentitiesOnly), no ControlMaster/agent, and later probes were 30/30 (a20) and
# 12/12 (a32, 17:5xZ) accepted with the same key; ssh-canary.log shows canary=ok on every run since 16:00Z. HTTPS-first fetch + SSH
# fallback stays; the canary log is the durable detector if rejections recur (look for canary=REJECT in ssh-canary.log).
# Per-run temp hygiene (t_9c360d3b attempt 18): git error/trace scratch files are named by PID. A run that was
# killed/timed out left them behind (5 leaked on 2026-11-04), and a later run reusing the PID could read a
# stale error (e.g. an ssh 'Permission denied (publickey)' or 'dubious ownership' from another repo/test) and
# report it against the wrong repo with no scheme label. Sweep this PID's names at start and remove on any exit.
# a20: scratch now lives in a private per-run mktemp -d (0700, unique, removed on EXIT) instead of predictable
# PID-named /tmp files, so no other run/test/PID reuse can ever supply a stale error for this run.
# a21: no predictable fallback name. If /tmp mktemp fails, retry under the private state dir; if that also fails,
# abort loudly (exit 70) rather than run with a shared/stale scratch path that could leak another run's error.
_DT="$(mktemp -d /tmp/drift-run.XXXXXX 2>/dev/null)" || { mkdir -p "$HOME/.hermes/state/drift-flow/tmp" 2>/dev/null; _DT="$(mktemp -d "$HOME/.hermes/state/drift-flow/tmp/run.XXXXXX" 2>/dev/null)"; } || _DT=""
if [ -z "${_DT:-}" ] || [ ! -d "$_DT" ] || [ ! -w "$_DT" ]; then echo "deploy-drift-check: cannot create private scratch dir (mktemp failed); aborting" >&2; exit 70; fi
_drift_tmp_cleanup() { rm -rf "$_DT"; }
_drift_tmp_stale_sweep() { find /tmp -maxdepth 1 \( -type d -name 'drift-run.*' -o -type f \( -name 'drift-fetch-err-*' -o -name 'drift-trace-*' -o -name 'drift-rl-err-*' -o -name 'drift-st-err-*' -o -name 'drift-push-err-*' \) \) -mmin +${DRIFT_TMP_MAX_AGE_MIN:-30} -exec rm -rf {} + 2>/dev/null; }
_drift_tmp_stale_sweep
trap _drift_tmp_cleanup EXIT

# Per ~/.hermes/doctrine/operations.md v2.14 "Non-login shell execution": cron
# and scheduler invocations get no PATH additions and no ~/.hermes/.env
# credentials by default. This script fetches from private/token-authed
# remotes, so it must source the env explicitly rather than assume the
# caller already did. Safe to source even if already loaded.
if [ -f "$HOME/.hermes/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$HOME/.hermes/.env"
  set +a
fi
# GitHub token moved to an executor-only file (rule 6, 2026-10-10); read it here.
if [ -f "$HOME/.hermes/secrets/github-executor.env" ]; then
  set -a
  . "$HOME/.hermes/secrets/github-executor.env"
  set +a
fi

# service_name:working_directory:branch
# Add a new line here whenever a new git-backed systemd service is created.
# This file IS the inventory -- keep it current, it's the single source of
# truth for "which live services run from which checkout."
#
# DRIFT_SERVICES lets a regression test inject a fabricated inventory instead
# of this production list -- never set in production. Newline-separated
# entries in the same "name:dir:branch" format.
if [ -n "${DRIFT_SERVICES:-}" ]; then
  mapfile -t SERVICES <<< "$DRIFT_SERVICES"
else
  SERVICES=(
    "life-wiki-api:/home/chris/services/life-wiki/vault:main"
    "life-wiki-web:/home/chris/services/life-wiki/vault:main"
    "glass-pepper-api:/home/chris/hermes/repos/The-Glass-Pepper:main"
    "logos-covenant-api:/home/chris/hermes/repos/Logos-Covenant:main"
    "northcaledonia-api:/home/chris/hermes/repos/North-Caledonia:master"
    "orion-api:/home/chris/hermes/repos/OrionFormationServicesInc:main"
    "NorCal_Hermes:/home/chris/hermes/repos/NorCal_Hermes:main"
  )
fi

# DRIFT_FOUND: a git command ran successfully and observed real divergence
# (behind/ahead/dirty) or a real inventory problem (missing checkout, unit
# WorkingDirectory mismatch). INSPECTION_FAILED: a git command could not
# answer the question at all (fetch/rev-list/status errored -- permission,
# dubious ownership, network). Never conflate the two -- see VERDICT CONTRACT
# above.
DRIFT_FOUND=0
INSPECTION_FAILED=0
REPORT=""
# FLOW carries the same findings as REPORT, as tab-separated records for
# drift_flow.py (see DRIFT FLOW below). Subjects for git findings are the repo
# path under $HOME; error text is stripped of tabs/newlines and URL userinfo.
FLOW=""
# t_8350cf47: one masker for everything captured or handed on: URL userinfo, GitHub tokens, auth headers.
_redact() {
  sed -E 's#//[^@/ ]*@#//***@#g; s#(gh[pousr]_|github_pat_)[A-Za-z0-9_]+#\1***#g; s#([Aa]uthorization: *([Bb]asic|[Bb]earer|token) +)[^ ]+#\1***#g'
}
_route_err() { tr '\n\t' '  ' < "$_DT"/fetch-err 2>/dev/null | _redact | head -c 400; }  # last fetch stderr, redacted
_flow() {
  local d
  d="$(printf '%s' "$3" | tr '\t\n' '  ' | _redact)"
  FLOW+="$(printf 'F\t%s\t%s\t%s' "$1" "$2" "$d")"$'\n'
  # t_8350cf47: every failed check (fetch, compare, status) leaves a redacted capture row.
  if [ "$1" = check_failed ]; then
    mkdir -p "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}" 2>/dev/null
    printf '%s\t%s\tcheck_failed\t%s\n' "$(date -u +%FT%TZ)" "$2" "$(printf '%s' "$d" | cut -c1-600)" \
      >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-failures.log" 2>/dev/null
  fi
}
_checked() { FLOW+="$(printf 'C\t%s' "$1")"$'\n'; }
# H = fixed by this check itself; drift_flow.py writes a ledger row and sends nothing.
_heal() {
  local d
  d="$(printf '%s' "$3" | tr '\t\n' '  ')"
  FLOW+="$(printf 'H\t%s\t%s\t%s' "$1" "$2" "$d")"$'\n'
}

# SELF-HEAL (2026-10-17). The drift ledger showed "VPS ahead of GitHub" several
# times a week with the same cause each time: a session committed straight in a
# live checkout and never pushed, and a paid repair card then pushed it as a plain
# fast-forward. For the checkouts listed here the check does that push itself, only
# when it is safe (see the loop). Company repos are deliberately not listed: their
# pushes stay with the company credential and the repair card.
DRIFT_AUTOPUSH="${DRIFT_AUTOPUSH:-$HOME/hermes/repos/NorCal_Hermes}"
DRIFT_AUTOPUSH_MIN_AGE="${DRIFT_AUTOPUSH_MIN_AGE:-900}"
# Added lines matching this are never auto-pushed (the match is tested, never printed).
SECRET_RE='BEGIN [A-Z ]*PRIVATE KEY|sk_live_[0-9A-Za-z]{10,}|rk_live_[0-9A-Za-z]{10,}|ghp_[0-9A-Za-z]{30,}|github_pat_[0-9A-Za-z_]{20,}|AKIA[0-9A-Z]{16}|xox[abprs]-[0-9A-Za-z-]{10,}|AIza[0-9A-Za-z_-]{30,}|sk-[A-Za-z0-9_-]{30,}'
_autopush_allowed() {
  local d
  for d in $DRIFT_AUTOPUSH; do [ "$d" = "$1" ] && return 0; done
  return 1
}

# True when a git failure message is a permission/ownership refusal rather
# than a network or auth problem -- classified separately in the report text,
# but both are INSPECTION_FAILED, never DRIFT_FOUND.
_is_permission_error() {
  case "$1" in
    *"dubious ownership"*|*"Permission denied"*|*"permission denied"*) return 0 ;;
    *) return 1 ;;
  esac
}

_label_err() {  # t_b9d4251d a14: label ssh-publickey text on https origins in EVERY failure path (rev-list/status paths were unlabelled)
  local _d="$1" _e="$2" _u; _u="$(git -C "$_d" remote get-url origin 2>/dev/null | sed -E 's#^(https?|ssh|git)(://|@).*#\1#; s#^git$#ssh#')"
  case "$_e" in *publickey*) if [ "$_u" = http ] || [ "$_u" = https ]; then _e="[origin is $_u; ssh error text not from this repo's own git command] $_e"; fi ;; esac
  printf '%s' "$_e"
}

for entry in "${SERVICES[@]}"; do
  svc="${entry%%:*}"
  rest="${entry#*:}"
  repo_dir="${rest%%:*}"
  branch="${rest#*:}"
  subj="${repo_dir#$HOME/}"
  _checked "$svc"
  err=""; rm -f "$_DT"/rl-err "$_DT"/st-err  # t_4116fd46 a11: per-repo reset; no error text or stale err file may carry into the next repo

  if [ ! -d "$repo_dir/.git" ]; then
    REPORT+="[MISSING] $svc: expected git repo at $repo_dir not found (checkout deleted or moved?)\n"
    _flow missing "$svc" "Expected a git checkout at $repo_dir; it is not there."
    DRIFT_FOUND=1
    continue
  fi

  # Confirm the systemd unit's WorkingDirectory still resolves inside this repo.
  # Catches the OTHER half of the bug class: unit re-pointed but this inventory not updated.
  unit_wd="$(systemctl --user show "${svc}.service" --property=WorkingDirectory 2>/dev/null | cut -d= -f2-)"
  if [ -n "$unit_wd" ] && [[ "$unit_wd" != "$repo_dir"* ]]; then
    REPORT+="[MISMATCH] $svc: systemd WorkingDirectory ($unit_wd) is not inside inventoried repo ($repo_dir) -- this inventory is stale, update deploy-drift-check.sh\n"
    _flow mismatch "$svc" "The service runs from $unit_wd, not from $repo_dir. The watchdog inventory is out of date."
    DRIFT_FOUND=1
  fi

  # Fetch quietly, bounded, never blocks the whole run on one dead remote.
  # Transient GitHub SSH publickey rejections occur intermittently (same key succeeds seconds
  # later); retry before declaring the check failed.
  _fetch_ok=0; _via=''; _err22=''; _err22_first=''; _r22=0; _r443=0; _rhttps=0; _lrc=0
  _r0=0; _x0=-; _x22=-; _x443=-; _xh=-; _e0=''; _e443=''; _eh=''  # t_8350cf47: exit status and stderr per route
  : > "$_DT"/fetch-err; : > "$_DT"/trace  # t_4116fd46: never let a previous repo's error text be attributed to this repo
  # Route 0 (t_7a0c8340 attempt 22): GitHub rejects the SSH deploy key on roughly half of connections
  # (measured 16/30 rejected) on both :22 and :443, while the HTTPS token path is unaffected (https-origin
  # repos never fail). Make the fetch-only HTTPS route the PRIMARY path when a token exists; SSH becomes the
  # fallback. Origin stays SSH (autopush still uses the deploy key).
  if [ -n "${GITHUB_TOKEN:-}" ] \
     && _slug0="$(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -nE 's#^git@[^:]+:(.+)$#\1#p')" && [ -n "$_slug0" ]; then
    if GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.extraheader" \
         GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 -w0)" \
         git -C "$repo_dir" fetch "https://github.com/$_slug0" "+refs/heads/$branch:refs/remotes/origin/$branch" --quiet 2>"$_DT"/fetch-err; then _fetch_ok=1; _via=https; else _lrc=$?; _x0=$_lrc; _r0=1; _e0="$(_route_err)"; fi
  fi
  _max22="${DRIFT_SSH22_TRIES:-10}"  # t_4116fd46 a18: tunable retry budget (default unchanged) so the selftest need not burn ~75s per failing case
  for _try in $(seq 1 "$_max22"); do
    [ "$_fetch_ok" = 1 ] && break
    if GIT_TRACE="$_DT"/trace git -C "$repo_dir" -c core.sshCommand="${GIT_SSH_COMMAND:-$(git -C "$repo_dir" config --get core.sshCommand 2>/dev/null || echo ssh)} -v" fetch origin "$branch" --quiet 2>"$_DT"/fetch-err; then _fetch_ok=1; _via=ssh22; break; else _lrc=$?; _x22=$_lrc; fi
    # Raw rejection evidence (t_468049f3 attempt 7): keep the sanitized ssh -v handshake of the first
    # rejection per run (which keys were offered, what the server answered) so root cause is
    # backed by data, not narrative. No key material: only debug1 auth/connection lines, fingerprints masked.
    if [ "$_r22" = 0 ] || [ "$_try" = "$_max22" ]; then  # first AND last rejection: a sustained window is captured at both ends (t_7a0c8340 attempt 15)
      mkdir -p "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}" 2>/dev/null
      { printf '=== %s %s\n' "$(date -u +%FT%TZ)" "$subj"
        grep -iE 'Connecting to|Connection established|Offering|Server accepts|Authentications that can continue|No more authentication|Permission denied|kex:|Remote protocol|Authenticat|identity file|Will attempt' "$_DT"/fetch-err 2>/dev/null \
          | sed -E 's#SHA256:[A-Za-z0-9+/=]+#SHA256:<fp>#g; s#(identity file|Offering public key:|Server accepts key:) [^ ]+#\1 <path>#g' | head -40
      } >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/ssh-rejection-trace.log" 2>/dev/null
    fi
    # t_4116fd46 a17: a permanent error (missing ref / not a repo) cannot clear on retry; fail fast instead of ~75s of sleeps.
    if grep -qiE "couldn't find remote ref|not a git repository|does not appear to be a git repository|repository not found" "$_DT"/fetch-err 2>/dev/null \
       && ! grep -qiE 'permission denied|publickey|timed out|reset by peer|could not resolve' "$_DT"/fetch-err 2>/dev/null; then
      _err22="$(grep -iE 'denied|fatal|error' "$_DT"/fetch-err 2>/dev/null | head -c 800 | tr '\n\t' '  ')"; _err22_first="$_err22"; _r22=$((_r22+1)); break
    fi
    _r22=$((_r22+1)); [ "$_r22" = 1 ] && _err22_first="$(grep -iE 'denied|fatal|error' "$_DT"/fetch-err 2>/dev/null | head -c 800 | tr '\n\t' '  ')"; _err22="$(grep -iE 'denied|fatal|error' "$_DT"/fetch-err 2>/dev/null | head -c 800 | tr '\n\t' '  ')"; [ "${DRIFT_SSH22_NOSLEEP:-0}" = 1 ] || sleep $(( 1 + _try + RANDOM % 3 ))  # jitter (t_7a0c8340 attempt 10): desync from other jobs hitting GitHub concurrently
  done
  # Second route (t_7a0c8340): GitHub rejects the same key on ~half of connections on
  # either endpoint, independently per connection. If port 22 never got through, try
  # the port-443 endpoint using the repo's own host alias (same key, nothing new).
  if [ "$_fetch_ok" != 1 ] && git -C "$repo_dir" remote get-url origin 2>/dev/null | grep -q '^git@github-'; then
    for _try in 1 2 3 4 5; do
      if GIT_SSH_COMMAND="ssh -o HostName=ssh.github.com -o Port=443 -o HostKeyAlias=github.com -o BatchMode=yes -o ConnectTimeout=10" \
           git -C "$repo_dir" fetch origin "$branch" --quiet 2>"$_DT"/fetch-err; then _fetch_ok=1; _via=ssh443; break; else _lrc=$?; _x443=$_lrc; _e443="$(_route_err)"; fi
      _r443=$((_r443+1)); sleep 2
    done
  fi
  # Third route (t_7a0c8340 attempt 3): the SSH deploy key is registered on the repo but
  # GitHub rejects it on a share of connections on BOTH endpoints. A different credential
  # path avoids it: HTTPS with the executor token, passed via GIT_CONFIG_* env so it never
  # appears in argv or the remote URL. Fetch-only (no push), SSH remote left untouched.
  if [ "$_fetch_ok" != 1 ] && [ -n "${GITHUB_TOKEN:-}" ] \
     && _slug="$(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -nE 's#^git@[^:]+:(.+)$#\1#p;s#^https://github\.com/(.+)$#\1#p')" && [ -n "$_slug" ]; then
    for _try in 1 2 3; do
      if GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="http.extraheader" \
           GIT_CONFIG_VALUE_0="Authorization: Basic $(printf 'x-access-token:%s' "$GITHUB_TOKEN" | base64 -w0)" \
           git -C "$repo_dir" fetch "https://github.com/$_slug" "+refs/heads/$branch:refs/remotes/origin/$branch" --quiet 2>"$_DT"/fetch-err; then _fetch_ok=1; _via=https; break; else _lrc=$?; _xh=$_lrc; _eh="$(_route_err)"; fi
      _rhttps=$((_rhttps+1)); sleep 2
    done
  fi
  # SSH canary (t_7a0c8340 attempt 24): HTTPS-first means SSH is no longer exercised on SSH-origin repos, so a
  # rejection handshake could never be captured and the root cause stayed unproven. When the HTTPS route answered,
  # probe the origin's SSH alias at most once per 20 min (no fetch, no state change, 15s bound) and log the result
  # to ssh-canary.log; on a reject, append the sanitized handshake to ssh-rejection-trace.log.
  if [ "$_via" = https ]; then
    _cd="${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}"; _chost="$(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -nE 's#^git@(github-[^:]+):.*#\1#p')"
    _cstamp="$_cd/ssh-canary-last-$(printf '%s' "$subj" | tr -c 'A-Za-z0-9._-' '_')"
    if [ -n "$_chost" ] && [ $(( $(date +%s) - $(stat -c %Y "$_cstamp" 2>/dev/null || echo 0) )) -ge "${DRIFT_CANARY_INTERVAL:-600}" ]; then
      touch "$_cstamp" 2>/dev/null
      _cout="$(timeout 15 ssh -v -o BatchMode=yes -T "git@$_chost" 2>&1 </dev/null)"
      if printf '%s' "$_cout" | grep -q 'successfully authenticated'; then _cres=ok; else _cres=REJECT; fi
      # a26: on REJECT, re-probe once after 3s so the log classifies the rejection as transient (retry=ok) or persistent (retry=REJECT).
      _cretry=-; if [ "$_cres" = REJECT ]; then sleep 3; if timeout 15 ssh -o BatchMode=yes -T "git@$_chost" 2>&1 </dev/null | grep -q 'successfully authenticated'; then _cretry=ok; else _cretry=REJECT; fi; fi
      printf '%s\t%s\tcanary=%s\tretry=%s\n' "$(date -u +%FT%TZ)" "$subj" "$_cres" "$_cretry" >> "$_cd/ssh-canary.log" 2>/dev/null
      if [ "$_cres" = REJECT ]; then
        { printf '=== canary %s %s\n' "$(date -u +%FT%TZ)" "$subj"
          printf '%s\n' "$_cout" | grep -iE 'Connecting to|Connection established|Offering|Server accepts|Authentications that can continue|No more authentication|Permission denied|kex:|Remote protocol|Authenticat|identity file|Will attempt' \
            | sed -E 's#SHA256:[A-Za-z0-9+/=]+#SHA256:<fp>#g; s#(identity file|Offering public key:|Server accepts key:) [^ ]+#\1 <path>#g' | head -40
        } >> "$_cd/ssh-rejection-trace.log" 2>/dev/null
      fi
    fi
  fi
  # Written before the grace cache can absorb the failure (t_8350cf47), so every
  # all-route failure keeps its exit statuses.
  if [ "$_fetch_ok" != 1 ]; then
    # Durable diagnostic (t_9c360d3b): record the failing fetch with the remote scheme so a
    # transient failure that clears before a repair card runs still leaves evidence.
    mkdir -p "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}" 2>/dev/null
    printf '%s\t%s\toperation=git-fetch-routes\texit_by_route=https0:%s,ssh22:%s,ssh443:%s,https:%s\thttps0_failures=%s\thttps0_err=%s\tssh443_err=%s\thttps_err=%s\n' \
      "$(date -u +%FT%TZ)" "$subj" "$_x0" "$_x22" "$_x443" "$_xh" "$_r0" "$_e0" "$_e443" "$_eh" \
      >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-failures.log" 2>/dev/null
  fi
  # Fourth guard (t_7a0c8340 attempt 5): GitHub intermittently rejects the key on every
  # route for a short window. If this checkout's origin/$branch ref was refreshed by a
  # successful fetch within DRIFT_FETCH_GRACE seconds (default 3h), compare against that
  # cached ref instead of reporting "state unknown"; a sustained outage still alerts
  # once the ref goes stale.
  if [ "$_fetch_ok" = 1 ]; then
    _lokd="${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/last-ok"; mkdir -p "$_lokd" 2>/dev/null
    date +%s > "$_lokd/$(printf '%s' "$subj" | tr -c 'A-Za-z0-9._-' '_')" 2>/dev/null
  fi
  # Per-run outcome evidence (t_468049f3 attempt 5): one line per repo per run -- which route
  # finally answered (ssh22/ssh443/https/grace-cache/none) and how many rejections preceded it --
  # so "transient" is backed by raw durable data instead of a narrative claim.
  _route=none
  if [ "$_fetch_ok" = 1 ]; then
    # Label by the route that actually answered (_via), not by failure counts: a first-try
    # success on 443/https has zero rejections and was mislabelled grace-cache.
    case "$_via" in
      ssh22) if git -C "$repo_dir" remote get-url origin 2>/dev/null | grep -q '^https\?://'; then _route=origin-https  # t_b9d4251d a17: plain fetch on an https origin uses no SSH; never log it as ssh22
             elif [ "$_r22" -eq 0 ]; then _route=ssh22; else _route=ssh22-after-retry; fi ;;
      ssh443|https) _route="$_via" ;;
      *) _route=grace-cache ;;
    esac
  fi
  mkdir -p "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}" 2>/dev/null
  # scheme= records the origin remote's scheme (ssh/https): "route=ssh22" only means the first
  # attempt (plain `git fetch origin`) answered, which for an https remote involves no SSH at all.
  _scheme="$(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -E 's#^(https?|ssh|git)(://|@).*#\1#; s#^git$#ssh#')"
  printf '%s\t%s\troute=%s\tr22=%s\tr443=%s\trhttps=%s\terr=%s\tscheme=%s\n' "$(date -u +%FT%TZ)" "$subj" "$_route" "$_r22" "$_r443" "$_rhttps" "$(printf '%s' "${_err22_first:--}" | _redact)" "${_scheme:--}" \
    >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-outcomes.log" 2>/dev/null
  # Durable retry telemetry (t_7a0c8340 attempt 7): record every run that needed a retry, so the
  # real GitHub rejection rate is measured instead of guessed.
  if [ "$_r22" -gt 0 ]; then
    mkdir -p "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}" 2>/dev/null
    printf '%s\t%s\tssh22_rejections=%s\tfetch_ok=%s\n' "$(date -u +%FT%TZ)" "$subj" "$_r22" "$_fetch_ok" \
      >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-retries.log" 2>/dev/null
  fi
  if [ "$_fetch_ok" != 1 ]; then
    # t_468049f3 attempt 4: FETCH_HEAD mtime is NOT a success marker -- a FAILED fetch rewrites
    # FETCH_HEAD too (verified), so using it made the grace window renew itself on every failure
    # and masked sustained outages forever. Use our own last-success epoch instead, written only
    # when a fetch really succeeds (below).
    _lok="${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/last-ok/$(printf '%s' "$subj" | tr -c 'A-Za-z0-9._-' '_')"
    if [ -f "$_lok" ] && git -C "$repo_dir" rev-parse -q --verify "origin/$branch" >/dev/null 2>&1 \
       && [ $(( $(date +%s) - $(cat "$_lok" 2>/dev/null || echo 0) )) -lt "${DRIFT_FETCH_GRACE:-10800}" ]; then
      _fetch_ok=1
    fi
  fi
  if [ "$_fetch_ok" != 1 ]; then
    err="$(cat "$_DT"/fetch-err 2>/dev/null | tr '\n' ' ')"
    # t_4116fd46: an https origin cannot yield an SSH publickey error; label it so the alert is not read as this repo's SSH key failing.
    err="$(_label_err "$repo_dir" "$err" | _redact)"  # t_b9d4251d a19: single labelling path (was a duplicated inline copy)
    printf '%s\t%s\toperation=git-fetch\texit_status=%s\troutes_failed=ssh22:%s,ssh443:%s,https:%s\tfetch_head_age=%ss\tssh22_first_err=%s\tssh22_last_err=%s\n' "$(date -u +%FT%TZ)" "$subj" "$_lrc" "$_r22" "$_r443" "$_rhttps" \
      "$([ -f "$repo_dir/.git/FETCH_HEAD" ] && echo $(( $(date +%s) - $(stat -c %Y "$repo_dir/.git/FETCH_HEAD") )) || echo none)" \
      "$(printf '%s' "${_err22_first:-}" | _redact)" \
      "$(printf '%s' "$_err22" | _redact)" \
      >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-failures.log" 2>/dev/null
    printf '%s\t%s\tscheme=%s\t%s\n' "$(date -u +%FT%TZ)" "$subj" \
      "$(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -E 's#^(https?|ssh|git)(://|@).*#\1#; s#^git$#ssh#')" \
      "$(printf '%s' "$err" | _redact | cut -c1-300)" \
      >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-failures.log" 2>/dev/null
    # Scheme-mismatch anomaly (t_dbb7a1fb): an https origin cannot produce an SSH "publickey" error. If that
    # text shows up for an https remote, capture the git/env context that could rewrite https->ssh (url.*.insteadOf,
    # GIT_CONFIG_*/GIT_SSH_COMMAND names only, no values) so the unexplained alert of 2026-11-04T11:30Z is provable next time.
    case "$err" in *publickey*)
      if git -C "$repo_dir" remote get-url origin 2>/dev/null | grep -q '^https\?://'; then
        printf '%s\t%s\tANOMALY https-origin-with-publickey-error\tinsteadOf=%s\tenv=%s\n' "$(date -u +%FT%TZ)" "$subj" \
          "$(git -C "$repo_dir" config --show-origin --get-regexp '^url\..*\.(insteadof|pushinsteadof)$' 2>/dev/null | _redact | tr '\n\t' '  ' | head -c 300)" \
          "$(env | cut -d= -f1 | grep -E '^(GIT_CONFIG|GIT_SSH|SSH_AUTH_SOCK|GIT_ASKPASS)' | tr '\n' ',')" \
          >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-failures.log" 2>/dev/null
        # a14: which child process git spawned (ssh vs https helper) for this fetch; sanitized, URL userinfo masked.
        printf '%s\t%s\tTRACE\t%s\n' "$(date -u +%FT%TZ)" "$subj" "$(grep -E 'run_command|git-remote|ssh' "$_DT"/trace 2>/dev/null | _redact | tr '\n\t' '  ' | head -c 600)" \
          >> "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fetch-failures.log" 2>/dev/null
      fi ;;
    esac
    # Debounce (t_468049f3 attempt 3): GitHub's per-connection key rejections can cover every
    # route for one whole run (retries inside a run are correlated). Require
    # DRIFT_FETCH_FAIL_STREAK (default 2) consecutive failed runs before alerting; the failure is
    # still logged above. A successful fetch resets the streak, so a sustained outage still alerts.
    _sd="${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fail-streak"; _sf="$_sd/$(printf '%s' "$subj" | tr -c 'A-Za-z0-9._-' '_')"
    mkdir -p "$_sd" 2>/dev/null
    # Time floor (t_468049f3 attempt 9): the streak counted runs, so two back-to-back runs (manual
    # `cron run` reruns, repair cards) inside one GitHub rejection window satisfied it in seconds.
    # State file is "<count> <first-failure-epoch>"; alert only if the failures also span
    # DRIFT_FETCH_FAIL_MIN_AGE seconds (default 600).
    _cnt=0; _first=0; [ -r "$_sf" ] && read -r _cnt _first < "$_sf"
    case "$_cnt" in ''|*[!0-9]*) _cnt=0 ;; esac; case "$_first" in ''|*[!0-9]*) _first=0 ;; esac
    _now=$(date +%s); [ "$_cnt" -eq 0 ] && _first=$_now
    _streak=$(( _cnt + 1 )); echo "$_streak $_first" > "$_sf" 2>/dev/null
    if [ "$_streak" -lt "${DRIFT_FETCH_FAIL_STREAK:-2}" ] || [ $(( _now - _first )) -lt "${DRIFT_FETCH_FAIL_MIN_AGE:-600}" ]; then
      rm -f "$_DT"/fetch-err "$_DT"/trace
      continue
    fi
    if _is_permission_error "$err"; then
      REPORT+="[PERMISSION] $svc ($repo_dir): git inspection blocked by an ownership/permission error, state UNVERIFIED (not drift) -- $err\n"
      _flow check_failed "$subj" "Git was blocked by an ownership or permission error (remote scheme: $(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -E 's#^(https?|ssh|git)(://|@).*#\1#; s#^git$#ssh#'); routes_failed https0:$_r0 ssh22:$_r22 ssh443:$_r443 https:$_rhttps; exit https0:$_x0 ssh22:$_x22 ssh443:$_x443 https:$_xh): $err"
    else
      REPORT+="[FETCH FAILED] $svc ($repo_dir): could not fetch origin/$branch, state UNVERIFIED (not drift) -- $err\n"
      _flow check_failed "$subj" "Could not fetch origin/$branch from GitHub (remote scheme: $(git -C "$repo_dir" remote get-url origin 2>/dev/null | sed -E 's#^(https?|ssh|git)(://|@).*#\1#; s#^git$#ssh#'); routes_failed https0:$_r0 ssh22:$_r22 ssh443:$_r443 https:$_rhttps; exit https0:$_x0 ssh22:$_x22 ssh443:$_x443 https:$_xh): $err"
    fi
    INSPECTION_FAILED=1
    rm -f "$_DT"/fetch-err "$_DT"/trace
    continue
  fi
  rm -f "${DRIFT_STATE_DIR:-$HOME/.hermes/state/drift-flow}/fail-streak/$(printf '%s' "$subj" | tr -c 'A-Za-z0-9._-' '_')" 2>/dev/null
  rm -f "$_DT"/fetch-err "$_DT"/trace

  behind="$(git -C "$repo_dir" rev-list --count HEAD.."origin/$branch" 2>"$_DT"/rl-err)"
  rc_behind=$?
  ahead="$(git -C "$repo_dir" rev-list --count "origin/$branch"..HEAD 2>>"$_DT"/rl-err)"
  rc_ahead=$?
  local_head="$(git -C "$repo_dir" log -1 --format='%h %ci' 2>/dev/null || echo "?")"

  if [ "$rc_behind" -ne 0 ] || [ "$rc_ahead" -ne 0 ]; then
    err="$(cat "$_DT"/rl-err 2>/dev/null | tr '\n' ' ')"; err="(git rev-list exit behind=$rc_behind ahead=$rc_ahead) $(_label_err "$repo_dir" "$err" | _redact)"
    if _is_permission_error "$err"; then
      REPORT+="[PERMISSION] $svc ($repo_dir): git inspection blocked by an ownership/permission error, state UNVERIFIED (not drift) -- $err\n"
      _flow check_failed "$subj" "Git was blocked by an ownership or permission error: $err"
    else
      REPORT+="[INSPECT FAILED] $svc ($repo_dir): could not compare against origin/$branch, state UNVERIFIED (not drift) -- $err\n"
      _flow check_failed "$subj" "Could not compare against origin/$branch: $err"
    fi
    INSPECTION_FAILED=1
    rm -f "$_DT"/rl-err
    continue
  fi
  rm -f "$_DT"/rl-err

  # A live checkout parked on a side branch is its own finding (2026-10-15/16:
  # reported as "ahead", which pushing could never clear). It needs a person.
  ap_note=""
  hold=0
  cur_branch="$(git -C "$repo_dir" symbolic-ref --short -q HEAD 2>/dev/null || echo "(detached)")"
  if [ "$cur_branch" != "$branch" ]; then
    REPORT+="[BRANCH] $svc ($repo_dir): live checkout is on $cur_branch, not $branch ($ahead commit(s) not on origin/$branch).\n"
    _flow wrong_branch "$subj" "The live checkout is on $cur_branch, not $branch; $ahead commit(s) there are not on GitHub $branch. The service runs whatever is checked out. Decide: merge it to $branch, or switch the checkout back to $branch."
    DRIFT_FOUND=1
    ahead=0; behind=0
  elif [ "$ahead" != "0" ] && [ "$behind" = "0" ] && _autopush_allowed "$repo_dir"; then
    ap_dirty="$(git -C "$repo_dir" status --porcelain 2>/dev/null | wc -l)"
    ap_age=$(( $(date +%s) - $(git -C "$repo_dir" log -1 --format=%ct 2>/dev/null || date +%s) ))
    ap_range="$(git -C "$repo_dir" rev-parse --short "origin/$branch")..$(git -C "$repo_dir" rev-parse --short HEAD)"
    if [ "$ap_dirty" != "0" ]; then
      ap_note="not auto-pushed: uncommitted work is still in the checkout"
    elif [ "$ap_age" -lt "$DRIFT_AUTOPUSH_MIN_AGE" ]; then
      # The committing session may still push it; decide next run, no alert and no "resolved".
      REPORT+="[SETTLING] $svc ($repo_dir): $ahead new commit(s) only ${ap_age}s old; checked again next run.\n"
      ahead=0
      hold=1
    elif git -C "$repo_dir" diff "origin/$branch"..HEAD 2>/dev/null | grep '^+' | grep -q -E "$SECRET_RE"; then
      ap_note="not auto-pushed: the commits contain text that looks like a credential"
    elif timeout 90 git -C "$repo_dir" push --quiet origin "HEAD:refs/heads/$branch" 2>"$_DT"/push-err; then
      REPORT+="[AUTO-PUSHED] $svc ($repo_dir): $ahead commit(s) $ap_range pushed to origin/$branch (fast-forward).\n"
      _heal ahead "$subj" "Pushed $ahead commit(s) $ap_range to GitHub $branch as a plain fast-forward (no force)."
      ahead=0
    else
      ap_note="auto-push failed: $(head -c 200 "$_DT"/push-err 2>/dev/null | tr '\n' ' ' | _redact)"
    fi
    rm -f "$_DT"/push-err
  fi

  if [ "$behind" != "0" ]; then
    REPORT+="[DRIFT] $svc ($repo_dir): $behind commit(s) behind origin/$branch. Deployed HEAD: $local_head\n"
    DRIFT_FOUND=1
  fi

  if [ "$ahead" != "0" ]; then
    REPORT+="[UNPUSHED] $svc ($repo_dir): $ahead commit(s) exist locally but never reached origin/$branch -- possible data at risk if this checkout is ever discarded.\n"
    DRIFT_FOUND=1
  fi

  vps_sha="$(git -C "$repo_dir" rev-parse --short HEAD 2>/dev/null || echo "?")"
  gh_sha="$(git -C "$repo_dir" rev-parse --short "origin/$branch" 2>/dev/null || echo "?")"
  if [ "$behind" != "0" ] && [ "$ahead" != "0" ]; then
    _flow diverged "$subj" "The VPS has $ahead commit(s) GitHub lacks, and GitHub has $behind the VPS lacks ($branch). VPS $vps_sha, GitHub $gh_sha."
  elif [ "$behind" != "0" ]; then
    _flow behind "$subj" "GitHub has $behind commit(s) on $branch that the VPS does not. VPS $vps_sha, GitHub $gh_sha."
  elif [ "$ahead" != "0" ]; then
    _flow ahead "$subj" "The VPS has $ahead commit(s) on $branch that GitHub does not. VPS $vps_sha, GitHub $gh_sha.${ap_note:+ ($ap_note.)}"
  fi

  # Uncommitted/untracked changes sitting in a deploy checkout are themselves
  # a risk (exactly what blocked the life-wiki-vault pull today) -- surface them.
  dirty="$(git -C "$repo_dir" status --porcelain 2>"$_DT"/st-err | wc -l)"
  rc_status=${PIPESTATUS[0]}
  if [ "$rc_status" -ne 0 ]; then
    err="$(cat "$_DT"/st-err 2>/dev/null | tr '\n' ' ')"; err="(git status exit $rc_status) $(_label_err "$repo_dir" "$err" | _redact)"
    if _is_permission_error "$err"; then
      REPORT+="[PERMISSION] $svc ($repo_dir): git inspection blocked by an ownership/permission error, state UNVERIFIED (not drift) -- $err\n"
      _flow check_failed "$subj" "Git was blocked by an ownership or permission error: $err"
    else
      REPORT+="[INSPECT FAILED] $svc ($repo_dir): could not read working-tree status, state UNVERIFIED (not drift) -- $err\n"
      _flow check_failed "$subj" "Could not read the working-tree status: $err"
    fi
    INSPECTION_FAILED=1
  elif [ "$dirty" != "0" ]; then
    REPORT+="[DIRTY] $svc ($repo_dir): $dirty uncommitted/untracked path(s) in the deploy checkout.\n"
    DRIFT_FOUND=1
    _flow dirty "$subj" "$dirty uncommitted or untracked path(s) in the VPS checkout."
  fi
  rm -f "$_DT"/st-err
  [ "$hold" = "1" ] || _checked "$subj"
done

# Heartbeat: this job is silent when clean, and per execution-honesty.md a job that
# reports only on failure is indistinguishable from one that never ran. Written every
# run, clean or not, so "no alert last night" becomes a checkable claim.
HEARTBEAT="${DRIFT_HEARTBEAT:-$HOME/.hermes/state/deploy-drift-check.json}"
mkdir -p "$(dirname "$HEARTBEAT")"
# Priority: a confirmed real divergence always outranks an unrelated
# inspection failure elsewhere in the run. Only when nothing could be
# confirmed AND at least one repo could not be inspected do we report
# UNVERIFIED -- never CLEAN when something was skipped, per fail-closed.
if [ "$DRIFT_FOUND" -eq 1 ]; then
  DRIFT_VERDICT=DRIFT
elif [ "$INSPECTION_FAILED" -eq 1 ]; then
  DRIFT_VERDICT=UNVERIFIED
else
  DRIFT_VERDICT=CLEAN
fi
{
  echo "{"
  echo "  \"checker\": \"deploy-drift-check.sh\","
  echo "  \"ran_at\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\","
  echo "  \"verdict\": \"$DRIFT_VERDICT\""
  echo "}"
} > "$HEARTBEAT"

# DRIFT FLOW (doctrine 2.37, synchronization.md "Drift repair -- alert, repair,
# close"): production runs hand findings to drift_flow.py, which sends one
# alert per drift, routes the repair to Claude Code, and prints a resolved or
# human-needed message only when that changes. Its stdout is what this
# no_agent job delivers, so the same unresolved drift is not re-sent every
# run. Test runs (DRIFT_SERVICES set) keep the raw report below, unchanged.
# If drift_flow.py itself fails, the raw report is printed so nothing is lost.
if [ -z "${DRIFT_SERVICES:-}" ] && [ -z "${DRIFT_FLOW_DISABLE:-}" ]; then
  printf "%b" "$REPORT" > "$HOME/.hermes/state/deploy-drift-report.txt"
  if printf '%s' "$FLOW" | python3 "$HOME/.hermes/scripts/drift_flow.py" process \
       --monitor deploy-drift-watchdog \
       --rerun "~/.local/bin/hermes-run 'hermes cron run eeb1f301abfc'"; then
    exit 0
  fi
  echo "(drift_flow.py failed -- raw report follows)"
fi

if [ "$DRIFT_FOUND" -eq 1 ] || [ "$INSPECTION_FAILED" -eq 1 ]; then
  printf "DEPLOY DRIFT CHECK -- issues found ($(date -Iseconds))\n\n"
  printf "%b" "$REPORT"
  [ -n "${DRIFT_STRICT_EXIT:-}" ] && exit 1
  exit 0
else
  # Silent on success by design -- no_agent cron jobs stay quiet when clean.
  exit 0
fi
