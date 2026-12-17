"""kanban_block waiting_on: the parent link lands in the block transaction."""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_auto_repair as base

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

kanban_home = base.kanban_home


def _running(conn, title="child"):
    tid = kb.create_task(conn, title=title, assignee="worker")
    conn.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
    conn.commit()
    return tid


def test_running_card_blocks_with_open_parent_link(kanban_home):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = _running(conn)
        with pytest.raises(ValueError, match="already running"):
            kb.link_tasks(conn, parent, child)
        assert kb.block_task(conn, child, reason="wait", kind="dependency",
                             waiting_on=[parent])
        row = conn.execute("SELECT status, block_kind FROM tasks WHERE id=?",
                           (child,)).fetchone()
        assert row["block_kind"] == "dependency" and row["status"] == "todo"
        assert conn.execute(
            "SELECT 1 FROM task_links WHERE parent_id=? AND child_id=?",
            (parent, child)).fetchone()
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
        conn.commit()
        kb.recompute_ready(conn)
        assert conn.execute("SELECT status FROM tasks WHERE id=?",
                            (child,)).fetchone()["status"] == "ready"


def test_bad_waiting_on_blocks_nothing(kanban_home):
    with kb.connect_closing() as conn:
        child = _running(conn)
        with pytest.raises(ValueError, match="unknown"):
            kb.block_task(conn, child, reason="x", kind="dependency",
                          waiting_on=["t_nope"])
        with pytest.raises(ValueError, match="itself"):
            kb.block_task(conn, child, reason="x", kind="dependency",
                          waiting_on=[child])
        with pytest.raises(ValueError, match="requires kind"):
            kb.block_task(conn, child, reason="x", kind="needs_input",
                          waiting_on=[child])
        assert conn.execute("SELECT status FROM tasks WHERE id=?",
                            (child,)).fetchone()["status"] == "running"


def test_done_parent_still_rekinds_needs_input(kanban_home):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
        conn.commit()
        child = _running(conn)
        kb.block_task(conn, child, reason="x", kind="dependency", waiting_on=[parent])
        assert conn.execute("SELECT block_kind FROM tasks WHERE id=?",
                            (child,)).fetchone()["block_kind"] == "needs_input"
