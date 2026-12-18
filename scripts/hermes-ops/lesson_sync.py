#!/usr/bin/env python3
"""lesson_sync: feed the Hermes lesson table real rules (Christopher 2026-11-17).

  corrections   Christopher's corrections (vault Business/Systems/Christopher-Corrections.md)
                -> ACTIVE lessons he authored. Edited/removed rows retire the old version.
  import FILE   when/do/because JSONL (mistake-log rewrite) -> retrievable candidates keyed
                by error signature; shown on every repair card whose error matches.
  weekly        [--dry-run] report + open Claude cards for lessons matched >=3 times so they
                become a hook or a skill change (skill changes go through `skill-basket stage`).
                Lessons matching a THEMES pattern share ONE card per theme (2026-12-17,
                Christopher: near-duplicate lessons were each waiting for their own card).
                Report opens with "automatic fixes vs. still written only".
  reconcile     [--apply] set state=retired on rows this script stamped retired but left
                as candidates.

Idempotent: every row carries a content hash in its evidence. Runs under the Hermes venv.
"""
import hashlib, json, re, sqlite3, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, "/home/chris/.hermes/hermes-agent-next")
from hermes_cli import kanban_db as kb

VAULT = Path("/home/chris/services/life-wiki/vault")
CORRECTIONS = VAULT / "Business/Systems/Christopher-Corrections.md"
REPORTS = Path("/home/chris/.hermes/lesson-reports")
STATE = REPORTS / "weekly-state.json"
HERMES = "/home/chris/.hermes/hermes-agent-next/venv/bin/hermes"
CORR_BY, MLOG_BY = "christopher", "mistake-log-rules"
HOOK_THRESHOLD, MAX_CARDS, MAX_PER_CARD = 3, 3, 5
# (key, card title, pattern). Matched against the lesson's opening situation (first 200
# chars) only; first match wins; unmatched lessons get their own card. A theme card holds
# at most MAX_PER_CARD lessons (highest hits); the rest wait for the next week.
THEMES = [
    ("stale-triage", "Auto-close cards whose problem was already fixed elsewhere",
     r"out-of-band|reconcile-overtaken|already ruled it closed"),
    ("run-handoff", "Make worker runs always hand the card on",
     r"kanban_request_review|run-bound kanban"),
    ("verifier-read", "Read verifier results fully and correctly",
     r"verifier (result|verdict|ends|asks)|verdict_unreadable|VERDICT:|crashed verifier"),
    ("drift-proof", "Prove drift repairs with live git parity",
     r"drift repair|ls-remote"),
    ("usage-limit", "Requeue usage-limit exits without counting a failure",
     r"\b429\b|usage[- ]limit"),
    ("blocked-proof", "Prove blocked rows against live card state",
     r"launch[- ]board"),
    ("gateway-crash", "Handle worker crashes caused by a gateway restart automatically",
     r"Kanban owner refused|Gateway (draining|disconnect|connection)"),
    ("rerun-after-crash", "Stop redoing work a later run already finished",
     r"later run"),
]


def h(text):
    return hashlib.sha256(text.strip().lower().encode()).hexdigest()[:16]


def existing(conn, created_by):
    out = {}
    for r in conn.execute(
        "SELECT id, evidence FROM task_lessons WHERE created_by = ? AND retired_at IS NULL",
        (created_by,),
    ):
        try:
            out[json.loads(r["evidence"] or "{}").get("hash")] = r["id"]
        except Exception:
            pass
    out.pop(None, None)
    return out


def insert(conn, *, lesson, error_text, created_by, active, applicability, source, extra):
    sig = kb.error_signature(error_text) if error_text else ""
    ev = {"hash": h(lesson), "source": source, **extra}
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO task_lessons (source_task_id, tenant, scope, applicability, lesson, "
            "evidence, error_signature, created_by, created_at, active, state) "
            "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (source, kb.LESSON_SCOPE_GLOBAL, applicability, lesson[: kb.LESSON_MAX_CHARS],
             json.dumps(ev), sig or None, created_by, int(time.time()), 1 if active else 0,
             kb.LESSON_STATE_ACTIVE if active else kb.LESSON_STATE_CANDIDATE),
        )
        return int(cur.lastrowid)


def retire(conn, ids, by, reason):
    # Through the kernel: it sets state='retired' with the stamp and appends the event.
    # A stamp without the state left rows queued as candidates that retire_lesson refused.
    for i in ids:
        kb.retire_lesson(conn, i, actor=by, reason=reason)


STRANDED_SQL = ("state = ? AND active = 0 AND retired_at IS NOT NULL "
                "AND retired_by = 'lesson_sync'")


def cmd_reconcile(conn, apply=False):
    """Finish retirements this script stamped without setting state (t_7b034fc8).

    Only ``state`` changes. The original who/when/why stay, and each row gets a
    ``lesson_retired`` event. Dry run unless ``apply``.
    """
    with kb.write_txn(conn):
        rows = conn.execute(
            f"SELECT id, source_task_id, retired_at, retired_by, retired_reason "
            f"FROM task_lessons WHERE {STRANDED_SQL} ORDER BY id",
            (kb.LESSON_STATE_CANDIDATE,),
        ).fetchall()
        for r in rows if apply else []:
            conn.execute(
                f"UPDATE task_lessons SET state = ? WHERE id = ? AND {STRANDED_SQL}",
                (kb.LESSON_STATE_RETIRED, r["id"], kb.LESSON_STATE_CANDIDATE),
            )
            kb._append_event(
                conn, r["source_task_id"], "lesson_retired",
                {"lesson_id": r["id"], "from_state": kb.LESSON_STATE_CANDIDATE,
                 "was_binding": False, "actor": "claude_code",
                 "reason": r["retired_reason"], "stamped_by": r["retired_by"],
                 "stamped_at": r["retired_at"],
                 "reconciliation": "t_7b034fc8: state aligned to existing retirement "
                                   "stamp; not evidence that any fix is verified"},
            )
    print(f"reconcile: {len(rows)} stranded rows, {len(rows) if apply else 0} reconciled")
    return len(rows)


def cmd_corrections(conn):
    rows = []
    for line in CORRECTIONS.read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not re.match(r"20\d\d-\d\d-\d\d$", cells[0]):
            continue
        date, when, do, because, applies = cells[:5]
        lesson = f"When {when.rstrip('.')}, do {do.rstrip('.')}, because {because.rstrip('.')}."
        rows.append((date, lesson, when, applies or "all"))
    have = existing(conn, CORR_BY)
    want, added, refused = set(), 0, []
    for date, lesson, when, applies in rows:
        key = h(lesson)
        want.add(key)
        if key in have:
            continue
        problem = kb.lesson_rule_problem(lesson)
        if problem:
            refused.append(f"{date}: {problem}")
            continue
        try:
            applies = kb.normalize_lesson_applicability(applies)
        except Exception:
            refused.append(f"{date}: bad 'Applies to' {applies!r}")
            continue
        insert(conn, lesson=lesson, error_text=when, created_by=CORR_BY, active=True,
               applicability=applies, source="christopher-corrections",
               extra={"date": date, "file": str(CORRECTIONS.relative_to(VAULT))})
        added += 1
    gone = [i for k, i in have.items() if k not in want]
    retire(conn, gone, "lesson_sync", "row edited or removed in Christopher-Corrections.md")
    print(f"corrections: {len(rows)} rows, {added} added, {len(gone)} retired, {len(refused)} refused")
    for r in refused:
        print("  refused", r)


def cmd_import(conn, path):
    have = existing(conn, MLOG_BY)
    added = skipped = 0
    bad = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("skip") or not r.get("lesson"):
            skipped += 1
            continue
        if r.get("company"):
            skipped += 1  # company-specific: stays in that company's notes, not the shared table
            continue
        lesson = r["lesson"].strip()
        problem = kb.lesson_rule_problem(lesson)
        if problem:
            bad.append((r.get("line"), problem))
            continue
        if h(lesson) in have:
            continue
        insert(conn, lesson=lesson, error_text=r.get("error_text") or lesson, created_by=MLOG_BY,
               active=False, applicability=kb.LESSON_SELECTOR_ALL, source="mistake-log",
               extra={"date": r.get("date"), "line": r.get("line"),
                      "file": "Jobs/mistake-logging.md"})
        added += 1
    # the raw one-row-per-entry import from September is replaced by this rewrite
    old = [x["id"] for x in conn.execute(
        "SELECT id FROM task_lessons WHERE created_by = 'mistake-log-import' AND retired_at IS NULL")]
    if added:
        retire(conn, old, "lesson_sync", "replaced by when/do/because rewrite of the mistake log")
    print(f"import: {added} added, {skipped} skipped, {len(bad)} refused, {len(old) if added else 0} old raw rows retired")
    for b in bad[:20]:
        print("  refused line", b)


def theme_of(text):
    for key, title, pat in THEMES:
        if re.search(pat, (text or "")[:200], re.IGNORECASE):
            return key, title
    return None, None


def open_card(title, body, key):
    r = subprocess.run([HERMES, "kanban", "create", title, "--body", body,
                        "--assignee", "default", "--executor-lane", "claude",
                        "--idempotency-key", key], check=False,
                       capture_output=True, text=True, timeout=120)
    m = re.search(r"t_[0-9a-f]{8}", r.stdout or "")
    return m.group(0) if m else None


CARD_RULES = ("Make the mistake impossible to repeat: change the code so the right thing happens "
              "by default, or add a check that reports it and says what to fix. Do NOT add a new "
              "blocking gate or approval step (Christopher 2026-11-17: no more gates). Skill "
              "changes go through `skill-basket stage` (never edit a live skill). Fit inside the "
              "30-minute run cap: if the whole set does not fit, fix the highest-hit lesson and "
              "say which remain. Then retire or narrow each lesson you covered with a note "
              "pointing at the mechanism.")


BASKET = Path("/home/chris/.hermes/skill-basket")
COMMIT_RE = re.compile(r"(?i)\b(?:commit(?:ted)?|sha|HEAD)\b[^\n]{0,60}?\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
NOT_LIVE_RE = re.compile(r"(?i)\b(?:isn'?t|is not|not|never)\s+(?:live|committed|staged|applied)\b|nothing (?:is )?staged")
EXPOSURE_TOP, WORKS_MIN_EXPOSURES = 20, 10
RECUR_MIN, RECUR_DAYS = 2, 30


def basket_items():
    """[(dir name, state 'applied'|'ready', manifest)] from the skill basket."""
    out = []
    for state in ("applied", "pending"):
        for d in sorted((BASKET / state).glob("*/manifest.json")):
            try:
                m = json.loads(d.read_text())
            except Exception:
                continue
            out.append((d.parent.name, "applied" if state == "applied" else "ready", m))
    return out


def fix_status(conn, lesson_id, card, items):
    """Is the card's fix live? -> ('live'|'waiting', evidence, basket item name or None).

    Live = card done AND (result names a commit OR its skill-basket item is applied).
    """
    row = conn.execute("SELECT status, result FROM tasks WHERE id = ?", (card,)).fetchone()
    result = (row["result"] or "") if row else ""
    mine = [(n, st) for n, st, m in items
            if m.get("card") == card or re.search(rf"#{lesson_id}\b", m.get("reason") or "")]
    if any(st == "applied" for n, st in mine):
        return "live", "basket:" + next(n for n, st in mine if st == "applied"), None
    if COMMIT_RE.search(result) and not NOT_LIVE_RE.search(result[:600]):
        return "live", "commit", None
    pend = next((n for n, st in mine if st == "ready"), None)
    return "waiting", None, pend


def cmd_weekly(conn, dry_run=False):
    REPORTS.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE.read_text()) if STATE.exists() else {"carded": {}}
    state.setdefault("carded", {})
    state.setdefault("history", {})
    now = int(time.time())
    since = now - 90 * 86400
    hits = {}
    events, causes, repair_rows = [], [], []
    for ev in conn.execute(
        "SELECT task_id, payload, created_at FROM task_events WHERE kind = 'repair_started' AND created_at > ?",
        (since,)
    ):
        try:
            pl = json.loads(ev["payload"] or "{}")
            causes.append((str(pl.get("cause") or ""), ev["created_at"],
                           {int(x) for x in pl.get("matched_lessons") or []}))
            repair_rows.append((ev["created_at"], pl.get("subject_id") or ev["task_id"],
                                str(pl.get("cause") or ""),
                                {int(x) for x in pl.get("matched_lessons") or []}))
            for lid in pl.get("matched_lessons") or []:
                lid = int(lid)
                hits[lid] = hits.get(lid, 0) + 1
                events.append((lid, ev["created_at"]))
        except Exception:
            pass
    week = now - 7 * 86400
    PROMOTED_SQL = ("SELECT COUNT(*) FROM task_events WHERE kind = 'lesson_promoted' "
                    "AND payload LIKE '%repair_rule_verified%' AND created_at > ?")
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]

    # Repeat lessons still live, with the status of their fix card.
    repeat = []
    for lid, n in sorted(hits.items(), key=lambda t: -t[1]):
        if n < HOOK_THRESHOLD:
            continue
        row = conn.execute("SELECT lesson, retired_at FROM task_lessons WHERE id = ?", (lid,)).fetchone()
        if row is None or row["retired_at"]:
            continue
        card = state["carded"].get(str(lid))
        status, done_at = None, None
        if card:
            t = conn.execute("SELECT status, completed_at FROM tasks WHERE id = ?", (card,)).fetchone()
            if t:
                status, done_at = t["status"], t["completed_at"]
        repeat.append({"id": lid, "n": n, "lesson": row["lesson"], "card": card,
                       "status": status, "done_at": done_at})

    # Open cards: one per theme, one per unmatched lesson; biggest total hits first.
    prior_by_theme = {}
    for r in repeat:
        if r["card"]:
            prior_by_theme.setdefault(theme_of(r["lesson"])[0], set()).add(r["card"])
    groups = {}
    for r in repeat:
        if r["card"]:
            continue
        key, title = theme_of(r["lesson"])
        gk = key or f"lesson-{r['id']}"
        g = groups.setdefault(gk, {"title": title or f"Turn lesson #{r['id']} into a hook or skill change",
                                   "theme": key, "items": []})
        g["items"].append(r)
    opened = 0
    for gk, g in sorted(groups.items(), key=lambda kv: -sum(i["n"] for i in kv[1]["items"][:MAX_PER_CARD])):
        if opened >= MAX_CARDS:
            break
        g["items"] = g["items"][:MAX_PER_CARD]
        ids = [i["id"] for i in g["items"]]
        if g["theme"]:
            listing = "\n\n".join(f"- Lesson #{i['id']} ({i['n']} repairs in 90 days):\n{i['lesson']}"
                                  for i in g["items"])
            prior = sorted(prior_by_theme.get(g["theme"], ()))
            body = (f"These {len(ids)} lessons are the same kind of mistake and keep repeating, so "
                    f"remembering them is not enough. Fix the whole kind of mistake once.\n\n"
                    + (f"Earlier card(s) on this theme: {', '.join(prior)}. Read what they did first.\n\n"
                       if prior else "")
                    + CARD_RULES + "\n\nLessons:\n" + listing)
            key = f"lesson-theme-{g['theme']}-{h(','.join(map(str, sorted(ids))))}"
        else:
            i = g["items"][0]
            body = (f"Lesson #{i['id']} matched {i['n']} repairs in 90 days, so remembering it is not "
                    f"enough.\n\n{CARD_RULES}\n\nLesson:\n{i['lesson']}")
            key = f"lesson-hook-{i['id']}"
        card = "(dry run)" if dry_run else open_card(g["title"], body, key)
        if card:
            opened += 1
            for i in g["items"]:
                i["new_card"] = card
                if not dry_run:
                    state["carded"][str(i["id"])] = card

    # Written rules vs. automatic fixes.
    items = basket_items()
    fixed, waiting, retired_now = [], [], []
    # Candidates: every still-active carded lesson, whatever its hit count (retirement must not
    # depend on the repeat threshold). A persisted 'done' is not clearance: fix_status (live
    # detector) is re-run in this same pass for each one.
    by_id = {r["id"]: r for r in repeat}
    cands = list(repeat)
    for lid_s, cid in state["carded"].items():
        lid = int(lid_s)
        if lid in by_id:
            continue
        row = conn.execute("SELECT lesson, retired_at FROM task_lessons WHERE id = ?", (lid,)).fetchone()
        t = conn.execute("SELECT status, completed_at FROM tasks WHERE id = ?", (cid,)).fetchone()
        if row is None or row["retired_at"] or t is None:
            continue
        cands.append({"id": lid, "n": hits.get(lid, 0), "lesson": row["lesson"], "card": cid,
                      "status": t["status"], "done_at": t["completed_at"]})
    for r in cands:
        if r["status"] != "done":
            continue
        live, how, pend = fix_status(conn, r["id"], r["card"], items)
        r["live_via"], r["basket_item"] = how, pend
        (fixed if live == "live" else waiting).append(r)
    for r in fixed:
        if not dry_run:
            try:
                kb.retire_lesson(conn, r["id"], actor="lesson_sync", reason=f"mechanism:{r['card']}")
            except Exception as e:  # report, never break the weekly run
                r["retire_error"] = str(e)[:80]
        retired_now.append(r)
    # Report counters: the repeating population (3+ repairs) and the below-threshold carded
    # retirement candidates are kept apart so each section reconciles with its own population.
    rep_ids = {r["id"] for r in repeat}
    fixed_rep = [r for r in fixed if r["id"] in rep_ids]
    waiting_rep = [r for r in waiting if r["id"] in rep_ids]
    fixed_low = [r for r in fixed if r["id"] not in rep_ids]
    waiting_low = [r for r in waiting if r["id"] not in rep_ids]
    dropped = [r for r in repeat if r["status"] == "archived"]
    working = [r for r in repeat if r["card"] and r["id"] not in {x["id"] for x in fixed_rep + waiting_rep}
               and r not in dropped]
    new = [r for r in repeat if r.get("new_card")]
    written = [r for r in repeat if not r["card"] and not r.get("new_card")]
    done_all = 0  # only fixes that are really live (commit named or basket item applied)
    for lid_s, cid in state["carded"].items():
        t = conn.execute("SELECT status FROM tasks WHERE id = ?", (cid,)).fetchone()
        if t and t["status"] == "done" and fix_status(conn, int(lid_s), cid, items)[0] == "live":
            done_all += 1
    still = []
    for r in fixed:  # still repeating after a LIVE fix only
        after = sum(1 for lid, ts in events if lid == r["id"] and r["done_at"] and ts > r["done_at"])
        if after:
            still.append((r, after))

    # Retired-by-mechanism lessons: same signature recurring >=2 in 30 days -> ONE follow-up card.
    recur = []
    cut = now - RECUR_DAYS * 86400
    for lr in conn.execute("SELECT id, lesson, error_signature, retired_at, retired_reason FROM task_lessons "
                           "WHERE retired_at IS NOT NULL AND retired_reason LIKE 'mechanism:%'"):
        sig = lr["error_signature"]
        # one count per repair event; the failure signature must match (lesson id only when the lesson has none)
        n = sum(1 for c, ts, m in causes if ts > max(cut, lr["retired_at"])
                and ((kb.error_signature(c) == sig) if sig else (lr["id"] in m)))
        if n >= RECUR_MIN:
            card = "(dry run)" if dry_run else open_card(
                f"Lesson #{lr['id']} came back after its fix ({n} in {RECUR_DAYS} days)",
                f"Lesson #{lr['id']} was retired as fixed ({lr['retired_reason']}) but the same failure "
                f"signature recurred {n} times in {RECUR_DAYS} days, so the mechanism does not work.\n\n"
                f"{CARD_RULES}\n\nLesson:\n{lr['lesson']}", f"lesson-recur-{lr['id']}")
            recur.append((lr["id"], n, lr["retired_reason"], card))

    # Exposures vs repeats: exposure = matched repair; repeat = any later repair on the same
    # subject with the same failure fingerprint (lesson_teeth.fingerprint) after the active lesson
    # was shown there, whether or not that later repair matched the lesson again.
    from hermes_cli import lesson_teeth
    expo = {}
    shown = {}  # (subject, fingerprint) -> {lesson id: first time shown while active}
    created = {r["id"]: r["created_at"] for r in conn.execute("SELECT id, created_at FROM task_lessons")}
    for ts, subj, cause, matched in sorted(repair_rows, key=lambda t: t[0]):
        here = shown.setdefault((subj, lesson_teeth.fingerprint(cause)), {})
        for lid, first in here.items():
            if ts > first:
                expo[lid][1] += 1
        for lid in matched:
            expo.setdefault(lid, [0, 0])[0] += 1
            if ts > (created.get(lid) or 0):  # shown before it was active is no basis for a repeat
                here.setdefault(lid, ts)
    ranked = sorted(expo.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))[:EXPOSURE_TOP]
    works = sorted(((l, e) for l, e in expo.items() if e[0] >= WORKS_MIN_EXPOSURES and e[1] == 0),
                   key=lambda kv: -kv[1][0])
    ltext = {r["id"]: r["lesson"] for r in conn.execute(
        f"SELECT id, lesson FROM task_lessons WHERE id IN ({','.join(str(i) for i in expo)})")} if expo else {}
    today = time.strftime('%Y-%m-%d')
    prev = sorted(k for k in state["history"] if k < today)
    trend = (f" (last report {prev[-1]}: {state['history'][prev[-1]]})" if prev else "")
    if not dry_run:
        state["history"][today] = len(repeat)

    lines = [f"# Lesson report {today}", "",
             f"**Turned into automatic fixes: {done_all}. Still written only: {len(written)}.**", "",
             "## Written rules vs. automatic fixes",
             f"- lessons repeating (3+ repairs in 90 days): {len(repeat)}{trend}",
             f"- fix live, lessons retired (of these): {len(fixed_rep)}",
             f"- fix waiting to go live (card done, not applied): {len(waiting_rep)}",
             f"- fix card open: {len(working)}",
             f"- fix card closed without a fix: {len(dropped)}",
             f"- fix cards opened this run: {len(new)}" + (" (dry run, none really opened)" if dry_run else ""),
             f"- still written only, no fix card yet: {len(written)}",
             f"- fixed but still repeating since the fix: {len(still)}"]
    lines += [f"  - #{r['id']} ({r['card']}): {after} repairs since the fix" for r, after in still]
    lines += [f"- below the repeat threshold (carded, checked live in the same pass): "
              f"retired {len(fixed_low)}, waiting {len(waiting_low)} (not counted in the repeating lessons above)"]
    for r in waiting:
        lines.append(f"  - Fix waiting to go live ({'basket item ' + r['basket_item'] if r['basket_item'] else 'nothing staged in skill-basket'}): "
                     f"#{r['id']} ({r['card']})")
    for r in retired_now:
        lines.append(f"  - retired #{r['id']} mechanism:{r['card']} (live via {r['live_via']})"
                     + (" [dry run]" if dry_run else "") + (f" [retire failed: {r['retire_error']}]" if r.get("retire_error") else ""))
    lines += ["",
              f"- active lessons: {q('SELECT COUNT(*) FROM task_lessons WHERE active = 1')}",
              f"- retrievable rules (candidates): {q('SELECT COUNT(*) FROM task_lessons WHERE active = 0 AND retired_at IS NULL')}",
              f"- new repair rules this week: {q('SELECT COUNT(*) FROM task_lessons WHERE created_by LIKE ? AND created_at > ?', 'repair:%', week)}",
              f"- repair rules switched on this week: {q(PROMOTED_SQL, week)}",
              "- repairs refused for a missing rule: see repair-gate output (gate text 'no prevention rule')",
              "", "## Rules hit 3+ times (should become a hook or skill change)"]
    for r in repeat:
        tag = theme_of(r["lesson"])[0]
        status = f" [{r['status']}]" if r["status"] else ""
        theme = f" ({tag})" if tag else ""
        shown = r["card"] or (f"{r['new_card']} (new)" if r.get("new_card") else "card pending")
        lines.append(f"- #{r['id']} hit {r['n']}x -> {shown}{status}{theme}: "
                     f"{r['lesson'][:160]}")
    lines += ["", f"## Retired lessons that came back ({RECUR_MIN}+ in {RECUR_DAYS} days)"]
    lines += [f"- #{i} {n}x since retirement ({why}) -> {c}" for i, n, why, c in recur] or ["- none"]
    lines += ["", f"## Exposures vs repeats (top {EXPOSURE_TOP}, 90 days; repeat = same subject + same failure after the lesson was shown)"]
    lines += [f"- #{l} exposures {e[0]}, repeats {e[1]}: {ltext.get(l, '')[:110]}" for l, e in ranked] or ["- no matches"]
    lines += ["", f"## Works ({WORKS_MIN_EXPOSURES}+ exposures, 0 repeats)"]
    lines += [f"- #{l} exposures {e[0]}: {ltext.get(l, '')[:110]}" for l, e in works] or ["- none yet"]
    if not dry_run:
        STATE.write_text(json.dumps(state, indent=1))
        (REPORTS / f"{today}.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def main():
    conn = kb.connect()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "corrections"
    if cmd == "corrections":
        cmd_corrections(conn)
    elif cmd == "import":
        cmd_import(conn, sys.argv[2])
    elif cmd == "reconcile":
        cmd_reconcile(conn, apply="--apply" in sys.argv[2:])
    elif cmd == "weekly":
        dry = "--dry-run" in sys.argv[2:]
        if not dry:
            cmd_corrections(conn)
        cmd_weekly(conn, dry_run=dry)
    else:
        sys.exit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
