"""Artifact drift is reported (never gated) between review handoff and verdict (#1933)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture(autouse=True)
def _registered(monkeypatch):
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _events(conn, tid, kind):
    return [
        json.loads(r["payload"])
        for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id",
            (tid, kind),
        )
    ]


def _handoff(conn, art: Path):
    tid = kb.create_task(conn, title="t", assignee="default", gauntlet=True)
    claimed = kb.claim_task(conn, tid)
    ok = kb.request_review(
        conn, tid, summary="done", reviewer="bob",
        metadata={"artifacts": [str(art)], "changed_files": ["a"], "verification": ["b"]},
        expected_run_id=claimed.current_run_id,
    )
    assert ok
    return tid


@pytest.mark.parametrize("mutate", [False, True])
def test_drift_event_only_when_changed_and_verdict_identical(kanban_home, tmp_path, mutate):
    art = tmp_path / "out.txt"
    art.write_text("one")
    old = hashlib.sha256(b"one").hexdigest()
    with kb.connect_closing() as conn:
        tid = _handoff(conn, art)
        rr = _events(conn, tid, "review_requested")[0]
        fps = rr["artifact_fingerprints"]
        assert len(fps) == 1 and fps[0]["sha256"] == old and fps[0]["size"] == 3
        # fingerprinted file is the one named in the payload
        staged = Path(fps[0]["path"])
        if mutate:
            staged.write_text("two!")
        ok, detail = kb.record_verification(conn, tid, passed=True, verifier="bob")
        assert (ok, detail) == (True, kb.VERIFICATION_VERIFIED)
        drift = _events(conn, tid, "artifact_changed_during_verification")
        if mutate:
            assert len(drift) == 1
            ch = drift[0]["artifacts"][0]
            assert ch["old_sha256"] == old
            assert ch["new_sha256"] == hashlib.sha256(b"two!").hexdigest()
            assert any("Artifact changed" in c.body for c in kb.list_comments(conn, tid))
        else:
            assert drift == []
