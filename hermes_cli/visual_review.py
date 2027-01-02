"""Review-only Forge (Claude) visual-review runner.

Lets a ``delegate_task`` production child (or its parent) obtain a genuine Claude
PASS/FAIL verdict on named image/video files WITHOUT touching Kanban.

Design (capability repair t_c35e6e4d, option a): this module never imports
``kanban_db`` or ``exec_supervisor`` and writes no execution record, so the
child-context Kanban-mutation fence is neither crossed nor weakened. The
Claude subprocess is read-only (``--allowed-tools Read``, ``--permission-mode
default``) and runs with every ``HERMES_KANBAN_*`` / delegated-child env key
stripped so it cannot reach the board either.

FAIL latch (t_4aa079f2): identical input can draw PASS on one run and FAIL on
the next, so an explicit reviewer FAIL is recorded and, once recorded, returned
for every later submission of the same media bytes with the same criteria. PASS is never stored
or replayed: the latch can only turn a result into FAIL. No review runs when the
latch is not writable; if the write itself fails after a FAIL, the result says
FAIL NOT LATCHED and that FAIL is not remembered.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, KANBAN_ENV_KEYS

MEDIA_EXT = {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov"}
DEFAULT_ROOTS = ("/home/chris/.hermes/content/social-posts",)
REVIEWER = "Forge"
LATCH_DIR = "/home/chris/.hermes/state/forge-fail-latch"


class VisualReviewError(Exception):
    pass


_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+\S+|(?i:token|key|secret)=\S+)")


def _exact_text(value, limit: int | None = 2000) -> str:
    """Reviewer output kept verbatim (tail-trimmed to `limit` chars when set,
    full text when limit is None) with secret-shaped tokens masked."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    redacted = _SECRET_RE.sub("[REDACTED]", (value or "").strip())
    return redacted if limit is None else redacted[-limit:]


def _clean_env() -> dict:
    drop = set(KANBAN_ENV_KEYS) | {DELEGATED_CHILD_ENV_MARKER}
    return {k: v for k, v in os.environ.items()
            if k not in drop and not k.startswith("HERMES_KANBAN")}


def _resolve_media(paths: Iterable[str], roots: Iterable[str]) -> list[Path]:
    root_paths = [Path(r).resolve() for r in roots]
    out: list[Path] = []
    for p in paths:
        rp = Path(p).resolve()
        if rp.suffix.lower() not in MEDIA_EXT:
            raise VisualReviewError(f"not a reviewable media file: {p}")
        if not rp.is_file():
            raise VisualReviewError(f"missing file: {p}")
        if not any(rp == r or r in rp.parents for r in root_paths):
            raise VisualReviewError(f"path outside allowed review roots: {p}")
        out.append(rp)
    if not out:
        raise VisualReviewError("no media paths supplied")
    return out


def _parse_verdict(text: str) -> tuple[str, str]:
    for line in reversed([l.strip() for l in text.splitlines() if l.strip()]):
        up = line.upper()
        if up.startswith("VERDICT:"):
            v = up.split(":", 1)[1].strip().split()[0].strip(".,;") if up.split(":", 1)[1].strip() else ""
            if v in ("PASS", "FAIL"):
                return v, line
    return "FAIL", "no parseable VERDICT: PASS|FAIL line (fail closed)"


def _latch_path(latch_dir: str, manifest: list[dict], criteria: str) -> Path:
    """Key on the set of media bytes and the criteria words, not names or order."""
    key = json.dumps([sorted({m["sha256"] for m in manifest}), " ".join(criteria.split())])
    return Path(latch_dir) / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _latched_fail(path: Path, manifest: list[dict]) -> Optional[dict]:
    """FAIL result if a record exists or cannot be ruled out, else None."""
    record: dict = {}
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        detail = f"FAIL latch unreadable (fail closed): {type(exc).__name__}: {path}"
    else:
        try:
            record = dict(json.loads(text))
        except (ValueError, TypeError):
            pass
        detail = (f"latched FAIL from {record.get('recorded_at', 'an earlier review')}: same media bytes and "
                  "criteria. Change the media, or state in the criteria what changed. "
                  f"Record: {path}")
    return {"reviewer": REVIEWER, "verdict": "FAIL", "media": manifest, "detail": detail,
            "latched": True, "raw": str(record.get("raw", ""))}


def _latch_writable(latch_dir: Path) -> None:
    """Raise OSError unless a record can be created and renamed into place."""
    latch_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=latch_dir, suffix=".probe", delete=False) as tmp:
        tmp.write("probe")
    os.replace(tmp.name, tmp.name + ".ok")
    os.unlink(tmp.name + ".ok")


def _record_fail(path: Path, result: dict, criteria: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {**result, "criteria": criteria, "recorded_at": datetime.now(timezone.utc).isoformat()}
    with tempfile.NamedTemporaryFile("w", dir=path.parent, suffix=".tmp", delete=False) as tmp:
        json.dump(record, tmp, indent=2)
    os.replace(tmp.name, path)


def review_media(
    paths: Iterable[str],
    *,
    criteria: str = "",
    roots: Optional[Iterable[str]] = None,
    timeout: int = 300,
    claude_bin: Optional[str] = None,
    latch_dir: Optional[str] = None,
) -> dict:
    """Return ``{reviewer, verdict, media:[{file,sha256,bytes}], detail}``. Fails closed."""
    media = _resolve_media(paths, roots or DEFAULT_ROOTS)
    manifest = [
        {"file": str(m), "sha256": hashlib.sha256(m.read_bytes()).hexdigest(), "bytes": m.stat().st_size}
        for m in media
    ]
    latch = _latch_path(latch_dir or LATCH_DIR, manifest, criteria)
    earlier = _latched_fail(latch, manifest)
    if earlier:
        return earlier
    try:  # never draw a verdict whose FAIL could not be remembered
        _latch_writable(latch.parent)
    except OSError as exc:
        return {"reviewer": REVIEWER, "verdict": "FAIL", "media": manifest,
                "detail": f"FAIL latch not writable, no review run (fail closed): {type(exc).__name__}"}
    prompt = (
        "You are Forge, the visual reviewer of record. Use the Read tool to view EACH file below "
        "(for video, view the file/frames you can). Judge for defects, off-brand or unsafe content. "
        + (f"Criteria: {criteria}\n" if criteria else "")
        + "Files:\n" + "\n".join(f"- {m['file']}" for m in manifest)
        + "\nEnd your reply with exactly one line: VERDICT: PASS or VERDICT: FAIL"
    )
    binary = claude_bin or shutil.which("claude") or "claude"
    argv = [binary, "-p", prompt, "--output-format", "text",
            "--allowed-tools", "Read", "--permission-mode", "default"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              env=_clean_env(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raw_stderr = getattr(exc, "stderr", None)
        err = _exact_text(raw_stderr)
        err_full = _exact_text(raw_stderr, limit=None)
        return {"reviewer": REVIEWER, "verdict": "FAIL", "media": manifest, "stderr": err,
                "stderr_full": err_full,
                "detail": f"reviewer unavailable: {type(exc).__name__}" + (f": {err}" if err else "")}
    if proc.returncode != 0:
        # exact reviewer text, e.g. an expired login, so callers do not guess at the cause.
        # "stderr"/"stdout_tail" stay abbreviated (display-sized) for backward compatibility;
        # "stderr_full"/"stdout_full" never truncate, so a root cause further back than the
        # last 2000/500 chars is never discarded (t_938dcb6f repair 3, per t_c79adb0a finding).
        err, out = _exact_text(proc.stderr), _exact_text(proc.stdout, 500)
        err_full, out_full = _exact_text(proc.stderr, limit=None), _exact_text(proc.stdout, limit=None)
        shown = err or out
        return {"reviewer": REVIEWER, "verdict": "FAIL", "media": manifest,
                "stderr": err, "stdout_tail": out,
                "stderr_full": err_full, "stdout_full": out_full,
                "detail": f"reviewer exited rc={proc.returncode}" + (f": {shown}" if shown else "")}
    verdict, detail = _parse_verdict(proc.stdout)
    result = {"reviewer": REVIEWER, "verdict": verdict, "media": manifest, "detail": detail,
              "raw": proc.stdout[-4000:]}
    if verdict == "PASS":
        # a concurrent review of the same input may have failed while this one ran
        return _latched_fail(latch, manifest) or result
    if detail.upper().startswith("VERDICT:"):  # a reviewer FAIL, not an unparseable reply
        try:
            _record_fail(latch, result, criteria)
        except OSError as exc:
            result["latch_error"] = f"FAIL not recorded: {type(exc).__name__}"
            result["detail"] = f"{detail} (FAIL NOT LATCHED: do not resubmit unchanged media)"
    return result


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="forge-visual-review", description=__doc__)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--criteria", default="")
    a = ap.parse_args(argv)
    try:
        res = review_media(a.paths, criteria=a.criteria)
    except VisualReviewError as exc:
        print(json.dumps({"verdict": "FAIL", "detail": str(exc)}))
        return 2
    print(json.dumps(res, indent=2))
    return 0 if res["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
