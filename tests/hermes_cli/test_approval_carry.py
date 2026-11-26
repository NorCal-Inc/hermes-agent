"""Christopher 2026-11-26: approval carries from parent to child."""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_auto_repair as base

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

kanban_home = base.kanban_home


def _ask(conn, tid):
    assert kb.block_task(conn, tid, reason="may I?", kind="approval_required")


def _row(conn, tid):
    return kb.get_task(conn, tid)


def test_decision_carries_down_to_waiting_children(kanban_home):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="deploy change", assignee="worker")
        named = kb.create_task(conn, title=f"handoff for {parent}", assignee="worker")
        stranger = kb.create_task(conn, title="unrelated", assignee="worker")
        _ask(conn, parent)
        _ask(conn, named)
        _ask(conn, stranger)
        assert kb.resolve_task_approval(conn, parent, decision="approve")
        assert _row(conn, parent).status != "blocked"
        assert _row(conn, named).status != "blocked"
        assert len(base._events(conn, named, kb.APPROVAL_CARRIED_EVENT)) == 1
        assert _row(conn, stranger).status == "blocked"


def test_child_asking_after_approval_inherits_it_once(kanban_home):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="deploy change", assignee="worker")
        _ask(conn, parent)
        assert kb.resolve_task_approval(conn, parent, decision="approve")
        child = kb.create_task(conn, title=f"do it for {parent}", assignee="worker")
        _ask(conn, child)
        assert _row(conn, child).status != "blocked"
        assert base._events(conn, child, "approval_granted")
        # Asking a second time is a new question: it waits for Christopher
        # (the repeat-block router may park it in triage instead of blocked).
        _ask(conn, child)
        assert _row(conn, child).status in ("blocked", "triage")
        assert len(base._events(conn, child, "approval_granted")) == 1
        assert len(base._events(conn, child, kb.APPROVAL_CARRIED_EVENT)) == 1


def test_denial_carries_and_stays_blocked(kanban_home):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="deploy change", assignee="worker")
        child = kb.create_task(conn, title=f"do it for {parent}", assignee="worker")
        _ask(conn, parent)
        _ask(conn, child)
        assert kb.resolve_task_approval(conn, parent, decision="deny")
        c = _row(conn, child)
        assert c.status == "blocked" and c.block_kind == "needs_input"
        assert base._events(conn, child, "approval_denied")


def test_approval_does_not_carry_up(kanban_home):
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="deploy change", assignee="worker")
        child = kb.create_task(conn, title=f"do it for {parent}", assignee="worker")
        _ask(conn, parent)
        _ask(conn, child)
        assert kb.resolve_task_approval(conn, child, decision="approve")
        assert _row(conn, parent).status == "blocked"
