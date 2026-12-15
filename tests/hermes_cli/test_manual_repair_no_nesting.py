"""Christopher 2026-12-15: a hand-made repair card never gets a repair of its own.

Erika can make "Repair: X" cards by hand (created_by=erika, linked to X by a
repairs relation). The nesting guard only checked created_by == auto-repair,
so when such a card failed verification twice the system opened
"Repair: Repair: X" (t_4f5f8f80 on the Orion redirect-header work).
"""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_auto_repair as base

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

kanban_home = base.kanban_home


def _repairs_of(conn, task_id):
    return [
        r["from_task_id"] for r in conn.execute(
            "SELECT from_task_id FROM task_relations WHERE to_task_id = ? AND relation = ?",
            (task_id, kb.RELATION_REPAIRS),
        ).fetchall()
    ]


def test_manual_repair_failing_gets_no_repair_child(kanban_home):
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="Orion redirect headers", assignee="worker", created_by="erika")
        manual = kb.create_task(conn, title="Repair: Orion redirect headers", assignee="worker", created_by="erika")
        kb.add_task_relation(conn, manual, root, kb.RELATION_REPAIRS)
        kb._start_verifier_fail_repair(conn, manual, "verifier: NO-GO")
        titles = [r["title"] for r in conn.execute("SELECT title FROM tasks").fetchall()]
        assert not any(t.startswith("Repair: Repair:") for t in titles), titles
        assert _repairs_of(conn, manual) == []


def test_ordinary_card_still_gets_its_one_repair(kanban_home):
    with kb.connect_closing() as conn:
        root = kb.create_task(conn, title="plain work", assignee="worker", created_by="erika")
        rid = kb._start_verifier_fail_repair(conn, root, "verifier: NO-GO")
        assert rid is not None
        assert _repairs_of(conn, root) == [rid]
