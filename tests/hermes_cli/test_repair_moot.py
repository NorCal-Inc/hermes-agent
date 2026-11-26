"""Christopher 2026-11-26: a repair whose subject is closed retires as moot."""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_auto_repair as base

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

kanban_home = base.kanban_home


@pytest.mark.parametrize("close", ["archive", "done"])
def test_repair_for_closed_subject_is_retired_not_parked(kanban_home, close):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="subject work", assignee="worker")
        rep = kb._open_auto_repair(conn, tid, cause="boom", trigger="breaker_trip")
        assert rep is not None
        if close == "archive":
            kb.archive_task(conn, tid)
        else:
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        assert kb.supersede_auto_repair(conn, rep, reason="gate red") == tid
        assert kb.get_task(conn, rep).status == "archived"
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before
        assert len(base._events(conn, rep, "repair_moot")) == 1
