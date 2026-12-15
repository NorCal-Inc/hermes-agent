"""Tenant isolation fixes F2, F4 and F5 from RCA t_4bf05f6d (INC-2026-12-02-PROP).

F2: auto-repair cards inherit the subject's tenant instead of being tenantless.
F4: build_worker_context sections only render records owned by the same tenant
    (NULL matches NULL, so shared-lane behaviour is unchanged).
F5: lessons_for_error with tenant=None only searches global/shared-lane rules,
    and _matching_past_rules embeds only the subject tenant's rules in repairs.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_context as kbctx

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")


@pytest.fixture
def conn(tmp_path: Path):
    db = kb.connect(tmp_path / "kanban.db")
    try:
        yield db
    finally:
        db.close()


def _add_run(conn, task_id: str, profile: str, summary: str, *, ended_at: int | None = None):
    now = int(time.time())
    ended = ended_at if ended_at is not None else now
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, "
            "ended_at, outcome, summary) VALUES (?, ?, 'done', ?, ?, 'completed', ?)",
            (task_id, profile, now - 10, ended, summary),
        )
        return int(cur.lastrowid)


def _add_lesson_row(conn, text: str, *, tenant, scope: str, signature: str | None = None):
    now = int(time.time())
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO task_lessons (source_task_id, tenant, scope, applicability, "
            "lesson, error_signature, created_by, created_at, active, state) "
            "VALUES (?, ?, ?, 'all', ?, ?, 'tester', ?, 1, ?)",
            ("t_src", tenant, scope, text, signature, now, kb.LESSON_STATE_ACTIVE),
        )
        return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# F2 — auto-repair cards stay in the subject's tenant
# ---------------------------------------------------------------------------

class TestF2AutoRepairTenant:
    def test_repair_of_tenant_subject_inherits_tenant(self, conn):
        subject = kb.create_task(
            conn, title="Orion failing card", assignee="default", tenant="orion",
        )
        repair_id = kb._open_auto_repair(
            conn, subject, cause="boom: subprocess exited 1", trigger="t",
        )
        assert repair_id is not None
        assert kb.get_task(conn, repair_id).tenant == "orion"

    def test_repair_of_shared_subject_stays_shared(self, conn):
        subject = kb.create_task(conn, title="Shared failing card", assignee="default")
        repair_id = kb._open_auto_repair(
            conn, subject, cause="boom: subprocess exited 1", trigger="t",
        )
        assert repair_id is not None
        assert kb.get_task(conn, repair_id).tenant is None


# ---------------------------------------------------------------------------
# F4 — worker-context sections are tenant-filtered (NULL matches NULL)
# ---------------------------------------------------------------------------

class TestF4WorkerContextTenantFilter:
    def test_role_history_hides_other_tenant_runs_and_keeps_shared(self, conn):
        orion_card = kb.create_task(
            conn, title="Orion work", assignee="default", tenant="orion",
        )
        _add_run(conn, orion_card, "default", "ORION-LEAK-SUMMARY", ended_at=2000)
        shared_card = kb.create_task(conn, title="Shared work", assignee="default")
        _add_run(conn, shared_card, "default", "SHARED-VISIBLE-SUMMARY", ended_at=1000)
        current_shared = kb.create_task(conn, title="Current shared", assignee="default")

        ctx = kb.build_worker_context(conn, current_shared)
        assert "ORION-LEAK-SUMMARY" not in ctx
        assert "SHARED-VISIBLE-SUMMARY" in ctx

        current_orion = kb.create_task(
            conn, title="Current Orion", assignee="default", tenant="orion",
        )
        ctx_orion = kb.build_worker_context(conn, current_orion)
        assert "ORION-LEAK-SUMMARY" in ctx_orion
        assert "SHARED-VISIBLE-SUMMARY" not in ctx_orion

    def test_parent_results_skip_other_tenant_parents(self, conn):
        orion_parent = kb.create_task(
            conn, title="Orion parent", assignee="default", tenant="orion",
        )
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='done', result=? WHERE id=?",
                ("ORION-PARENT-SECRET", orion_parent),
            )
        glass_parent = kb.create_task(
            conn, title="Glass parent", assignee="default", tenant="glass-pepper",
        )
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='done', result=? WHERE id=?",
                ("GLASS-PARENT-VISIBLE", glass_parent),
            )
        child = kb.create_task(
            conn, title="Child card", assignee="default", tenant="glass-pepper",
            parents=[orion_parent, glass_parent],
        )
        ctx = kb.build_worker_context(conn, child)
        assert "GLASS-PARENT-VISIBLE" in ctx
        assert "ORION-PARENT-SECRET" not in ctx

    def test_attachments_comments_and_prior_attempts_are_filtered(self, conn, tmp_path):
        orion_card = kb.create_task(
            conn, title="Orion card", assignee="default", tenant="orion",
        )
        glass_card = kb.create_task(
            conn, title="Glass card", assignee="default", tenant="glass-pepper",
        )
        kb.add_comment(conn, orion_card, "worker", "ORION-COMMENT")
        kb.add_comment(conn, glass_card, "worker", "GLASS-COMMENT")
        orion_file = tmp_path / "orion.txt"
        orion_file.write_text("x")
        glass_file = tmp_path / "glass.txt"
        glass_file.write_text("x")
        kb.add_attachment(
            conn, orion_card, filename="orion.txt",
            stored_path=str(orion_file), size=1,
        )
        kb.add_attachment(
            conn, glass_card, filename="glass.txt",
            stored_path=str(glass_file), size=1,
        )
        _add_run(conn, glass_card, "default", "GLASS-ATTEMPT-SUMMARY")

        now = int(time.time())
        lines: list[str] = []
        kbctx._ctx_comments(
            lines, conn, kb.list_comments(conn, orion_card)
            + kb.list_comments(conn, glass_card), now, tenant="orion",
        )
        text = "\n".join(lines)
        assert "ORION-COMMENT" in text and "GLASS-COMMENT" not in text

        lines = []
        kbctx._ctx_attachments(
            lines, kb.list_attachments(conn, orion_card)
            + kb.list_attachments(conn, glass_card), conn, tenant="orion",
        )
        text = "\n".join(lines)
        assert "orion.txt" in text and "glass.txt" not in text

        lines = []
        kbctx._ctx_prior_attempts(lines, conn, glass_card, now, tenant="orion")
        assert "GLASS-ATTEMPT-SUMMARY" not in "\n".join(lines)

        lines = []
        kbctx._ctx_prior_attempts(lines, conn, glass_card, now, tenant="glass-pepper")
        assert "GLASS-ATTEMPT-SUMMARY" in "\n".join(lines)


# ---------------------------------------------------------------------------
# F5 — lessons_for_error / repair bodies do not cross tenants
# ---------------------------------------------------------------------------

_ERR = "widget pipeline exploded"
_RULE_GLOBAL = (
    "When the global pipeline fails on widget, do restart the worker, "
    "because stale state blocks retries."
)
_RULE_ORION = (
    "When the orion pipeline fails on widget, do restart the orion worker, "
    "because stale state blocks retries."
)


class TestF5LessonsTenantFilter:
    def test_untenanted_caller_does_not_see_company_lesson(self, conn):
        src_shared = kb.create_task(conn, title="shared src", assignee="default")
        src_orion = kb.create_task(
            conn, title="orion src", assignee="default", tenant="orion",
        )
        global_lesson = kb.record_error_lesson(
            conn, error_text=_ERR, lesson=_RULE_GLOBAL,
            source_task_id=src_shared, tenant=None,
        )
        orion_lesson = kb.record_error_lesson(
            conn, error_text=_ERR, lesson=_RULE_ORION,
            source_task_id=src_orion, tenant="orion",
        )

        none_hits = {h["id"] for h in kb.lessons_for_error(conn, _ERR)}
        assert global_lesson["id"] in none_hits
        assert orion_lesson["id"] not in none_hits

        orion_hits = {
            h["id"] for h in kb.lessons_for_error(conn, _ERR, tenant="orion")
        }
        assert {global_lesson["id"], orion_lesson["id"]} <= orion_hits

    def test_overlap_fallback_is_also_tenant_filtered(self, conn):
        global_id = _add_lesson_row(
            conn, "widget pipeline exploded restart global worker safely",
            tenant=None, scope=kb.LESSON_SCOPE_GLOBAL,
        )
        orion_id = _add_lesson_row(
            conn, "widget pipeline exploded restart orion worker safely",
            tenant="orion", scope=kb.LESSON_SCOPE_TENANT,
        )
        hits = {h["id"] for h in kb.lessons_for_error(conn, "widget pipeline exploded")}
        assert global_id in hits
        assert orion_id not in hits

    def test_repair_body_embeds_only_same_tenant_rules(self, conn):
        src_glass = kb.create_task(
            conn, title="glass src", assignee="default", tenant="glass-pepper",
        )
        src_orion = kb.create_task(
            conn, title="orion src", assignee="default", tenant="orion",
        )
        foreign_rule = (
            "When plasmaprobe desyncs, do reset the foreign gateway, "
            "because FOREIGN-SENTINEL stale sockets block recovery."
        )
        own_rule = (
            "When plasmaprobe desyncs, do reset the orion gateway, "
            "because OWN-SENTINEL stale sockets block recovery."
        )
        kb.record_error_lesson(
            conn, error_text="plasmaprobe desync", lesson=foreign_rule,
            source_task_id=src_glass, tenant="glass-pepper",
        )
        kb.record_error_lesson(
            conn, error_text="plasmaprobe desync", lesson=own_rule,
            source_task_id=src_orion, tenant="orion",
        )
        subject = kb.create_task(
            conn, title="Orion subject", assignee="default", tenant="orion",
        )
        repair_id = kb._open_auto_repair(
            conn, subject, cause="plasmaprobe desync", trigger="t",
        )
        assert repair_id is not None
        body = kb.get_task(conn, repair_id).body or ""
        assert "OWN-SENTINEL" in body
        assert "FOREIGN-SENTINEL" not in body
