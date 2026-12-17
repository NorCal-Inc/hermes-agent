"""Tests for the explicit claude-first recovery lane.

Covers:

1. DB layer: executor_lane / recovery_gate_cmd validation, persistence
   through create_task + from_row, and legacy-DB migration — proving the
   new field is backward-compatible (NULL/absent = unchanged behaviour).
2. Tool + CLI exposure: the new fields are reachable from task creation
   surfaces (kanban_create tool schema, `hermes kanban create` flags).
3. recovery_lane.run_claude_first_recovery: Claude runs before Codex, Codex
   only runs after a mechanical (never self-reported) gate failure, each
   gets exactly one bounded attempt, and both completion and escalation
   outcomes call the right kanban_db primitives.
4. cli.py source-order regression: the recovery-lane bypass in the
   dispatcher-spawned worker's single-query path must appear, and must
   appear strictly before the calls that build/run the normal Hermes
   agent/tool loop (_init_agent / run_conversation) — proving an explicit
   recovery task never reaches the Hermes worker loop.
5. Normal (non-recovery) tasks are unaffected: dependency promotion via
   complete_task's recompute_ready still works exactly as before.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import recovery_lane


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------


def test_recovery_lane_requires_gate_cmd(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="recovery_gate_cmd is required"):
            kb.create_task(
                conn, title="fix it", assignee="default",
                executor_lane=kb.EXECUTOR_LANE_CLAUDE_RECOVERY,
            )


def test_gate_cmd_requires_recovery_lane(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="only valid with"):
            kb.create_task(
                conn, title="fix it", assignee="default",
                recovery_gate_cmd="pytest -q",
            )


def test_invalid_executor_lane_rejected(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="executor_lane must be one of"):
            kb.create_task(
                conn, title="fix it", assignee="default",
                executor_lane="not_a_real_lane",
                recovery_gate_cmd="pytest -q",
            )


def test_executor_lane_persists_through_create_and_get(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="fix broken gate", assignee="default",
            executor_lane=kb.EXECUTOR_LANE_CLAUDE_RECOVERY,
            recovery_gate_cmd="pytest -q tests/test_gate.py",
        )
        task = kb.get_task(conn, tid)
    assert task.executor_lane == "claude_recovery"
    assert task.recovery_gate_cmd == "pytest -q tests/test_gate.py"


def test_direct_claude_lane_normalizes_to_default_carrier(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="audit skills", assignee="overall_manager",
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        task = kb.get_task(conn, tid)
    assert task.executor_lane == "claude"
    assert task.assignee == "default"
    assert task.recovery_gate_cmd is None


def test_assignee_claude_is_shorthand_for_direct_lane(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="audit skills", assignee="claude")
        task = kb.get_task(conn, tid)
    assert task.executor_lane == "claude"
    assert task.assignee == "default"


def test_assignee_atlas_is_shorthand_for_readonly_codex_verifier(kanban_home):
    with kb.connect() as conn:
        subject = kb.create_task(conn, title="implementation subject", assignee="default")
        tid = kb.create_task(
            conn, title="verify implementation", assignee="atlas", parents=[subject]
        )
        task = kb.get_task(conn, tid)
    assert task.executor_lane == "codex_verify"
    assert task.assignee == "default"
    assert task.recovery_gate_cmd is None


def test_explicit_codex_verify_lane_normalizes_to_default_carrier(kanban_home):
    with kb.connect() as conn:
        subject = kb.create_task(conn, title="implementation subject", assignee="default")
        tid = kb.create_task(
            conn, title="verify implementation", assignee="overall_manager",
            executor_lane=kb.EXECUTOR_LANE_CODEX_VERIFY, parents=[subject],
        )
        task = kb.get_task(conn, tid)
    assert task.executor_lane == "codex_verify"
    assert task.assignee == "default"


def test_recovery_gate_cmd_rejected_on_direct_claude_lane(kanban_home):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="only valid with"):
            kb.create_task(
                conn, title="audit skills", assignee="default",
                executor_lane=kb.EXECUTOR_LANE_CLAUDE,
                recovery_gate_cmd="pytest -q",
            )


def test_normal_task_defaults_executor_lane_none(kanban_home):
    """Backward compatibility: existing callers that never set the new
    fields get identical behaviour to before this change."""
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="ordinary task", assignee="default")
        task = kb.get_task(conn, tid)
    assert task.executor_lane is None
    assert task.recovery_gate_cmd is None


def test_legacy_db_migrates_executor_lane_columns(tmp_path, monkeypatch):
    """A tasks table created before this change must gain the new columns
    on init, with existing rows defaulting to the pre-existing behaviour."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    db_path = kb.kanban_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = sqlite3.connect(db_path)
    legacy.execute(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            assignee TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            priority INTEGER NOT NULL DEFAULT 0,
            created_by TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT,
            claim_lock TEXT,
            claim_expires INTEGER
        )
        """
    )
    legacy.execute(
        "INSERT INTO tasks (id, title, status, priority, created_at, workspace_kind) "
        "VALUES ('legacy1', 'old', 'ready', 0, 1, 'scratch')"
    )
    legacy.commit()
    legacy.close()

    kb.init_db()
    with kb.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert "executor_lane" in cols
        assert "recovery_gate_cmd" in cols
        task = kb.get_task(conn, "legacy1")
    assert task.executor_lane is None
    assert task.recovery_gate_cmd is None


def test_dispatcher_normalizes_legacy_atlas_ready_card(kanban_home, monkeypatch):
    from hermes_cli import profiles
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="legacy atlas verify", assignee="default", initial_status="running")
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET assignee='atlas', executor_lane=NULL, status='ready', claim_lock=NULL, claim_expires=NULL WHERE id=?",
                (tid,),
            )
        monkeypatch.setattr(profiles, "profile_exists", lambda name: name == "default")
        spawned=[]
        res = kb.dispatch_once(
            conn,
            spawn_fn=lambda task, workspace, **kw: spawned.append((task.id, task.assignee, task.executor_lane)) or 4242,
            max_spawn=1,
        )
        task = kb.get_task(conn, tid)
    assert task.assignee == "default"
    assert task.executor_lane == "codex_verify"
    assert res.spawned and res.spawned[0][0] == tid
    assert spawned and spawned[0][2] == "codex_verify"


# ---------------------------------------------------------------------------
# Creation surfaces (tool schema + CLI flags)
# ---------------------------------------------------------------------------


def test_kanban_create_tool_schema_exposes_executor_lane():
    from tools.kanban_tools import KANBAN_CREATE_SCHEMA

    props = KANBAN_CREATE_SCHEMA["parameters"]["properties"]
    assert "executor_lane" in props
    assert "claude" in props["executor_lane"]["enum"]
    assert "codex_verify" in props["executor_lane"]["enum"]
    assert "claude_recovery" in props["executor_lane"]["enum"]
    assert "recovery_gate_cmd" in props


def test_kanban_cli_create_parser_has_executor_lane_flags():
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="kanban_action")
    kc.build_parser(sub)

    args = parser.parse_args([
        "kanban", "create", "fix the gate",
        "--assignee", "default",
        "--executor-lane", "claude_recovery",
        "--recovery-gate-cmd", "pytest -q",
    ])
    assert args.executor_lane == "claude_recovery"
    assert args.recovery_gate_cmd == "pytest -q"


def test_kanban_cli_create_accepts_direct_claude_lane():
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="kanban_action")
    kc.build_parser(sub)

    args = parser.parse_args([
        "kanban", "create", "audit skills",
        "--assignee", "default",
        "--executor-lane", "claude",
    ])
    assert args.executor_lane == "claude"
    assert args.recovery_gate_cmd is None


def test_kanban_cli_create_accepts_codex_verify_lane():
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="kanban_action")
    kc.build_parser(sub)
    args = parser.parse_args([
        "kanban", "create", "verify it",
        "--assignee", "default",
        "--executor-lane", "codex_verify",
    ])
    assert args.executor_lane == "codex_verify"


def test_kanban_cli_create_defaults_executor_lane_none():
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="kanban_action")
    kc.build_parser(sub)

    args = parser.parse_args(["kanban", "create", "ordinary task", "--assignee", "default"])
    assert args.executor_lane is None
    assert args.recovery_gate_cmd is None


# ---------------------------------------------------------------------------
# Atlas / Codex read-only verifier lane
# ---------------------------------------------------------------------------


def test_codex_verify_task_does_not_recursively_require_gauntlet_review(kanban_home):
    # Retargeted for commit a43147e66e ("Reduce automatic Gauntlet verification
    # scope"), which removed parent->child gauntlet inheritance from create_task.
    # That removal is the fix for the verifier self-review loop recorded in vault
    # Business/Operations/2026-09-20-transport-aware-boot-hardening.md, section
    # "Round 5's routing, and a board defect": t_a1242c14 inherited
    # gauntlet_enforced=1 from its parent and gauntlet-enforcing a *verifier* card
    # is what produced the self-review loop on t_fd296c4a.
    #
    # The enforcement flag is therefore now set explicitly rather than inherited.
    # It is still set, deliberately: the assertion under test is that the
    # codex_verify lane is exempt from recursive review, and that claim is only
    # falsifiable while gauntlet_enforced is True. Dropping the flag instead of
    # re-sourcing it would make the final assertion pass vacuously.
    with kb.connect() as conn:
        subject = kb.create_task(
            conn, title="gauntlet subject", assignee="default", gauntlet=True
        )
        tid = kb.create_task(
            conn, title="independent verify", assignee="atlas",
            parents=[subject], gauntlet=True,
        )
        task = kb.get_task(conn, tid)
        assert task.executor_lane == kb.EXECUTOR_LANE_CODEX_VERIFY
        assert task.gauntlet_enforced is True
        assert kb.gauntlet_required(conn, tid) is False

        # Inheritance is gone: an ordinary child of the same governed parent is
        # not enforced. Pinned here so the precondition above cannot quietly
        # revert to being inherited rather than explicit.
        ordinary = kb.create_task(
            conn, title="implementation", assignee="default", parents=[subject]
        )
        assert kb.get_task(conn, ordinary).gauntlet_enforced is False


def test_codex_verify_launcher_writes_only_governed_scratch(monkeypatch):
    monkeypatch.setattr(recovery_lane.ex.shutil, "which", lambda name: f"/bin/{name}")
    argv = recovery_lane.ex.LAUNCHERS["codex.verify"].build({
        "prompt": "verify", "last_message_path": "/tmp/last.txt"
    })
    assert argv[0] == "/bin/codex"
    assert argv[1] == "exec"
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert "--skip-git-repo-check" in argv


def test_codex_verifier_runs_from_governed_scratch_for_external_target(monkeypatch, tmp_path):
    external = "/home/chris/hermes/repos/Logos-Covenant"
    task = _make_recovery_task(
        executor_lane=kb.EXECUTOR_LANE_CODEX_VERIFY,
        recovery_gate_cmd=None,
        body="Verify external repo read-only.",
        workspace_kind="dir",
        workspace_path=external,
    )
    conn = object(); calls=[]; complete_calls=[]
    scratch_root = tmp_path / "kanban-workspaces"
    monkeypatch.setattr(recovery_lane.kb, "connect", lambda: conn)
    monkeypatch.setattr(recovery_lane.kb, "get_task", lambda c, tid: task)
    monkeypatch.setattr(recovery_lane.kb, "workspaces_root", lambda: scratch_root)
    monkeypatch.setattr(recovery_lane, "_claim_codex_verifier_attempt", lambda c, tid, rid: True)
    monkeypatch.setattr(
        recovery_lane, "_invoke_codex_verifier",
        lambda prompt, cwd, timeout, *, task_id=None: calls.append((prompt,cwd)) or recovery_lane.AttemptResult(
            "codex", 0, "--- last message ---\nPASS\nATLAS_VERDICT: PASS", "",
            execution_id="x_verify", execution_status=recovery_lane.ex.STATUS_COMPLETED,
        ),
    )
    monkeypatch.setattr(recovery_lane.kb, "complete_task", lambda c, tid, **kw: complete_calls.append(kw) or True)
    monkeypatch.setattr(recovery_lane.kb, "block_task", lambda *a, **k: True)
    monkeypatch.setattr(recovery_lane.kb, "add_comment", lambda *a, **k: 1)
    assert recovery_lane.run_codex_verifier("t_recover") == 0
    assert calls
    prompt,cwd = calls[0]
    assert external in prompt
    assert cwd == str(scratch_root / "t_recover" / "atlas-verify")
    assert len(complete_calls) == 1


def test_codex_verifier_completes_readonly_task(monkeypatch, tmp_path):
    workspace = tmp_path / "verify-work"
    task = _make_recovery_task(
        executor_lane=kb.EXECUTOR_LANE_CODEX_VERIFY,
        recovery_gate_cmd=None,
        body="Verify the implementation read-only.",
        workspace_kind="scratch",
        workspace_path=str(workspace),
    )
    conn = object(); complete_calls=[]; block_calls=[]; comments=[]
    monkeypatch.setattr(recovery_lane.kb, "connect", lambda: conn)
    monkeypatch.setattr(recovery_lane.kb, "get_task", lambda c, tid: task)
    monkeypatch.setattr(recovery_lane.kb, "resolve_workspace", lambda t: workspace)
    monkeypatch.setattr(recovery_lane.kb, "set_workspace_path", lambda *a, **k: None)
    monkeypatch.setattr(recovery_lane, "_claim_codex_verifier_attempt", lambda c, tid, rid: True)
    monkeypatch.setattr(
        recovery_lane, "_invoke_codex_verifier",
        lambda prompt, cwd, timeout, *, task_id=None: recovery_lane.AttemptResult(
            "codex", 0, "trace\n--- last message ---\nPASS all checks; GO\nATLAS_VERDICT: PASS",
            "", execution_id="x_fake_codex_verify",
            execution_status=recovery_lane.ex.STATUS_COMPLETED,
        ),
    )
    monkeypatch.setattr(
        recovery_lane.kb, "complete_task",
        lambda c, tid, **kw: complete_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        recovery_lane.kb, "block_task",
        lambda c, tid, **kw: block_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        recovery_lane.kb, "add_comment",
        lambda c, tid, author, body: comments.append((author, body)) or 1,
    )
    rc = recovery_lane.run_codex_verifier("t_recover")
    assert rc == 0
    assert not block_calls
    assert len(complete_calls) == 1
    assert complete_calls[0]["result"] == "PASS all checks; GO\nATLAS_VERDICT: PASS"
    assert complete_calls[0]["metadata"]["sandbox"] == "workspace-write-scratch; target-read-only"


def test_codex_verifier_prompt_enforces_bounded_scope_guardrail():
    task = type("T", (), {
        "id": "t_guardrail",
        "title": "Independent verification: bounded acceptance",
        "tenant": None,
        "workspace_path": "/tmp/verify",
        "body": "Verify exact path and sha only.",
    })()
    prompt = recovery_lane._build_codex_verifier_prompt(task)
    assert "SCOPE GUARDRAIL — deny-by-default exploration" in prompt
    assert "Do NOT perform schema discovery" in prompt
    assert "repository/history searches" in prompt
    assert "profile enumeration" in prompt
    assert "broad filesystem/database inspection" in prompt
    assert "Stop as soon as every explicit acceptance criterion has enough evidence" in prompt
    assert "return BLOCKER/FAIL" in prompt


def test_atlas_verdict_parser_is_fail_closed():
    assert recovery_lane._atlas_verdict("ok\nATLAS_VERDICT: PASS") is True
    assert recovery_lane._atlas_verdict("bad\nATLAS_VERDICT: FAIL") is False
    assert recovery_lane._atlas_verdict("PASS") is None
    assert recovery_lane._atlas_verdict("ATLAS_VERDICT: PASS\ntrailing prose") is None


def test_codex_verifier_fail_completes_so_verdict_can_return_to_subject(monkeypatch, tmp_path):
    task = _make_recovery_task(
        executor_lane=kb.EXECUTOR_LANE_CODEX_VERIFY,
        recovery_gate_cmd=None,
        body="Verify deployment gate.",
        workspace_kind="scratch",
        workspace_path=str(tmp_path),
    )
    conn=object(); complete_calls=[]; block_calls=[]
    monkeypatch.setattr(recovery_lane.kb, "connect", lambda: conn)
    monkeypatch.setattr(recovery_lane.kb, "get_task", lambda c, tid: task)
    monkeypatch.setattr(recovery_lane.kb, "workspaces_root", lambda: tmp_path)
    monkeypatch.setattr(recovery_lane, "_claim_codex_verifier_attempt", lambda *a: True)
    monkeypatch.setattr(
        recovery_lane, "_invoke_codex_verifier",
        lambda *a, **k: recovery_lane.AttemptResult(
            "codex", 0, "--- last message ---\nNO-GO\nATLAS_VERDICT: FAIL", "",
            execution_id="x_fail", execution_status=recovery_lane.ex.STATUS_COMPLETED,
        ),
    )
    monkeypatch.setattr(recovery_lane.kb, "complete_task", lambda *a, **k: complete_calls.append(k) or True)
    monkeypatch.setattr(recovery_lane.kb, "block_task", lambda *a, **k: block_calls.append(k) or True)
    monkeypatch.setattr(recovery_lane.kb, "add_comment", lambda *a, **k: 1)
    assert recovery_lane.run_codex_verifier("t_recover") == 0
    assert len(complete_calls) == 1
    assert complete_calls[0]["result"] == "NO-GO\nATLAS_VERDICT: FAIL"
    assert block_calls == []


# ---------------------------------------------------------------------------
# recovery_lane.run_claude_executor — ordinary direct Claude lane
# ---------------------------------------------------------------------------


def test_direct_claude_executor_completes_with_attachment(monkeypatch):
    # Harvesting requires a task-owned scratch workspace (<workspaces_root>/<id>).
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", "/tmp")
    task = _make_recovery_task(
        executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        recovery_gate_cmd=None,
        body="Read-only audit. Attach the final brief as a file.",
        workspace_kind="scratch",
        workspace_path="/tmp/t_recover",
    )
    conn = object()
    complete_calls = []
    block_calls = []
    comments = []
    monkeypatch.setattr(recovery_lane.kb, "connect", lambda: conn)
    monkeypatch.setattr(recovery_lane.kb, "get_task", lambda c, tid: task)
    monkeypatch.setattr(recovery_lane, "_claim_direct_claude_attempt", lambda c, tid, rid: True)
    monkeypatch.setattr(recovery_lane, "_snapshot_workspace", lambda cwd: {})
    monkeypatch.setattr(
        recovery_lane, "_invoke_claude",
        lambda prompt, cwd, timeout, *, task_id=None: recovery_lane.AttemptResult(
            "claude", 0, '{"result":"Audit finished with evidence."}', "",
            execution_id="x_fake_claude",
            execution_status=recovery_lane.ex.STATUS_COMPLETED,
        ),
    )
    monkeypatch.setattr(
        recovery_lane, "_changed_workspace_files",
        lambda cwd, before: [Path("/tmp/t_recover/skill-audit.md")],
    )
    monkeypatch.setattr(
        recovery_lane, "_attach_changed_files",
        lambda c, tid, files: [str(f) for f in files],
    )
    monkeypatch.setattr(
        recovery_lane.kb, "complete_task",
        lambda c, tid, **kw: complete_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        recovery_lane.kb, "block_task",
        lambda c, tid, **kw: block_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        recovery_lane.kb, "add_comment",
        lambda c, tid, author, body: comments.append((author, body)) or 1,
    )

    rc = recovery_lane.run_claude_executor("t_recover")

    assert rc == 0
    assert len(complete_calls) == 1
    assert block_calls == []
    assert complete_calls[0]["metadata"]["executor_lane"] == "claude"
    assert complete_calls[0]["metadata"]["attached_files"] == [
        "/tmp/t_recover/skill-audit.md"
    ]


# ---------------------------------------------------------------------------
# 2026-09-14 t_b8d62378: evidence harvesting is scoped to the task
# ---------------------------------------------------------------------------

# The files run 2822 attached from its HERMES_HOME ``dir`` workspace
# (task_attachments 763-777), relative to that workspace. The live board's own
# ``kanban.db-wal``/``-shm`` are stood in for by copies so the test cannot
# disturb its sandbox database.
_T_B8_HARVESTED = (
    "cron/ticker_heartbeat", "cron/ticker_last_success",
    "norcal/boot/__pycache__/recovery_boot.cpython-312.pyc",
    "archive/kanban.db-shm", "archive/kanban.db-wal", "kanban (1).db-shm", "kanban (1).db-wal",
    "logs/agent.log", "logs/gateway.log", "logs/orion-api.log",
    "state/skill-integrity.status.json", "gateway.heartbeat",
    "state/board_watch_state.json",
)


def _run_direct_claude(monkeypatch, tid, writes):
    def fake_invoke(prompt, cwd, timeout, *, task_id=None):
        for path, data in writes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return recovery_lane.AttemptResult(
            "claude", 0, '{"result":"stopped; no changes"}', "",
            execution_id="x_fake_claude",
            execution_status=recovery_lane.ex.STATUS_COMPLETED,
        )

    monkeypatch.setattr(recovery_lane, "_claim_direct_claude_attempt", lambda c, t, r: True)
    monkeypatch.setattr(recovery_lane, "_invoke_claude", fake_invoke)
    return recovery_lane.run_claude_executor(tid)


def test_shared_hermes_home_workspace_is_never_harvested(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="Build recursive health controller", assignee="default",
            body="Attach the evidence packet before handoff.",
            workspace_kind="dir", workspace_path=str(kanban_home),
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        assert kb.claim_task(conn, tid)
    for rel in _T_B8_HARVESTED:
        target = kanban_home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"before")
    writes = {kanban_home / rel: b"changed during the run" for rel in _T_B8_HARVESTED}

    assert _run_direct_claude(monkeypatch, tid, writes) == 0

    with kb.connect_closing() as conn:
        assert kb.list_attachments(conn, tid) == []
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        (reason,) = [
            json.loads(r["payload"])["reason"] for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='blocked'", (tid,))
        ]
    assert str(kb.task_attachments_dir(tid)) in reason and "not task-owned" in reason
    assert not kb.task_attachments_dir(tid).exists() or not any(kb.task_attachments_dir(tid).iterdir())


def test_task_owned_scratch_harvests_artifacts_but_never_logs_or_databases(kanban_home, monkeypatch):
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="audit brief", assignee="default",
            body="Attach the final brief.", executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        root = kb.resolve_workspace(kb.get_task(conn, tid))
        kb.set_workspace_path(conn, tid, str(root))
        assert kb.claim_task(conn, tid)
    writes = {
        root / "brief.md": b"# brief\n",
        root / "notes" / "findings.txt": b"evidence\n",
        root / "run.log": b"log\n",
        root / "logs" / "orion-api.log": b"company log\n",
        root / "state.db-wal": b"wal\n",
        root / "__pycache__" / "x.cpython-312.pyc": b"pyc\n",
        root / ".env.local": b"KEY=value\n",
        root / "gateway.log.1": b"rotated\n",
        root / "secrets" / "token.txt": b"not evidence\n",
        root / "logs" / "board_watch_state.json": b"{}\n",
    }

    assert _run_direct_claude(monkeypatch, tid, writes) == 0

    with kb.connect_closing() as conn:
        names = sorted(a.filename for a in kb.list_attachments(conn, tid))
        assert kb.get_task(conn, tid).status != "blocked"
    assert names == ["brief.md", "findings.txt"]


def test_task_owned_workspace_scope(kanban_home):
    def task(**kw):
        return _make_recovery_task(executor_lane=kb.EXECUTOR_LANE_CLAUDE, recovery_gate_cmd=None, **kw)

    scratch = kb.workspaces_root() / "t_recover"
    assert recovery_lane._task_owned_workspace(
        task(workspace_kind="scratch", workspace_path=str(scratch))) == scratch.resolve()
    assert recovery_lane._task_owned_workspace(
        task(workspace_kind="dir", workspace_path=str(kanban_home))) is None
    assert recovery_lane._task_owned_workspace(
        task(workspace_kind="scratch", workspace_path="/tmp/claude-direct-test")) is None
    assert recovery_lane._task_owned_workspace(
        task(workspace_kind="dir", workspace_path=str(kb.workspaces_root()))) is None
    repo_wt = kanban_home / "repo" / ".worktrees" / "t_recover"
    assert recovery_lane._task_owned_workspace(
        task(workspace_kind="worktree", workspace_path=str(repo_wt))) == repo_wt.resolve()
    assert recovery_lane._task_owned_workspace(
        task(workspace_kind="worktree", workspace_path=str(repo_wt.parent / "t_other"))) is None


def test_register_attachment_dir_files_makes_files_first_class(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="artifact registration", assignee="default")
        root = kb.task_attachments_dir(tid)
        root.mkdir(parents=True, exist_ok=True)
        artifact = root / "brief.md"
        artifact.write_text("audit evidence\n", encoding="utf-8")

        registered = recovery_lane._register_attachment_dir_files(conn, tid)
        attachments = kb.list_attachments(conn, tid)

    assert registered == [str(artifact.resolve())]
    assert len(attachments) == 1
    assert attachments[0].filename == "brief.md"
    assert Path(attachments[0].stored_path).resolve() == artifact.resolve()
    assert attachments[0].size == artifact.stat().st_size


def test_direct_claude_executor_accepts_existing_registered_attachment(monkeypatch):
    task = _make_recovery_task(
        executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        recovery_gate_cmd=None,
        body="Attach the final audit brief.",
        workspace_kind="scratch",
        workspace_path="/tmp/claude-direct-test",
    )
    conn = object()
    complete_calls = []
    block_calls = []
    monkeypatch.setattr(recovery_lane.kb, "connect", lambda: conn)
    monkeypatch.setattr(recovery_lane.kb, "get_task", lambda c, tid: task)
    monkeypatch.setattr(recovery_lane, "_claim_direct_claude_attempt", lambda c, tid, rid: True)
    monkeypatch.setattr(recovery_lane, "_snapshot_workspace", lambda cwd: {})
    monkeypatch.setattr(
        recovery_lane, "_invoke_claude",
        lambda prompt, cwd, timeout, *, task_id=None: recovery_lane.AttemptResult(
            "claude", 0, "done", "",
            execution_id="x_fake_claude",
            execution_status=recovery_lane.ex.STATUS_COMPLETED,
        ),
    )
    monkeypatch.setattr(recovery_lane, "_changed_workspace_files", lambda cwd, before: [])
    monkeypatch.setattr(recovery_lane, "_register_attachment_dir_files", lambda c, tid: [])
    monkeypatch.setattr(recovery_lane.kb, "list_attachments", lambda c, tid: [object()])
    monkeypatch.setattr(
        recovery_lane.kb, "complete_task",
        lambda c, tid, **kw: complete_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        recovery_lane.kb, "block_task",
        lambda c, tid, **kw: block_calls.append(kw) or True,
    )
    monkeypatch.setattr(recovery_lane.kb, "add_comment", lambda *a, **k: 1)

    rc = recovery_lane.run_claude_executor("t_recover")

    assert rc == 0
    assert len(complete_calls) == 1
    assert block_calls == []


def test_direct_claude_executor_blocks_when_required_attachment_missing(monkeypatch):
    task = _make_recovery_task(
        executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        recovery_gate_cmd=None,
        body="Attach the final audit brief.",
        workspace_kind="scratch",
        workspace_path="/tmp/claude-direct-test",
    )
    conn = object()
    complete_calls = []
    block_calls = []
    monkeypatch.setattr(recovery_lane.kb, "connect", lambda: conn)
    monkeypatch.setattr(recovery_lane.kb, "get_task", lambda c, tid: task)
    monkeypatch.setattr(recovery_lane, "_claim_direct_claude_attempt", lambda c, tid, rid: True)
    monkeypatch.setattr(recovery_lane, "_snapshot_workspace", lambda cwd: {})
    monkeypatch.setattr(
        recovery_lane, "_invoke_claude",
        lambda prompt, cwd, timeout, *, task_id=None: recovery_lane.AttemptResult(
            "claude", 0, "done", "",
            execution_id="x_fake_claude",
            execution_status=recovery_lane.ex.STATUS_COMPLETED,
        ),
    )
    monkeypatch.setattr(recovery_lane, "_changed_workspace_files", lambda cwd, before: [])
    monkeypatch.setattr(
        recovery_lane.kb, "complete_task",
        lambda c, tid, **kw: complete_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        recovery_lane.kb, "block_task",
        lambda c, tid, **kw: block_calls.append(kw) or True,
    )
    monkeypatch.setattr(recovery_lane.kb, "add_comment", lambda *a, **k: 1)

    rc = recovery_lane.run_claude_executor("t_recover")

    assert rc == 0
    assert complete_calls == []
    assert len(block_calls) == 1
    assert "required an attached artifact" in block_calls[0]["reason"]


# ---------------------------------------------------------------------------
# recovery_lane.run_claude_first_recovery — mechanical harness
# ---------------------------------------------------------------------------


def _make_recovery_task(**overrides):
    fields = dict(
        id="t_recover",
        title="pipeline broken",
        body="tests/test_gate.py is failing on main",
        assignee="default",
        status="running",
        priority=0,
        created_by="dispatcher",
        created_at=1,
        started_at=1,
        completed_at=None,
        workspace_kind="dir",
        workspace_path="/tmp/does-not-matter",
        claim_lock="lock",
        claim_expires=None,
        tenant=None,
        executor_lane=kb.EXECUTOR_LANE_CLAUDE_RECOVERY,
        recovery_gate_cmd="pytest -q tests/test_gate.py",
        max_runtime_seconds=None,
        current_run_id=42,
    )
    fields.update(overrides)
    return kb.Task(**fields)


class _Harness:
    """Wires recovery_lane's kb.* and subprocess-invoking calls to scripted
    fakes and records call order, without touching a real DB or spawning a
    real claude/codex process."""

    def __init__(self, monkeypatch, task, gate_results, already_started=None):
        self.calls: list[str] = []
        self.complete_calls: list[dict] = []
        self.block_calls: list[dict] = []
        self.comment_calls: list[dict] = []
        self._gate_results = list(gate_results)
        self.started = set(already_started or [])

        monkeypatch.setattr(recovery_lane.kb, "connect", lambda: object())
        monkeypatch.setattr(recovery_lane.kb, "get_task", lambda conn, tid: task)

        def fake_claim_attempt(conn, tid, kind, run_id):
            if kind in self.started:
                return False
            self.started.add(kind)
            return True

        monkeypatch.setattr(recovery_lane, "_claim_attempt", fake_claim_attempt)

        # The lane now launches every external process through the execution
        # supervisor, so these doubles stand in for a SUPERVISED attempt:
        # they take the ``task_id`` the lane threads through for the execution
        # record, and a successful one has to carry the supervisor status as
        # well as the exit code. That is not test bookkeeping — ``AttemptResult
        # .ok`` deliberately refuses to read a bare rc=0 as success, because a
        # controller-lost or terminated execution can leave one behind. A fake
        # that could still claim success with an exit code alone would be
        # faking the exact thing the supervisor exists to distinguish.
        def fake_invoke_claude(prompt, cwd, timeout, *, task_id=None):
            self.calls.append("claude")
            return recovery_lane.AttemptResult(
                "claude", 0, "claude did work", "",
                execution_id="x_fake_claude",
                execution_status=recovery_lane.ex.STATUS_COMPLETED,
            )

        def fake_invoke_codex(prompt, cwd, timeout, *, task_id=None):
            self.calls.append("codex")
            return recovery_lane.AttemptResult(
                "codex", 0, "codex did work", "",
                execution_id="x_fake_codex",
                execution_status=recovery_lane.ex.STATUS_COMPLETED,
            )

        def fake_run_gate(cmd, cwd, timeout, *, task_id=None):
            self.calls.append("gate")
            ok = self._gate_results.pop(0)
            return recovery_lane.GateResult(ok, 0 if ok else 1, "gate output")

        def fake_complete_task(conn, tid, **kw):
            self.complete_calls.append(kw)
            return True

        def fake_block_task(conn, tid, **kw):
            self.block_calls.append(kw)
            return True

        def fake_add_comment(conn, tid, author, body):
            self.comment_calls.append({"author": author, "body": body})
            return 1

        monkeypatch.setattr(recovery_lane, "_invoke_recovery_claude", fake_invoke_claude)
        monkeypatch.setattr(recovery_lane, "_invoke_codex", fake_invoke_codex)
        monkeypatch.setattr(recovery_lane, "_run_gate", fake_run_gate)
        monkeypatch.setattr(recovery_lane.kb, "complete_task", fake_complete_task)
        monkeypatch.setattr(recovery_lane.kb, "block_task", fake_block_task)
        monkeypatch.setattr(recovery_lane.kb, "add_comment", fake_add_comment)


def test_gate_already_green_on_resume_invokes_no_executor(monkeypatch):
    task = _make_recovery_task()
    h = _Harness(monkeypatch, task, gate_results=[True])

    rc = recovery_lane.run_claude_first_recovery("t_recover")

    assert rc == 0
    assert h.calls == ["gate"], "a green resume gate must not consume Claude or Codex"
    assert len(h.complete_calls) == 1
    assert len(h.block_calls) == 0


def test_gate_green_after_claude_never_invokes_codex(monkeypatch):
    task = _make_recovery_task()
    h = _Harness(monkeypatch, task, gate_results=[False, True])

    rc = recovery_lane.run_claude_first_recovery("t_recover")

    assert rc == 0
    assert h.calls == ["gate", "claude", "gate"], "must not invoke codex once Claude makes the gate green"
    assert len(h.complete_calls) == 1
    assert len(h.block_calls) == 0


def test_codex_only_invoked_after_claude_gate_failure(monkeypatch):
    task = _make_recovery_task()
    h = _Harness(monkeypatch, task, gate_results=[False, False, True])

    rc = recovery_lane.run_claude_first_recovery("t_recover")

    assert rc == 0
    assert h.calls == ["gate", "claude", "gate", "codex", "gate"], (
        "resume gate runs first; codex only after Claude and the mechanical "
        "post-Claude gate check both leave the gate red"
    )
    assert len(h.complete_calls) == 1
    assert len(h.block_calls) == 0


def test_both_fail_escalates_exactly_once_no_retries(monkeypatch):
    task = _make_recovery_task()
    h = _Harness(monkeypatch, task, gate_results=[False, False, False])

    rc = recovery_lane.run_claude_first_recovery("t_recover")

    assert rc == 0
    assert h.calls == ["gate", "claude", "gate", "codex", "gate"]
    assert h.calls.count("claude") == 1, "claude gets exactly one bounded attempt"
    assert h.calls.count("codex") == 1, "codex gets exactly one bounded attempt"
    assert len(h.complete_calls) == 0
    assert len(h.block_calls) == 1, "exactly one escalation, no retry loop"
    assert len(h.comment_calls) >= 1


def test_gate_is_reverified_mechanically_not_trusted_from_self_report(monkeypatch):
    """Even though both _invoke_claude and _invoke_codex fakes return
    returncode=0 ("I succeeded"), the harness must still treat the outcome
    as failure because the gate command itself reports red."""
    task = _make_recovery_task()
    h = _Harness(monkeypatch, task, gate_results=[False, False, False])

    recovery_lane.run_claude_first_recovery("t_recover")

    assert len(h.block_calls) == 1
    assert len(h.complete_calls) == 0


def test_missing_gate_cmd_blocks_defensively_without_invoking_either_cli(monkeypatch):
    task = _make_recovery_task(recovery_gate_cmd=None)
    h = _Harness(monkeypatch, task, gate_results=[])

    rc = recovery_lane.run_claude_first_recovery("t_recover")

    assert rc == 0
    assert h.calls == []
    assert len(h.block_calls) == 1


def test_non_recovery_task_is_refused_defensively(monkeypatch):
    task = _make_recovery_task(executor_lane=None)
    h = _Harness(monkeypatch, task, gate_results=[])

    rc = recovery_lane.run_claude_first_recovery("t_recover")

    assert rc == 1
    assert h.calls == []
    assert len(h.complete_calls) == 0
    assert len(h.block_calls) == 0


# ---------------------------------------------------------------------------
# cli.py source-order regression: recovery lane must precede the normal
# Hermes worker loop (_init_agent / run_conversation) for the dispatcher's
# single-query worker path — this is the actual defect being fixed.
# ---------------------------------------------------------------------------


def test_cli_recovery_bypass_precedes_hermes_worker_loop():
    # v0.22.5 merge moved the lane branch into _norcal_kanban_lane_dispatch;
    # the guarantee is unchanged: every explicit lane exits before any Hermes
    # agent, prompt or toolset is built.
    cli_path = Path(__file__).resolve().parents[2] / "cli.py"
    source = cli_path.read_text(encoding="utf-8")

    helper = source.index("def _norcal_kanban_lane_dispatch(query)")
    helper_end = source.index("\ndef ", helper + 1)
    body = source[helper:helper_end]
    pos = body.index(
        '_kanban_task_id = os.environ.get("HERMES_KANBAN_TASK", "").strip()'
    )
    for lane, runner in (
        ("EXECUTOR_LANE_CLAUDE:", "run_claude_executor"),
        ("EXECUTOR_LANE_CODEX_VERIFY", "run_codex_verifier"),
        ("EXECUTOR_LANE_CLAUDE_VERIFY", "run_claude_verifier"),
        ("EXECUTOR_LANE_CLAUDE_RECOVERY", "run_claude_first_recovery"),
    ):
        check = body.index(f"_lane == _kb_lane.{lane}", pos)
        exit_ = body.index(f"sys.exit({runner}(_kanban_task_id))", check)
        assert check < exit_, f"{runner} must exit right after its lane check"
        pos = exit_

    call = source.index("_norcal_kanban_lane_dispatch(query)\n", helper_end)
    build = source.index("_build_cli_from_args(model,", call)
    next_init_agent = source.index("_run_single_query_mode(cli,", call)  # agent init lives here
    next_run_conversation = source.index("cli.run()", call)  # interactive loop
    assert call < build < next_init_agent, (
        "the recovery-lane bypass must mechanically exit before the worker "
        "ever calls _init_agent — no Hermes agent/system-prompt/toolset may "
        "be built for an explicit recovery task"
    )
    assert call < next_run_conversation, (
        "the recovery-lane bypass must exit before run_conversation — no "
        "Hermes reasoning/tool loop may run for an explicit recovery task"
    )


def test_recovery_lane_module_has_no_hermes_agent_loop_coupling():
    """The recovery lane itself must never construct a Hermes agent or
    reasoning loop — it is pure subprocess + kanban_db plumbing."""
    import inspect

    source = inspect.getsource(recovery_lane)
    for forbidden in ("AIAgent(", "run_conversation(", "_init_agent(", "conversation_loop"):
        assert forbidden not in source, (
            f"recovery_lane.py must not reference {forbidden!r} — it is a "
            "mechanical bypass of the Hermes worker loop, not a caller of it"
        )


# ---------------------------------------------------------------------------
# Normal Kanban behaviour unchanged: dependency promotion still works for
# both ordinary tasks and completion via the recovery lane's direct
# complete_task call (which must still drive recompute_ready).
# ---------------------------------------------------------------------------


def test_dependency_promotion_unaffected_by_new_field(kanban_home):
    with kb.connect() as conn:
        parent_id = kb.create_task(conn, title="parent", assignee="default")
        child_id = kb.create_task(
            conn, title="child", assignee="default", parents=[parent_id],
        )
        child = kb.get_task(conn, child_id)
        assert child.status == "todo", "child must wait on its parent, as before"

        assert kb.complete_task(conn, parent_id, result="done")

        child = kb.get_task(conn, child_id)
        assert child.status == "ready", "recompute_ready must still promote the child"


def test_recovery_lane_completion_promotes_dependents(kanban_home):
    """The recovery lane calls kb.complete_task directly (bypassing the
    worker tool layer) — that call must still drive recompute_ready so
    dependent tasks promote, exactly like a normal worker's completion."""
    with kb.connect() as conn:
        parent_id = kb.create_task(
            conn, title="fix the gate", assignee="default",
            executor_lane=kb.EXECUTOR_LANE_CLAUDE_RECOVERY,
            recovery_gate_cmd="true",
        )
        child_id = kb.create_task(
            conn, title="depends on recovery", assignee="default", parents=[parent_id],
        )
        assert kb.get_task(conn, child_id).status == "todo"

        assert kb.complete_task(
            conn, parent_id, result="Recovery lane: gate green.",
            metadata={"recovery_lane": "claude_recovery"},
        )

        assert kb.get_task(conn, child_id).status == "ready"


def test_restart_skips_already_recorded_claude_attempt(monkeypatch):
    task = _make_recovery_task()
    h = _Harness(
        monkeypatch, task, gate_results=[False, False, True],
        already_started={"recovery_claude_started"},
    )
    rc = recovery_lane.run_claude_first_recovery("t_recover")
    assert rc == 0
    assert h.calls == ["gate", "gate", "codex", "gate"]


def test_restart_after_both_attempts_runs_neither_again(monkeypatch):
    task = _make_recovery_task()
    h = _Harness(
        monkeypatch, task, gate_results=[False, False, False],
        already_started={"recovery_claude_started", "recovery_codex_started"},
    )
    rc = recovery_lane.run_claude_first_recovery("t_recover")
    assert rc == 0
    assert h.calls == ["gate", "gate", "gate"]
    assert len(h.block_calls) == 1


def test_gate_parser_rejects_shell_operators():
    assert recovery_lane._gate_argv("/bin/true --flag") == ["/bin/true", "--flag"]
    with pytest.raises(ValueError, match="shell operators"):
        recovery_lane._gate_argv("/bin/true && rm -rf /tmp/x")


def test_attempt_marker_is_durable_and_stale_run_is_rejected(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="recovery", assignee="default",
            executor_lane=kb.EXECUTOR_LANE_CLAUDE_RECOVERY,
            recovery_gate_cmd="/bin/true",
        )
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status='running', current_run_id=42 WHERE id=?",
                (tid,),
            )
        assert recovery_lane._claim_attempt(
            conn, tid, "recovery_claude_started", 42
        ) is True
        assert recovery_lane._claim_attempt(
            conn, tid, "recovery_claude_started", 42
        ) is False
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET current_run_id=43 WHERE id=?", (tid,))
        with pytest.raises(RuntimeError, match="stale recovery run"):
            recovery_lane._claim_attempt(
                conn, tid, "recovery_codex_started", 42
            )


def test_telegram_notify_wake_inherits_to_dependent_continuation(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="recovery", assignee="default")
        kb.add_notify_sub(
            conn, task_id=parent, platform="telegram", chat_id="-1003809943982",
            chat_type="group", notifier_profile="overall_manager",
            delivery_mode="notify+wake",
        )
        child = kb.create_task(
            conn, title="parked continuation", assignee="default",
            parents=[parent],
        )
        rows = kb.list_notify_subs(conn, child)
    assert len(rows) == 1
    row = rows[0]
    assert row["platform"] == "telegram"
    assert row["chat_id"] == "-1003809943982"
    assert row["notifier_profile"] == "overall_manager"
    assert row["delivery_mode"] == "notify+wake"


def test_recovery_executor_uses_distinct_supervisor_command_classes(monkeypatch):
    calls = []
    def fake_run_supervised(**kw):
        calls.append((kw["command_class"], kw["spec"]))
        return type("R", (), {
            "exit_code": 0, "stdout": "ok", "stderr": "", "timed_out": False,
            "error": None, "execution_id": "x_test", "status": recovery_lane.ex.STATUS_COMPLETED,
        })()
    monkeypatch.setattr(recovery_lane.ex, "run_supervised", fake_run_supervised)
    recovery_lane._invoke_recovery_claude("repair", "/tmp", 10, task_id="t_recover")
    recovery_lane._invoke_codex("repair", "/tmp", 10, task_id="t_recover")
    assert calls[0][0] == "claude.recovery"
    assert calls[0][1]["task_id"] == "t_recover"
    assert calls[1][0] == "codex.recovery"
    assert calls[1][1]["task_id"] == "t_recover"


# ---------------------------------------------------------------------------
# 2026-10-15 t_8d1e8152: direct executors get CURRENT card context
# ---------------------------------------------------------------------------

def _capture_direct_claude_prompt(monkeypatch, tid):
    seen = {}

    def fake_invoke(prompt, cwd, timeout, *, task_id=None):
        seen["prompt"], seen["cwd"] = prompt, cwd
        return recovery_lane.AttemptResult(
            "claude", 0, '{"result":"done"}', "", execution_id="x_fake",
            execution_status=recovery_lane.ex.STATUS_COMPLETED,
        )

    monkeypatch.setattr(recovery_lane, "_claim_direct_claude_attempt", lambda c, t, r: True)
    monkeypatch.setattr(recovery_lane, "_invoke_claude", fake_invoke)
    assert recovery_lane.run_claude_executor(tid) == 0
    return seen


def test_direct_executor_prompt_carries_current_board_context_across_fail_rework(
    kanban_home, monkeypatch, tmp_path,
):
    source = tmp_path / "real-source"
    source.mkdir()
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="Resubmit quota work", assignee="default", tenant="co-a",
            body="ORIGINAL-BODY: resubmit the unchanged patch 822fefa.",
            workspace_kind="dir", workspace_path=str(source),
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        other = kb.create_task(
            conn, title="UNRELATED-CARD-TITLE", assignee="default", tenant="co-b",
            body="OTHER-TENANT-BODY",
        )
        kb.add_comment(conn, other, "christopher", "OTHER-TENANT-DIRECTIVE")
        kb.add_comment(conn, tid, "atlas", "REVIEWER-FAIL: evidence missing owner browser step")
        kb.add_comment(conn, tid, "christopher", "NEW-DIRECTIVE: hard quota, ONE request only")
        att = kb.task_attachments_dir(tid) / "evidence.txt"
        att.parent.mkdir(parents=True, exist_ok=True)
        att.write_text("x")
        kb.add_attachment(
            conn, tid, filename="evidence.txt", stored_path=str(att), size=1,
        )
        assert kb.claim_task(conn, tid)

    first = _capture_direct_claude_prompt(monkeypatch, tid)["prompt"]
    assert "ORIGINAL-BODY" in first
    assert "NEW-DIRECTIVE: hard quota, ONE request only" in first
    assert "REVIEWER-FAIL" in first
    assert str(att) in first
    assert str(source) in first
    # newest directive outranks the original body in the rendered prompt
    assert first.index("NEW-DIRECTIVE") < first.index("ORIGINAL-BODY")
    for leaked in ("UNRELATED-CARD-TITLE", "OTHER-TENANT", "Recent work by"):
        assert leaked not in first

    # FAIL -> rework: a changed comment, a new attachment and a new workspace.
    source2 = tmp_path / "reworked-source"
    source2.mkdir()
    with kb.connect_closing() as conn:
        kb.add_comment(conn, tid, "christopher", "SECOND-DIRECTIVE: attach owner-browser proof")
        att2 = kb.task_attachments_dir(tid) / "proof2.txt"
        att2.write_text("y")
        kb.add_attachment(conn, tid, filename="proof2.txt", stored_path=str(att2), size=1)
        conn.execute("UPDATE tasks SET workspace_path=? WHERE id=?", (str(source2), tid))
        conn.commit()
        # The first launch already closed its run; record a handoff claim on
        # it and send the card back to ready as a reviewer FAIL would.
        conn.execute(
            "UPDATE task_runs SET summary='PRIOR-HANDOFF-CLAIM' WHERE task_id=?", (tid,))
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL WHERE id=?", (tid,))
        conn.commit()
        assert kb.claim_task(conn, tid)

    second = _capture_direct_claude_prompt(monkeypatch, tid)["prompt"]
    assert "SECOND-DIRECTIVE: attach owner-browser proof" in second
    assert second.index("SECOND-DIRECTIVE") < second.index("NEW-DIRECTIVE")
    assert str(att2) in second and str(source2) in second
    assert "PRIOR-HANDOFF-CLAIM" in second
    assert "UNRELATED-CARD-TITLE" not in second


def test_direct_executor_context_is_bounded(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="storm", assignee="default", body="B" * 100_000,
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        for i in range(200):
            kb.add_comment(conn, tid, "christopher", f"c{i} " + "z" * 50_000)
        task = kb.get_task(conn, tid)
        ctx = recovery_lane._task_context(conn, task)
    assert 0 < len(ctx) < 120_000
    assert len(recovery_lane._build_claude_task_prompt(task, ctx)) < 125_000


def test_direct_executor_context_calls_out_comments_posted_after_run_start(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="live", assignee="default", body="body",
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        assert kb.claim_task(conn, tid)
        task = kb.get_task(conn, tid)
        started = conn.execute(
            "SELECT started_at FROM task_runs WHERE id=?", (task.current_run_id,)).fetchone()[0]
        for body, ts in (("BEFORE-RUN-NOTE", started - 50), ("AFTER-RUN-NOTE", started + 45)):
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) "
                "VALUES (?, 'christopher', ?, ?)", (tid, body, ts))
        conn.commit()
        section = recovery_lane._comments_since_run_start(conn, task)
    assert "AFTER-RUN-NOTE" in section
    assert "BEFORE-RUN-NOTE" not in section
    assert "since this run started (1)" in section


def test_verifier_context_names_subject_workspace_as_readonly_target_distinct_from_scratch(
    kanban_home, tmp_path,
):
    source = tmp_path / "subject-src"
    source.mkdir()
    scratch = tmp_path / "verifier-scratch"
    scratch.mkdir()
    with kb.connect_closing() as conn:
        subj = kb.create_task(
            conn, title="subject", assignee="default", body="impl",
            workspace_kind="dir", workspace_path=str(source),
        )
        ver = kb.create_task(
            conn, title="verify", assignee="atlas", body="verify it",
            workspace_kind="dir", workspace_path=str(scratch), parents=[subj],
        )
        kb.add_task_relation(conn, ver, subj, kb.RELATION_VERIFIES)
        ctx = recovery_lane._verifier_subject_context(conn, ver)
        vtask = kb.get_task(conn, ver)
    assert f"Subject workspace (the real source under verification): {source}" in ctx
    assert "READ-ONLY" in ctx and "separate scratch" in ctx
    prompt = recovery_lane._build_codex_verifier_prompt(vtask, "", ctx)
    assert str(source) in prompt
    assert str(scratch) != str(source)
    assert "verifier-scratch" not in ctx


def test_real_failed_verifier_finding_reaches_next_direct_launch(kanban_home, monkeypatch):
    """The detailed FAIL travels verifier child -> return hook -> next prompt.

    Nothing is inserted into the subject's comments by the test: the finding
    arrives only through the verifier child's completion and the real return
    hook in ``complete_task``.
    """
    finding = "Profile matrix omits 5 of 32 profiles"
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="Matrix work", assignee="default", tenant="co-a",
            body="ORIGINAL-BODY", gauntlet=True,
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        kb.create_task(  # cross-tenant decoy; must not leak into the prompt
            conn, title="UNRELATED-CARD-TITLE", assignee="default", tenant="co-b")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
        kb.add_attachment(
            conn, tid, filename="EVIDENCE.md",
            stored_path=f"/tmp/{tid}/EVIDENCE.md", size=10, uploaded_by="claude-lane",
        )
        assert kb.request_review(
            conn, tid, summary="done", expected_run_id=claimed.current_run_id,
        ) is True
        child = kb._open_verifier_child(conn, tid)
        assert child is not None
        vrun = kb.claim_task(conn, child)
        assert vrun is not None
        with kb.write_txn(conn):
            kb._append_event(
                conn, child, "codex_verifier_started", {"executor": "codex"},
                run_id=vrun.current_run_id,
            )
        long_tail = "X" * 20000
        assert kb.complete_task(
            conn, child,
            summary=f"{finding}\nVERDICT: FAIL",
            result=f"Detail: {finding}.\nVERDICT: FAIL\n{long_tail}",
            expected_run_id=vrun.current_run_id,
        ) is True
        # The real hook routed the subject back to rework by itself.
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.claim_task(conn, tid)

    prompt = _capture_direct_claude_prompt(monkeypatch, tid)["prompt"]
    assert finding in prompt
    assert "returned FAIL" in prompt
    assert "UNRELATED-CARD-TITLE" not in prompt
    assert len(prompt) < 120_000
    assert long_tail not in prompt


def test_recovery_gate_output_includes_comments_posted_after_run_start(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn, title="rec", assignee="default", body="body",
            executor_lane=kb.EXECUTOR_LANE_CLAUDE,
        )
        assert kb.claim_task(conn, tid)
        task = kb.get_task(conn, tid)
        started = conn.execute(
            "SELECT started_at FROM task_runs WHERE id=?", (task.current_run_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) "
            "VALUES (?, 'christopher', 'GATE-AFTER-NOTE', ?)", (tid, started + 45))
        conn.commit()
        gate = recovery_lane._gate_with_comments(
            conn, task, recovery_lane.GateResult(False, 1, "gate said no"))
    assert "gate said no" in gate.evidence
    assert "GATE-AFTER-NOTE" in gate.evidence
