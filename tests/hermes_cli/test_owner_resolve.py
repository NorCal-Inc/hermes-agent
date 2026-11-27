"""Christopher 2026-11-26: owner says resolved -> the card closes."""

from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import test_kanban_auto_repair as base

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

kanban_home = base.kanban_home
CLEAN: dict = {}


def test_owner_resolve_closes_card_and_its_machinery(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="sign in to Google", assignee="worker")
        rep = kb._open_auto_repair(conn, tid, cause="boom", trigger="breaker_trip")
        assert rep is not None
        ok, err = kb.owner_resolve(conn, tid, confirmed_by="Christopher",
                                   note="I signed in, it's done", env=CLEAN)
        assert ok, err
        row = kb.get_task(conn, tid)
        assert row.status == "archived"
        assert row.terminal_disposition == kb.DISPOSITION_OWNER_RESOLVED
        assert "I signed in" in (row.disposition_reason or "")
        assert kb.get_task(conn, rep).status == "archived"
        assert len(base._events(conn, tid, kb.OWNER_RESOLVED_EVENT)) == 1
        # Automation cannot bring it back.
        assert not kb.unblock_task(conn, tid)
        assert kb._open_auto_repair(conn, tid, cause="x", trigger="breaker_trip") is None


def test_owner_resolve_frees_dead_stop(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="subject", assignee="worker")
        assert kb.dead_stop(conn, tid, reason="repair failed")
        ok, err = kb.owner_resolve(conn, tid, confirmed_by="Christopher",
                                   note="fixed it by hand", env=CLEAN)
        assert ok, err
        assert kb.get_task(conn, tid).terminal_disposition == kb.DISPOSITION_OWNER_RESOLVED


@pytest.mark.parametrize("kw,needle", [
    ({"confirmed_by": "", "note": "done"}, "confirmed_by"),
    ({"confirmed_by": "Christopher", "note": " "}, "note"),
])
def test_owner_resolve_requires_who_and_words(kanban_home, kw, needle):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="worker")
        ok, err = kb.owner_resolve(conn, tid, env=CLEAN, **kw)
        assert not ok and needle in err
        assert kb.get_task(conn, tid).status != "archived"


def test_worker_cannot_owner_resolve(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="worker")
        marker = next(iter(kb._GOVERNED_RUN_ENV_MARKERS))
        ok, err = kb.owner_resolve(conn, tid, confirmed_by="Christopher",
                                   note="done", env={marker: tid})
        assert not ok and "automation" in err
        assert kb.get_task(conn, tid).status != "archived"
