"""Lesson #1827: a Launch Board repair must advance an eligible row."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import launch_board_gate as gate

pytestmark = pytest.mark.usefixtures("all_assignees_spawnable")

PROOF = "Step performed: build page\nResult: QR generated: qr.png\n"
TITLE = "Launch board: move the top row (2026-11-22)"
CAUSE = "NO-GO. The repair corrected arithmetic but did not advance an eligible row."
RULE = ("When a board repair is told no row moved, do re-pick an eligible row, "
        "because arithmetic is not advancement.")


def _board(
    path: Path, step4: str = "build page", moved: str = date.today().isoformat(),
    needs4: str = "Nothing now",
) -> None:
    path.write_text(
        "| Rank | Product | Status | Next real step | Needs Christopher | Last moved |\n"
        "|---|---|---|---|---|---|\n"
        f"| 1 | A | s | index | YES: MFA | {moved} |\n"
        f"| 4 | D | s | {step4} | {needs4} | {moved} |\n"
        f"| 6 | F | s | swap | ON HOLD. Do not work this row | {moved} |\n"
        f"| 9 | I | s | list | Nothing now | {moved} |\n",
        encoding="utf-8",
    )


@pytest.fixture
def kanban_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def board(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "Launch-Board.md"
    monkeypatch.setattr(gate, "BOARD_PATH", path)
    (tmp_path / "proof.txt").write_text(PROOF)
    _board(path)
    return path


def _proof() -> str:
    return f" Proof: {gate.BOARD_PATH.parent / 'proof.txt'}"


def _check(change, title=TITLE, proof=True):
    if proof:
        change += _proof()
    return gate.problem(title, change, {"1": "index", "4": "build page"}, 1)


@pytest.mark.parametrize("cause", [
    "corrected the arithmetic but did not advance an eligible row",
    "the release step was not completed or verified live",
    "did not complete the launch step or send the required ask",
    "did not complete the listed launch step",
    "did not verify a live launch step",
    "did not complete and verify an eligible launch step",
    "did not advance and verify a launch step",
    "it did not complete a launch step",
    "failed to advance an eligible row",  # t_b6838484 bypass
    "the eligible row never moved", "verifier lacked evidence", "",
])
def test_every_failure_wording_is_checked(tmp_path, monkeypatch, board, cause):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title=TITLE, assignee="default")
        assert kb.claim_task(conn, tid, claimer="default")
        kb._record_task_failure(conn, tid, cause, outcome="crashed", failure_limit=1)
        kb.record_auto_repair(
            conn, tid, root_cause="wrong row", change="Corrected the counts",
            check="read board", author="default", lesson=RULE,
        )
        ok, reason = kb.auto_repair_gate(conn, tid)
    assert not ok and "names no picked row" in reason


def test_arithmetic_fix_is_refused(board):
    assert "names no picked row" in _check("Corrected the counts on row 6")


def test_unchanged_next_step_is_refused(board):
    assert "unchanged" in _check("Picked row 4. row 1 waits: MFA")


def test_advanced_row_passes(board):
    _board(board, step4="generate QR")
    assert _check("Picked row 4. row 1 waits: MFA") is None


@pytest.mark.parametrize("needs", [
    "Still YES: approve deploy", "Daily budget figure", "Which program", "",
    "Nothing until Christopher approves deploy", "Nothing now; YES: approve deploy",
    "None until the budget is set", "Nothing except the MFA tap",
])
def test_picked_row_waiting_on_christopher_is_refused(board, needs):
    _board(board, step4="generate QR", needs4=needs)
    assert "waits on Christopher" in _check("Picked row 4. row 1 waits: MFA")


@pytest.mark.parametrize("baseline", [None, {}, {"1": "index"}])
@pytest.mark.parametrize("step4", ["build page", "generate QR"])
def test_missing_baseline_is_refused(board, baseline, step4):
    _board(board, step4=step4)
    reason = gate.problem(TITLE, "Picked row 4. row 1 waits: MFA", baseline, 1)
    assert reason and "no repair-start baseline" in reason


@pytest.mark.parametrize("needs", ["Nothing", "None.", "**Nothing now**", "Nothing needed"])
def test_bare_nothing_cell_is_eligible(board, needs):
    _board(board, step4="generate QR", needs4=needs)
    assert _check("Picked row 4. row 1 waits: MFA") is None


@pytest.mark.parametrize("content", [None, "", "# no table\n", "extra-cell", "dup"])
@pytest.mark.parametrize("baseline", [None, {"4": "build page"}])
def test_unreadable_board_is_refused(board, content, baseline):
    if content is None:
        board.unlink()
    elif content == "extra-cell":
        board.write_text(board.read_text().replace("| index |", "| in | dex |"))
    elif content == "dup":
        board.write_text(board.read_text().replace("| 9 |", "| 4 |"))
    else:
        board.write_text(content)
    reason = gate.problem(TITLE, "Picked row 4. row 1 waits: MFA", baseline, 1)
    assert reason and "could not be fully read" in reason


@pytest.mark.parametrize("step", ["", "  ", "-", "**TBD**", "n/a", "None", "Done.", "Nothing now", "None needed."])
def test_blank_or_placeholder_step_is_refused(board, step):
    _board(board, step4=step)
    assert "blank or a placeholder" in _check("Picked row 4. row 1 waits: MFA")


@pytest.mark.parametrize("step", ["Build page.", "**build  page**", "build the page", "Build a page now."])
def test_cosmetic_edit_is_not_movement(board, step):
    _board(board, step4=step)
    assert "unchanged" in _check("Picked row 4. row 1 waits: MFA")


@pytest.mark.parametrize("moved", ["not a date", "", "2026-13-40", "2999-01-01"])
@pytest.mark.parametrize("started", [None, 1])
def test_invalid_last_moved_is_refused(board, moved, started):
    _board(board, step4="generate QR", moved=moved)
    reason = gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA", {"4": "build page"}, started,
    )
    assert reason and "not a real YYYY-MM-DD" in reason


def test_higher_rank_must_be_accounted_for(board):
    _board(board, step4="generate QR")
    assert "[1]" in _check("Picked row 4.")


def test_held_row_is_refused(board):
    assert "on hold" in _check("Picked row 6. row 1 waits: MFA; row 4 waits: deploy")


def test_stale_last_moved_is_refused(board):
    _board(board, step4="generate QR", moved="1969-01-01")
    assert "Last moved" in _check("Picked row 4. row 1 waits: MFA")


def test_no_eligible_row_cannot_skip_a_nothing_needed_row(board):
    _board(board, needs4="Still YES: approve deploy")
    change = "No eligible row. " + "".join(f"row {k} waits: x; " for k in (1, 4, 6, 9))
    assert "[9]" in _check(change)
    board.write_text(board.read_text().replace("Nothing now", "YES: pick"))
    assert _check(change) is None


def test_other_cards_pass(board):
    assert _check("x", title="ordinary work") is None


def test_kernel_gate_end_to_end(tmp_path, monkeypatch, board):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title=TITLE, assignee="default")
        assert kb.claim_task(conn, tid, claimer="default")
        kb._record_task_failure(conn, tid, CAUSE, outcome="crashed", failure_limit=1)

        def record(change):
            kb.record_auto_repair(
                conn, tid, root_cause="wrong row", change=change,
                check="read board", author="default", lesson=RULE,
            )
            return kb.auto_repair_gate(conn, tid)

        ok, reason = record("Corrected the counts")
        assert not ok and "not proven to have advanced" in reason
        ok, reason = record("Picked row 4. row 1 waits: MFA")
        assert not ok and "unchanged" in reason
        _board(board, step4="generate QR")
        ok, reason = record("Picked row 4. row 1 waits: MFA")
        assert not ok and "Proof:" in reason
        (tmp_path / "proof.txt").write_text(PROOF)
        ok, reason = record("Picked row 4. row 1 waits: MFA" + _proof())
        assert ok, reason


@pytest.mark.parametrize("snapshotless", [False, True])
def test_kernel_seeds_a_missing_baseline(tmp_path, monkeypatch, board, snapshotless):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title=TITLE, assignee="default")
        assert kb.claim_task(conn, tid, claimer="default")
        with monkeypatch.context() as m:
            if snapshotless:
                m.setattr(gate, "snapshot", lambda title: None)
            kb._record_task_failure(conn, tid, CAUSE, outcome="crashed", failure_limit=1)
        kb.record_auto_repair(
            conn, tid, root_cause="wrong row",
            change="Picked row 4. row 1 waits: MFA" + _proof(),
            check="read board", author="default", lesson=RULE,
        )
        for _ in range(2):  # re-running an unchanged board never turns green
            ok, reason = kb.auto_repair_gate(conn, tid)
            assert not ok and ("unchanged" in reason or "baseline" in reason)
        _board(board, step4="generate QR")
        (tmp_path / "proof.txt").write_text(PROOF)
        ok, reason = kb.auto_repair_gate(conn, tid)
        assert ok, reason


def test_reworded_step_without_proof_is_refused(board):
    _board(board, step4="generate QR")
    reason = _check("Picked row 4. row 1 waits: MFA", proof=False)
    assert reason and "names no 'Proof:" in reason


@pytest.mark.parametrize("kind,expect", [
    ("missing", "not a non-empty file"), ("empty", "not a non-empty file"),
    ("board", "board itself"), ("stale", "before this repair opened"),
])
def test_bad_proof_is_refused(board, tmp_path, kind, expect):
    _board(board, step4="generate QR")
    path = tmp_path / "p.txt"
    if kind == "empty":
        path.write_text("  \n")
    elif kind == "board":
        path = board
    elif kind == "stale":
        path.write_text("old")
        os.utime(path, (10, 10))
    reason = gate.problem(
        TITLE, f"Picked row 4. row 1 waits: MFA Proof: {path}",
        {"4": "build page"}, 1000,
    )
    assert reason and expect in reason


@pytest.mark.parametrize("title,briefed", [(TITLE, True), ("Matrix work", False)])
def test_launch_board_verifier_is_told_to_read_the_proof(
    kanban_home, title, briefed,
):
    """The part code cannot judge reaches the verifier card (t_1323e76b)."""
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title=title, assignee="default", gauntlet=True)
        claimed = kb.claim_task(conn, tid)
        kb.add_attachment(
            conn, tid, filename="EVIDENCE.md",
            stored_path=f"/tmp/{tid}/EVIDENCE.md", size=10, uploaded_by="claude-lane",
        )
        assert kb.request_review(
            conn, tid, summary="done", expected_run_id=claimed.current_run_id,
        )
        child = kb._open_verifier_child(conn, tid)
        body = kb.get_task(conn, child).body
    assert ("shows the picked row's Next real step being performed" in body) is briefed


@pytest.mark.parametrize("content", [
    "Unrelated scratch note; no packet sent.\n",
    "Step performed: water the plants\nResult: done at the sink\n",
    "Step performed: mail school packet\nResult: receipt 123\n",  # replacement text
    "Step performed: send school packet\n",  # no result
    "Step performed: send school packet\nResult:\n",
    "Step performed: send school packet\nResult: done\n",
    "Step performed: send school packet\nResult: Send the school packet\n",
    "Result: receipt 123\nsend school packet\n",
])
def test_reworded_step_with_unbound_proof_is_refused(board, tmp_path, content):
    # t_33bd6ee7: row 1 waits, row 4 reworded, fresh but unrelated proof file.
    _board(board, step4="Mail school packet")
    (tmp_path / "proof.txt").write_text(content)
    reason = gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA" + _proof(),
        {"1": "index", "4": "Send school packet"}, 1,
    )
    assert reason and "proof" in reason and "Send school packet" in reason


def test_proof_bound_to_repair_start_step_passes(board, tmp_path):
    _board(board, step4="await school reply")
    (tmp_path / "proof.txt").write_text(
        "- **Step performed:** Send the school packet.\n- Result: mail id 8812 accepted\n"
    )
    assert gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA" + _proof(),
        {"1": "index", "4": "Send school packet"}, 1,
    ) is None


def test_verifier_brief_names_the_repair_start_step():
    assert '"Next real step" means the repair-start step' in gate.verifier_brief(TITLE)


@pytest.mark.parametrize("result", [
    "No packet was sent.", "Not sent", "nothing happened", "The packet was not sent",
    "packet wasn't mailed", "could not send it", "send failed", "never mailed", "packet not yet sent",
])
def test_result_saying_the_step_did_not_happen_is_refused(board, tmp_path, result):
    _board(board, step4="Mail school packet")
    (tmp_path / "proof.txt").write_text(
        f"Step performed: send school packet\nResult: {result}\n"
    )
    reason = gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA" + _proof(),
        {"4": "Send school packet"}, 1,
    )
    assert reason and "did not happen" in reason


@pytest.mark.parametrize("result", [
    "mail id 8812 accepted; no reply yet", "sent, not yet acknowledged",
    "QR generated: qr.png",
])
def test_result_with_a_later_caveat_passes(board, tmp_path, result):
    _board(board, step4="await school reply")
    (tmp_path / "proof.txt").write_text(
        f"Step performed: send school packet\nResult: {result}\n"
    )
    assert gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA" + _proof(),
        {"4": "send school packet"}, 1,
    ) is None


@pytest.mark.parametrize("result", [
    "The packet remained unsent.", "After review, no packet was sent.",  # t_db30797d
    "Mail id 8812 drafted; the packet was not sent", "Reviewed the list. Nothing was mailed.",
    "Checked the inbox but never sent it", "packet still unmailed", "sending is pending",
    "will send the packet tomorrow", "0 packets sent", "send was skipped", "didnt send",
    "packet left incomplete", "sent nothing, no reply yet", "no reply yet",
    "mail id 8812 accepted\nResult: the packet remained unsent",
    "mail id 8812 accepted\n  correction: no packet was sent",
    "QR page reviewed\nno packet was sent",
])
def test_result_stating_non_completion_anywhere_is_refused(board, tmp_path, result):
    _board(board, step4="Mail school packet")
    (tmp_path / "proof.txt").write_text(
        f"Step performed: send school packet\nResult: {result}\n"
    )
    reason = gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA" + _proof(),
        {"4": "Send school packet"}, 1,
    )
    assert reason and ("did not happen" in reason or "what came of" in reason)


@pytest.mark.parametrize("result", [
    "Mail id 8812 accepted; no reply yet", "mail id 8812 accepted, awaiting reply",
    "form submitted. No response yet.", "published at https://example.org/a.b?x=1",
])
def test_result_with_only_a_reply_caveat_passes(board, tmp_path, result):
    _board(board, step4="await school reply")
    (tmp_path / "proof.txt").write_text(
        f"Step performed: send school packet\nResult: {result}\n\nNotes: none\n"
    )
    assert gate.problem(
        TITLE, "Picked row 4. row 1 waits: MFA" + _proof(),
        {"4": "send school packet"}, 1,
    ) is None
