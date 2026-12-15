"""Christopher 2026-12-15 (Orion t_151c2130): a repair that recorded a real
change released "one new independent verification", but no verifier card was
ever made. The one-verifier-per-change guard only counted a new review handoff
or a non-system comment as a change, never the repair itself, so the card sat
in review/pending with nothing running."""
import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli.test_kanban_auto_repair import (
    kanban_home, _subject_failed_twice,
)


@pytest.fixture(autouse=True)
def _advisory(monkeypatch):
    monkeypatch.setattr(kb, "objective_attempt_budget_enforced", lambda: False)
    monkeypatch.setattr(kb, "_reopen_failed_subject_in_place", lambda *a, **k: False)


def _make_like_live(conn, tid):
    """Move the last verifier's start after every existing event so that, as
    on t_151c2130, nothing after it counts as a change. Returns that time."""
    lanes = sorted(kb.INDEPENDENT_VERIFIER_LANES)
    marks = ",".join("?" * len(lanes))
    vid = conn.execute(
        "SELECT t.id FROM task_links l JOIN tasks t ON t.id = l.child_id "
        f"WHERE l.parent_id = ? AND t.executor_lane IN ({marks}) "
        "ORDER BY t.created_at DESC LIMIT 1",
        (tid, *lanes),
    ).fetchone()["id"]
    later = int(conn.execute("SELECT MAX(created_at) FROM task_events").fetchone()[0]) + 600
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (later, vid))
    return later


def test_unchanged_work_gets_no_second_verifier(kanban_home):
    with kb.connect_closing() as conn:
        tid = _subject_failed_twice(conn)
        _make_like_live(conn, tid)
        assert kb._verifier_already_ran_for_this_change(conn, tid)


def test_released_repair_counts_as_a_change(kanban_home):
    with kb.connect_closing() as conn:
        tid = _subject_failed_twice(conn)
        since = _make_like_live(conn, tid)
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO task_events (task_id, kind, payload, created_at) "
                "VALUES (?, 'verifier_released_after_repair', '{}', ?)",
                (tid, since + 60),
            )
        assert not kb._verifier_already_ran_for_this_change(conn, tid)
