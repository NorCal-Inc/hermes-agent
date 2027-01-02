"""Regression: a delegated child can get a Forge verdict without Kanban mutation rights."""
import os
import stat

import pytest

from hermes_cli import visual_review as vr


def _fake_claude(tmp_path, body):
    p = tmp_path / "fakeclaude"
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.fixture(autouse=True)
def latch_dir(tmp_path, monkeypatch):
    d = tmp_path / "latch"
    monkeypatch.setattr(vr, "LATCH_DIR", str(d))
    return d


@pytest.fixture
def media(tmp_path):
    root = tmp_path / "slot"
    root.mkdir()
    f = root / "a.png"
    f.write_bytes(b"\x89PNG fake")
    return root, f


def test_delegated_child_gets_verdict_and_env_is_scrubbed(tmp_path, media, monkeypatch):
    root, f = media
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    # fake reviewer fails loudly if any kanban/delegated env leaked into it
    binp = _fake_claude(tmp_path, 'env | grep -q "HERMES_KANBAN\\|HERMES_DELEGATED" && { echo leaked; exit 3; }\n'
                                  'echo "looks fine"; echo "VERDICT: PASS"\n')
    res = vr.review_media([str(f)], roots=[str(root)], claude_bin=binp)
    assert res["verdict"] == "PASS" and res["reviewer"] == "Forge"
    assert res["media"][0]["sha256"]


def test_fail_verdict_and_fail_closed(tmp_path, media):
    root, f = media
    assert vr.review_media([str(f)], roots=[str(root)],
                           claude_bin=_fake_claude(tmp_path, 'echo "VERDICT: FAIL"\n'))["verdict"] == "FAIL"
    assert vr.review_media([str(f)], roots=[str(root)],
                           claude_bin=_fake_claude(tmp_path, 'echo "no verdict"\n'))["verdict"] == "FAIL"


def test_path_outside_roots_rejected(tmp_path, media):
    root, _ = media
    other = tmp_path / "x.png"
    other.write_bytes(b"x")
    with pytest.raises(vr.VisualReviewError):
        vr.review_media([str(other)], roots=[str(root)])


def test_module_does_not_import_kanban():
    src = open(vr.__file__).read()
    assert "import kanban_db" not in src and "exec_supervisor" not in src.replace("exec_supervisor`", "")\
        .replace("``exec_supervisor``", "")


def test_kanban_fence_still_closed_for_children(monkeypatch):
    from agent.delegation_context import delegated_child_context
    from hermes_cli import kanban_db as kb
    with delegated_child_context():
        with pytest.raises(PermissionError):
            kb._assert_not_delegated_child_mutation()


def _review(tmp_path, root, files, body, criteria="natural hands"):
    return vr.review_media([str(f) for f in files], criteria=criteria, roots=[str(root)],
                           claude_bin=_fake_claude(tmp_path, body))


PASS = 'echo "VERDICT: PASS"\n'
FAIL = 'echo "bad hand"; echo "VERDICT: FAIL"\n'


def test_fail_cannot_flip_to_pass_on_identical_bytes(tmp_path, media):
    root, f = media
    assert _review(tmp_path, root, [f], FAIL)["verdict"] == "FAIL"
    copy = root / "renamed.png"
    copy.write_bytes(f.read_bytes())
    for files, criteria in (([f], "natural hands"), ([copy], "natural  hands\n"), ([f, copy], "natural hands")):
        res = _review(tmp_path, root, files, PASS, criteria)
        assert res["verdict"] == "FAIL" and res["latched"] and "bad hand" in res["raw"]
        assert [m["file"] for m in res["media"]] == [str(p) for p in files]


def test_latched_fail_does_not_call_reviewer(tmp_path, media):
    root, f = media
    _review(tmp_path, root, [f], FAIL)
    mark = tmp_path / "called"
    _review(tmp_path, root, [f], f'touch "{mark}"; ' + PASS)
    assert not mark.exists()


def test_pass_is_never_replayed_and_later_fail_sticks(tmp_path, media, latch_dir):
    root, f = media
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "PASS"
    assert not list(latch_dir.glob("*"))
    assert _review(tmp_path, root, [f], FAIL)["verdict"] == "FAIL"
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "FAIL"


def test_changed_bytes_or_criteria_get_fresh_review(tmp_path, media):
    root, f = media
    _review(tmp_path, root, [f], FAIL)
    assert _review(tmp_path, root, [f], PASS, "caption file corrected")["verdict"] == "PASS"
    f.write_bytes(b"\x89PNG regenerated")
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "PASS"


@pytest.mark.parametrize("body", ['echo "no verdict"\n', "exit 7\n", 'echo "VERDICT: MAYBE"\n'])
def test_reviewer_malfunction_is_not_latched(tmp_path, media, body):
    root, f = media
    assert _review(tmp_path, root, [f], body)["verdict"] == "FAIL"
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "PASS"


def test_concurrent_fail_overrides_inflight_pass(tmp_path, media):
    root, f = media
    manifest = [{"sha256": __import__("hashlib").sha256(f.read_bytes()).hexdigest()}]
    record = vr._latch_path(vr.LATCH_DIR, manifest, "natural hands")
    # the other review records its FAIL while this reviewer is still running
    body = f'mkdir -p "{record.parent}"; echo "{{}}" > "{record}"; ' + PASS
    assert _review(tmp_path, root, [f], body)["verdict"] == "FAIL"


def test_corrupt_or_unreadable_latch_fails_closed(tmp_path, media, latch_dir):
    root, f = media
    _review(tmp_path, root, [f], FAIL)
    next(latch_dir.glob("*.json")).write_text("not json")
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "FAIL"
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("x")
    res = vr.review_media([str(f)], roots=[str(root)], latch_dir=str(blocked),
                          claude_bin=_fake_claude(tmp_path, PASS))
    assert res["verdict"] == "FAIL" and "unreadable" in res["detail"]


def test_unwritable_latch_still_reports_fail(tmp_path, media, monkeypatch):
    root, f = media

    def boom(*a, **k):
        raise PermissionError
    monkeypatch.setattr(vr, "_record_fail", boom)
    res = _review(tmp_path, root, [f], FAIL)
    assert res["verdict"] == "FAIL" and res["latch_error"]
    assert "FAIL NOT LATCHED" in res["detail"]


def test_unwritable_latch_runs_no_review(tmp_path, media, monkeypatch):
    root, f = media

    def boom(*a, **k):
        raise PermissionError
    monkeypatch.setattr(vr, "_latch_writable", boom)
    mark = tmp_path / "called"
    res = _review(tmp_path, root, [f], f'touch "{mark}"; ' + PASS)
    assert res["verdict"] == "FAIL" and "not writable" in res["detail"] and not mark.exists()


def test_writable_probe_leaves_no_files(tmp_path, media, latch_dir):
    root, f = media
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "PASS"
    assert list(latch_dir.iterdir()) == []


def test_reviewer_failure_reports_exact_stderr_and_is_not_latched(tmp_path, media):
    root, f = media
    body = 'echo "login reached its time limit" >&2\necho "api-k""ey=abc123xyz" >&2\nexit 1\n'
    res = _review(tmp_path, root, [f], body)
    assert res["verdict"] == "FAIL"
    assert "rc=1" in res["detail"] and "login reached its time limit" in res["detail"]
    assert "login reached its time limit" in res["stderr"]
    assert "abc123xyz" not in res["detail"] + res["stderr"]
    assert _review(tmp_path, root, [f], PASS)["verdict"] == "PASS"  # malfunction not latched


def test_reviewer_failure_falls_back_to_stdout_when_stderr_empty(tmp_path, media):
    root, f = media
    res = _review(tmp_path, root, [f], 'echo "Invalid API response"\nexit 1\n')
    assert "Invalid API response" in res["detail"] and res["stderr"] == ""


def test_reviewer_failure_preserves_full_stderr_beyond_2000_chars(tmp_path, media):
    """Atlas verifier t_c79adb0a finding: _exact_text's [-limit:] tail-trim
    (limit=2000) could discard the actual failure cause. stderr_full must
    keep the complete redacted text no matter how long, even when the root
    cause sits earlier than the trailing 2000/500-char display window."""
    root, f = media
    marker = "ROOT-CAUSE-MARKER-AT-START"
    padding = "z" * 2500  # separated by a space so it never merges into one secret-shaped token
    body = 'echo "' + marker + " " + padding + '" >&2\nexit 1\n'
    res = _review(tmp_path, root, [f], body)
    assert res["verdict"] == "FAIL"
    assert len(res["stderr_full"]) > 2000, "full text must not be capped at the abbreviated limit"
    assert marker in res["stderr_full"], "full stderr must preserve the root cause"
    assert marker not in res["stderr"], "abbreviated stderr is expected to truncate it"


def test_reviewer_unavailable_also_preserves_full_stderr(tmp_path, media, monkeypatch):
    """Same full/abbreviated split applies to the OSError/TimeoutExpired path
    (reviewer binary missing or hung), not just the rc!=0 path."""
    root, f = media
    marker = "TIMEOUT-ROOT-CAUSE"
    long_stderr = marker + " " + "z" * 2500

    def boom(*a, **k):
        raise vr.subprocess.TimeoutExpired(cmd="claude", timeout=300, output=None, stderr=long_stderr)
    monkeypatch.setattr(vr.subprocess, "run", boom)
    res = vr.review_media([str(f)], roots=[str(root)])
    assert res["verdict"] == "FAIL"
    assert marker in res["stderr_full"]
    assert marker not in res["stderr"]
