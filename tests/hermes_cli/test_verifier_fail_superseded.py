"""A FAIL answered by a later verifier must not defer that verifier's PASS (t_6917396a)."""
from hermes_cli import kanban_db as kb

from tests.hermes_cli.test_kanban_self_review_recovery import (
    _subject_awaiting_verification,
    kanban_home,
)

FAIL_REASON = "returned FAIL in the current phase"


def _new_verifier(conn, subject):
    vid = kb.create_task(
        conn, title=f"Independent verification: {subject} (re-check)",
        assignee="default", executor_lane=kb.DEFAULT_INDEPENDENT_VERIFIER_LANE,
        parents=[subject], gauntlet=True,
    )
    kb.add_task_relation(conn, vid, subject, kb.RELATION_VERIFIES, created_by="test")
    with kb.write_txn(conn):
        kb._append_event(conn, subject, "independent_verifier_child_created",
                         {"verifier_task": vid, "lane": kb.DEFAULT_INDEPENDENT_VERIFIER_LANE})
    return vid


def _fail(conn, subject, vid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done', result=? WHERE id=?",
                     ("VERDICT: FAIL\nnot met", vid))
        kb._append_event(conn, subject, "verifier_verdict_returned",
                         {"verifier_task": vid, "verdict": "FAIL"})


def test_fail_before_later_verifier_opened_does_not_block(kanban_home):
    with kb.connect_closing() as conn:
        subject = _subject_awaiting_verification(conn)
        first = kb._open_verifier_child(conn, subject)
        _fail(conn, subject, first)
        later = _new_verifier(conn, subject)
        assert kb._verifier_children_block_finalize(
            conn, subject, exclude_verifier_id=later) is None


def test_sibling_fail_after_later_verifier_opened_still_blocks(kanban_home):
    with kb.connect_closing() as conn:
        subject = _subject_awaiting_verification(conn)
        first = kb._open_verifier_child(conn, subject)
        later = _new_verifier(conn, subject)
        _fail(conn, subject, first)
        reason = kb._verifier_children_block_finalize(
            conn, subject, exclude_verifier_id=later)
        assert reason is not None and FAIL_REASON in reason


_ = kanban_home
