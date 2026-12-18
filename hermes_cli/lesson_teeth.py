"""Lessons with teeth and a tick limit (Christopher 2026-12-16, Muse task 39).

1. A lesson matched to a failure is written as required steps into the
   checklist the retrying agent reads, not left as a number in a log.
2. The same failure fingerprint after its lesson was applied opens no new
   repair card: the card is blocked with a yes/no question for Christopher.
3. A card that ticks TICK_LIMIT times with no progress stops ticking and asks.

``ask-christopher sweep`` (cron) texts blocked needs_input yes/no questions.
"""
from __future__ import annotations

import json
import re
from typing import Optional

CHECKLIST_HEADER = "## REQUIRED CHECKLIST FOR THIS RETRY"
TICK_LIMIT = 5
_NOT_PROGRESS = (
    "observation_tick", "observation_timer_armed", "gauntlet_stale",
    "respawn_guarded", "verifier_respawn_refused_unchanged",
    "execution_refused", "execution_reconcile_failed",
    "claim_refused_tenant_conflict", "independent_verification_unroutable",
    "history_delete_refused", "attachment_delete_refused", "tick_limit_reached",
)


def _kb():
    from hermes_cli import kanban_db
    return kanban_db


def _payload(row) -> dict:
    try:
        return json.loads(row["payload"] or "{}") or {}
    except (ValueError, TypeError):
        return {}


def fingerprint(cause: str) -> str:
    """Failure fingerprint without the per-repair wrapper text."""
    from hermes_cli.kanban_db_dispatch import _error_fingerprint
    text = re.sub(r"^\s*Previous repair t_[0-9a-f]+ could not turn its gate green\.\s*",
                  "", (cause or "").strip())
    return _error_fingerprint(text)


# -- 1a: the retry checklist -------------------------------------------------

def checklist(lessons: list) -> str:
    """Render ``[{id, lesson}]`` as numbered steps the agent must carry out."""
    if not lessons:
        return ""
    steps = [f"[ ] Step {n}: {' '.join(str(m['lesson']).split())[:900]} (lesson #{m['id']})"
             for n, m in enumerate(lessons, 1)]
    return "\n".join([
        CHECKLIST_HEADER,
        "This failure has happened before. Do every step below, in order, as part "
        "of this run. In your result, state for each step what you did, or why "
        "it does not apply.",
        *steps,
    ])


def retry_lessons(conn, task_id: str) -> list:
    """Lessons that belong on this card's next run. Empty on a first run."""
    kb = _kb()
    row = conn.execute("SELECT tenant, last_failure_error FROM tasks WHERE id = ?",
                       (task_id,)).fetchone()
    if row is None:
        return []
    ids: list = []
    for ev in conn.execute(
        "SELECT task_id, payload FROM task_events WHERE kind = 'repair_started' AND "
        "(task_id = ? OR task_id IN (SELECT to_task_id FROM task_relations "
        "WHERE from_task_id = ? AND relation = ?)) ORDER BY id DESC",
        (task_id, task_id, kb.RELATION_REPAIRS),
    ):
        p = _payload(ev)
        if ev["task_id"] == task_id or p.get("repair_id") == task_id:
            ids = [int(i) for i in p.get("matched_lessons") or []]
            break
    out = []
    for i in ids:
        r = conn.execute("SELECT id, lesson, retired_at FROM task_lessons WHERE id = ?",
                         (i,)).fetchone()
        if r is not None and r["retired_at"] is None:
            out.append({"id": int(r["id"]), "lesson": r["lesson"]})
    if row["last_failure_error"]:
        for m in kb._matching_past_rules(conn, row["last_failure_error"], tenant=row["tenant"]):
            if int(m["id"]) not in [x["id"] for x in out]:
                out.append({"id": int(m["id"]), "lesson": m["lesson"]})
    return out[:5]


def record_applied(conn, task_id: str) -> None:
    """At claim time, durably note which lessons this run was handed."""
    kb = _kb()
    lessons = retry_lessons(conn, task_id)
    if not lessons:
        return
    row = conn.execute("SELECT last_failure_error FROM tasks WHERE id = ?", (task_id,)).fetchone()
    cause = str(row["last_failure_error"] or "")
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, "lesson_checklist_applied", {
            "lessons": [m["id"] for m in lessons],
            "fingerprint": fingerprint(cause) if cause else None,
        })


# -- 1b: same failure after its lesson ---------------------------------------

def repeat_after_lesson(conn, subject_id: str, cause: str) -> Optional[list]:
    """Lesson ids already applied to this exact failure, else None."""
    kb = _kb()
    fp = fingerprint(cause)
    if not fp:
        return None
    ids = [subject_id, *kb._repair_ids_for_subject(conn, subject_id)]
    marks = ",".join("?" * len(ids))
    for ev in conn.execute(
        f"SELECT kind, payload FROM task_events WHERE task_id IN ({marks}) AND kind IN "
        "('repair_started', 'lesson_checklist_applied') ORDER BY id DESC", ids,
    ):
        p = _payload(ev)
        if ev["kind"] == "repair_started":
            lessons, seen = p.get("matched_lessons"), fingerprint(str(p.get("cause") or ""))
        else:
            lessons, seen = p.get("lessons"), p.get("fingerprint")
        if lessons and seen == fp:
            return [int(i) for i in lessons]
    return None


def _ask_block(conn, task_id: str, question: str, comment: str, kind: str, payload: dict) -> None:
    kb = _kb()
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', "
            "claim_lock = NULL, claim_expires = NULL, worker_pid = NULL WHERE id = ? "
            "AND status NOT IN ('done', 'archived')", (task_id,))
        kb._append_event(conn, task_id, kind, payload)
        kb._append_event(conn, task_id, "blocked", {"reason": question, "kind": "needs_input"})
        kb.add_comment(conn, task_id, "erika", comment)


def escalate_repeat(conn, subject_id: str, cause: str, lessons: list,
                    open_repairs: tuple = ()) -> None:
    """No new repair card: retire the failed one(s) and stop for Claude's board sweep."""
    kb = _kb()
    texts = []
    for i in lessons:
        r = conn.execute("SELECT lesson FROM task_lessons WHERE id = ?", (i,)).fetchone()
        texts.append(f"#{i}: {r['lesson'] if r else '(missing)'}")
    row = conn.execute("SELECT tenant FROM tasks WHERE id = ?", (subject_id,)).fetchone()
    what = "" if row["tenant"] else f" Failure: {' '.join(cause.split())[:200]}."
    question = (
        f"For Claude's board sweep: card {subject_id} failed the same way again after lesson "
        f"{', '.join(f'#{i}' for i in lessons)} was applied.{what} No new repair card was "
        "opened. Fix the cause a different way.")
    comment = (
        "Stopped for Claude's board sweep instead of opening another repair card.\n\n"
        f"Failure: {cause[:1500]}\n\nLesson applied:\n" + "\n".join(texts) +
        "\n\nWhat happened anyway: the same failure fingerprint "
        f"({fingerprint(cause)}) came back.")
    for rid in open_repairs:
        kb.unlink_tasks(conn, rid, subject_id)
        kb.archive_task(conn, rid)
    _ask_block(conn, subject_id, question, comment, "repeat_failure_escalated",
               {"lessons": lessons, "fingerprint": fingerprint(cause)})


# -- 2: tick limit -----------------------------------------------------------

def _last_progress(conn, task_id: str) -> int:
    """Newest real event on the card or on anything it waits for."""
    ids = [task_id] + [r["parent_id"] for r in conn.execute(
        "SELECT parent_id FROM task_links WHERE child_id = ?", (task_id,))]
    return int(conn.execute(
        f"SELECT COALESCE(MAX(id), 0) FROM task_events WHERE task_id IN ({','.join('?' * len(ids))}) "
        f"AND kind NOT IN ({','.join('?' * len(_NOT_PROGRESS))})",
        (*ids, *_NOT_PROGRESS),
    ).fetchone()[0])


def ticking_suppressed(conn, task_id: str) -> bool:
    """True once the card was escalated and nothing real has happened since."""
    row = conn.execute(
        "SELECT MAX(id) AS i FROM task_events WHERE task_id = ? AND kind = 'tick_limit_reached'",
        (task_id,)).fetchone()
    if row["i"] is None:
        return False
    # The escalation writes its own block and comment events right after the marker.
    own = conn.execute(
        "SELECT payload FROM task_events WHERE id = ?", (row["i"],)).fetchone()
    return _last_progress(conn, task_id) <= int(_payload(own).get("through") or row["i"])


def enforce_tick_limit(conn, timer_id: str, task_id: str) -> bool:
    """After a tick: escalate when TICK_LIMIT ticks passed with no progress."""
    kb = _kb()
    since = _last_progress(conn, task_id)
    n = sum(1 for ev in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'observation_tick' "
        "AND id > ?", (task_id, since)) if _payload(ev).get("timer_id") == timer_id)
    if n < TICK_LIMIT:
        return False
    row = conn.execute("SELECT status, block_kind, terminal_disposition FROM tasks WHERE id = ?",
                       (task_id,)).fetchone()
    if row is None or row["status"] in ("done", "archived", "running"):
        return False
    already_asked = bool(row["terminal_disposition"]) or (
        row["status"] == "blocked" and row["block_kind"] in ("needs_input", "approval_required"))
    if not already_asked:
        _ask_block(
            conn, task_id,
            f"For Claude's board sweep: card {task_id} was rechecked {n} times with no change "
            "or progress, so checking stopped. Find out why nothing moved.",
            f"Stopped ticking after {n} rechecks with no state change or progress. "
            "Marked needs-input for Claude's board sweep.",
            "tick_limit_escalated", {"ticks": n})
    # History is append-only, so the marker is written once, after the ask.
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, "tick_limit_reached", {
            "ticks": n, "timer_id": timer_id, "through": _last_progress(conn, task_id)})
    return True
