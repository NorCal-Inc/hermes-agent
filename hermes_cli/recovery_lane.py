"""Claude-first recovery lane for explicitly marked Kanban recovery tasks.

This module is the mechanical bypass for a task created with
``executor_lane=EXECUTOR_LANE_CLAUDE_RECOVERY`` (see ``hermes_cli.kanban_db``).
It is invoked from ``cli.py`` BEFORE the normal Hermes worker path builds an
agent, a system prompt, or a tool-calling loop — nothing here calls a Hermes
model or a Hermes tool (``kanban_show``, ``read_file``, ``terminal``, ...).

Sequence, each step plain deterministic Python:

1. Invoke Claude Code exactly once, bounded by a timeout ("one bounded
   repair attempt").
2. Mechanically run the task's ``recovery_gate_cmd`` and check its exit
   code — never trust Claude's own report of success.
3. Gate green -> complete the task directly via ``kanban_db.complete_task``
   (which promotes dependents via its own ``recompute_ready`` call). Done.
4. Gate still red -> invoke Codex exactly once with the original failure
   plus Claude's evidence, bounded by the same timeout.
5. Re-run the same gate command mechanically.
6. Gate green -> complete the task, noting both attempts.
7. Gate still red -> block the task once (kind="needs_input") with both
   attempts' evidence recorded as a comment. One escalation, no retry loop.

Steps 3 and 6 assume the card allows an executor to close itself. When the
card is Gauntlet-enforced (``tasks.gauntlet_enforced``, or the board-wide
``kanban.gauntlet_enforcement`` config), it does not: this lane is an
executor, so a green gate hands the card to the review lane as
VERIFICATION_PENDING with the gate evidence attached instead of completing
it. See ``_handoff_for_verification``.

Every external process in that sequence — both agentic attempts and the gate
command — is launched through ``hermes_cli.exec_supervisor`` rather than a
bare ``subprocess.run(timeout=...)``.

This lane is where the split-brain actually happened. ``subprocess.run``'s
timeout kills only the direct child, so a Claude invocation that hit the
bound was reported to the controller as a timeout while its surviving
grandchildren kept working, unsupervised, and later produced commits. The
supervisor removes that outcome structurally: a durable execution record
exists before the process does, the child is started in its own session so
the whole tree is signalable as one group, and every exit path — timeout,
exception, KeyboardInterrupt — either confirms the group dead or transfers
ownership to the supervisor in the same transaction. There is no path on
which this lane returns while an executor it started is still running
unowned.

The lane keeps its own Gauntlet handoff (``route_task=False`` on every
launch) because its evidence is the GATE's exit code, gathered after the
executor exits — a handoff fired by the supervisor at executor-exit time
would move the card out of ``running`` before the gate had even run.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from hermes_cli import exec_supervisor as ex
from hermes_cli import kanban_db as kb

# Bound on each of the Claude and Codex attempts when the task doesn't set
# its own max_runtime_seconds. Deliberately generous — this is one shot, not
# a loop, so there's no compounding cost to a long-ish bound.
DEFAULT_ATTEMPT_TIMEOUT_SECONDS = 1800
# Separate (short) bound for the gate command itself — a test suite or CI
# gate should never legitimately run as long as an agentic repair attempt.
DEFAULT_GATE_TIMEOUT_SECONDS = 600
# How much of each CLI's stdout/stderr is kept as evidence in comments/
# metadata. Full transcripts belong in the CLI's own session logs.
EVIDENCE_MAX_CHARS = 4000


@dataclass
class AttemptResult:
    executor: str
    returncode: Optional[int]
    stdout: str
    stderr: str
    timed_out: bool = False
    error: Optional[str] = None
    #: Durable execution record this attempt ran under. Carried into the
    #: evidence so a human reading a blocked card can run
    #: ``hermes kanban exec show <id>`` and see who owned the process and how
    #: it actually ended, rather than inferring it from an exit code.
    execution_id: Optional[str] = None
    #: Supervisor status (completed / failed / timed_out / controller_lost /
    #: terminated / stale). ``returncode == 0`` alone is NOT success here.
    execution_status: Optional[str] = None

    @property
    def ok(self) -> bool:
        """Whether this attempt genuinely ran to a clean finish.

        Deliberately not ``returncode == 0``: a controller-lost or terminated
        execution can leave a stale zero lying around, and the entire point of
        the supervisor is that the status, not the exit code, is the authority
        on whether an executor finished.
        """
        return self.execution_status == ex.STATUS_COMPLETED and self.returncode == 0

    @property
    def infrastructure(self) -> bool:
        """Whether the control plane ended this attempt, rather than the work.

        A runtime cap, a lease/liveness reap, an orphan-policy kill or an
        operator terminate says nothing about whether the repair was going
        well. Keeping the two apart is what lets the lane block the card as
        "resume me" instead of "this approach failed", and what keeps the
        ordinary implementation retry budget unspent.
        """
        return ex.is_infrastructure_termination(self.execution_status)

    @property
    def revoked(self) -> bool:
        """Whether the BOARD withdrew this attempt's run while it was working.

        Cancelled or archived, handed to a different run, or left running
        past the supervisor's handoff grace with the process still alive. Not
        an infrastructure termination and not an implementation failure: the
        card already has a decision, and this attempt must write nothing more
        to it — least of all a "resume me" block.
        """
        return self.execution_status == ex.STATUS_CONTRACT_REVOKED

    @property
    def evidence(self) -> str:
        suffix = f" [execution {self.execution_id}]" if self.execution_id else ""
        if self.error:
            return f"[{self.executor}] invocation error: {self.error}{suffix}"
        if self.timed_out:
            return (
                f"[{self.executor}] timed out (rc=None); the supervisor "
                f"confirmed the process group ended{suffix}"
            )
        if self.execution_status and self.execution_status != ex.STATUS_COMPLETED:
            # Name the CLASS in the evidence line itself. This string is what a
            # human and the next executor read off the blocked card, and
            # "execution ended failed (rc=143)" was read as an implementation
            # failure on t_aef6bbe1 when it was the supervisor's own SIGTERM.
            if self.revoked:
                klass = "contract_revoked"
            else:
                klass = "infrastructure" if self.infrastructure else "implementation"
            return (
                f"[{self.executor}] execution ended "
                f"{self.execution_status} (rc={self.returncode}) "
                f"[failure_class={klass}]{suffix}"
            )
        parts = [f"[{self.executor}] rc={self.returncode}{suffix}"]
        if self.stdout.strip():
            parts.append(f"stdout:\n{_truncate(self.stdout)}")
        if self.stderr.strip():
            parts.append(f"stderr:\n{_truncate(self.stderr)}")
        return "\n".join(parts)


@dataclass
class GateResult:
    ok: bool
    returncode: Optional[int]
    output: str
    timed_out: bool = False
    error: Optional[str] = None

    @property
    def evidence(self) -> str:
        if self.error:
            return f"[gate] invocation error: {self.error}"
        if self.timed_out:
            return "[gate] timed out"
        return f"[gate] rc={self.returncode}\n{_truncate(self.output)}"


def _truncate(text: str) -> str:
    text = text or ""
    if len(text) <= EVIDENCE_MAX_CHARS:
        return text
    return text[:EVIDENCE_MAX_CHARS] + f"\n... [truncated, {len(text)} chars total]"


def _build_repair_prompt(task: kb.Task, prior_evidence: Optional[str] = None) -> str:
    lines = [
        "You are performing a bounded automated repair on a Hermes Kanban "
        "recovery task. Fix the underlying issue so the following gate "
        "command passes, then stop.",
        "",
        f"Task title: {task.title}",
        "",
        "Task body / failure description:",
        task.body or "(no body)",
        "",
        f"Gate command (must exit 0 when you are done): {task.recovery_gate_cmd}",
    ]
    if prior_evidence:
        lines += [
            "",
            "A previous automated repair attempt already ran and did NOT "
            "make the gate pass. Its evidence (do not repeat the same "
            "unsuccessful approach):",
            prior_evidence,
        ]
    return "\n".join(lines)


def _task_context(conn, task: kb.Task) -> str:
    """This card's current board context, bounded by build_worker_context.

    Incident 2026-10-15: the prompt carried only the original body, so later
    operator corrections, the reviewer's FAIL, the prior handoff and
    attachments never reached the direct executor and it resubmitted the
    same work. The existing worker-context renderer already orders operator
    directives above the body and caps every field; reuse it, minus the
    sections that reach into other cards.
    """
    try:
        ctx = kb.build_worker_context(conn, task.id, isolated=True).strip()
    except Exception:
        return ""
    return "\n\n".join(p for p in (ctx, _comments_since_run_start(conn, task)) if p)


def _comments_since_run_start(conn, task: kb.Task) -> str:
    """Operator comments posted after this run started, called out explicitly (#1861).

    The Claude lane has no live steer channel, so a comment that landed between
    run start and prompt build is surfaced here instead of being lost. Read-only;
    returns "" on any doubt.
    """
    try:
        run_id = getattr(task, "current_run_id", None)
        if not run_id:
            return ""
        row = conn.execute("SELECT started_at FROM task_runs WHERE id = ?", (int(run_id),)).fetchone()
        if not row or row[0] is None:
            return ""
        newer = [c for c in kb.list_comments(conn, task.id) if (c.created_at or 0) > int(row[0])][-_SUBJECT_COMMENTS:]
        if not newer:
            return ""
        return "\n".join([
            f"Comments posted since this run started ({len(newer)}) — newest operator input, take into account:",
            *[f"[{c.author}] {_clip(c.body, _SUBJECT_COMMENT_CAP)}" for c in newer],
        ])
    except Exception:
        return ""


def _build_claude_task_prompt(task: kb.Task, context: str = "") -> str:
    return "\n".join([
        "You are the direct Claude Code executor for one Hermes Kanban task.",
        "Do the task itself; do not create or manage Kanban cards. The wrapper",
        "will record completion or blocking after your process exits.",
        "",
        f"Task ID: {task.id}",
        f"Task title: {task.title}",
        f"Tenant: {task.tenant or 'shared / none'}",
        "",
        *(
            [
                "Current task context (supplied by the Hermes launcher from the live board; "
                "newest operator directives and the latest reviewer verdict supersede the "
                "original body; prior handoffs are claims, not proof):",
                context,
            ]
            if context
            else ["Task body / acceptance criteria:", task.body or "(no body)"]
        ),
        "",
        "Execution rules:",
        "- Work only within the authority/scope stated in the task body.",
        "- Treat read-only/no-mutation wording as binding.",
        "- Never print or expose secrets or credential values.",
        "- If a file/brief/artifact is requested, write it into this card's attachment "
        f"directory: {kb.task_attachments_dir(task.id, tenant=task.tenant)}. Only that directory and a "
        "workspace owned by this card are ever attached; shared logs, databases and "
        "other files are not evidence.",
        "- Run the narrow verification appropriate to the task before stopping.",
        "- End with a concise factual result: what you did, exact evidence/tests, and any blocker.",
    ])


_HEALTH_LIVE_STATUSES = ("open", "escalated", "held")


def _iso_ts(value) -> Optional[float]:
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value)).timestamp()
    except Exception:
        return None


def _verifier_recovery_scope(conn, task_id: str) -> str:
    """Name a verifier as the recovery task when its subject caused the light finding.

    Incident 2026-10-12: verifier t_303041ae refused as "not the recovery
    task" while verifying t_0e17b647, the very card whose missing evidence had
    escalated the light tier. The finding cleared when the verifier was
    created, but the boot still read the older light heartbeat, so the worker
    saw a not-ready boot and nothing said it was the recovery (boot
    constraint 15). A finding counts while unresolved, or resolved after the
    heartbeat the boot reads. Read-only; returns "" on any doubt.
    """
    try:
        subjects = set(kb.relation_targets(conn, task_id, kb.RELATION_VERIFIES))
        if not subjects:
            return ""
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
        state_dir = home / "state" / "system-health-controller"
        state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
        beat = json.loads((state_dir / "heartbeat-light.json").read_text(encoding="utf-8"))
        beat_ts = float(beat.get("finished_ts") or 0)
        hits = []
        for rec in (state.get("fingerprints") or {}).values():
            if not isinstance(rec, dict) or rec.get("tier") != "light":
                continue
            if rec.get("subject") not in subjects:
                continue
            if rec.get("status") in _HEALTH_LIVE_STATUSES:
                live = True
            else:
                resolved = _iso_ts(rec.get("resolved_at"))
                live = rec.get("status") == "resolved" and resolved is not None and resolved > beat_ts
            if live:
                hits.append(f"{rec.get('invariant')} ({rec.get('signature')}) on {rec.get('subject')}")
        if not hits:
            return ""
    except Exception:
        return ""
    return (
        "RECOVERY SCOPE (set by the Hermes launcher from health-controller state, not by the card): "
        "the subject of this verification is the named cause of the light health finding "
        + "; ".join(sorted(hits))
        + ". Verifying it is the recovery of that failed readiness gate under boot constraint 14, "
        "so a not-ready boot state caused by this finding does not block this verification. "
        "Scope is unchanged: read-only, limited to this verdict."
    )


_SUBJECT_TEXT_CAP = 12000
_SUBJECT_COMMENT_CAP = 2000
_SUBJECT_COMMENTS = 6


def _clip(text: str, cap: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= cap else f"{text[:cap]}\n[... truncated, {len(text) - cap} more characters]"


def _verifier_subject_context(conn, task_id: str) -> str:
    """The card(s) this verifier verifies, inlined into its prompt.

    Incident 2026-10-14: verifiers t_c8171572, t_d794a8e8 and t_04544c5b were
    told only the subject's id. The Codex sandbox has no kanban command, so
    reading the subject depended on the verifier guessing a lookup: some
    queried kanban.db directly and passed, these found nothing and returned
    BLOCKER with the evidence already attached. The launcher now hands over
    the subject's body, latest handoff, recent comments and the absolute
    paths of its attachments -- the "subject task and its attached evidence"
    the scope guardrail already authorizes. Read-only; returns "" on any doubt.
    """
    try:
        blocks = []
        for sid in kb.relation_targets(conn, task_id, kb.RELATION_VERIFIES):
            subject = kb.get_task(conn, sid)
            if subject is None:
                continue
            lines = [
                f"--- SUBJECT {subject.id} ---",
                f"Title: {subject.title}",
                f"Status: {subject.status}; assignee: {subject.assignee or '-'}; "
                f"tenant: {subject.tenant or 'shared / none'}",
                *(
                    [
                        f"Subject workspace (the real source under verification): {subject.workspace_path}",
                        "This path is an authorized READ-ONLY verification target: inspect and run "
                        "read-only checks against it, but do not write to it. Your own working "
                        "directory is separate scratch and is not the subject.",
                    ]
                    if subject.workspace_path
                    else []
                ),
                "Body:",
                _clip(subject.body or "(no body)", _SUBJECT_TEXT_CAP),
                "Latest handoff summary (the implementer's own claim; verify it, do not trust it):",
                _clip(kb.latest_summary(conn, sid) or "(none)", _SUBJECT_TEXT_CAP),
            ]
            comments = kb.list_comments(conn, sid)[-_SUBJECT_COMMENTS:]
            if comments:
                lines.append(f"Most recent comments ({len(comments)}):")
                lines += [f"[{c.author}] {_clip(c.body, _SUBJECT_COMMENT_CAP)}" for c in comments]
            attachments = kb.list_attachments(conn, sid)
            lines.append("Attachments (read by absolute path):" if attachments else "Attachments: none")
            lines += [f"- {a.stored_path} ({a.size} bytes)" for a in attachments]
            blocks.append("\n".join(lines))
    except Exception:
        return ""
    if not blocks:
        return ""
    return "\n\n".join([
        "SUBJECT CONTEXT (supplied by the Hermes launcher from the live board, not by the card):",
        *blocks,
    ])


def _build_codex_verifier_prompt(task: kb.Task, recovery_scope: str = "", subject_context: str = "") -> str:
    return "\n".join([
        "You are Atlas, the independent Codex verification executor for one Hermes Kanban task.",
        "This is a READ-ONLY verification lane. Do not edit files, commit, deploy, or mutate services/databases.",
        *([recovery_scope] if recovery_scope else []),
        "Re-derive only the requested checks independently from the narrow evidence/sources named by the acceptance criteria and report falsifiable evidence.",
        "Do not trust an implementer's self-report when the task asks you to verify it.",
        "SCOPE GUARDRAIL — deny-by-default exploration:",
        "- Inspect only the subject task, its attached evidence, and exact files/paths/state explicitly named by the verification brief.",
        "- Do NOT perform schema discovery, repository/history searches, profile enumeration, broad filesystem/database inspection, or code-mode exploration unless an explicit acceptance criterion requires that exact action.",
        "- If a preferred utility is unavailable, use the narrowest equivalent method against the same named source; do not widen scope to discover alternatives.",
        "- Stop as soon as every explicit acceptance criterion has enough evidence for PASS/FAIL. Additional investigation after that point is out of scope.",
        "- If an acceptance criterion cannot be checked from the authorized sources, return BLOCKER/FAIL for that criterion rather than exploring unrelated state.",
        "",
        f"Task ID: {task.id}",
        f"Task title: {task.title}",
        f"Tenant: {task.tenant or 'shared / none'}",
        f"Target workspace/path: {task.workspace_path or '(none; use task brief paths)'}",
        "The verifier process itself runs from a governed scratch directory. Read the target path by absolute path when the brief requires it.",
        "",
        "Verification brief / acceptance criteria:",
        task.body or "(no body)",
        *(["", subject_context] if subject_context else []),
        "",
        "End with a concise structured verdict: PASS/FAIL per requested item, evidence, and explicit GO/NO-GO when applicable.",
        "The FINAL line must be exactly one of: ATLAS_VERDICT: PASS or ATLAS_VERDICT: FAIL.",
    ])


def _build_claude_verifier_prompt(task: kb.Task, recovery_scope: str = "", subject_context: str = "") -> str:
    """Mirrors ``_build_codex_verifier_prompt`` for the claude_verify lane.

    Same read-only posture, same deny-by-default scope guardrail, same
    required-item framing. Only the executor name and the final anchored
    verdict marker differ (``CLAUDE_VERDICT`` rather than ``ATLAS_VERDICT``,
    so :func:`_claude_verifier_verdict` can never be confused by a stray
    Atlas-formatted line in quoted/pasted evidence).
    """
    return "\n".join([
        "You are the independent Claude verification executor for one Hermes Kanban task.",
        "This is a READ-ONLY verification lane. Do not edit files, commit, deploy, or mutate services/databases.",
        *([recovery_scope] if recovery_scope else []),
        "Re-derive only the requested checks independently from the narrow evidence/sources named by the acceptance criteria and report falsifiable evidence.",
        "Do not trust an implementer's self-report when the task asks you to verify it.",
        "SCOPE GUARDRAIL — deny-by-default exploration:",
        "- Inspect only the subject task, its attached evidence, and exact files/paths/state explicitly named by the verification brief.",
        "- Do NOT perform schema discovery, repository/history searches, profile enumeration, broad filesystem/database inspection, or code-mode exploration unless an explicit acceptance criterion requires that exact action.",
        "- If a preferred utility is unavailable, use the narrowest equivalent method against the same named source; do not widen scope to discover alternatives.",
        "- Stop as soon as every explicit acceptance criterion has enough evidence for PASS/FAIL. Additional investigation after that point is out of scope.",
        "- If an acceptance criterion cannot be checked from the authorized sources, return BLOCKER/FAIL for that criterion rather than exploring unrelated state.",
        "",
        f"Task ID: {task.id}",
        f"Task title: {task.title}",
        f"Tenant: {task.tenant or 'shared / none'}",
        f"Target workspace/path: {task.workspace_path or '(none; use task brief paths)'}",
        "The verifier process itself runs from a governed scratch directory. Read the target path by absolute path when the brief requires it.",
        "",
        "Verification brief / acceptance criteria:",
        task.body or "(no body)",
        *(["", subject_context] if subject_context else []),
        "",
        "End with a concise structured verdict: PASS/FAIL per requested item, evidence, and explicit GO/NO-GO when applicable.",
        "The FINAL line must be exactly one of: CLAUDE_VERDICT: PASS or CLAUDE_VERDICT: FAIL.",
    ])


def _extract_codex_result(stdout: str) -> str:
    text = (stdout or "").strip()
    marker = "--- last message ---"
    if marker in text:
        last = text.rsplit(marker, 1)[1].strip()
        if last:
            return last
    return _truncate(text) if text else "Codex verifier completed with no textual result."


def _atlas_verdict(result: str) -> Optional[bool]:
    """Parse the required final Atlas verdict line. Missing/ambiguous fails closed."""
    lines = [line.strip() for line in (result or "").splitlines() if line.strip()]
    if not lines:
        return None
    final = lines[-1]
    if final == "ATLAS_VERDICT: PASS":
        return True
    if final == "ATLAS_VERDICT: FAIL":
        return False
    return None


def _claude_verifier_verdict(result: str) -> Optional[bool]:
    """Parse the required final Claude-verifier verdict line. Mirrors ``_atlas_verdict``."""
    lines = [line.strip() for line in (result or "").splitlines() if line.strip()]
    if not lines:
        return None
    final = lines[-1]
    if final == "CLAUDE_VERDICT: PASS":
        return True
    if final == "CLAUDE_VERDICT: FAIL":
        return False
    return None


def _extract_claude_result(stdout: str) -> str:
    text = (stdout or "").strip()
    if not text:
        return "Claude executor completed with no textual result."
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            for key in ("result", "message", "content"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    except Exception:
        pass
    return _truncate(text)


def _snapshot_workspace(cwd: str) -> dict[str, tuple[int, int]]:
    root = Path(cwd)
    out: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return out
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            st = path.stat()
            out[str(rel)] = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            continue
    return out


def _changed_workspace_files(cwd: str, before: dict[str, tuple[int, int]]) -> list[Path]:
    root = Path(cwd)
    changed: list[Path] = []
    if not root.is_dir():
        return changed
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            st = path.stat()
            sig = (int(st.st_mtime_ns), int(st.st_size))
            if before.get(str(rel)) != sig:
                changed.append(path)
        except OSError:
            continue
    return sorted(changed, key=lambda p: str(p))


def _claim_direct_claude_attempt(conn, task_id: str, run_id: Optional[int]) -> bool:
    if run_id is None:
        raise RuntimeError("Claude executor task has no active run")
    kind = "claude_executor_started"
    with kb.write_txn(conn):
        current = conn.execute(
            "SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if (
            current is None
            or current["status"] != "running"
            or current["current_run_id"] is None
            or int(current["current_run_id"]) != int(run_id)
        ):
            raise RuntimeError("stale Claude executor run")
        prior = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? AND run_id = ? LIMIT 1",
            (task_id, kind, run_id),
        ).fetchone()
        if prior is not None:
            return False
        kb._append_event(
            conn, task_id, kind, {"executor": "claude"}, run_id=run_id
        )
    return True


def _claim_codex_verifier_attempt(conn, task_id: str, run_id: Optional[int]) -> bool:
    if run_id is None:
        raise RuntimeError("Codex verifier task has no active run")
    kind = "codex_verifier_started"
    with kb.write_txn(conn):
        current = conn.execute(
            "SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if (
            current is None
            or current["status"] != "running"
            or current["current_run_id"] is None
            or int(current["current_run_id"]) != int(run_id)
        ):
            raise RuntimeError("stale Codex verifier run")
        prior = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? AND run_id = ? LIMIT 1",
            (task_id, kind, run_id),
        ).fetchone()
        if prior is not None:
            return False
        kb._append_event(conn, task_id, kind, {"executor": "codex"}, run_id=run_id)
    return True


def _claim_claude_verifier_attempt(conn, task_id: str, run_id: Optional[int]) -> bool:
    """Mirrors ``_claim_codex_verifier_attempt`` for the claude_verify lane.

    Writes the ``claude_verifier_started`` event ``_attested_verifier_run``
    (``hermes_cli.kanban_db``) requires before any verdict from this run can
    be returned to the subject.
    """
    if run_id is None:
        raise RuntimeError("Claude verifier task has no active run")
    kind = "claude_verifier_started"
    with kb.write_txn(conn):
        current = conn.execute(
            "SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if (
            current is None
            or current["status"] != "running"
            or current["current_run_id"] is None
            or int(current["current_run_id"]) != int(run_id)
        ):
            raise RuntimeError("stale Claude verifier run")
        prior = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? AND run_id = ? LIMIT 1",
            (task_id, kind, run_id),
        ).fetchone()
        if prior is not None:
            return False
        kb._append_event(conn, task_id, kind, {"executor": "claude"}, run_id=run_id)
    return True


# Automatic evidence harvesting is scoped to a workspace the task owns. On
# 2026-09-14 (t_b8d62378 runs 2822/2824/2826) a card whose ``dir`` workspace was
# the shared HERMES_HOME attached the live kanban.db WAL, broad agent/gateway
# logs and a company-owned orion-api.log as "changed workspace files". Anything
# outside a task-owned workspace must be written deliberately into the task's
# attachment directory; log, database, bytecode and credential classes are
# never harvested even inside one.
_HARVEST_DENIED_DIRS = frozenset({"__pycache__", ".git", "logs", "log", "node_modules", "secrets"})
_HARVEST_DENIED_SUFFIXES = (
    ".log", ".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3",
    ".sqlite-wal", ".sqlite-shm", ".pyc", ".pyo", ".pem", ".key",
)


def _task_owned_workspace(task: kb.Task) -> Optional[Path]:
    """The workspace root when it belongs to this task alone, else ``None``."""
    if not task.workspace_path:
        return None
    root = Path(task.workspace_path).expanduser().resolve(strict=False)
    if root == (kb.tenant_workspaces_root(task.tenant) / task.id).resolve(strict=False):
        return root
    if (
        task.workspace_kind == "worktree"
        and root.name == task.id
        and root.parent.name == ".worktrees"
    ):
        return root
    return None


def _harvestable(path: Path, root: Path) -> bool:
    try:
        rel = path.resolve(strict=False).relative_to(root)
    except ValueError:
        return False
    if any(part in _HARVEST_DENIED_DIRS for part in rel.parts[:-1]):
        return False
    name = path.name.lower()
    return not (
        name.startswith(".env")
        or name.endswith(_HARVEST_DENIED_SUFFIXES)
        or ".log." in name
    )


def _attach_changed_files(conn, task_id: str, files: list[Path]) -> list[str]:
    attached: list[str] = []
    for path in files[:20]:
        try:
            data = path.read_bytes()
            kb.store_attachment_bytes(
                conn,
                task_id,
                path.name,
                data,
                uploaded_by="claude-lane",
            )
            attached.append(str(path))
        except Exception:
            # Attachment evidence is best-effort except when the task body
            # explicitly requires an attachment; the caller checks that case.
            continue
    return attached


def _register_attachment_dir_files(conn, task_id: str) -> list[str]:
    """Register files already written into this task's canonical attachment dir.

    Direct executors sometimes know the canonical attachment path and write the
    requested artifact there themselves. The blob is valid evidence, but the
    notifier/completion gate reads ``task_attachments`` rows, not the filesystem
    alone. Register any untracked regular files in that task-scoped directory
    without copying or renaming them. Idempotent on stored_path.
    """
    root = kb.task_attachments_dir_for(conn, task_id)
    if not root.is_dir():
        return []
    try:
        known = {
            str(Path(a.stored_path).resolve())
            for a in kb.list_attachments(conn, task_id)
            if getattr(a, "stored_path", None)
        }
    except Exception:
        known = set()
    registered: list[str] = []
    for path in sorted(root.iterdir(), key=lambda x: x.name):
        try:
            if not path.is_file() or path.name.startswith("."):
                continue
            resolved = str(path.resolve())
            if resolved in known:
                continue
            kb.add_attachment(
                conn, task_id, filename=path.name, stored_path=resolved,
                size=path.stat().st_size, uploaded_by="claude-lane",
            )
            known.add(resolved)
            registered.append(resolved)
        except Exception:
            continue
    return registered


_CODEX_RESET_RE = re.compile(
    r"try again at\s+(?:(?P<date>[A-Za-z]{3,9}\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})\s+)?"
    r"(?P<time>\d{1,2}:\d{2}\s*[AP]M)",
    re.IGNORECASE,
)


def _parse_codex_reset_at(text: str, now: Optional[float] = None) -> Optional[int]:
    """Epoch seconds of Codex's "try again at ..." time, or None.

    Codex prints host-local wall time, e.g. "try again at 7:16 PM." or
    "try again at Oct 17th, 2026 3:00 PM.". A bare time already past means
    tomorrow. Anything unparseable returns None so the caller keeps the
    existing fixed cooldown.
    """
    m = _CODEX_RESET_RE.search(text or "")
    if not m:
        return None
    now_dt = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
    try:
        clock = datetime.strptime(re.sub(r"\s+", " ", m.group("time").upper()), "%I:%M %p")
        if m.group("date"):
            month, day, year = re.sub(r"(\d)(st|nd|rd|th)", r"\1", m.group("date")).replace(",", "").split()
            date = datetime.strptime(f"{month[:3]} {day} {year}", "%b %d %Y")
            target = date.replace(
                hour=clock.hour, minute=clock.minute, tzinfo=now_dt.tzinfo,
            )
        else:
            target = now_dt.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
            if target <= now_dt:
                target += timedelta(days=1)
    except ValueError:
        return None
    return int(target.timestamp())


def _capacity_exhausted_markers(text: str) -> bool:
    """True when *text* (lowercased attempt stdout/stderr/error) names a provider
    usage/rate limit rather than a genuine verification failure."""
    return any(marker in text for marker in (
        "you've hit your usage limit",
        "you have hit your usage limit",
        "usage limit has been reached",
        "usage_limit_reached",
        "rate limit",
        "rate_limit",
    ))


def _handle_verifier_capacity_exhaustion(
    conn, task_id: str, *, lane_label: str, comment_author: str,
    expected_run_id: int, capacity_text: str, execution_id: Optional[str],
) -> int:
    """Shared capacity-exhaustion handling for both verifier lanes.

    Christopher's 2026-10-25 authorization (t_ab80ef2a): try the deterministic
    one-time lane swap FIRST (:func:`kb.swap_verifier_lane_once`) so a Claude
    capacity failure falls over to Codex, and vice versa, with no human in
    the loop and no LLM judgment call. Only when the swap itself declines
    (already swapped once on this subject, or the other lane is also
    unavailable to try) does this fall back to the prior behaviour: a neutral
    ``defer_rate_limited_task`` that preserves failure counters and lets the
    board's own cooldown/backoff retry the SAME lane later.
    """
    reason = f"{lane_label} provider capacity exhausted"
    reset_at = _parse_codex_reset_at(capacity_text) if lane_label == "Codex" else None
    if reset_at:
        reason += time.strftime(" (provider reset %Y-%m-%d %H:%M %Z)", time.localtime(reset_at))
    swapped_to = None
    try:
        swapped_to = kb.swap_verifier_lane_once(conn, task_id, reason=reason)
    except Exception:  # pragma: no cover - defensive; never worse than no swap
        swapped_to = None
    if swapped_to is not None:
        kb.add_comment(
            conn, task_id, author=comment_author,
            body=(
                f"{reason}; deterministically swapped to a new verifier "
                f"({swapped_to}) on the other independent-verifier lane."
            ),
        )
        return 0
    ok = kb.defer_rate_limited_task(
        conn, task_id, reason=reason + "; deferred without failure credit",
        expected_run_id=expected_run_id, execution_id=execution_id, reset_at=reset_at,
    )
    if ok:
        kb.add_comment(
            conn, task_id, author=comment_author,
            body=reason + " and the lane swap was not available (already swapped, or no sibling"
            " verifier could be opened); deferred without failure credit"
            + (f" [execution {execution_id}]" if execution_id else ""),
        )
    return 0 if ok else 1


def run_codex_verifier(task_id: str) -> int:
    """Run one independent verifier with writable scratch, read-only target access."""
    conn = kb.connect()
    try:
        task = kb.get_task(conn, task_id)
        if task is None or task.executor_lane != kb.EXECUTOR_LANE_CODEX_VERIFY:
            return 1
        expected_run_id = task.current_run_id
        if expected_run_id is None:
            return 1
        try:
            # Verifiers execute from the governed Kanban scratch root regardless
            # of the target repository path. This preserves execution.allowed_roots
            # while Codex may inspect the target by absolute path without making it writable.
            verifier_cwd = kb.tenant_workspaces_root(task.tenant) / task.id / "atlas-verify"
            verifier_cwd.mkdir(parents=True, exist_ok=True)
            cwd = str(verifier_cwd)
        except Exception as exc:
            return 0 if kb.block_task(
                conn, task_id, reason=f"Codex verifier scratch workspace resolution failed: {exc}",
                kind="needs_input", expected_run_id=expected_run_id,
            ) else 1
        timeout = int(task.max_runtime_seconds or DEFAULT_ATTEMPT_TIMEOUT_SECONDS)
        started_at = time.time()
        try:
            should_run = _claim_codex_verifier_attempt(conn, task_id, expected_run_id)
        except RuntimeError:
            return 1
        if not should_run:
            return 1
        attempt = _invoke_codex_verifier(
            _build_codex_verifier_prompt(
                task, _verifier_recovery_scope(conn, task_id), _verifier_subject_context(conn, task_id),
            ),
            cwd, timeout, task_id=task_id,
        )
        if not attempt.ok:
            if attempt.revoked:
                # The supervisor ended this run because the card stopped
                # being ours (cancelled/archived, replaced by another run, or
                # orphaned past the handoff grace). Write nothing to the
                # card: it is no longer this run's to route.
                return 1
            _capacity_text = "\n".join(
                part for part in (attempt.stdout, attempt.stderr, attempt.error or "") if part
            ).lower()
            if _capacity_exhausted_markers(_capacity_text):
                return _handle_verifier_capacity_exhaustion(
                    conn, task_id, lane_label="Codex", comment_author="atlas-codex-lane",
                    expected_run_id=expected_run_id, capacity_text=_capacity_text,
                    execution_id=attempt.execution_id,
                )
            reason = "Codex verifier failed or timed out.\n\n" + attempt.evidence
            # Bounded auto-retry FIRST (t_c645f27d/t_820c2104, 2026-11-04): the
            # verifier's own tool crashed -- no verdict, no FAIL -- so a retry
            # is cheap and does not touch verdict semantics at all. Only once
            # the retry budget is exhausted does this fall back to the
            # existing block_task escalation, unchanged.
            retried = kb.verifier_execution_crash_retry(
                conn, task_id, expected_run_id=expected_run_id, reason=reason,
                infrastructure=attempt.infrastructure,
                event_payload_extra={
                    "execution_id": attempt.execution_id,
                    "execution_status": attempt.execution_status,
                },
            )
            if retried:
                kb.add_comment(
                    conn, task_id, author="atlas-codex-lane",
                    body=attempt.evidence + "\n\n(bounded auto-retry: returned to the queue; "
                    "no verdict produced, not a FAIL)",
                )
                return 0
            ok = kb.block_task(
                conn, task_id, reason=reason, kind="needs_input",
                expected_run_id=expected_run_id,
                event_payload_extra={
                    "execution_id": attempt.execution_id,
                    "execution_status": attempt.execution_status,
                    "failure_class": (
                        "infrastructure" if attempt.infrastructure else "implementation"
                    ),
                },
            )
            if ok:
                kb.add_comment(conn, task_id, author="atlas-codex-lane", body=attempt.evidence)
            return 0 if ok else 1
        result = _extract_codex_result(attempt.stdout)
        summary = result[:4000]
        verdict = _atlas_verdict(result)
        if verdict is None:
            reason = (
                "Atlas verification result is missing the required final "
                "ATLAS_VERDICT line.\n\n" + result
            )
            ok = kb.block_task(
                conn, task_id, reason=reason, kind="needs_input",
                expected_run_id=expected_run_id,
            )
            if ok:
                kb.add_comment(conn, task_id, author="atlas-codex-lane", body=result)
            return 0 if ok else 1
        # PASS and FAIL are both successful verifier executions. The verifier
        # artifact must complete so complete_task's post-commit return hook can
        # route the machine-readable VERDICT back to the subject. Blocking the
        # verifier on FAIL strands a valid unfavorable verdict on the child.
        metadata = {
            "executor_lane": "codex_verify",
            "executor": "codex",
            "sandbox": "workspace-write-scratch; target-read-only",
            "duration_seconds": round(time.time() - started_at, 1),
        }
        try:
            ok = kb.complete_task(
                conn, task_id, result=result, summary=summary, metadata=metadata,
                expected_run_id=expected_run_id,
            )
        except kb.VerificationRequiredError:
            handed_off = _handoff_for_verification(
                conn, task_id, summary=summary, evidence=attempt.evidence,
                metadata=metadata, expected_run_id=expected_run_id,
                author="atlas-codex-lane",
            )
            return 0 if handed_off else 1
        if ok:
            kb.add_comment(conn, task_id, author="atlas-codex-lane", body=attempt.evidence)
        return 0 if ok else 1
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_claude_verifier(task_id: str) -> int:
    """Run one independent Claude verifier with writable scratch, read-only target access.

    Mirrors ``run_codex_verifier`` structurally. Christopher's 2026-10-25
    authorization (t_ab80ef2a) makes Claude the DEFAULT independent-verifier
    lane; this is the executor it dispatches to. A usage/rate-limit failure
    here falls over to Codex deterministically via
    ``_handle_verifier_capacity_exhaustion`` -> ``kb.swap_verifier_lane_once``.
    """
    conn = kb.connect()
    try:
        task = kb.get_task(conn, task_id)
        if task is None or task.executor_lane != kb.EXECUTOR_LANE_CLAUDE_VERIFY:
            return 1
        expected_run_id = task.current_run_id
        if expected_run_id is None:
            return 1
        try:
            # Same scratch-root posture as the Codex verifier: never the
            # target repository path, which stays read-only by omission.
            verifier_cwd = kb.tenant_workspaces_root(task.tenant) / task.id / "claude-verify"
            verifier_cwd.mkdir(parents=True, exist_ok=True)
            cwd = str(verifier_cwd)
        except Exception as exc:
            return 0 if kb.block_task(
                conn, task_id, reason=f"Claude verifier scratch workspace resolution failed: {exc}",
                kind="needs_input", expected_run_id=expected_run_id,
            ) else 1
        timeout = int(task.max_runtime_seconds or DEFAULT_ATTEMPT_TIMEOUT_SECONDS)
        started_at = time.time()
        try:
            should_run = _claim_claude_verifier_attempt(conn, task_id, expected_run_id)
        except RuntimeError:
            return 1
        if not should_run:
            return 1
        attempt = _invoke_claude_verifier(
            _build_claude_verifier_prompt(
                task, _verifier_recovery_scope(conn, task_id), _verifier_subject_context(conn, task_id),
            ),
            cwd, timeout, task_id=task_id,
        )
        if not attempt.ok:
            if attempt.revoked:
                return 1
            _capacity_text = "\n".join(
                part for part in (attempt.stdout, attempt.stderr, attempt.error or "") if part
            ).lower()
            if _capacity_exhausted_markers(_capacity_text):
                return _handle_verifier_capacity_exhaustion(
                    conn, task_id, lane_label="Claude", comment_author="claude-verify-lane",
                    expected_run_id=expected_run_id, capacity_text=_capacity_text,
                    execution_id=attempt.execution_id,
                )
            reason = "Claude verifier failed or timed out.\n\n" + attempt.evidence
            retried = kb.verifier_execution_crash_retry(
                conn, task_id, expected_run_id=expected_run_id, reason=reason,
                infrastructure=attempt.infrastructure,
                event_payload_extra={
                    "execution_id": attempt.execution_id,
                    "execution_status": attempt.execution_status,
                },
            )
            if retried:
                kb.add_comment(
                    conn, task_id, author="claude-verify-lane",
                    body=attempt.evidence + "\n\n(bounded auto-retry: returned to the queue; "
                    "no verdict produced, not a FAIL)",
                )
                return 0
            ok = kb.block_task(
                conn, task_id, reason=reason, kind="needs_input",
                expected_run_id=expected_run_id,
                event_payload_extra={
                    "execution_id": attempt.execution_id,
                    "execution_status": attempt.execution_status,
                    "failure_class": (
                        "infrastructure" if attempt.infrastructure else "implementation"
                    ),
                },
            )
            if ok:
                kb.add_comment(conn, task_id, author="claude-verify-lane", body=attempt.evidence)
            return 0 if ok else 1
        result = _extract_claude_result(attempt.stdout)
        summary = result[:4000]
        verdict = _claude_verifier_verdict(result)
        if verdict is None:
            reason = (
                "Claude verification result is missing the required final "
                "CLAUDE_VERDICT line.\n\n" + result
            )
            ok = kb.block_task(
                conn, task_id, reason=reason, kind="needs_input",
                expected_run_id=expected_run_id,
            )
            if ok:
                kb.add_comment(conn, task_id, author="claude-verify-lane", body=result)
            return 0 if ok else 1
        # PASS and FAIL are both successful verifier executions -- see the
        # matching comment in run_codex_verifier for why FAIL still completes.
        metadata = {
            "executor_lane": "claude_verify",
            "executor": "claude",
            "sandbox": "workspace-write-scratch; target-read-only",
            "duration_seconds": round(time.time() - started_at, 1),
        }
        try:
            ok = kb.complete_task(
                conn, task_id, result=result, summary=summary, metadata=metadata,
                expected_run_id=expected_run_id,
            )
        except kb.VerificationRequiredError:
            handed_off = _handoff_for_verification(
                conn, task_id, summary=summary, evidence=attempt.evidence,
                metadata=metadata, expected_run_id=expected_run_id,
                author="claude-verify-lane",
            )
            return 0 if handed_off else 1
        if ok:
            kb.add_comment(conn, task_id, author="claude-verify-lane", body=attempt.evidence)
        return 0 if ok else 1
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_claude_executor(task_id: str) -> int:
    """Run one ordinary task directly through Claude Code, no Hermes agent loop."""
    conn = kb.connect()
    try:
        task = kb.get_task(conn, task_id)
        if task is None or task.executor_lane != kb.EXECUTOR_LANE_CLAUDE:
            return 1
        expected_run_id = task.current_run_id
        if expected_run_id is None:
            return 1
        cwd = task.workspace_path or "."
        timeout = int(task.max_runtime_seconds or DEFAULT_ATTEMPT_TIMEOUT_SECONDS)
        started_at = time.time()

        try:
            should_run = _claim_direct_claude_attempt(conn, task_id, expected_run_id)
        except RuntimeError:
            return 1
        if not should_run:
            return 1

        requires_attachment = "attach" in (task.body or "").lower()
        harvest_root = _task_owned_workspace(task)
        track_files = harvest_root is not None and (
            task.workspace_kind == "scratch" or requires_attachment
        )
        before = _snapshot_workspace(str(harvest_root)) if track_files else {}
        attempt = _invoke_claude(
            _build_claude_task_prompt(task, _task_context(conn, task)), cwd, timeout, task_id=task_id,
        )

        # ``attempt.ok`` rather than ``returncode == 0``: the supervisor's
        # status is the authority on whether the executor finished. A
        # controller-lost or terminated execution can leave a zero behind,
        # and treating that as success is exactly the split-brain this lane
        # was rewired to end.
        if not attempt.ok:
            if attempt.revoked:
                # A revoked contract is NOT a resume instruction. The board
                # cancelled or archived this card, handed it to another run,
                # or left it outside running past the handoff grace while the
                # CLI was still working; the decision already exists and any write
                # from here — a block, a comment — would land on a run that is
                # not ours. The execution ledger holds the durable record.
                return 1
            # An infrastructure termination is a RESUME instruction, not a
            # verdict on the work: the workspace, the session transcript and
            # any attachments the attempt already produced are intact, and the
            # next attempt must continue from them rather than restart
            # diagnosis from zero. Say so on the card, because the card is the
            # only thing the next executor reads.
            if attempt.infrastructure:
                reason = (
                    "Direct Claude executor was terminated by the control "
                    "plane (infrastructure), not by a failure of the work. "
                    "Resume from the preserved workspace and evidence; do not "
                    "restart from zero.\n\n"
                ) + attempt.evidence
            else:
                reason = (
                    "Direct Claude executor failed or timed out.\n\n"
                    + attempt.evidence
                )
            ok = kb.block_task(
                conn,
                task_id,
                reason=reason,
                kind="needs_input",
                expected_run_id=expected_run_id,
                event_payload_extra={
                    "execution_id": attempt.execution_id,
                    "execution_status": attempt.execution_status,
                    "failure_class": (
                        "infrastructure" if attempt.infrastructure else "implementation"
                    ),
                },
            )
            if ok:
                kb.add_comment(
                    conn, task_id, author="claude-lane", body=attempt.evidence
                )
            return 0 if ok else 1

        changed = [
            path for path in _changed_workspace_files(str(harvest_root), before)
            if _harvestable(path, harvest_root)
        ] if track_files else []
        attached = _attach_changed_files(conn, task_id, changed) if changed else []
        # A direct executor may write an artifact straight into the canonical
        # per-task attachment directory. Register those files as first-class
        # task_attachments rows instead of treating the filesystem blob as
        # missing evidence.
        registered_in_place = _register_attachment_dir_files(conn, task_id)
        try:
            has_registered_attachment = bool(kb.list_attachments(conn, task_id))
        except Exception:
            has_registered_attachment = bool(attached or registered_in_place)
        if requires_attachment and not has_registered_attachment:
            ok = kb.block_task(
                conn,
                task_id,
                reason=(
                    "Direct Claude executor exited successfully but the task required an "
                    "attached artifact and no changed workspace file was produced. "
                    f"Evidence must be written into {kb.task_attachments_dir_for(conn, task_id)}"
                    + ("" if harvest_root is not None else
                       "; this card's workspace is not task-owned, so nothing in it "
                       "is attached automatically.")
                ),
                kind="needs_input",
                expected_run_id=expected_run_id,
            )
            if ok:
                kb.add_comment(
                    conn, task_id, author="claude-lane", body=attempt.evidence
                )
            return 0 if ok else 1

        result = _extract_claude_result(attempt.stdout)
        summary = result[:4000]
        metadata = {
            "executor_lane": "claude",
            "executor": "claude",
            "duration_seconds": round(time.time() - started_at, 1),
            "changed_workspace_files": [str(p) for p in changed],
            "attached_files": attached + registered_in_place,
            "evidence_harvest": (
                "task_owned_workspace" if track_files
                else "refused_workspace_not_task_owned" if harvest_root is None
                else "not_requested"
            ),
        }
        try:
            ok = kb.complete_task(
                conn,
                task_id,
                result=result,
                summary=summary,
                metadata=metadata,
                expected_run_id=expected_run_id,
            )
        except kb.VerificationRequiredError:
            handed_off = _handoff_for_verification(
                conn, task_id,
                summary=summary,
                evidence=(
                    f"{attempt.evidence}\n\n"
                    f"Attached files: {(attached + registered_in_place) or 'none'}"
                ),
                metadata=metadata,
                expected_run_id=expected_run_id,
                author="claude-lane",
            )
            return 0 if handed_off else 1
        if ok:
            kb.add_comment(
                conn,
                task_id,
                author="claude-lane",
                body=(
                    "Direct Claude executor completed.\n\n"
                    f"{attempt.evidence}\n\n"
                    f"Attached files: {(attached + registered_in_place) or 'none'}"
                ),
            )
        return 0 if ok else 1
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _invoke_claude(
    prompt: str, cwd: str, timeout: int, *, task_id: Optional[str] = None,
) -> AttemptResult:
    """One bounded Claude attempt, under durable supervisor ownership.

    The prompt is passed to the launcher in memory and is never persisted:
    the execution record stores the command CLASS (``claude.headless``), not
    the argv. See ``exec_supervisor.Launcher``.
    """
    return _supervised_attempt(
        "claude", "claude.headless", {"prompt": prompt}, cwd, timeout,
        task_id=task_id,
    )


def _invoke_codex_verifier(
    prompt: str, cwd: str, timeout: int, *, task_id: Optional[str] = None,
) -> AttemptResult:
    """One bounded independent Codex attempt in disposable writable scratch."""
    with tempfile.NamedTemporaryFile(prefix="hermes-codex-verify-", suffix=".txt", delete=False) as tmp:
        last_message_path = tmp.name
    try:
        attempt = _supervised_attempt(
            "codex", "codex.verify",
            {"prompt": prompt, "last_message_path": last_message_path},
            cwd, timeout, task_id=task_id,
        )
    finally:
        try:
            last_message = Path(last_message_path).read_text(encoding="utf-8", errors="replace")
        except Exception:
            last_message = ""
        try:
            Path(last_message_path).unlink(missing_ok=True)
        except Exception:
            pass
    if last_message.strip():
        attempt.stdout = f"{attempt.stdout}\n--- last message ---\n{last_message}"
    return attempt


def _invoke_claude_verifier(
    prompt: str, cwd: str, timeout: int, *, task_id: Optional[str] = None,
) -> AttemptResult:
    """One bounded independent Claude attempt, disposable writable scratch.

    Mirrors ``_invoke_codex_verifier``'s sandbox posture via the
    ``claude.verify`` launcher (see ``exec_supervisor._build_claude_verify``).
    """
    return _supervised_attempt(
        "claude", "claude.verify", {"prompt": prompt}, cwd, timeout,
        task_id=task_id,
    )


def _invoke_recovery_claude(
    prompt: str, cwd: str, timeout: int, *, task_id: Optional[str] = None,
) -> AttemptResult:
    """One bounded Claude recovery attempt using the recovery-only boot path."""
    if not task_id:
        return AttemptResult("claude", None, "", "", error="recovery task id missing")
    return _supervised_attempt(
        "claude", "claude.recovery", {"prompt": prompt, "task_id": task_id},
        cwd, timeout, task_id=task_id,
    )


def _execution_policy_for(task_id: Optional[str]) -> Optional[ex.ExecutionPolicy]:
    """The policy one card's supervised executions run under.

    ``None`` means the supervisor's own live policy, whose
    ``execution.max_runtime_seconds`` is the baseline ceiling for every card.
    Only a card carrying an approved override (``kb.approved_runtime_cap``:
    the governed ladder or a named human approval) gets that ceiling raised to
    its cap. Failing to establish the approval falls back to the baseline --
    a lookup error must never grant time.
    """
    if not task_id:
        return None
    try:
        with kb.connect_closing() as conn:
            approved = kb.approved_runtime_cap(conn, task_id)
    except Exception:
        return None
    if approved is None:
        return None
    policy = ex.load_policy()
    if approved <= policy.max_runtime_seconds:
        return None
    return replace(policy, max_runtime_seconds=approved)


def _supervised_attempt(
    executor: str,
    command_class: str,
    spec: dict,
    cwd: str,
    timeout: int,
    *,
    task_id: Optional[str] = None,
) -> AttemptResult:
    """Shared body for the agentic attempts.

    A policy refusal is returned as a failed attempt rather than raised: the
    lane's contract is one bounded attempt then a decision, and a refused
    launch is a decidable outcome. It is never silently retried, and the
    refusal text names the policy code so an operator can see which bound
    said no.
    """
    try:
        result = ex.run_supervised(
            command_class=command_class,
            spec=spec,
            cwd=cwd,
            task_id=task_id,
            timeout=timeout,
            policy=_execution_policy_for(task_id),
            # This lane performs its own Gauntlet handoff after the gate runs.
            route_task=False,
        )
    except ex.ExecutionPolicyError as exc:
        return AttemptResult(
            executor, None, "", "",
            error=f"refused by execution policy ({exc.code}): {exc}",
        )
    except Exception as exc:
        return AttemptResult(executor, None, "", "", error=str(exc))
    return AttemptResult(
        executor,
        result.exit_code,
        result.stdout,
        result.stderr,
        timed_out=result.timed_out,
        error=result.error,
        execution_id=result.execution_id,
        execution_status=result.status,
    )


def _invoke_codex(
    prompt: str, cwd: str, timeout: int, *, task_id: Optional[str] = None,
) -> AttemptResult:
    """One bounded Codex attempt, under durable supervisor ownership."""
    with tempfile.NamedTemporaryFile(
        prefix="hermes-recovery-codex-", suffix=".txt", delete=False
    ) as tmp:
        last_message_path = tmp.name
    try:
        if not task_id:
            return AttemptResult("codex", None, "", "", error="recovery task id missing")
        attempt = _supervised_attempt(
            "codex", "codex.recovery",
            {"prompt": prompt, "last_message_path": last_message_path, "task_id": task_id},
            cwd, timeout, task_id=task_id,
        )
    finally:
        try:
            last_message = Path(last_message_path).read_text(
                encoding="utf-8", errors="replace"
            )
        except Exception:
            last_message = ""
        try:
            Path(last_message_path).unlink(missing_ok=True)
        except Exception:
            pass
    if last_message.strip():
        attempt.stdout = f"{attempt.stdout}\n--- last message ---\n{last_message}"
    return attempt


def _gate_argv(gate_cmd: str) -> list[str]:
    """Parse a simple gate command without invoking a shell.

    Delegates to the supervisor so there is exactly ONE definition of what a
    gate command may contain. Two copies of a security-relevant parser drift,
    and the copy that drifts is always the one that stops refusing something.

    Re-raised as ``ValueError`` to preserve this function's historical
    contract for existing callers and tests.
    """
    try:
        return ex.gate_argv(gate_cmd)
    except ex.ExecutionPolicyError as exc:
        raise ValueError(f"recovery_gate_cmd rejected: {exc}") from exc


def _run_gate(
    gate_cmd: str, cwd: str, timeout: int, *, task_id: Optional[str] = None,
) -> GateResult:
    """Run the mechanical gate under supervision.

    The gate decides whether the card may be handed off, so an ambiguous gate
    is worse than a red one: ``ok`` requires the supervisor to have observed a
    genuine ``completed`` execution with exit code 0. A gate that was
    terminated, timed out, or lost its controller is NOT green, no matter what
    exit code happened to be recorded.
    """
    try:
        result = ex.run_supervised(
            command_class="shell.gate",
            spec={"command": gate_cmd},
            cwd=cwd,
            task_id=task_id,
            timeout=timeout,
            policy=_execution_policy_for(task_id),
            route_task=False,
        )
    except ex.ExecutionPolicyError as exc:
        return GateResult(
            False, None, "",
            error=f"refused by execution policy ({exc.code}): {exc}",
        )
    except Exception as exc:
        return GateResult(False, None, "", error=str(exc))
    output = (result.stdout or "") + (result.stderr or "")
    green = result.status == ex.STATUS_COMPLETED and result.exit_code == 0
    return GateResult(
        green, result.exit_code, output, timed_out=result.timed_out,
    )


def _claim_attempt(conn, task_id: str, kind: str, run_id: Optional[int]) -> bool:
    """Durably consume one executor attempt using the existing task event log."""
    if run_id is None:
        raise RuntimeError("recovery task has no active run")
    with kb.write_txn(conn):
        current = conn.execute(
            "SELECT status, current_run_id FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if (
            current is None
            or current["status"] != "running"
            or current["current_run_id"] is None
            or int(current["current_run_id"]) != int(run_id)
        ):
            raise RuntimeError("stale recovery run")
        row = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? LIMIT 1",
            (task_id, kind),
        ).fetchone()
        if row is not None:
            return False
        kb._append_event(
            conn, task_id, kind,
            {"executor": "claude" if kind == "recovery_claude_started" else "codex"},
            run_id=run_id,
        )
    return True


def _gate_with_comments(conn, task: kb.Task, gate: GateResult) -> GateResult:
    """Append comments posted since run start to the gate output (#1861)."""
    section = _comments_since_run_start(conn, task)
    if section:
        gate.output = (gate.output or "") + "\n" + section + "\n"
    return gate


def run_claude_first_recovery(task_id: str) -> int:
    """Run the explicit Claude-first recovery lane without a Hermes agent loop."""
    conn = kb.connect()
    try:
        task = kb.get_task(conn, task_id)
        if task is None or task.executor_lane != kb.EXECUTOR_LANE_CLAUDE_RECOVERY:
            return 1
        expected_run_id = task.current_run_id
        if expected_run_id is None:
            return 1
        if not task.recovery_gate_cmd:
            return 0 if kb.block_task(
                conn, task_id,
                reason="recovery lane misconfigured: no recovery_gate_cmd set",
                kind="needs_input", expected_run_id=expected_run_id,
            ) else 1
        try:
            _gate_argv(task.recovery_gate_cmd)
        except ValueError as exc:
            return 0 if kb.block_task(
                conn, task_id,
                reason=f"recovery lane misconfigured: {exc}",
                kind="needs_input", expected_run_id=expected_run_id,
            ) else 1

        cwd = task.workspace_path or "."
        attempt_timeout = int(task.max_runtime_seconds or DEFAULT_ATTEMPT_TIMEOUT_SECONDS)
        gate_timeout = min(attempt_timeout, DEFAULT_GATE_TIMEOUT_SECONDS)
        started_at = time.time()

        # Resume/human-intervention short circuit: the prerequisite may have
        # been repaired out-of-band while this recovery task was blocked.
        # Always test the deterministic gate before consuming another bounded
        # executor attempt. If it is already green, close through the recovery
        # lane with gate evidence and let normal dependency promotion proceed.
        pre_gate = _gate_with_comments(conn, task, _run_gate(
            task.recovery_gate_cmd, cwd, gate_timeout, task_id=task_id,
        ))
        if pre_gate.ok:
            return 0 if _complete(
                conn, task_id,
                summary="Recovery lane: gate already green at resume; no executor attempt required.",
                attempts=[], gate=pre_gate,
                started_at=started_at, expected_run_id=expected_run_id,
            ) else 1

        try:
            run_claude = _claim_attempt(
                conn, task_id, "recovery_claude_started", expected_run_id
            )
        except RuntimeError:
            return 1
        claude_attempt = (
            _invoke_recovery_claude(
                _build_repair_prompt(task), cwd, attempt_timeout, task_id=task_id,
            )
            if run_claude
            else AttemptResult(
                "claude", None, "", "",
                error="prior Claude attempt already recorded; not repeated",
            )
        )
        claude_gate = _gate_with_comments(conn, task, _run_gate(
            task.recovery_gate_cmd, cwd, gate_timeout, task_id=task_id,
        ))
        if claude_gate.ok:
            return 0 if _complete(
                conn, task_id,
                summary="Recovery lane: Claude repair verified gate green.",
                attempts=[claude_attempt], gate=claude_gate,
                started_at=started_at, expected_run_id=expected_run_id,
            ) else 1

        try:
            run_codex = _claim_attempt(
                conn, task_id, "recovery_codex_started", expected_run_id
            )
        except RuntimeError:
            return 1
        codex_attempt = (
            _invoke_codex(
                _build_repair_prompt(task, prior_evidence=claude_attempt.evidence),
                cwd, attempt_timeout, task_id=task_id,
            )
            if run_codex
            else AttemptResult(
                "codex", None, "", "",
                error="prior Codex attempt already recorded; not repeated",
            )
        )
        codex_gate = _gate_with_comments(conn, task, _run_gate(
            task.recovery_gate_cmd, cwd, gate_timeout, task_id=task_id,
        ))
        if codex_gate.ok:
            return 0 if _complete(
                conn, task_id,
                summary="Recovery lane: Codex repair verified gate green after Claude.",
                attempts=[claude_attempt, codex_attempt], gate=codex_gate,
                started_at=started_at, expected_run_id=expected_run_id,
            ) else 1

        return 0 if _escalate(
            conn, task_id,
            attempts=[claude_attempt, codex_attempt],
            gates=[claude_gate, codex_gate],
            expected_run_id=expected_run_id,
        ) else 1
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _attach_handoff_evidence(conn, task_id, *, summary, evidence) -> None:
    """Attach the run's own evidence when the card carries none yet."""
    try:
        if kb.subject_has_evidence(conn, task_id):
            return
        body = f"# Handoff evidence for {task_id}\n\n{summary}\n\n{evidence}\n"
        kb.store_attachment_bytes(
            conn, task_id, "handoff-evidence.md", body.encode("utf-8"),
            content_type="text/markdown", uploaded_by="executor-handoff",
        )
    except Exception:
        # Never fail the handoff over this; the unroutable alarm still fires.
        return


def _handoff_for_verification(
    conn, task_id, *, summary, evidence, metadata, expected_run_id, author
) -> bool:
    """Park a gauntlet-enforced task in the review lane with its gate evidence.

    The recovery lane is an executor, so under Gauntlet enforcement it may not
    close its own card even though its gate is a mechanical (non-LLM) check.
    Rather than fail the run, hand the work off as VERIFICATION_PENDING with
    the gate output attached — that is the one legal next step, and it keeps
    the evidence with the card for whoever records the verdict.

    The verifier dispatch gate only counts an *attachment* as evidence
    (``kb.subject_has_evidence``). A run that changed no workspace files (a
    scratch drift repair, a read-only check) used to post its evidence only
    as a comment, so the verifier route never opened and the card sat in
    review forever: 6 claude-lane cards, 2026-10-01..15. The same evidence is
    now attached first, before review is requested, so the gate sees it.
    """
    _attach_handoff_evidence(conn, task_id, summary=summary, evidence=evidence)
    ok = kb.request_review(
        conn, task_id,
        summary=summary,
        metadata=metadata,
        expected_run_id=expected_run_id,
    )
    if ok:
        kb.add_comment(
            conn, task_id, author=author,
            body=(
                "Gauntlet enforcement is on for this card, so the executor "
                "cannot self-complete. Handed off for verification with the "
                f"gate evidence below.\n\n{summary}\n\n{evidence}"
            ),
        )
    return bool(ok)


def _complete(
    conn, task_id, *, summary, attempts, gate, started_at, expected_run_id
) -> bool:
    evidence = "\n\n".join(a.evidence for a in attempts) + f"\n\n{gate.evidence}"
    metadata = {
        "recovery_lane": "claude_recovery",
        "executors": [a.executor for a in attempts],
        "duration_seconds": round(time.time() - started_at, 1),
    }
    try:
        ok = kb.complete_task(
            conn, task_id,
            result=summary,
            summary=summary,
            metadata=metadata,
            expected_run_id=expected_run_id,
        )
    except kb.VerificationRequiredError:
        return _handoff_for_verification(
            conn, task_id,
            summary=summary, evidence=evidence, metadata=metadata,
            expected_run_id=expected_run_id, author="recovery-lane",
        )
    if ok:
        kb.add_comment(
            conn, task_id, author="recovery-lane", body=f"{summary}\n\n{evidence}"
        )
    return ok


def _escalate(conn, task_id, *, attempts, gates, expected_run_id) -> bool:
    evidence = "\n\n".join(
        f"{a.evidence}\n\n{g.evidence}" for a, g in zip(attempts, gates)
    )
    # Auto-repair cards (t_5d7e889e Decision C) never park for a human: the
    # next repair card replaces this one, carrying this evidence.
    try:
        if kb.supersede_auto_repair(conn, task_id, reason=evidence[:3000]):
            return True
    except Exception:
        pass
    ok = kb.block_task(
        conn, task_id,
        reason=(
            "Recovery lane exhausted: Claude and Codex each had one attempt; "
            "the gate is still red. Evidence:\n\n"
            f"{evidence}"
        ),
        kind="needs_input",
        expected_run_id=expected_run_id,
    )
    if ok:
        kb.add_comment(
            conn, task_id, author="recovery-lane",
            body="Recovery attempts exhausted; escalated for human review.",
        )
    return ok
