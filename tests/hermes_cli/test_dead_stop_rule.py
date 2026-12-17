"""Christopher 2026-11-26 dead-stop rule.

"when a verifier fails, we send it back to you, when you fail it stops
dead.. no more tries and no more cards."

* first verifier FAIL -> one Claude repair (no worker rework round)
* that repair failing (repair_gate_red / verification_failed again) ->
  subject dead-stopped: blocked needs_input, disposition dead_stop, no new
  repair / verifier / diagnosis card, open machinery archived
* only release_dead_stop() puts it back, with one fresh repair
"""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_auto_repair as base

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

kanban_home = base.kanban_home


def _subject(conn):
    tid = kb.create_task(conn, title="subject work", assignee="worker")
    return tid


def _open_cards(conn):
    return {
        r["id"] for r in conn.execute(
            "SELECT id FROM tasks WHERE status NOT IN ('done','archived')"
        ).fetchall()
    }


def test_first_repair_then_second_failure_dead_stops(kanban_home):
    with kb.connect_closing() as conn:
        tid = _subject(conn)
        first = kb._open_auto_repair(
            conn, tid, cause="boom", trigger="verification_failed",
        )
        assert first is not None
        # Repair finished; a verifier on it is open.
        v = kb.create_task(conn, title=f"Independent verification: {first}",
                           assignee="codex", parents=[first])
        # Repair's work fails again.
        out = kb._open_auto_repair(
            conn, tid, cause="still boom", trigger="repair_gate_red",
            exclude=(first,),
        )
        assert out is None
        row = kb.get_task(conn, tid)
        assert row.status == "blocked"
        assert kb.is_dead_stopped(conn, tid)
        assert "DEAD STOP" in (row.result or "")
        assert kb.get_task(conn, first).status == "archived"
        assert kb.get_task(conn, v).status == "archived"
        assert _open_cards(conn) == {tid}
        assert len(base._events(conn, tid, "dead_stop")) == 1
        assert len(base._events(conn, tid, "repair_started")) == 1


def test_dead_stopped_card_gets_no_more_cards(kanban_home):
    with kb.connect_closing() as conn:
        tid = _subject(conn)
        first = kb._open_auto_repair(conn, tid, cause="a", trigger="verification_failed")
        kb._open_auto_repair(conn, tid, cause="b", trigger="verification_failed",
                             exclude=(first,))
        before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        for trig in ("verification_failed", "repair_gate_red", "breaker_trip"):
            assert kb._open_auto_repair(conn, tid, cause="c", trigger=trig) is None
        kb.dead_stop(conn, tid, reason="again")
        after = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        assert after == before
        assert len(base._events(conn, tid, "dead_stop")) == 1


def test_release_gives_exactly_one_more_repair(kanban_home):
    with kb.connect_closing() as conn:
        tid = _subject(conn)
        first = kb._open_auto_repair(conn, tid, cause="a", trigger="verification_failed")
        kb._open_auto_repair(conn, tid, cause="b", trigger="verification_failed",
                             exclude=(first,))
        assert kb.is_dead_stopped(conn, tid)
        # Release events sort by created_at seconds; step past the old repairs.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET created_at = created_at - 10 WHERE id = ?",
                         (first,))
        assert kb.release_dead_stop(conn, tid, by="christopher")
        assert not kb.is_dead_stopped(conn, tid)
        again = kb._open_auto_repair(conn, tid, cause="c", trigger="verification_failed")
        assert again is not None and again != first
        assert kb._open_auto_repair(conn, tid, cause="d", trigger="repair_gate_red",
                                    exclude=(again,)) is None
        assert kb.is_dead_stopped(conn, tid)


def test_release_refuses_card_that_is_not_dead_stopped(kanban_home):
    with kb.connect_closing() as conn:
        tid = _subject(conn)
        assert kb.release_dead_stop(conn, tid, by="christopher") is False


def test_dead_stop_is_irreversible_to_automation():
    assert kb.DISPOSITION_DEAD_STOP in kb.IRREVERSIBLE_DISPOSITIONS
    assert kb.DISPOSITION_DEAD_STOP in kb.VALID_TERMINAL_DISPOSITIONS


def test_release_does_not_lift_the_five_attempt_cap(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "repair_attempt_cap", lambda: 1)
    with kb.connect_closing() as conn:
        tid = _subject(conn)
        first = kb._open_auto_repair(conn, tid, cause="a", trigger="verification_failed")
        kb._open_auto_repair(conn, tid, cause="b", trigger="verification_failed",
                             exclude=(first,))
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET created_at = created_at - 10 WHERE id = ?",
                         (first,))
        assert kb.release_dead_stop(conn, tid, by="christopher")
        assert kb._open_auto_repair(conn, tid, cause="c", trigger="verification_failed") is None
        assert kb._repair_ids_for_subject(conn, tid) == [first]
        assert base._events(conn, tid, "repair_deferred_pending_recurrence")


def test_repair_card_never_gets_its_own_repair(kanban_home):
    """Christopher 2026-12-17: repair-of-repair is refused on every trigger;
    the repair card is parked and the root incident is told."""
    with kb.connect_closing() as conn:
        tid = _subject(conn)
        first = kb._open_auto_repair(conn, tid, cause="a", trigger="verification_failed")
        assert first is not None
        before = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        out = kb._open_auto_repair(
            conn, first, cause="repair itself broke", trigger="stalled",
        )
        assert out is None
        assert conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] <= before
        assert kb.is_dead_stopped(conn, first) or kb.get_task(conn, first).status == "archived"
        assert base._events(conn, first, "repair_of_repair_refused")
        assert kb._repair_ids_for_subject(conn, first) == []
