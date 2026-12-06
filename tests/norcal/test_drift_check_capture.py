"""A failed drift fetch records every route's exit status with stderr masked."""

import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "norcal/health/scripts/deploy-drift-check.sh"
# Assembled so no credential-shaped literal lives in the tree.
MARKER = "gh" + "p_" + "FAKEfake0000"


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("failing", ["fetch", "rev-list", "status", "fetch-grace", "status-long"])
def test_failure_capture_is_complete_and_masked(tmp_path: Path, failing: str) -> None:
    git = shutil.which("git")
    repo = tmp_path / "repo"
    subprocess.run([git, "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(
        [git, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    subprocess.run(
        [git, "-C", str(repo), "remote", "add", "origin", "git@github-fake:Org/repo.git"],
        check=True)
    subprocess.run(
        [git, "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)

    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "git").write_text(f"""#!/bin/bash
fail() {{ [ {failing} = status-long ] && printf 'x%.0s' {{1..900}} >&2; echo "fatal: https://user:{MARKER}@github.com/Org/repo token {MARKER}" >&2; exit "$1"; }}
case " $* " in
  *" fetch "*) case {failing} in fetch*) fail 41 ;; esac; exit 0 ;;
  *" rev-list "*) [ {failing} = rev-list ] && fail 42 ;;
  *" status "*) case {failing} in status*) fail 43 ;; esac ;;
esac
exec {git} "$@"
""")
    (shim / "git").chmod(0o755)

    state = tmp_path / "state"
    env = {
        "HOME": str(tmp_path),
        "PATH": f"{shim}:{os.environ['PATH']}",
        "GITHUB_TOKEN": MARKER,
        "DRIFT_SERVICES": f"repo:{repo}:main",
        "DRIFT_STATE_DIR": str(state),
        "DRIFT_HEARTBEAT": str(tmp_path / "heartbeat"),
        "DRIFT_SSH22_TRIES": "1",
        "DRIFT_SSH22_NOSLEEP": "1",
        "DRIFT_FETCH_FAIL_STREAK": "1",
        "DRIFT_FETCH_FAIL_MIN_AGE": "0",
        "DRIFT_FETCH_GRACE": "0",
    }
    if failing == "fetch-grace":
        (state / "last-ok").mkdir(parents=True)
        (state / "last-ok" / str(repo).replace("/", "_")).write_text(str(int(time.time())))
        env["DRIFT_FETCH_GRACE"] = "3600"
    done = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=90, check=False)

    logged = "".join(p.read_text() for p in state.rglob("*") if p.is_file())
    seen = done.stdout + done.stderr + logged
    assert MARKER not in seen
    expected = {"fetch": "41", "rev-list": "42", "status": "43",
                "fetch-grace": "41", "status-long": "43"}[failing]
    assert expected in seen
    if failing == "status-long":
        assert "git status exit 43" in (state / "fetch-failures.log").read_text()
    if failing.startswith("fetch"):
        assert "operation=git-fetch-routes" in logged
        assert "https0:41" in logged
