"""A released dead stop must re-arm the repair's validation-loop recheck (t_b3296340)."""
from hermes_cli import kanban_db as kb

from tests.hermes_cli.test_kanban_auto_repair import kanban_home


def _make_repair(conn):
    subject = kb.create_task(conn, title="subject", assignee="default")
    repair = kb._open_auto_repair(conn, subject, cause="boom", trigger="dispatcher")
    assert repair
    return subject, repair


def _observing(conn, tid):
    return conn.execute(
        "SELECT COUNT(*) FROM observation_timers WHERE task_id=? AND kind=? AND state=?",
        (tid, kb.VALIDATION_LOOP_TIMER_KIND, kb.OBSERVATION_STATE_OBSERVING),
    ).fetchone()[0]


def test_release_rearms_validation_loop(kanban_home):
    conn = kb.connect()
    _, repair = _make_repair(conn)
    assert _observing(conn, repair) == 1
    kb.dead_stop(conn, repair, reason="verifier failed", trigger="verification_failed")
    kb.clear_resolved_validation_loop_rechecks(conn)
    assert _observing(conn, repair) == 0
    assert kb.release_dead_stop(conn, repair, by="Christopher") is not None
    assert _observing(conn, repair) == 1
    ok, why = kb.validation_loop_entry_valid(conn, repair)
    assert ok, why
