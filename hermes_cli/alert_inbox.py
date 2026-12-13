"""Canonical local alert inbox — the file Erika reads instead of Discord.

One append-only JSONL file, one alert per line, at a deterministic path::

    <hermes-root>/state/alert-inbox/inbox.jsonl

Discord is unchanged: this module records the alert that Hermes already sends
(or would send) and never rewrites the outbound notify path's behaviour. It is
called from ONE place — ``tools.send_message_tool._handle_send``, the single
choke point every ``hermes send`` / ``send_message`` call passes through — so
the inbox line and the Discord post cannot diverge. See
``runbooks/alert-inbox.md`` for the Erika read path, the disable switch and the
one-step rollback.

Design rules (doctrine/discord_policy.md v2.2, doctrine/escalation.md):

* 24h duplicate suppression keyed on a stable id built from
  entity + code + severity + UTC day window. A level change is a new id, so it
  re-emits immediately; the next day is a new window, so a still-open issue is
  re-announced at most once per 24h.
* Severity 0/1 are recorded as digest items and are never posted.
* Records carry pointers (fingerprint, message ref, file path), never raw log
  bodies; credential-shaped values are redacted before the line is written.
* Bounded: rotation drops acked/resolved history only. Open records survive.

Nothing here raises into a caller: the last thing an alert path may do is break
the alert. ``plan_for_send`` / ``finish_send`` swallow their own failures.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import Any, Iterable, Optional

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

DISABLE_ENV = "HERMES_ALERT_INBOX_DISABLED"
PATH_ENV = "HERMES_ALERT_INBOX_PATH"

DEFAULT_RELATIVE_PATH = Path("state") / "alert-inbox" / "inbox.jsonl"

DEDUPE_WINDOW_SECONDS = 24 * 60 * 60

MAX_RECORDS = 5000
MAX_BYTES = 8 * 1024 * 1024
# After rotation, closed history is trimmed to this fraction of MAX_RECORDS.
ROTATE_KEEP_FRACTION = 0.75

STATUS_OPEN = "open"
STATUS_ACK = "ack"
STATUS_RESOLVED = "resolved"
_STATUSES = (STATUS_OPEN, STATUS_ACK, STATUS_RESOLVED)

POST_POSTED = "posted"
POST_FAILED = "failed"
POST_DIGEST = "policy-digest"
POST_DRY_RUN = "dry-run"
POST_RECORD_ONLY = "record-only"
POST_DUPLICATE = "duplicate-suppressed"

# Tags that make a message an alert without any caller change. ``health`` is
# the existing system-health-controller subject convention; the plain tags
# cover script-level alerts and the discord_policy format standard.
_ALERT_TAGS = {"health", "alert", "alerts", "escalation"}

_SENTENCE_MAX = 240
_POINTER_MAX = 200

# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Known credential shapes.
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"), "<redacted-key>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "<redacted-key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "<redacted-token>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "<redacted-token>"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{8,}"), "<redacted-token>"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), "<redacted-key>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<redacted-key>"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"), "<redacted-jwt>"),
    # Scheme credentials in URLs and headers.
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{12,}"), r"\1 <redacted-token>"),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password|passwd|authorization)\b\s*[:=]\s*\S+"),
     r"\1=<redacted>"),
    # account-number-shaped digit runs (12-17 digits, not part of a longer run)
    (re.compile(r"(?<![\d-])\d{12,17}(?![\d-])"), "<redacted-number>"),
    # Long opaque hex/base64 blobs.
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "<redacted-token>"),
    (re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"), "<redacted-token>"),
)

_EMAIL = re.compile(r"\b([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")


def redact(value: str) -> str:
    """Scrub credential-shaped values and customer identifiers from free text."""
    if not value:
        return ""
    text = str(value)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    text = _EMAIL.sub(r"\1***@\2", text)
    return text


def _one_sentence(value: str) -> str:
    """First non-empty line, trimmed to a bounded one-sentence summary."""
    text = redact(str(value or "")).strip()
    for line in text.splitlines():
        line = line.strip()
        if line:
            text = line
            break
    text = re.sub(r"\s+", " ", text)
    if len(text) > _SENTENCE_MAX:
        text = text[: _SENTENCE_MAX - 1].rstrip() + "…"
    return text


def _pointer(value: str, fallback: str) -> str:
    """A pointer, never content: first line, bounded, redacted."""
    text = _one_sentence(value) if value else ""
    if not text:
        return fallback
    if len(text) > _POINTER_MAX:
        text = text[: _POINTER_MAX - 1].rstrip() + "…"
    return text


def _slug(value: str, limit: int = 48) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", redact(str(value or "")).lower()).strip("_")
    return (text[:limit].strip("_")) or "alert"


# --------------------------------------------------------------------------
# Paths / time / id
# --------------------------------------------------------------------------


def _hermes_root() -> Path:
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root())
    except Exception:  # pragma: no cover - constants unavailable (tests, partial installs)
        return Path(os.path.expanduser("~/.hermes"))


def inbox_path() -> Path:
    """Canonical inbox file. ``HERMES_ALERT_INBOX_PATH`` overrides it (tests, probes)."""
    override = os.environ.get(PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return _hermes_root() / DEFAULT_RELATIVE_PATH


def disabled() -> bool:
    """Kill switch: stop inbox writes without touching the notify path."""
    return os.environ.get(DISABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _now() -> datetime:
    return datetime.now().astimezone()


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def stable_id(entity: str, code: str, severity: int, when: Optional[datetime] = None) -> str:
    """Stable alert id: entity + code + severity + UTC day window.

    Same issue, same level, same day -> same id (mechanical dedupe). A level
    change or the next day -> a new id, so the alert re-emits.
    """
    moment = (when or _now()).astimezone(UTC)
    window = moment.strftime("%Y-%m-%d")
    material = "|".join([str(entity).strip().lower(), str(code).strip().lower(),
                         str(int(severity)), window])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# Store primitives
# --------------------------------------------------------------------------


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


class _Lock:
    """Exclusive advisory lock around a read-modify-write of the inbox."""

    def __init__(self, path: Path):
        self._path = _lock_path(path)
        self._fh = None

    def __enter__(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._path, "a+")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
        return False


def _read_lines(path: Path) -> list[str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return [line for line in raw.splitlines() if line.strip()]


def _load(path: Path) -> list[dict]:
    records: list[dict] = []
    for line in _read_lines(path):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn trailing line must never break the read path
        if isinstance(record, dict):
            records.append(record)
    return records


def _atomic_write(path: Path, records: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _archive_dropped(path: Path, dropped: list[dict]) -> None:
    """Closed history ages out into one bounded archive generation."""
    if not dropped:
        return
    archive = path.with_name("inbox.archive.jsonl")
    try:
        existing = _read_lines(archive)
        merged = existing + [json.dumps(r, ensure_ascii=False, sort_keys=True) for r in dropped]
        limit = max(MAX_RECORDS, 1)
        if len(merged) > limit:
            merged = merged[-limit:]
        tmp = archive.with_name(archive.name + ".tmp")
        tmp.write_text("\n".join(merged) + "\n", encoding="utf-8")
        os.replace(tmp, archive)
    except OSError:
        pass  # the archive is best-effort; the live inbox is already correct


def _rotate_if_needed(path: Path) -> Optional[dict]:
    """Trim closed history when the inbox exceeds its bound. Open records never drop."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    lines = _read_lines(path)
    if size <= MAX_BYTES and len(lines) <= MAX_RECORDS:
        return None
    records = _load(path)
    live = [r for r in records if str(r.get("status") or STATUS_OPEN) != STATUS_RESOLVED]
    closed = [r for r in records if str(r.get("status") or STATUS_OPEN) == STATUS_RESOLVED]
    keep_closed = max(int(MAX_RECORDS * ROTATE_KEEP_FRACTION) - len(live), 0)
    keep = live + closed[-keep_closed:] if keep_closed else live
    # Keep original order for the survivors.
    kept_ids = {id(r) for r in keep}
    survivor_records = [r for r in records if id(r) in kept_ids]
    dropped = [r for r in records if id(r) not in kept_ids]
    _atomic_write(path, survivor_records)
    _archive_dropped(path, dropped)
    return {"before": len(records), "after": len(survivor_records), "dropped": len(dropped)}


def _find_duplicate(records: list[dict], record: dict, now: datetime) -> Optional[dict]:
    """24h duplicate rule: same id, or same entity+code+severity inside the window.

    Only unresolved history counts. ``discord_policy.md`` says do not re-post
    "until 24 hours have passed or the status changes", so a resolved issue that
    recurs is a new alert, not a duplicate.
    """
    cutoff = now - timedelta(seconds=DEDUPE_WINDOW_SECONDS)
    live = [r for r in records if str(r.get("status") or STATUS_OPEN) != STATUS_RESOLVED]
    for existing in reversed(live):
        if existing.get("id") == record.get("id"):
            return existing
    for existing in reversed(live):
        try:
            same_key = (str(existing.get("entity", "")).strip().lower() == record["entity"].lower()
                        and str(existing.get("code", "")).strip().lower() == record["code"].lower()
                        and int(existing.get("severity", -1)) == record["severity"])
        except (TypeError, ValueError):
            continue
        if same_key:
            created = _parse_ts(existing.get("created_at"))
            if created is None or created >= cutoff:
                return existing
    return None


def build_record(
    *,
    entity: str,
    code: str,
    severity: int,
    summary: str,
    company_lane: Optional[str] = None,
    source: str = "hermes-send",
    evidence_pointer: Optional[str] = None,
    recommended_action: Optional[str] = None,
    post_status: str = POST_POSTED,
    discord_post_ref: Optional[str] = None,
    not_posted: bool = False,
    dry_run: bool = False,
    status: str = STATUS_OPEN,
    when: Optional[datetime] = None,
) -> dict:
    moment = when or _now()
    entity_clean = _slug(entity) if not str(entity).strip() else redact(str(entity).strip())
    code_clean = _slug(code) if not str(code).strip() else redact(str(code).strip())
    lane = redact(str(company_lane).strip()) if company_lane else entity_clean
    return {
        "id": stable_id(entity_clean, code_clean, int(severity), moment),
        "created_at": _iso(moment),
        "severity": int(severity),
        "entity": entity_clean,
        "company_lane": lane,
        "source": redact(str(source or "hermes-send")),
        "summary": _one_sentence(summary),
        "evidence_pointer": _pointer(evidence_pointer or "", f"message:{source or 'hermes-send'}"),
        "recommended_action": _one_sentence(recommended_action or "Erika: review and route to the owning lead"),
        "status": status if status in _STATUSES else STATUS_OPEN,
        "ack_at": None,
        "resolved_at": None,
        "discord_post_ref": redact(str(discord_post_ref)) if discord_post_ref else None,
        "not_posted": bool(not_posted),
        "post_status": post_status,
        "code": code_clean,
        "dry_run": bool(dry_run),
    }


def record_alert(**kwargs) -> dict:
    """Plan + commit one alert in a single call (no Discord involvement).

    Returns ``{"recorded": bool, "suppressed": bool, "id": str, "record": dict|None,
    "existing": dict|None}``.
    """
    plan = plan_alert(**kwargs)
    if plan.get("suppressed"):
        return {"recorded": False, "suppressed": True, "id": plan["id"], "record": None,
                "existing": plan.get("existing")}
    committed = commit_plan(plan)
    return {"recorded": bool(committed), "suppressed": False, "id": plan["id"],
            "record": plan["record"], "existing": None}


def plan_alert(**kwargs) -> dict:
    """Decide (without writing) whether this alert is a duplicate."""
    now = kwargs.pop("when", None) or _now()
    record = build_record(when=now, **kwargs)
    path = inbox_path()
    if disabled():
        return {"decision": "disabled", "id": record["id"], "record": record, "suppressed": False,
                "path": str(path), "existing": None}
    with _Lock(path):
        existing = _find_duplicate(_load(path), record, now)
    if existing is not None:
        return {"decision": "duplicate", "id": existing.get("id") or record["id"], "record": record,
                "suppressed": True, "path": str(path), "existing": existing}
    return {"decision": "record", "id": record["id"], "record": record, "suppressed": False,
            "path": str(path), "existing": None}


def commit_plan(plan: dict, *, post_status: Optional[str] = None,
                discord_post_ref: Optional[str] = None, not_posted: Optional[bool] = None) -> bool:
    """Append a planned record. Returns True when a line was written."""
    if plan.get("decision") in {"disabled", "duplicate"}:
        return False
    record = dict(plan["record"])
    if post_status is not None:
        record["post_status"] = post_status
    if discord_post_ref is not None:
        record["discord_post_ref"] = redact(str(discord_post_ref))
    if not_posted is not None:
        record["not_posted"] = bool(not_posted)
    path = Path(plan.get("path") or inbox_path())
    try:
        with _Lock(path):
            rotation = _rotate_if_needed(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        if rotation:
            record["_rotation"] = rotation
        plan["record"] = record
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Read path (Erika uses the file directly; this is the shell-free mirror)
# --------------------------------------------------------------------------


def read_records(*, open_only: bool = False, limit: Optional[int] = None,
                 min_severity: Optional[int] = None) -> list[dict]:
    records = _load(inbox_path())
    if open_only:
        records = [r for r in records if str(r.get("status") or STATUS_OPEN) in (STATUS_OPEN, STATUS_ACK)]
    if min_severity is not None:
        records = [r for r in records if int(r.get("severity", 0) or 0) >= int(min_severity)]
    if limit is not None and limit >= 0:
        records = records[-limit:] if limit else []
    return records


def set_status(record_id: str, status: str) -> Optional[dict]:
    """Ack or resolve one record. The only rewrite besides rotation."""
    if status not in _STATUSES:
        raise ValueError(f"unknown status: {status}")
    path = inbox_path()
    if not path.exists():
        return None
    stamp = _iso(_now())
    with _Lock(path):
        records = _load(path)
        for record in records:
            if record.get("id") != record_id:
                continue
            record["status"] = status
            if status == STATUS_ACK:
                record["ack_at"] = record.get("ack_at") or stamp
            elif status == STATUS_RESOLVED:
                record["resolved_at"] = record.get("resolved_at") or stamp
                record["ack_at"] = record.get("ack_at") or stamp
            _atomic_write(path, records)
            _rotate_if_needed(path)
            return record
    return None


def rotate(force: bool = False) -> dict:
    path = inbox_path()
    with _Lock(path):
        if force:
            records = _load(path)
            live = [r for r in records if str(r.get("status") or STATUS_OPEN) != STATUS_RESOLVED]
            closed = [r for r in records if str(r.get("status") or STATUS_OPEN) == STATUS_RESOLVED]
            keep_closed = max(int(MAX_RECORDS * ROTATE_KEEP_FRACTION) - len(live), 0)
            kept = live + closed[-keep_closed:] if keep_closed else live
            survivors = [r for r in records if r in kept]
            dropped = [r for r in records if r not in kept]
            _atomic_write(path, survivors)
            _archive_dropped(path, dropped)
            return {"rotated": True, "before": len(records), "after": len(survivors),
                    "dropped": len(dropped), "path": str(path)}
        changed = _rotate_if_needed(path)
        return {"rotated": bool(changed), **(changed or {}), "path": str(path)}


# --------------------------------------------------------------------------
# Classification of a send
# --------------------------------------------------------------------------

_POLICY_FORMAT = re.compile(r"^\[(?P<entity>[^\]|]{1,60})\]\s*\|\s*Level\s*(?P<level>[0-4])\s*\|\s*(?P<rest>.*)$")
_TAGGED = re.compile(r"^\[(?P<tag>[A-Za-z0-9 _&.\-]{1,40})\]\s*(?P<rest>.*)$")
_KV = re.compile(r"^\s*(?P<key>[A-Za-z_][A-Za-z0-9_ ]{1,30})\s*:\s*(?P<value>.+)$")
_LEVEL_HINT = re.compile(r"(?i)\blevel\s*([0-4])\b|\bseverity\s*[:=]\s*([0-4])\b")


def _kv_block(message: str) -> dict:
    body = {}
    for line in message.splitlines()[1:]:
        match = _KV.match(line)
        if match:
            body[match.group("key").strip().lower()] = match.group("value").strip()
    return body


def classify_message(message: str) -> Optional[dict]:
    """Derive alert metadata from an existing alert-shaped message, if it is one.

    Recognises the discord_policy format standard (``[ENTITY] | Level N | ...``)
    and the system-health-controller subject convention (``[health] <invariant>
    DEGRADED``). Anything else is not an alert and is left alone.
    """
    text = (message or "").lstrip()
    if not text:
        return None
    first_line = text.splitlines()[0].strip()

    policy = _POLICY_FORMAT.match(first_line)
    if policy:
        summary = policy.group("rest").strip() or first_line
        entity = policy.group("entity").strip()
        return {
            "severity": int(policy.group("level")),
            "entity": entity,
            "code": f"policy:{_slug(summary, 40)}",
            "company_lane": entity,
            "summary": summary,
            "evidence_pointer": "",
            "recommended_action": "",
        }

    tagged = _TAGGED.match(first_line)
    if not tagged:
        return None
    tag = tagged.group("tag").strip().lower()
    if tag not in _ALERT_TAGS:
        return None
    rest = tagged.group("rest").strip()
    body = _kv_block(text)

    severity = None
    hint = _LEVEL_HINT.search(text)
    if hint:
        severity = int(hint.group(1) or hint.group(2))
    if severity is None:
        upper = rest.upper()
        if "RESOLVED" in upper:
            severity = 2  # status change -> next operational review, never re-posted as new
        else:
            severity = 3  # degraded / held / generic alert: attention today
    invariant = body.get("invariant")
    entity = body.get("subject") or body.get("entity") or ""
    code = invariant or f"{tag}:{_slug(rest, 40)}"
    if rest and entity:
        summary = f"{rest} — {entity}"
    elif rest:
        summary = rest
    elif invariant:
        summary = f"{invariant} alert"
    else:
        summary = f"{tag} alert"
    pointer = ""
    if body.get("fingerprint"):
        pointer = f"fingerprint:{body['fingerprint']}"
    elif body.get("evidence"):
        pointer = body["evidence"]
    lane = body.get("company_lane") or body.get("lane") or ("hermes" if tag == "health" else (entity or "hermes"))
    return {
        "severity": int(severity),
        "entity": entity or "hermes",
        "code": code,
        "company_lane": lane,
        "summary": summary,
        "evidence_pointer": pointer,
        "recommended_action": body.get("action") or body.get("recommended_action") or "",
    }


def _explicit_alert(args: dict) -> Optional[dict]:
    """Metadata supplied by ``hermes send --alert-level ...`` (opt-in producers)."""
    payload = args.get("alert") if isinstance(args, dict) else None
    if not isinstance(payload, dict) or not payload:
        return None
    severity = payload.get("severity", payload.get("level"))
    entity = str(payload.get("entity") or "").strip()
    if severity is None or not entity:
        raise ValueError("alert metadata requires level and entity")
    severity = int(severity)
    if not 0 <= severity <= 4:
        raise ValueError("alert level must be 0-4")
    summary = str(payload.get("summary") or payload.get("subject") or "").strip()
    return {
        "severity": severity,
        "entity": entity,
        "code": str(payload.get("code") or "").strip() or f"message:{_slug(summary, 40)}",
        "company_lane": str(payload.get("company_lane") or payload.get("lane") or entity).strip(),
        "summary": summary or f"level {severity} alert for {entity}",
        "evidence_pointer": str(payload.get("evidence_pointer") or payload.get("evidence") or "").strip(),
        "recommended_action": str(payload.get("recommended_action") or payload.get("action") or "").strip(),
        "dry_run": bool(payload.get("dry_run")),
    }


def _post_ref(platform_name: str, chat_id: Any, result: Any) -> Optional[str]:
    if not platform_name or chat_id in (None, ""):
        return None
    message_id = None
    if isinstance(result, dict):
        message_id = result.get("message_id") or result.get("id")
    if message_id:
        return f"{platform_name}:{chat_id}:{message_id}"
    return f"{platform_name}:{chat_id}"


# --------------------------------------------------------------------------
# Choke-point hook (called from tools/send_message_tool.py only)
# --------------------------------------------------------------------------


def plan_for_send(args: dict, platform_name: str, chat_id: Any, thread_id: Any,
                  message: str) -> Optional[dict]:
    """Plan the inbox record for one outbound send.

    Returns ``None`` for non-alert messages (the common case). For opted-in
    alerts (``args['alert']``) it returns ``decision='skip'`` when policy says
    do not post (level 0/1, dry-run, or a 24h duplicate) so the caller can skip
    the platform call. Auto-detected legacy alerts never change the send.
    """
    if disabled():
        return None
    explicit = _explicit_alert(args)
    classification = explicit or classify_message(message)
    if not classification:
        return None
    meta = dict(classification)
    dry_run = bool(meta.pop("dry_run", False))
    plan = plan_alert(
        entity=meta["entity"],
        code=meta["code"],
        severity=meta["severity"],
        summary=meta["summary"],
        company_lane=meta["company_lane"],
        source=f"hermes-send:{platform_name}" if platform_name else "hermes-send",
        evidence_pointer=meta.get("evidence_pointer") or _post_ref(platform_name, chat_id, None) or "",
        recommended_action=meta.get("recommended_action") or "",
        dry_run=dry_run,
        post_status=POST_POSTED,
    )
    plan["explicit"] = explicit is not None
    plan["dry_run"] = dry_run
    plan["severity"] = plan["record"]["severity"]
    plan["platform"] = platform_name
    plan["chat_id"] = chat_id
    plan["target"] = _post_ref(platform_name, chat_id, None)
    if not explicit:
        plan["decision_action"] = "mirror"
        return plan

    # Opt-in alert send: one decision point for the post and the record.
    # Duplicate first: a repeat inside 24h is a repeat whatever the level, and
    # saying so is more useful to the caller than "dry run".
    if plan.get("suppressed"):
        plan["decision_action"] = "skip"
        plan["skip_reason"] = POST_DUPLICATE
    elif dry_run:
        plan["decision_action"] = "skip"
        plan["skip_reason"] = POST_DRY_RUN
    elif plan["severity"] <= 1:
        plan["decision_action"] = "skip"
        plan["skip_reason"] = POST_DIGEST
    else:
        plan["decision_action"] = "send"
    return plan


def skip_result(plan: dict) -> dict:
    """The JSON result for a send that policy withheld."""
    reason = plan.get("skip_reason") or POST_DIGEST
    committed = False
    if plan.get("decision") == "record":
        committed = commit_plan(plan, post_status=reason, not_posted=True)
    existing = plan.get("existing") or {}
    return {
        "success": True,
        "skipped": True,
        "reason": reason,
        "alert_id": plan.get("id"),
        "inbox": str(plan.get("path") or inbox_path()),
        "recorded": bool(committed),
        "duplicate_of": (existing.get("id") if reason == POST_DUPLICATE else None),
        "note": {
            POST_DIGEST: "Level 0/1 recorded in the alert inbox; digests only, not posted to Discord.",
            POST_DRY_RUN: "Dry run: recorded in the alert inbox; nothing posted to Discord.",
            POST_DUPLICATE: "Duplicate within 24h suppressed by stable id; Discord was not re-posted.",
        }.get(reason, "Recorded in the alert inbox."),
    }


def finish_send(plan: Optional[dict], result: Any) -> None:
    """Record the outcome of a send that actually went to the platform."""
    if not plan:
        return
    if plan.get("suppressed") or plan.get("decision") == "duplicate":
        # The 24h policy already owns a record for this issue; do not add a second line.
        return
    delivered = isinstance(result, dict) and bool(result.get("success"))
    ref = _post_ref(str(plan.get("platform") or ""), plan.get("chat_id"), result) if delivered else None
    commit_plan(plan, post_status=POST_POSTED if delivered else POST_FAILED,
                discord_post_ref=ref, not_posted=not delivered)


__all__ = [
    "DEDUPE_WINDOW_SECONDS",
    "DEFAULT_RELATIVE_PATH",
    "DISABLE_ENV",
    "MAX_BYTES",
    "MAX_RECORDS",
    "PATH_ENV",
    "STATUS_ACK",
    "STATUS_OPEN",
    "STATUS_RESOLVED",
    "build_record",
    "classify_message",
    "commit_plan",
    "disabled",
    "finish_send",
    "inbox_path",
    "plan_alert",
    "plan_for_send",
    "read_records",
    "record_alert",
    "redact",
    "rotate",
    "set_status",
    "skip_result",
    "stable_id",
]
