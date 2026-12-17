"""Breaker trip creates a repair card instead of a human hold (t_bf453ced).

Part 1/3 of the t_5d7e889e kernel decomposition. Christopher's directive is
explicit and has no attempt cap: an ORDINARY task failure that trips the
circuit breaker in ``_record_task_failure`` must create a governed repair
card (via ``create_repair_task``, on the ``claude_recovery`` executor lane so
the existing recovery lane in ``hermes_cli.recovery_lane`` runs it) and park
the subject in ``todo`` behind it -- never ``blocked``/``needs_input`` for a
human to triage.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb

_RULE = ("When a scheduled job holds a stale lock at start, do clear it before running, because the leftover lock blocked every later run.")

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _events(conn, task_id, kind=None):
    rows = kb.list_events(conn, task_id)
    if kind is None:
        return rows
    return [r for r in rows if r.kind == kind]


def _running_task(conn, assignee="default"):
    tid = kb.create_task(conn, title="ordinary work that keeps failing", assignee=assignee)
    claimed = kb.claim_task(conn, tid, claimer=assignee)
    assert claimed is not None
    return tid


class TestBreakerTripCreatesRepair:
    def test_trip_creates_linked_repair_not_needs_input(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)

            blocked = kb._record_task_failure(
                conn, tid, "boom: subprocess exited 1",
                outcome="crashed", failure_limit=1,
            )
            assert blocked is True

            task = kb.get_task(conn, tid)
            # Never a human hold for an ordinary failure.
            assert task.block_kind != "needs_input"
            # Parked in todo, gated on the repair, not left 'blocked'.
            assert task.status == "todo"

            incoming_repairs = kb.task_relations(
                conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
            )
            assert len(incoming_repairs) == 1
            repair_id = incoming_repairs[0]["from_task_id"]

            repair = kb.get_task(conn, repair_id)
            assert repair.executor_lane == kb.EXECUTOR_LANE_CLAUDE_RECOVERY
            # Decision B: every auto-repair is Erika's, under the ONE durable
            # "Operational Error Repairs" umbrella.
            assert repair.recovery_owner == "erika"
            [umbrella_id] = kb.relation_targets(conn, repair_id, kb.RELATION_UMBRELLA)
            umbrella = kb.get_task(conn, umbrella_id)
            assert umbrella.title == "Operational Error Repairs"
            assert umbrella.status == "done"
            # Decision D: a real gate, not the no-op 'true'.
            assert repair.recovery_gate_cmd != "true"
            assert repair.recovery_gate_cmd.endswith(f"kanban repair-gate {tid}")
            assert kb.missing_repair_relations(conn, repair_id) == []
            assert kb.relation_targets(conn, repair_id, kb.RELATION_REPAIRS) == [tid]

            # Dependency edge actually gates the subject on the repair.
            assert repair_id in kb.parent_ids(conn, tid)

            started = _events(conn, tid, "repair_started")
            assert len(started) == 1
            payload = started[0].payload
            assert payload["repair_id"] == repair_id
            assert payload["subject_id"] == tid
            assert payload["attempt"] == 1
            assert "boom" in payload["cause"]

            # Decision C: no gave_up event/state for an ordinary failure.
            assert _events(conn, tid, "gave_up") == []
            assert len(_events(conn, tid, "failure_routed_to_repair")) == 1
            # But the human-decision comment is gone.
            comments = kb.list_comments(conn, tid)
            assert not any("human decision" in c.body for c in comments)
            assert not any(
                e.kind == "repair_start_failed" for e in _events(conn, tid)
            )

    def test_second_and_third_trips_each_open_a_fresh_repair(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)
            repair_ids = []
            for error in ("first failure", "second failure", "second failure"):
                with kb.write_txn(conn):
                    conn.execute(
                        "UPDATE tasks SET status='running' WHERE id=?", (tid,)
                    )
                kb._record_task_failure(
                    conn, tid, error, outcome="crashed", failure_limit=1,
                )
                [repair_id] = [
                    r for r in kb._repair_ids_for_subject(conn, tid)
                    if r not in repair_ids
                ]
                repair_ids.append(repair_id)
                # Real repair cards cannot close without a recorded change.
                kb.record_auto_repair(
                    conn, repair_id, root_cause="r",
                    change=f"change {len(repair_ids)}", lesson=_RULE, check="c",
                )
                # The repair ran and closed; the subject reran and failed again.
                with kb.write_txn(conn):
                    conn.execute(
                        "UPDATE tasks SET status='done' WHERE id=?", (repair_id,)
                    )

            assert len(set(repair_ids)) == 3
            started = _events(conn, tid, "repair_started")
            assert [s.payload["attempt"] for s in started] == [1, 2, 3]
            assert [s.payload["same_error_as_previous"] for s in started] == [
                False, False, True,
            ]
            umbrellas = {
                kb.relation_targets(conn, r, kb.RELATION_UMBRELLA)[0]
                for r in repair_ids
            }
            assert len(umbrellas) == 1
            # The repeated fingerprint is flagged; the fresh one is not.
            assert "SAME ERROR AGAIN" in kb.get_task(conn, repair_ids[2]).body
            assert "SAME ERROR AGAIN" not in kb.get_task(conn, repair_ids[1]).body
            assert _events(conn, tid, "gave_up") == []
            assert kb.get_task(conn, tid).block_kind != "needs_input"

    def test_trip_does_not_push_dependents_to_needs_input(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)
            dep = kb.create_task(
                conn, title="waits on the failing task", assignee="default",
                parents=[tid],
            )
            kb._record_task_failure(
                conn, tid, "boom", outcome="crashed", failure_limit=1,
            )
            dep_task = kb.get_task(conn, dep)
            assert dep_task.status == "todo"
            assert dep_task.block_kind != "needs_input"
            assert _events(conn, dep, "linked_task_gave_up") == []
            assert not any(
                "human decision" in c.body for c in kb.list_comments(conn, dep)
            )


class TestOperationalUmbrella:
    def test_umbrella_is_created_once(self, kanban_home):
        with kb.connect_closing() as conn:
            first = kb.ensure_operational_repairs_umbrella(conn)
            second = kb.ensure_operational_repairs_umbrella(conn)
            assert first == second
            rows = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE title = ?",
                ("Operational Error Repairs",),
            ).fetchone()[0]
            assert rows == 1


class TestRepairGate:
    def _tripped(self, conn, error="boom"):
        tid = _running_task(conn)
        kb._record_task_failure(conn, tid, error, outcome="crashed", failure_limit=1)
        return tid, kb.open_repair_for_subject(conn, tid)

    def test_gate_red_without_a_rule_and_status_lines_refused(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, _repair_id = self._tripped(conn)
            kb.record_auto_repair(conn, tid, root_cause="r", change="c", check="k")
            ok, reason = kb.auto_repair_gate(conn, tid)
            assert not ok and "prevention rule" in reason
            with pytest.raises(ValueError):
                kb.record_auto_repair(
                    conn, tid, root_cause="r", change="c", check="k",
                    lesson="Verification FAILED for task t_1234abcd (verifier x): no reason",
                )
            assert kb.lesson_rule_problem("fixed it") is not None
            assert kb.lesson_rule_problem(_RULE) is None

    def test_rule_is_candidate_until_subject_passes(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, repair_id = self._tripped(conn)
            kb.record_auto_repair(conn, tid, root_cause="r", change="c", check="k", lesson=_RULE)
            row = conn.execute(
                "SELECT id, active FROM task_lessons WHERE source_task_id = ? "
                "AND retired_at IS NULL", (repair_id,)).fetchone()
            assert row is not None and row["active"] == 0
            assert kb._activate_repair_lessons(conn, tid, "codex_verify:test") == [row["id"]]
            assert conn.execute("SELECT active FROM task_lessons WHERE id = ?",
                                (row["id"],)).fetchone()[0] == 1

    def test_gate_red_until_a_repair_is_recorded(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, repair_id = self._tripped(conn)
            ok, reason = kb.auto_repair_gate(conn, tid)
            assert not ok and "no repair recorded" in reason
            with pytest.raises(ValueError):
                kb.record_auto_repair(conn, tid, root_cause="x", change="", check="y")
            assert kb.record_auto_repair(
                conn, tid, root_cause="stale lock", change="clear lock on start",
                lesson=_RULE, check="reran the job",
            ) == repair_id
            ok, reason = kb.auto_repair_gate(conn, tid)
            assert ok, reason

    def test_gate_red_when_change_repeats_previous_repair(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            kb.record_auto_repair(
                conn, first, root_cause="a", change="Clear the lock", lesson=_RULE, check="c",
            )
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status='done' WHERE id=?", (first,))
                conn.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
            kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1)
            second = kb.open_repair_for_subject(conn, tid)
            assert second and second != first
            assert "Clear the lock" in kb.get_task(conn, second).body
            kb.record_auto_repair(
                conn, second, root_cause="a", change="clear  the LOCK", lesson=_RULE, check="c",
            )
            ok, reason = kb.auto_repair_gate(conn, tid)
            assert not ok and "same as previous repair" in reason
            kb.record_auto_repair(
                conn, second, root_cause="lock never released",
                change="release the lock in the finally block", lesson=_RULE, check="c",
            )
            ok, _ = kb.auto_repair_gate(conn, tid)
            assert ok

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_red_gate_after_both_attempts_opens_next_repair_not_human(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            kb.record_auto_repair(
                conn, first, root_cause="a", change="clear the lock", lesson=_RULE, check="c",
            )
            nxt = kb.supersede_auto_repair(conn, first, reason="gate still red")
            assert nxt and nxt != first
            assert kb.get_task(conn, first).status == "archived"
            subject = kb.get_task(conn, tid)
            # Never released in between: still parked, now behind the new card.
            assert subject.status == "todo"
            assert nxt in kb.parent_ids(conn, tid)
            assert first not in kb.parent_ids(conn, tid)
            assert kb.get_task(conn, nxt).block_kind != "needs_input"
            started = _events(conn, tid, "repair_started")
            assert [e.payload["attempt"] for e in started] == [1, 2]
            assert kb._REPAIR_NEW_APPROACH_PREFIX in kb.get_task(conn, nxt).body

    def test_supersede_ignores_cards_that_are_not_auto_repairs(self, kanban_home):
        with kb.connect_closing() as conn:
            other = kb.create_task(conn, title="plain card", assignee="default")
            assert kb.supersede_auto_repair(conn, other, reason="x") is None


class TestRepairLoopNoNesting:
    """2026-10-23: 26 nested "Repair: Repair: ..." cards on t_cd5937cc."""

    def _tripped(self, conn):
        tid = _running_task(conn)
        kb._record_task_failure(conn, tid, "boom", outcome="crashed", failure_limit=1)
        return tid, kb.open_repair_for_subject(conn, tid)

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_failing_repair_card_is_superseded_not_repaired(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            kb.record_auto_repair(
                conn, first, root_cause="a", change="clear the lock", lesson=_RULE, check="c",
            )
            nxt = kb._start_verifier_fail_repair(conn, first, "verifier: still broken")
            assert nxt and nxt != first
            assert kb.relation_targets(conn, nxt, kb.RELATION_REPAIRS) == [tid]
            assert kb._repair_ids_for_subject(conn, first) == []
            assert kb.get_task(conn, first).status == "archived"
            assert not kb.get_task(conn, nxt).title.startswith("Repair: Repair:")
            started = _events(conn, tid, "repair_started")
            assert [e.payload["attempt"] for e in started] == [1, 2]

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_repair_with_no_change_goes_to_diagnosis_not_new_card(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            out = kb._start_verifier_fail_repair(conn, first, "verifier: still broken")
            assert out is None
            assert kb.open_repair_for_subject(conn, tid) is None
            assert len(kb._repair_ids_for_subject(conn, tid)) == 1
            assert kb.get_task(conn, first).status == "archived"
            assert first not in kb.parent_ids(conn, tid)
            subject = kb.get_task(conn, tid)
            assert subject.status == "triage"
            assert kb.block_loop_repair_pending(conn, tid)

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_supersede_with_no_change_reports_routed(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            assert kb.supersede_auto_repair(conn, first, reason="gate red") == tid
            assert kb.get_task(conn, tid).status == "triage"

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_diagnosis_exit_is_loop_repair(self, kanban_home):
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            kb._start_verifier_fail_repair(conn, first, "still broken")
            with pytest.raises(kb.BlockLoopRepairRequired):
                kb.specify_triage_task(conn, tid, author="claude")
            kb.record_block_loop_repair(
                conn, tid, root_cause="r", change="c", check="k", author="claude",
            )
            assert kb.specify_triage_task(conn, tid, author="claude")
            assert kb.get_task(conn, tid).status in ("todo", "ready")

    def test_gate_green_when_subject_reconciled_overtaken(self, kanban_home):
        # t_0adeb90a: the repair closed its subject as overtaken; gate stayed red.
        with kb.connect_closing() as conn:
            tid, _first = self._tripped(conn)
            ok, why = kb.reconcile_overtaken_by_events(
                conn, tid, actor="claude", reason="superseded",
                evidence="other card", superseded_by=None,
            )
            assert ok, why
            ok, reason = kb.auto_repair_gate(conn, tid)
            assert ok and "overtaken" in reason

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_after_loop_repair_next_failure_gets_a_repair_card(self, kanban_home):
        # Review finding 1: diagnosis must not switch the repair lane off for good.
        with kb.connect_closing() as conn:
            tid, first = self._tripped(conn)
            kb._start_verifier_fail_repair(conn, first, "still broken")
            kb.record_block_loop_repair(
                conn, tid, root_cause="r", change="new fix", check="k", author="claude",
            )
            kb.specify_triage_task(conn, tid, author="claude")
            assert kb._last_repair_brought_new_change(conn, tid)
            nxt = kb._open_auto_repair(conn, tid, cause="fails again", trigger="t")
            assert nxt and nxt != first
            assert kb.get_task(conn, tid).status != "triage"

    def test_no_loop_flag_when_subject_is_running(self, kanban_home):
        # Review finding 2: a claimed subject is not routed, so no flag is left.
        with kb.connect_closing() as conn:
            tid = _running_task(conn)
            assert kb._route_repair_loop_to_diagnosis(
                conn, tid, cause="x", trigger="t",
            ) is False
            assert not kb.block_loop_repair_pending(conn, tid)
            assert kb.get_task(conn, tid).status == "running"


class TestRecoveryLinkageFailureLeavesSubjectUntouched:
    def test_linkage_error_emits_repair_start_failed_and_preserves_state(
        self, kanban_home, monkeypatch
    ):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)

            def _boom(*a, **k):
                raise kb.RecoveryLinkageError("forced: subject vanished mid-link")

            monkeypatch.setattr(kb, "create_repair_task", _boom)

            blocked = kb._record_task_failure(
                conn, tid, "boom again",
                outcome="crashed", failure_limit=1,
            )
            assert blocked is True

            task = kb.get_task(conn, tid)
            # Prior state (set by the trip branch itself) is left exactly as
            # it was -- no repair, no needs_input human hold either.
            assert task.status == "blocked"
            assert task.block_kind != "needs_input"
            assert kb.task_relations(
                conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
            ) == []

            failed = _events(conn, tid, "repair_start_failed")
            assert len(failed) == 1
            assert failed[0].payload["subject_id"] == tid
            assert "forced" in failed[0].payload["error"]
            assert _events(conn, tid, "repair_started") == []


class TestRepairCompletionResumesSubject:
    """Part 2/3 (t_7b99f87c): completing the repair resumes the subject."""

    @staticmethod
    def _drive_repair_to_done(conn, repair_id):
        """Full Gauntlet chain: claim -> request_review -> independent PASS.

        ``create_repair_task`` always sets ``gauntlet_enforced=True`` on a
        governed repair card (the ``declares_repair`` branch in
        ``create_task``), so a bare ``complete_task`` is refused until the
        card has gone through review and collected a VERIFIED verdict from
        an identity independent of its own assignee/implementer.
        """
        claimed = kb.claim_task(conn, repair_id)
        assert claimed is not None and claimed.status == "running"
        ok = kb.request_review(
            conn, repair_id, summary="Repair complete: fixed the subject.",
            reviewer="independent-reviewer",
            expected_run_id=claimed.current_run_id,
        )
        assert ok is True
        ok, detail = kb.record_verification(
            conn, repair_id, passed=True, verifier="independent-reviewer",
            evidence={"command": "pytest -q", "exit_code": 0},
        )
        assert (ok, detail) == (True, kb.VERIFICATION_VERIFIED)
        ok = kb.complete_task(
            conn, repair_id, summary="Repair complete: fixed the subject.",
        )
        assert ok is True

    def test_completing_repair_moves_subject_todo_to_ready_and_emits_notice(
        self, kanban_home
    ):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)

            blocked = kb._record_task_failure(
                conn, tid, "boom: subprocess exited 1",
                outcome="crashed", failure_limit=1,
            )
            assert blocked is True

            subject = kb.get_task(conn, tid)
            assert subject.status == "todo"

            incoming_repairs = kb.task_relations(
                conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
            )
            assert len(incoming_repairs) == 1
            repair_id = incoming_repairs[0]["from_task_id"]

            self._drive_repair_to_done(conn, repair_id)

            subject_after = kb.get_task(conn, tid)
            assert subject_after.status == "ready"

            resumed = _events(conn, tid, "repair_completed_subject_resumed")
            assert len(resumed) == 1
            payload = resumed[0].payload
            assert payload["repair_id"] == repair_id
            assert payload["subject_id"] == tid
            assert payload["resumed_status"] == "ready"

    def test_completing_repair_when_subject_still_gated_emits_no_notice(
        self, kanban_home
    ):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)

            kb._record_task_failure(
                conn, tid, "boom: subprocess exited 1",
                outcome="crashed", failure_limit=1,
            )
            incoming_repairs = kb.task_relations(
                conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
            )
            repair_id = incoming_repairs[0]["from_task_id"]

            # Add a second, unrelated parent dependency that is NOT done, so
            # the subject stays gated even after the repair completes.
            other_parent = kb.create_task(
                conn, title="unrelated blocking dependency", assignee="default",
            )
            kb.link_tasks(conn, other_parent, tid)

            self._drive_repair_to_done(conn, repair_id)

            subject_after = kb.get_task(conn, tid)
            # Still gated by the other undone parent -- must not have been
            # force-promoted, and no false "resumed" notice should fire.
            assert subject_after.status == "todo"
            assert _events(conn, tid, "repair_completed_subject_resumed") == []


# ---------------------------------------------------------------------------
# Part 3/3 (t_6450901b): repeated verifier FAIL creates a repair card, and a
# repair that records a change releases exactly one new verifier.
# ---------------------------------------------------------------------------

from tests.hermes_cli.test_kanban_self_review_recovery import (
    _repair_and_hand_off,
    _run_verifier,
    _subject_awaiting_verification,
)

_FAIL = "Workstation evidence file missing.\n\nVERDICT: FAIL"


def _open_verifiers(conn, tid):
    return [
        r["id"] for r in conn.execute(
            "SELECT c.id FROM task_links l JOIN tasks c ON c.id = l.child_id "
            "WHERE l.parent_id = ? AND c.executor_lane = ? "
            "AND c.status NOT IN ('done', 'archived')",
            (tid, kb.DEFAULT_INDEPENDENT_VERIFIER_LANE),
        ).fetchall()
    ]


def _open_repair(conn, tid):
    for rel in kb.task_relations(
        conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
    ):
        if kb.get_task(conn, rel["from_task_id"]).status not in ("done", "archived"):
            return rel["from_task_id"]
    return None


def _no_needs_input(conn, *ids):
    for i in ids:
        assert kb.get_task(conn, i).block_kind != "needs_input"


@pytest.fixture
def _advisory_budget(monkeypatch):
    monkeypatch.setattr(kb, "objective_attempt_budget_enforced", lambda: False)
    # These tests drive the governed repair lane, which since Christopher 2026-12-15 is
    # reached only by money/security work; the reopen-once rule is covered below.
    monkeypatch.setattr(kb, "_reopen_failed_subject_in_place", lambda *a, **k: False)


def _subject_failed_twice(conn):
    # Christopher 2026-11-26: the FIRST verifier FAIL opens the Claude
    # repair (no worker rework round), so one fail is enough now.
    tid = _subject_awaiting_verification(conn)
    _run_verifier(conn, tid, _FAIL)
    return tid


@pytest.mark.usefixtures("_advisory_budget")
class TestVerifierFailCreatesRepair:
    """Part 3/3 (t_6450901b)."""

    def test_two_fails_create_linked_repair_not_needs_input(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_failed_twice(conn)
            repair = _open_repair(conn, tid)
            assert repair is not None
            assert tid in kb.relation_targets(conn, repair, kb.RELATION_REPAIRS)
            assert repair in kb.parent_ids(conn, tid)
            started = _events(conn, tid, "repair_started")
            assert len(started) == 1
            assert started[0].payload["repair_id"] == repair
            assert started[0].payload["trigger"] == "verification_failed"
            assert "Workstation evidence file missing" in kb.get_task(conn, repair).body
            assert kb.get_task(conn, tid).status == "review"
            # More ticks never duplicate the repair.
            for _ in range(5):
                kb._ensure_independent_verifier_child(conn, tid, implementer="default")
            assert len(kb.task_relations(
                conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
            )) == 1
            _no_needs_input(conn, tid, repair)

    def test_repair_with_change_releases_one_claimable_verifier(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_failed_twice(conn)
            repair = _open_repair(conn, tid)
            assert _open_verifiers(conn, tid) == []
            TestRepairCompletionResumesSubject._drive_repair_to_done(conn, repair)

            task = kb.get_task(conn, tid)
            assert task.verification_state == kb.VERIFICATION_PENDING
            released = _events(conn, tid, "verifier_released_after_repair")
            assert len(released) == 1
            assert released[0].payload["repair_id"] == repair
            verifiers = _open_verifiers(conn, tid)
            assert len(verifiers) == 1
            assert kb._repeated_fail_anchor(conn, tid) is None
            # Claimable: the dependency gate lets it through.
            assert kb.get_task(conn, verifiers[0]).status == "ready"
            claimed = kb.claim_task(conn, verifiers[0])
            assert claimed is not None and claimed.status == "running"
            _no_needs_input(conn, tid, repair)

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_identical_change_starts_new_repair_not_verifier(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_failed_twice(conn)
            first = _open_repair(conn, tid)
            TestRepairCompletionResumesSubject._drive_repair_to_done(conn, first)
            # The released verifier fails again, twice -> next repair.
            _run_verifier(conn, tid, _FAIL)
            _repair_and_hand_off(conn, tid)
            _run_verifier(conn, tid, _FAIL)
            second = _open_repair(conn, tid)
            assert second is not None and second != first
            # Same summary text as the first repair -> identical change.
            TestRepairCompletionResumesSubject._drive_repair_to_done(conn, second)

            assert len(_events(conn, tid, "verifier_released_after_repair")) == 1
            assert len(_events(conn, tid, "repair_needs_new_approach")) == 1
            assert _open_verifiers(conn, tid) == []
            # 2026-10-23: an identical change is no new evidence, so the
            # subject goes to diagnosis (triage + loop-repair), not a third card.
            assert _open_repair(conn, tid) is None
            assert kb.get_task(conn, tid).status == "triage"
            assert kb.block_loop_repair_pending(conn, tid)
            _no_needs_input(conn, tid, first, second)

    def test_empty_change_starts_new_repair_not_verifier(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_failed_twice(conn)
            repair = _open_repair(conn, tid)
            with kb.write_txn(conn):
                kb._append_event(conn, tid, "repair_change_recorded", {"fingerprint": "x"})
            assert kb._release_verifier_after_repair(
                conn, tid, repair_id=repair, change_text="   ",
            ) is None
            assert _events(conn, tid, "verifier_released_after_repair") == []
            assert len(_events(conn, tid, "repair_needs_new_approach")) == 1
            assert kb.get_task(conn, tid).verification_state == kb.VERIFICATION_FAILED
            assert _open_verifiers(conn, tid) == []
            _no_needs_input(conn, tid)

    def test_repair_link_failure_records_event_not_needs_input(
        self, kanban_home, monkeypatch
    ):
        def _boom(*a, **k):
            raise kb.RecoveryLinkageError("forced link failure")

        monkeypatch.setattr(kb, "create_repair_task", _boom)
        with kb.connect_closing() as conn:
            tid = _subject_failed_twice(conn)
            assert _open_repair(conn, tid) is None
            failed = _events(conn, tid, "repair_start_failed")
            assert len(failed) == 1 and failed[0].payload["trigger"] == "verification_failed"


class TestNoRepairAgainstTerminalSubject:
    """t_ae87c65e root-cause fix: a subject already closed with an
    IRREVERSIBLE_DISPOSITIONS terminal state (e.g. OVERTAKEN_BY_EVENTS) must
    never get a fresh repair card opened against it.

    Before this fix, ``_open_auto_repair`` only checked for an existing open
    repair and whether the previous repair brought a new change -- it never
    checked whether the subject itself was already terminally closed. A
    repair opened against an archived/OVERTAKEN_BY_EVENTS subject is
    unwinnable by construction: ``repair-gate`` refuses to resume an
    archived subject, so the repair card can only ever end in "recovery
    attempts exhausted; escalated for human review" even though the
    underlying decision was already made and recorded as the disposition
    itself (live incident: t_0adeb90a/t_68332405 nested against archived
    t_1ee44487, 2026-10-23).
    """

    def test_open_auto_repair_skips_terminal_subject(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _running_task(conn)
            assert kb.block_task(
                conn, tid, reason="obsolete", kind="needs_input",
            )
            ok, reason = kb.reconcile_overtaken_by_events(
                conn, tid, actor="erika", reason="superseded",
                evidence="superseded by a later decision",
            )
            assert ok, reason
            task = kb.get_task(conn, tid)
            assert task.status == "archived"
            assert task.terminal_disposition == kb.DISPOSITION_OVERTAKEN_BY_EVENTS

            repair_id = kb._open_auto_repair(
                conn, tid, cause="boom", trigger="verification_failed",
            )
            assert repair_id is None

            skipped = _events(conn, tid, "repair_skipped_terminal_subject")
            assert len(skipped) == 1
            assert (
                skipped[0].payload["terminal_disposition"]
                == kb.DISPOSITION_OVERTAKEN_BY_EVENTS
            )
            # No repair card was linked against the terminal subject.
            assert kb.task_relations(
                conn, tid, relation=kb.RELATION_REPAIRS, direction="to",
            ) == []

    def test_terminal_subject_refusal_is_recorded_once_per_distinct_payload(self, kanban_home):
        """t_c74fb1e5: a caller that re-offers the same terminal subject every
        tick must not write one suppressor event per tick (7,387 in 60 days)."""
        with kb.connect_closing() as conn:
            tid = _running_task(conn)
            assert kb.block_task(conn, tid, reason="obsolete", kind="needs_input")
            ok, reason = kb.reconcile_overtaken_by_events(
                conn, tid, actor="erika", reason="superseded",
                evidence="superseded by a later decision",
            )
            assert ok, reason
            for _ in range(5):
                assert kb._open_auto_repair(
                    conn, tid, cause="boom", trigger="stall_watchdog",
                ) is None
            assert len(_events(conn, tid, "repair_skipped_terminal_subject")) == 1
            # A different trigger is a distinct refusal and is still recorded.
            kb._open_auto_repair(conn, tid, cause="boom", trigger="crashed")
            assert len(_events(conn, tid, "repair_skipped_terminal_subject")) == 2

    def test_supersede_auto_repair_also_refuses_terminal_subject(self, kanban_home):
        """Same guard applies via the supersede path (repeated gate-red repair)."""
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            repair_id = kb._open_auto_repair(
                conn, tid, cause="boom", trigger="verification_failed",
            )
            assert repair_id is not None

            # The repair gates the subject, so it cannot be blocked first;
            # archive it directly, as the live incident subject ended up.
            kb.archive_task(conn, tid)

            result = kb.supersede_auto_repair(
                conn, repair_id, reason="gate still red",
            )
            # No new repair: the subject is terminal. Christopher 2026-11-26:
            # the old repair retires as moot instead of parking for a human.
            assert result == tid
            assert kb.get_task(conn, repair_id).status == "archived"
            assert _events(conn, repair_id, "repair_moot")


# ---------------------------------------------------------------------------
# Christopher, 2026-11-04 (Erika desktop session): hard maximum of FIVE
# investigation/repair attempts per failure fingerprint, counted across
# replacement/descendant cards; a renamed child or a verifier rejection must
# not reset the count. At the cap the loop stops and records an honest
# "historical cause unresolved; deferred pending recurrence" disposition -- it
# never fabricates a root cause or marks an unproven repair VERIFIED.
# ---------------------------------------------------------------------------


@pytest.fixture
def _enforced_budget(monkeypatch):
    """Board attempt-budget mode = enforce (the cap is bindable)."""
    monkeypatch.setattr(kb, "objective_attempt_budget_enforced", lambda: True)


@pytest.fixture
def _advisory_budget_local(monkeypatch):
    """Board attempt-budget mode = advisory (cap recorded but not refused)."""
    monkeypatch.setattr(kb, "objective_attempt_budget_enforced", lambda: False)


def _subject(conn):
    """A fresh, unclaimed subject (a running subject cannot be linked as a child)."""
    return kb.create_task(
        conn, title="ordinary work that keeps failing", assignee="default",
    )


def _open_and_close_repair(conn, tid, error, n):
    """Open one auto-repair for the subject, record a NEW change, then close it."""
    rid = kb._open_auto_repair(conn, tid, cause=error, trigger="five_cap_test")
    assert rid is not None
    kb.record_auto_repair(
        conn, rid, root_cause=f"why {n}", change=f"distinct change {n}",
        lesson=_RULE, check=f"check {n}",
    )
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (rid,))
    return rid


@pytest.mark.usefixtures("_enforced_budget")
class TestRepeatAfterLesson:
    def test_same_failure_after_its_lesson_asks_instead_of_repairing(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            for n in (1, 2):
                _open_and_close_repair(conn, tid, "identical boom", n)
            assert kb._open_auto_repair(
                conn, tid, cause="identical boom", trigger="five_cap_test",
            ) is None
            assert len(kb._repair_ids_for_subject(conn, tid)) == 2
            assert len(_events(conn, tid, "repeat_failure_escalated")) == 1
            subject = kb.get_task(conn, tid)
            assert (subject.status, subject.block_kind) == ("blocked", "needs_input")


class TestFiveAttemptCap:
    @pytest.fixture(autouse=True)
    def _cap_in_isolation(self, monkeypatch):
        # These drive one identical failure five times to reach the cap; the
        # repeat-after-lesson stop (2026-12-16) would end that run first.
        monkeypatch.setattr(
            "hermes_cli.lesson_teeth.repeat_after_lesson", lambda *a, **k: None)

    def test_attempts_one_to_five_permitted_sixth_refused(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            ids = [
                _open_and_close_repair(conn, tid, "identical boom", n)
                for n in range(1, 6)
            ]
            assert len(set(ids)) == 5
            started = _events(conn, tid, "repair_started")
            assert [e.payload["attempt"] for e in started] == [1, 2, 3, 4, 5]

            refused = kb._open_auto_repair(
                conn, tid, cause="identical boom", trigger="five_cap_test",
            )
            assert refused is None
            # No sixth card was opened and the five failures/evidence remain.
            assert len(kb._repair_ids_for_subject(conn, tid)) == 5
            for rid in ids:
                assert kb.get_task(conn, rid) is not None
            deferred = _events(conn, tid, "repair_deferred_pending_recurrence")
            assert len(deferred) == 1
            assert deferred[0].payload["attempts"] >= 5
            assert deferred[0].payload["cap"] == kb.repair_attempt_cap()
            assert "deferred pending recurrence" in deferred[0].payload["disposition"]
            # Nothing fabricated and nothing waived: no VERIFIED repair, no
            # human hold, and the subject is still open (not closed).
            assert _events(conn, tid, "gave_up") == []
            subject = kb.get_task(conn, tid)
            assert subject.status not in ("done", "archived")
            assert subject.block_kind != "needs_input"
            assert not any(
                kb.get_task(conn, r).terminal_disposition
                for r in itertools.chain([tid], ids)
            )

    def test_cap_records_once_not_on_every_tick(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            for n in range(1, 6):
                _open_and_close_repair(conn, tid, "identical boom", n)
            for _ in range(4):
                assert kb._open_auto_repair(
                    conn, tid, cause="identical boom", trigger="five_cap_test",
                ) is None
            assert len(_events(conn, tid, "repair_deferred_pending_recurrence")) == 1

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_descendant_replacement_cannot_reset_the_count(self, kanban_home):
        """A renamed/superseded replacement is still counted (no reset)."""
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            ids = [
                _open_and_close_repair(conn, tid, "identical boom", n)
                for n in range(1, 6)
            ]
            assert len(kb._repair_ids_for_subject(conn, tid)) == 5
            # Contractually a verifier FAIL supersedes the repair with a fresh
            # card rooted at the SAME subject -- the count must not reset, and
            # the renamed replacement is refused too.
            out = kb.supersede_auto_repair(conn, ids[-1], reason="gate red")
            # 2026-11-15: at the cap the failed repair is retired (archived)
            # and the subject id is returned; still no sixth card.
            assert out == tid
            assert kb.get_task(conn, ids[-1]).status == "archived"
            assert kb.get_task(conn, tid).status not in ("done", "archived")
            started = _events(conn, tid, "repair_started")
            assert len(started) == 5

    @pytest.mark.skip(reason="replaced by the Christopher 2026-11-26 dead-stop rule (one Claude repair, then stop); see test_dead_stop_rule.py")
    def test_capped_repair_retires_its_open_verifier(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            _ids = [
                _open_and_close_repair(conn, tid, "identical boom", n)
                for n in range(1, 5)
            ]
            last = kb._open_auto_repair(conn, tid, cause="identical boom", trigger="five_cap_test")
            kb.record_auto_repair(conn, last, root_cause="r5", change="c5", lesson=_RULE, check="k5")
            v = kb.create_task(conn, title="Independent verification: x", assignee="codex",
                               parents=[last])
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET executor_lane=?, status='blocked' WHERE id=?",
                             (kb.EXECUTOR_LANE_CODEX_VERIFY, v))
            out = kb.supersede_auto_repair(conn, last, reason="verifier FAIL")
            assert out == tid
            assert kb.get_task(conn, last).status == "archived"
            assert kb.get_task(conn, v).status == "archived"
            assert len(_events(conn, tid, "repair_started")) == 5

    def test_fresh_incident_starts_its_own_attempt_count(self, kanban_home):
        """A fresh occurrence is a new incident: the cap does not block it."""
        with kb.connect_closing() as conn:
            first = _subject(conn)
            for n in range(1, 6):
                _open_and_close_repair(conn, first, "identical boom", n)
            assert kb._open_auto_repair(
                conn, first, cause="identical boom", trigger="five_cap_test",
            ) is None
            # A genuinely fresh occurrence arrives as a new subject card and is
            # captured under the normal path (attempt 1), not blocked globally.
            second = _subject(conn)
            fresh = kb._open_auto_repair(
                conn, second, cause="identical boom", trigger="five_cap_test",
            )
            assert fresh is not None
            started = _events(conn, second, "repair_started")
            assert [e.payload["attempt"] for e in started] == [1]


@pytest.mark.usefixtures("_advisory_budget_local")
class TestFiveAttemptCapIgnoresAdvisoryMode:
    @pytest.fixture(autouse=True)
    def _cap_in_isolation(self, monkeypatch):
        # These drive one identical failure five times to reach the cap; the
        # repeat-after-lesson stop (2026-12-16) would end that run first.
        monkeypatch.setattr(
            "hermes_cli.lesson_teeth.repeat_after_lesson", lambda *a, **k: None)

    def test_advisory_mode_still_enforces_cap(self, kanban_home):
        """Christopher's hard cap binds even when attempt-budget mode is advisory."""
        with kb.connect_closing() as conn:
            tid = _subject(conn)
            _ids = [
                _open_and_close_repair(conn, tid, "identical boom", n)
                for n in range(1, 6)
            ]
            sixth = kb._open_auto_repair(
                conn, tid, cause="identical boom", trigger="five_cap_test",
            )
            assert sixth is None
            assert len(kb._repair_ids_for_subject(conn, tid)) == 5
            assert len(_events(conn, tid, "repair_deferred_pending_recurrence")) == 1


def _all_ids(conn):
    return {r["id"] for r in conn.execute("SELECT id FROM tasks").fetchall()}


class TestFailedCheckReopensSameCardOnce:
    """Christopher 2026-12-15: a failed check reopens the SAME card once; a second failure on the
    same subject escalates as one item; money/security work keeps the governed repair card."""

    def test_first_fail_reopens_same_card_history_intact_no_new_card(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_awaiting_verification(conn)
            runs_before = conn.execute("SELECT COUNT(*) AS n FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["n"]
            events_before = {e.id for e in kb.list_events(conn, tid)}
            ids_before = _all_ids(conn)
            _run_verifier(conn, tid, _FAIL)
            task = kb.get_task(conn, tid)
            assert task.status == "ready"                      # same card id, back to ready
            assert _open_repair(conn, tid) is None
            assert len(_events(conn, tid, "verification_failed_reopened")) == 1
            assert not _events(conn, tid, "repair_started")
            # prior attempt, evidence and verdict are preserved in the card's own history
            assert events_before <= {e.id for e in kb.list_events(conn, tid)}
            assert conn.execute("SELECT COUNT(*) AS n FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["n"] >= runs_before
            assert any(a.filename == "EXECUTION-EVIDENCE-PACKET.md" for a in kb.list_attachments(conn, tid))
            assert "Workstation evidence file missing" in " ".join(c.body for c in kb.list_comments(conn, tid))
            created = _all_ids(conn) - ids_before
            assert not [t for t in created if kb.get_task(conn, t).created_by == kb.AUTO_REPAIR_CREATED_BY]

    def test_second_fail_escalates_one_item_not_a_repair_card(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_awaiting_verification(conn)
            _run_verifier(conn, tid, _FAIL)
            _repair_and_hand_off(conn, tid)
            _run_verifier(conn, tid, _FAIL)
            task = kb.get_task(conn, tid)
            assert task.status == "blocked"
            assert len(_events(conn, tid, "verification_failed_reopened")) == 1
            assert len(_events(conn, tid, "verification_failed_escalated")) == 1
            assert _open_repair(conn, tid) is None
            assert not _events(conn, tid, "repair_started")

    def test_money_or_security_subject_keeps_governed_repair_card(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _subject_awaiting_verification(conn, title="Fix Stripe refund payment flow")
            _run_verifier(conn, tid, _FAIL)
            assert not _events(conn, tid, "verification_failed_reopened")
            assert _open_repair(conn, tid) is not None


class TestLessonDedupeAtCapture:
    def _repair(self, conn, error, tenant=None):
        tid = _running_task(conn)
        if tenant:
            conn.execute("UPDATE tasks SET tenant = ? WHERE id = ?", (tenant, tid))
            conn.commit()
        kb._record_task_failure(conn, tid, error, outcome="crashed", failure_limit=1)
        return tid, kb.open_repair_for_subject(conn, tid)

    def _rows(self, conn):
        return conn.execute(
            "SELECT id, tenant FROM task_lessons WHERE retired_at IS NULL"
        ).fetchall()

    def test_same_lesson_twice_one_row_one_event_gate_passes(self, kanban_home):
        with kb.connect_closing() as conn:
            t1, _r1 = self._repair(conn, "boom one")
            t2, r2 = self._repair(conn, "boom two")
            kb.record_auto_repair(conn, t1, root_cause="r", change="c1", check="k", lesson=_RULE)
            kb.record_auto_repair(conn, t2, root_cause="r", change="c2", check="k", lesson=_RULE)
            rows = self._rows(conn)
            assert len(rows) == 1
            ev = _events(conn, r2, "lesson_reinforced")
            assert len(ev) == 1
            assert ev[0].payload["lesson_id"] == rows[0]["id"]
            assert ev[0].payload["repair_id"] == r2
            assert kb._record_repair_lesson(conn, r2, _RULE, None) == rows[0]["id"]
            ok, _ = kb.auto_repair_gate(conn, t2)
            assert ok

    def test_distinct_lesson_still_inserts(self, kanban_home):
        other = ("When the database migration times out on startup, do raise the "
                 "busy timeout first, because writers starved the schema lock.")
        with kb.connect_closing() as conn:
            t1, _ = self._repair(conn, "boom one")
            t2, _ = self._repair(conn, "totally different failure xyz")
            kb.record_auto_repair(conn, t1, root_cause="r", change="c1", check="k", lesson=_RULE)
            kb.record_auto_repair(conn, t2, root_cause="r", change="c2", check="k", lesson=other)
            assert len(self._rows(conn)) == 2

    def test_tenant_copied_and_dedupe_is_per_tenant(self, kanban_home):
        with kb.connect_closing() as conn:
            t1, _ = self._repair(conn, "boom one", tenant="acme")
            t2, _ = self._repair(conn, "boom two", tenant="other")
            kb.record_auto_repair(conn, t1, root_cause="r", change="c1", check="k", lesson=_RULE)
            kb.record_auto_repair(conn, t2, root_cause="r", change="c2", check="k", lesson=_RULE)
            assert sorted(r["tenant"] for r in self._rows(conn)) == ["acme", "other"]


def _task_with_runs(conn, outcomes):
    tid = kb.create_task(conn, title="runs history", assignee="default")
    t = 1_000_000
    for out in outcomes:
        conn.execute(
            "INSERT INTO task_runs (task_id, status, started_at, ended_at, outcome) "
            "VALUES (?, 'done', ?, ?, ?)", (tid, t, t + 1, out),
        )
        t += 10
    conn.commit()
    return tid


class TestSupersededCrashRepairSkipped:
    @pytest.mark.parametrize("outcomes", [["crashed", "blocked"], ["crashed", "completed"]])
    @pytest.mark.parametrize("trigger", ["crashed", "stall_watchdog"])
    def test_later_nonfailure_run_skips_repair(self, kanban_home, outcomes, trigger):
        with kb.connect_closing() as conn:
            tid = _task_with_runs(conn, outcomes)
            assert kb._open_auto_repair(conn, tid, cause="boom", trigger=trigger) is None
            assert kb._open_auto_repair(conn, tid, cause="boom", trigger=trigger) is None
            assert len(_events(conn, tid, "repair_skipped_superseded_crash")) == 1
            assert _events(conn, tid, "repair_started") == []

    def test_crash_after_block_still_opens_repair(self, kanban_home):
        with kb.connect_closing() as conn:
            tid = _task_with_runs(conn, ["blocked", "crashed"])
            rid = kb._open_auto_repair(conn, tid, cause="boom", trigger="crashed")
            assert rid is not None
            assert _events(conn, tid, "repair_skipped_superseded_crash") == []


@pytest.mark.usefixtures("_advisory_budget")
class TestRepairAttachmentsCarried:
    def test_attachment_carried_before_verifier_and_idempotent(self, kanban_home):
        import hashlib
        with kb.connect_closing() as conn:
            tid = _subject_failed_twice(conn)
            repair = _open_repair(conn, tid)
            data = b"repair evidence bytes"
            kb.store_attachment_bytes(conn, repair, "evidence.txt", data)
            TestRepairCompletionResumesSubject._drive_repair_to_done(conn, repair)
            subj = kb.list_attachments(conn, tid)
            digests = [
                hashlib.sha256(open(a.stored_path, "rb").read()).hexdigest()
                for a in subj if Path(a.stored_path).exists()
            ]
            assert hashlib.sha256(data).hexdigest() in digests
            assert len(_events(conn, tid, "repair_attachments_carried")) == 1
            assert len(_open_verifiers(conn, tid)) == 1
            # Double release carries nothing more.
            assert kb._carry_repair_attachments(conn, tid, repair) == []
            assert len(kb.list_attachments(conn, tid)) == len(subj)
