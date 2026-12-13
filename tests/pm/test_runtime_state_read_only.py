"""A read-only install tree must not kill a read-only command (t_63851310).

`hermes alerts inbox --open --limit 20` exited 1 in a verifier sandbox because
the launcher tried to create a ``.leases`` entry on a read-only filesystem. A
command that only reads has nothing to protect on a tree nobody can write, so
leasing degrades to "no lease" with one warning instead of raising.

The control for this regression is ``git show HEAD:hermes_cli/runtime_state.py``
before the repair: ``lease_directory`` raised ``PermissionError`` on exactly
these two directories.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_cli.runtime_state import lease_directory


def _generation(root: Path, *, leases: bool = True) -> Path:
    generation = root / "environments" / "generation-1"
    (generation / "venv").mkdir(parents=True)
    (generation / ".lease-managed").touch()
    if leases:
        (generation / ".leases").mkdir()
    return generation


def _read_only(path: Path) -> None:
    path.chmod(0o555)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_lease_degrades_when_the_lease_directory_is_read_only(tmp_path):
    generation = _generation(tmp_path)
    _read_only(generation / ".leases")
    try:
        release = lease_directory(generation)  # must not raise
    finally:
        (generation / ".leases").chmod(0o755)
    assert release() is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_lease_degrades_when_the_lease_directory_cannot_be_created(tmp_path):
    generation = _generation(tmp_path, leases=False)
    _read_only(generation)
    try:
        release = lease_directory(generation)  # mkdir fails: still no raise
    finally:
        generation.chmod(0o755)
    assert release() is None
    assert not (generation / ".leases").exists()


def test_writable_generation_still_takes_and_releases_a_lease(tmp_path):
    generation = _generation(tmp_path)
    release = lease_directory(generation)
    assert len(list((generation / ".leases").iterdir())) == 1
    release()
    assert list((generation / ".leases").iterdir()) == []


def test_pre_lease_generation_is_never_leased(tmp_path):
    generation = _generation(tmp_path, leases=False)
    (generation / ".lease-managed").unlink()
    assert lease_directory(generation)() is None
    assert not (generation / ".leases").exists()
