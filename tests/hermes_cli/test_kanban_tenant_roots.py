"""F6 — per-tenant workspace and attachment roots (INC-2026-12-02-PROP).

Company-scoped cards must not share a filesystem root with other companies or
with the shared lane. The design keeps both roots as strict descendants of the
existing board roots (``<board>/workspaces/tenants/<seg>/<task_id>`` and
``<board>/attachments/tenants/<seg>/<task_id>``) so every containment check —
managed-scratch detection, dashboard download's ``relative_to(attachments_root)``
guard, sandbox mounts — keeps working with no data migration: existing cards
already carry their absolute ``workspace_path`` / ``stored_path`` in the DB and
stay where they are.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import profiles

LANES = {"orion_lead": "orion", "logos_lead": "logos"}


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK",
                "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK",
                "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    return home


@pytest.fixture(autouse=True)
def lanes(monkeypatch):
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)
    monkeypatch.setattr(
        profiles, "profile_company",
        lambda name: profiles.SHARED_LANE if name == "default" else LANES.get(name),
    )


class TestRootResolution:
    def test_shared_and_tenantless_keep_legacy_roots(self, kanban_home):
        assert kb.tenant_workspaces_root(None) == kb.workspaces_root()
        assert kb.tenant_workspaces_root("shared") == kb.workspaces_root()
        assert kb.tenant_workspaces_root("  ") == kb.workspaces_root()
        assert kb.tenant_attachments_root(None) == kb.attachments_root()
        assert kb.tenant_attachments_root("SHARED") == kb.attachments_root()

    def test_company_lane_gets_deterministic_isolated_segment(self, kanban_home):
        orion = kb.tenant_workspaces_root("orion")
        logos = kb.tenant_workspaces_root("logos")
        assert orion != logos
        assert orion != kb.workspaces_root()
        assert orion == kb.tenant_workspaces_root("Orion ")  # canonical, stable
        assert orion.parent.name == "tenants"
        assert orion.parent.parent == kb.workspaces_root()
        # Strict descendants: containment checks keep holding.
        assert orion.resolve().is_relative_to(kb.workspaces_root().resolve())
        seg = orion.name
        assert "/" not in seg and ".." not in seg
        assert kb.tenant_attachments_root("orion").parent.parent == kb.attachments_root()

    def test_lanes_sanitizing_to_same_slug_stay_separate(self, kanban_home):
        a = kb.tenant_workspaces_root("a/b")
        b = kb.tenant_workspaces_root("a_b")
        assert a != b
        assert ".." not in a.name and "/" not in a.name

    def test_task_attachments_dir_tenant_scope(self, kanban_home):
        legacy = kb.task_attachments_dir("t_x")
        scoped = kb.task_attachments_dir("t_x", tenant="orion")
        assert legacy == kb.attachments_root() / "t_x"
        assert scoped == kb.tenant_attachments_root("orion") / "t_x"
        assert scoped != legacy


class TestWorkspaceIsolation:
    def test_resolve_workspace_lands_company_card_under_tenant_root(self, kanban_home):
        with kb.connect_closing() as conn:
            orion_id = kb.create_task(conn, title="o", assignee="orion_lead", tenant="orion")
            logos_id = kb.create_task(conn, title="l", assignee="logos_lead", tenant="logos")
            shared_id = kb.create_task(conn, title="s", assignee="default")
            o = kb.resolve_workspace(kb.get_task(conn, orion_id))
            l = kb.resolve_workspace(kb.get_task(conn, logos_id))
            s = kb.resolve_workspace(kb.get_task(conn, shared_id))
        assert o == kb.tenant_workspaces_root("orion") / orion_id
        assert l == kb.tenant_workspaces_root("logos") / logos_id
        assert s == kb.workspaces_root() / shared_id
        assert len({o, l, s}) == 3
        assert o.is_dir() and l.is_dir() and s.is_dir()
        # All still under the managed board root.
        for p in (o, l, s):
            assert p.resolve().is_relative_to(kb.workspaces_root().resolve())


class TestAttachmentsIsolation:
    def test_store_attachment_bytes_tenant_scoped(self, kanban_home):
        with kb.connect_closing() as conn:
            orion_id = kb.create_task(conn, title="o", assignee="orion_lead", tenant="orion")
            shared_id = kb.create_task(conn, title="s", assignee="default")
            a1 = kb.store_attachment_bytes(conn, orion_id, "e.txt", b"orion", uploaded_by="t")
            a2 = kb.store_attachment_bytes(conn, shared_id, "e.txt", b"shared", uploaded_by="t")
            att1 = kb.get_attachment(conn, a1)
            att2 = kb.get_attachment(conn, a2)
            dir_for_orion = kb.task_attachments_dir_for(conn, orion_id)
        p1, p2 = Path(att1.stored_path), Path(att2.stored_path)
        assert p1.is_file() and p2.is_file()
        assert p1.parent == kb.tenant_attachments_root("orion") / orion_id
        assert p2.parent == kb.attachments_root() / shared_id
        # The dashboard download guard uses relative_to(attachments_root()).
        for p in (p1, p2):
            assert p.resolve().is_relative_to(kb.attachments_root().resolve())
        assert dir_for_orion == p1.parent

    def test_task_attachments_dir_for_shared_card_is_legacy(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = kb.create_task(conn, title="s", assignee="default")
            assert kb.task_attachments_dir_for(conn, tid) == kb.attachments_root() / tid

    def test_two_company_cards_never_share_attachment_dir(self, kanban_home):
        with kb.connect_closing() as conn:
            o = kb.create_task(conn, title="o", assignee="orion_lead", tenant="orion")
            g = kb.create_task(conn, title="g", assignee="logos_lead", tenant="logos")
            assert kb.task_attachments_dir_for(conn, o) != kb.task_attachments_dir_for(conn, g)
