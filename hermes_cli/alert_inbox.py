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
* Severity 0/1 are recorded as digest items and are never posted. That rule is
  enforced for opted-in alerts (``args['alert']``); a legacy alert that merely
  *looks* like a level-1 alert is recorded and still posted, because the inbox
  must never change an existing caller's delivery.
* ONE decision per send, taken and written under the store lock: the duplicate
  check and the row that records its outcome happen in the same critical
  section (``decide_alert``). Overlapping sends for the same stable id cannot
  both be told to post, because the first one's row is committed — as a
  ``pending`` CLAIM — before the transport is allowed to run. ``finish_send``
  then closes that same claim with the real outcome. A pre-check that is not
  committed is not a decision; it is only a hint (``plan_alert``).
* One ROW per send, always, with its reason. A recognised legacy duplicate is
  still posted (existing callers' delivery never changes), and its row says
  ``duplicate-mirror`` and carries the reference of the post it made, so the
  inbox line is never suppressed while the transport posts.
* A claim that never became a post (transport failure, or a sender that died
  and was healed after ``CLAIM_TTL_SECONDS``) does not suppress the next send:
  the 24h window is about a post that went out, not about an attempt that did
  not (``_never_posted``).
* Records carry pointers (fingerprint, message ref, file path), never raw log
  bodies. ``evidence_pointer`` must be one address token — optionally with one
  short ``(...)`` annotation — and is replaced with a benign pointer when it
  looks like raw output or a payload. Customer identifiers are redacted (email,
  phone, account number, ``Mr``/marked names, including marker-led lowercase
  names); a summary that still looks like it names a customer is refused and
  replaced with a neutral sentence. See ``SANITISATION`` below for which is which.
* Bounded: rotation drops acked/resolved history only. Open records survive.

Nothing here raises into a caller: the last thing an alert path may do is break
the alert. ``plan_for_send`` / ``finish_send`` swallow their own failures. One
exception is deliberate: an *opted-in* alert whose claim cannot be committed is
withheld (``inbox-claim-failed``), because posting without a committed claim is
exactly the double-post defect this module exists to prevent. Settable via
``HERMES_ALERT_INBOX_DISABLED=1`` when the store itself is broken.

SANITISATION — decision table (which rule does what):

===================  =============================================  =============
input                rule                                            outcome
===================  =============================================  =============
evidence_pointer     must be ONE address token after the scheme     REPLACED with
                     (``fingerprint:abc``, ``discord:42:m1``, a      ``message:<source>``
                     path or a URL), or one short ``(...)``
                     annotation; anything else is treated as content
summary              emails, phone numbers, account numbers,         REDACTED in place
                     ``Mr/Mrs/Ms/Dr/Prof <Name>``,
                     ``customer/client/tenant <Name>`` (Titlecase or
                     lowercase, unless the words are ops nouns)
summary              a surviving Titlecase name pair that is not     REFUSED: the whole
                     the alert's own entity/lane/code vocabulary     sentence becomes
                                                                     ``level N alert for <entity>``
entity/lane/code     routing identifiers, kept as written, but an    REDACTED in place
                     honorific/marker-led person name inside them
                     is redacted
===================  =============================================  =============
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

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

# A claimed row older than this is a sender that died between the claim and the
# post, not a live send: the next send for that id may claim it again. Kept well
# above any transport timeout so a slow post is never re-posted underneath
# itself, and short enough that a crashed sender cannot silence an alert for 24h.
CLAIM_TTL_SECONDS = 5 * 60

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
# A legacy (auto-detected) duplicate is still posted — the inbox never changes
# an existing caller's delivery — so its row says so instead of pretending the
# repeat did not happen.
POST_DUPLICATE_MIRROR = "duplicate-mirror"
# Written BEFORE the transport runs. It is the dedupe claim, not the outcome.
POST_PENDING = "pending"
# Same, for a legacy duplicate that is being mirrored: in flight it must be
# distinguishable from the finished ``duplicate-mirror`` row, or closing the
# claim could re-close a row that is already closed.
POST_PENDING_MIRROR = "pending-mirror"
# The claim itself could not be committed, so an opted-in alert was withheld.
POST_CLAIM_FAILED = "inbox-claim-failed"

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
    # Customer identifiers: phone numbers before the generic digit-run rule.
    (re.compile(r"(?<![\d+])\+1[\s.\-]?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?![\d])"),
     "<redacted-phone>"),
    (re.compile(r"(?<![\d])(?:\(\d{3}\)\s?|\d{3}[\s.\-])\d{3}[\s.\-]\d{4}(?![\d])"),
     "<redacted-phone>"),
    # account-number-shaped digit runs (12-17 digits, not part of a longer run)
    (re.compile(r"(?<![\d-])\d{12,17}(?![\d-])"), "<redacted-number>"),
    # Long opaque hex/base64 blobs.
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "<redacted-token>"),
    (re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"), "<redacted-token>"),
)

_EMAIL = re.compile(r"\b([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")

# Names: honorifics and customer-marker-led names are unambiguous, so they are
# redacted in place and the sentence keeps its meaning.
_HONORIFIC_NAME = re.compile(
    r"\b(?P<title>Mr|Mrs|Ms|Miss|Dr|Prof)\.?(?P<gap>\s+)(?P<name>[A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){0,2})"
)
_MARKED_NAME = re.compile(
    r"(?i:\b(?:customer|client|contact|tenant|patient|subscriber|borrower|member"
    r"|account\s+holder|policy\s+holder)\b)"
    r"(?P<gap>\s*(?:name\s*)?[:=\-]?\s*)"
    r"(?P<name>[A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){1,2})"
)
# The same markers introduce lowercase names ("customer jane doe cannot log
# in"), which the Titlecase rule cannot see. Only obvious ops nouns are spared,
# so ``customer portal login failed`` keeps its meaning while a name is redacted.
_MARKED_NAME_LC = re.compile(
    r"(?i:\b(?:customer|client|contact|tenant|patient|subscriber|borrower|member)\b)"
    r"(?P<gap>\s+(?:name\s*)?[:=\-]?\s*)"
    r"(?P<name>[a-z]{2,20}(?:\s+[a-z]{2,20}){1,2})"
)
# Ordinary nouns that follow a marker without naming anybody. Redaction is
# preferred when in doubt; these only stop it from eating operational text.
_NON_NAME_NOUNS = frozenset("""
account accounts address alert alerts api application app billing card cards
case cases dashboard data debit document documents email emails endpoint field
fields file files form forms invoice invoices login logout name names
notification notifications number numbers order orders page pages payment
payments phone portal profile queue record records refund report reports
request requests reset signin signup site status support ticket tickets
user users website
""".split())

# Two adjacent Titlecase words are the shape of a person name. Operations
# vocabulary is exempted so ordinary alert summaries are never touched; the
# alert's own entity/lane/code words are exempted by the caller.
_NAME_PAIR = re.compile(r"\b[A-Z][a-z]{1,20}\s+[A-Z][a-z]{1,20}\b")
_NON_NAME_TOKENS = frozenset("""
a an and api app application backup backups window windows missed miss at risk
alert alerts ash board bucket build builds cache cert certs certificate channel
cloud cluster code cpu cron cronjob database db deploy deployed deployment desk
detected digests digest disk disks dns domain drift email emails endpoint
error errors escalation expired expiring failed failing failure filesystem
firewall full gateway gpu health heartbeat hermes host hosts inbox incident
integration job jobs journal key keys lane latency level levels load local log
logs memory message messages metric metrics monitor monitoring node nodes
nightly open ops outbox packet parse pending pipeline policy pool port process
postgres pressure probe queue raid rate rebuild recovery replica request reset
response restart rotated rotation run runner runbook s3 script secret secrets
service services session sessions slack space ssl state storage stream sync
system task tasks telegram thread token tokens trace traffic tls update usage
user users vault volume warning webhook whatsapp worker workspace write
""".split())

# --------------------------------------------------------------------------
# Pointer validation
# --------------------------------------------------------------------------

# A pointer is an address, never content. Anything that is not one of these
# shapes is replaced with a benign pointer: the inbox must not become the place
# a raw log body or payload is persisted.
_POINTER_SCHEMES = frozenset("""
alert api artifact backup card commit cron dashboard discord doc document email
evidence file fingerprint grafana gs host http https id incident issue job
journal kanban key lane log logs mail message metric monitor node path pr
prometheus ref run runbook s3 sentry sheet slack snapshot span systemd task
telegram thread trace unit url wiki
""".split())
_SCHEME_POINTER = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]{1,15}):(?P<rest>\S(?:.*\S)?)$")
_PATH_POINTER = re.compile(r"^(?:~|\.{1,2})?/[\w.@%+\-]+(?:/[\w.@%+\-]*)*(?::\d+(?:-\d+)?)?$")
_REL_PATH_POINTER = re.compile(r"^[\w.@%+\-]+/[\w.@%+\-/]*(?::\d+(?:-\d+)?)?$")
_URL_POINTER = re.compile(r"(?i)^https?://\S+$")
# A scheme's value must be a single address token: ``fingerprint:9f2c``,
# ``discord:42:m1``, ``s3://bucket/key``, ``/var/log/x.log:12``. One short
# parenthesised annotation is allowed because the health controller writes
# ``fingerprint:<hex> (health-controller state)``. Anything else after the
# scheme — ``log:ERROR disk full``, ``https://x/boom ERROR at line 9`` — is
# content wearing a scheme, so it is not a pointer.
_POINTER_ANNOTATION = re.compile(r"^(?P<value>\S+)\s+\((?P<note>[^()\r\n]{1,80})\)$")
_POINTER_VALUE = re.compile(r"^[\w.@%+/:~?#*\-]+$")


def redact(value: str) -> str:
    """Scrub credential-shaped values and customer identifiers from free text."""
    if not value:
        return ""
    text = str(value)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    text = _EMAIL.sub(r"\1***@\2", text)
    return text


def _redact_names(text: str) -> str:
    """Redact honorific- and marker-led person names in place."""
    text = _HONORIFIC_NAME.sub(lambda m: f"{m.group('title')}.{m.group('gap')}<redacted-name>", text)
    text = _MARKED_NAME.sub(lambda m: "<redacted-name>", text)
    return _MARKED_NAME_LC.sub(_redact_marked_lower, text)


def _redact_marked_lower(match: re.Match[str]) -> str:
    """Redact a marker-led lowercase name unless every word is an ops noun."""
    name = match.group("name")
    words = [word.lower() for word in name.split()]
    if all(word in _NON_NAME_NOUNS or word in _NON_NAME_TOKENS for word in words):
        return match.group(0)
    head = match.group(0)[: len(match.group(0)) - len(name)]
    return f"{head}<redacted-name>"


def _structural_id(value: Any, fallback: str) -> str:
    """Routing identifier (entity/lane/code): redacted, never a person name.

    Entity and lane are the vocabulary the whole record is deduped and routed
    on, so they are kept as written — except that an honorific- or marker-led
    person name inside them is redacted like anywhere else.
    """
    text = str(value or "").strip()
    if not text:
        return fallback
    text = re.sub(r"\s+", " ", _redact_names(redact(text))).strip()
    return text or fallback


def _vocabulary(*values: Any) -> set[str]:
    words: set[str] = set()
    for value in values:
        for word in re.split(r"[^A-Za-z0-9]+", str(value or "")):
            if word:
                words.add(word.lower())
    return words


def _residual_name(text: str, vocabulary: Iterable[str]) -> Optional[str]:
    """A surviving Titlecase name pair that is not alert vocabulary, else None."""
    allowed = set(vocabulary) | set(_NON_NAME_TOKENS)
    for match in _NAME_PAIR.finditer(text):
        first, second = match.group(0).split()[:2]
        if first.lower() in allowed or second.lower() in allowed:
            continue
        return match.group(0)
    return None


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


def _safe_sentence(value: str, *, neutral: str, vocabulary: Iterable[str] = ()) -> str:
    """Redact identifiers in free text; refuse (substitute ``neutral``) a name."""
    text = _one_sentence(value)
    if not text:
        return neutral
    text = _redact_names(text)
    if _residual_name(text, vocabulary):
        return neutral
    text = re.sub(r"\s+", " ", text).strip()
    return text or neutral


def _is_pointer(text: str) -> bool:
    """True only for address-shaped values (never for prose, logs or payloads)."""
    if not text or "\n" in text or "\r" in text:
        return False
    if _URL_POINTER.match(text):
        return True
    if any(ch in text for ch in "{}[]<>\t") or "=" in text or '"' in text:
        return False
    if _PATH_POINTER.match(text) or _REL_PATH_POINTER.match(text):
        return True
    scheme = _SCHEME_POINTER.match(text)
    if not scheme:
        return False
    name = scheme.group("scheme").lower()
    if name not in _POINTER_SCHEMES:
        return False
    rest = scheme.group("rest").strip()
    annotated = _POINTER_ANNOTATION.match(rest)
    if annotated:
        value = annotated.group("value")
    elif " " in rest:
        return False  # ``log:ERROR disk full`` is content wearing a scheme
    else:
        value = rest
    return bool(_POINTER_VALUE.match(value.strip("()")))


def _pointer(value: str, fallback: str) -> str:
    """A pointer, never content: validated, bounded, redacted."""
    text = _pointer_text(value)
    if not text:
        return fallback
    return text


def _pointer_text(value: str) -> str:
    text = _one_sentence(value) if value else ""
    if not text:
        return ""
    if len(text) > _POINTER_MAX:
        text = text[: _POINTER_MAX - 1].rstrip() + "…"
    return text if _is_pointer(text) else ""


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


def _append_record(path: Path, record: dict) -> None:
    """Append one line. Caller holds the lock; the write is fsynced before return."""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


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


def _row_key(row: dict) -> tuple[str, str]:
    return (str(row.get("id") or ""), str(row.get("created_at") or ""))


def _is_stale_claim(row: dict, now: datetime) -> bool:
    """A ``pending`` row whose sender never came back: not evidence of a post."""
    if str(row.get("post_status") or "") not in (POST_PENDING, POST_PENDING_MIRROR):
        return False
    created = _parse_ts(row.get("created_at"))
    if created is None:
        return True
    try:
        return (now - created).total_seconds() > CLAIM_TTL_SECONDS
    except TypeError:
        return True


def _heal_stale_claims(records: list[dict], now: datetime) -> set[tuple[str, str]]:
    """Close abandoned claims in memory; return their keys so they stop suppressing."""
    healed: set[tuple[str, str]] = set()
    for row in records:
        if _is_stale_claim(row, now):
            row["post_status"] = POST_FAILED
            row["not_posted"] = True
            healed.add(_row_key(row))
    return healed


def _never_posted(row: dict) -> bool:
    """A row that proves nothing was delivered must not suppress the next send.

    The claim is written before the transport runs, so a crash or a transport
    failure leaves a ``failed`` row behind. Treating that as "already alerted"
    would silence the alert for 24h on the strength of a post that never
    happened; ``discord_policy.md``'s 24h window is about a post that went out.
    """
    return str(row.get("post_status") or "") == POST_FAILED and bool(row.get("not_posted"))


def _find_duplicate(records: list[dict], record: dict, now: datetime,
                    ignore: Optional[set[tuple[str, str]]] = None) -> Optional[dict]:
    """24h duplicate rule: same id, or same entity+code+severity inside the window.

    Only unresolved history counts. ``discord_policy.md`` says do not re-post
    "until 24 hours have passed or the status changes", so a resolved issue that
    recurs is a new alert, not a duplicate. A failed/abandoned claim is not a
    post, so it never suppresses (``_never_posted``).
    """
    skip = ignore or set()
    cutoff = now - timedelta(seconds=DEDUPE_WINDOW_SECONDS)
    live = [r for r in records
            if str(r.get("status") or STATUS_OPEN) != STATUS_RESOLVED
            and _row_key(r) not in skip
            and not _never_posted(r)]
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
    entity_clean = _structural_id(entity, _slug(entity))
    code_clean = _structural_id(code, _slug(code))
    lane = _structural_id(company_lane, entity_clean) if company_lane else entity_clean
    vocabulary = _vocabulary(entity_clean, code_clean, lane)
    neutral_summary = f"level {int(severity)} alert for {entity_clean or 'hermes'}"
    return {
        "id": stable_id(entity_clean, code_clean, int(severity), moment),
        "created_at": _iso(moment),
        "severity": int(severity),
        "entity": entity_clean,
        "company_lane": lane,
        "source": redact(str(source or "hermes-send")),
        "summary": _safe_sentence(summary, neutral=neutral_summary, vocabulary=vocabulary),
        "evidence_pointer": _pointer(
            evidence_pointer or "", f"message:{_slug(str(source or 'hermes-send'), 24)}"),
        "recommended_action": _safe_sentence(
            recommended_action or "", neutral="Erika: review and route to the owning lead",
            vocabulary=vocabulary),
        "status": status if status in _STATUSES else STATUS_OPEN,
        "ack_at": None,
        "resolved_at": None,
        "discord_post_ref": _structural_id(discord_post_ref, "") if discord_post_ref else None,
        "not_posted": bool(not_posted),
        "post_status": post_status,
        "code": code_clean,
        "dry_run": bool(dry_run),
    }


# --------------------------------------------------------------------------
# The one decision point
# --------------------------------------------------------------------------


def decide_alert(
    record: dict,
    *,
    path: Path,
    now: datetime,
    explicit: bool,
    dry_run: bool = False,
    record_only: bool = False,
) -> dict:
    """Decide AND record one send, atomically, under the store lock.

    Decision order (identical for every caller, in this order, one outcome per
    send, each carrying its reason):

    1. ``disabled``  — the kill switch is on; no read, no write, send proceeds.
    2. ``duplicate`` — a live record for the stable id (or the same
       entity+code+severity inside 24h) already exists.
       * opted-in alert   -> ``skip``, reason ``duplicate-suppressed``;
       * legacy alert     -> ``mirror``, reason ``duplicate-mirror``: the post
         still happens (existing caller behaviour) and the repeat is recorded.
    3. ``dry-run``   — record, ``skip``, ``not_posted``.
    4. ``policy-digest`` — opted-in level 0/1: record, ``skip``, ``not_posted``.
    5. otherwise      — CLAIM: the record is appended with ``post_status``
       ``pending`` *before* the caller is told to post, so an overlapping send
       for the same id re-reads a committed row and is suppressed.

    ``reason`` is the recorded why. For ``duplicate`` (opted-in) nothing new is
    written — the existing row is the record — and the reason travels in the
    returned plan / ``skip_result`` JSON, which is what ``hermes send`` prints
    and cron logs.
    """
    severity = int(record["severity"])
    plan: dict = {
        "decision": "record",
        "decision_action": "send" if explicit else "mirror",
        "reason": None,
        "skip_reason": None,
        "id": record["id"],
        "record": record,
        "path": str(path),
        "existing": None,
        "committed": False,
        "claimed": False,
        "final": False,
        "claim": None,
        "explicit": bool(explicit),
        "dry_run": bool(dry_run),
        "severity": severity,
        "case": None,
    }
    if disabled():
        plan.update(decision="disabled", reason="disabled", case="disabled")
        return plan
    try:
        with _Lock(path):
            records = _load(path)
            healed = _heal_stale_claims(records, now)
            if healed:
                _atomic_write(path, records)
            existing = _find_duplicate(records, record, now, ignore=healed)
            rotation = _rotate_if_needed(path)
            if rotation:
                records = _load(path)
            if existing is not None:
                plan["existing"] = existing
                if explicit or record_only:
                    plan.update(decision="duplicate", decision_action="skip",
                                reason=POST_DUPLICATE, skip_reason=POST_DUPLICATE,
                                case="duplicate",
                                id=existing.get("id") or record["id"])
                    logger.info("alert decision skip id=%s reason=%s", plan["id"], POST_DUPLICATE)
                    return plan
                row = dict(record)
                row["post_status"] = POST_PENDING_MIRROR
                row["not_posted"] = False
                _append_record(path, row)
                plan.update(decision="record", decision_action="mirror",
                            reason=POST_DUPLICATE_MIRROR, skip_reason=POST_DUPLICATE_MIRROR,
                            case="duplicate-mirror", record=row, committed=True, final=True,
                            claim={"id": row["id"], "created_at": row["created_at"],
                                   "record": row, "expected": POST_PENDING_MIRROR})
                logger.info("alert decision mirror id=%s reason=%s", plan["id"], POST_DUPLICATE_MIRROR)
                return plan
            if record_only:
                _append_record(path, record)
                plan.update(case="record-only", committed=True, final=True,
                            reason=str(record.get("post_status") or POST_RECORD_ONLY))
                return plan
            if dry_run:
                row = dict(record)
                row["post_status"] = POST_DRY_RUN
                row["not_posted"] = True
                _append_record(path, row)
                plan.update(decision_action="skip", reason=POST_DRY_RUN, skip_reason=POST_DRY_RUN,
                            case="dry-run", record=row, committed=True, final=True)
                logger.info("alert decision skip id=%s reason=%s", plan["id"], POST_DRY_RUN)
                return plan
            if explicit and severity <= 1:
                row = dict(record)
                row["post_status"] = POST_DIGEST
                row["not_posted"] = True
                _append_record(path, row)
                plan.update(decision_action="skip", reason=POST_DIGEST, skip_reason=POST_DIGEST,
                            case="policy-digest", record=row, committed=True, final=True)
                logger.info("alert decision skip id=%s reason=%s", plan["id"], POST_DIGEST)
                return plan
            row = dict(record)
            row["post_status"] = POST_PENDING
            row["not_posted"] = False
            _append_record(path, row)
            plan.update(case="claim", record=row, committed=True, claimed=True,
                        claim={"id": row["id"], "created_at": row["created_at"], "record": row})
            logger.info("alert decision %s id=%s reason=%s", plan["decision_action"], plan["id"], "claimed")
            return plan
    except OSError as exc:
        plan["error"] = f"{exc.__class__.__name__}: {exc}"
        logger.warning("alert inbox unavailable at %s: %s", path, exc)
        if explicit:
            # Posting without a committed claim is the double-post defect: withhold.
            plan.update(decision="record", decision_action="skip", reason=POST_CLAIM_FAILED,
                        skip_reason=POST_CLAIM_FAILED, case="claim-failed", committed=False)
        else:
            # A legacy caller's delivery is never changed by the inbox: post, record best-effort.
            plan.update(decision_action="mirror", reason="inbox-unwritable",
                        skip_reason="inbox-unwritable", case="store-unavailable", committed=False)
        return plan


def record_alert(**kwargs) -> dict:
    """Plan + commit one alert atomically (no Discord involvement).

    Returns ``{"recorded": bool, "suppressed": bool, "id": str, "record": dict|None,
    "existing": dict|None}``.
    """
    now = kwargs.pop("when", None) or _now()
    record = build_record(when=now, **kwargs)
    plan = decide_alert(record, path=inbox_path(), now=now, explicit=False, record_only=True)
    if plan.get("decision") == "duplicate":
        return {"recorded": False, "suppressed": True, "id": plan["id"], "record": None,
                "existing": plan.get("existing")}
    return {"recorded": bool(plan.get("committed")), "suppressed": False, "id": plan["id"],
            "record": plan.get("record"), "existing": None}


def plan_alert(**kwargs) -> dict:
    """Advisory pre-check: would this alert be recorded? (Reads, writes nothing.)

    Not a decision — a pre-check alone cannot dedupe overlapping sends. The
    authoritative, atomic decision is ``decide_alert`` (used by ``record_alert``,
    ``plan_for_send`` and therefore ``hermes send``).
    """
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
    """Append a planned record. Returns True when a line was written.

    Fallback path only: a plan from ``decide_alert`` already wrote its row (as a
    claim or as a final row) and is closed by ``finish_send``. This exists for
    callers that hold a bare (advisory) plan, e.g. an older CLI record path.
    """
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
            _append_record(path, record)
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
    """Decide (and record) the inbox outcome for one outbound send.

    Returns ``None`` for non-alert messages (the common case). For opted-in
    alerts (``args['alert']``) it returns ``decision_action='skip'`` when policy
    says do not post (level 0/1, dry-run, a 24h duplicate, or a claim that could
    not be committed) so the caller can skip the platform call. Auto-detected
    legacy alerts never change the send: their action is ``mirror`` and their
    decision row is already written when this returns.
    """
    if disabled():
        return None
    explicit = _explicit_alert(args)
    classification = explicit or classify_message(message)
    if not classification:
        return None
    meta = dict(classification)
    dry_run = bool(meta.pop("dry_run", False))
    now = _now()
    record = build_record(
        entity=meta["entity"],
        code=meta["code"],
        severity=meta["severity"],
        summary=meta["summary"],
        company_lane=meta["company_lane"],
        source=f"hermes-send:{platform_name}" if platform_name else "hermes-send",
        evidence_pointer=meta.get("evidence_pointer") or _post_ref(platform_name, chat_id, None) or "",
        recommended_action=meta.get("recommended_action") or "",
        dry_run=dry_run,
        post_status=POST_PENDING,
        when=now,
    )
    plan = decide_alert(record, path=inbox_path(), now=now,
                        explicit=explicit is not None, dry_run=dry_run)
    plan["platform"] = platform_name
    plan["chat_id"] = chat_id
    plan["target"] = _post_ref(platform_name, chat_id, None)
    plan["severity"] = int(plan["record"].get("severity", record["severity"]))
    return plan


def skip_result(plan: dict) -> dict:
    """The JSON result for a send that policy withheld."""
    reason = plan.get("skip_reason") or plan.get("reason") or POST_DIGEST
    committed = bool(plan.get("committed"))
    if not committed and plan.get("decision") == "record" and not plan.get("claim") \
            and plan.get("case") is None:
        committed = commit_plan(plan, post_status=reason, not_posted=True)
    existing = plan.get("existing") or {}
    if reason == POST_CLAIM_FAILED:
        return {
            "success": False,
            "skipped": True,
            "reason": reason,
            "alert_id": plan.get("id"),
            "inbox": str(plan.get("path") or inbox_path()),
            "recorded": False,
            "duplicate_of": None,
            "error": f"alert inbox could not commit the claim: {plan.get('error')}; alert withheld",
            "note": ("The inbox claim is committed before the platform post (atomic dedupe). "
                     "Set HERMES_ALERT_INBOX_DISABLED=1 to send without the inbox."),
        }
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


def _finalize_claim(path: Path, claim: dict, *, post_status: str,
                    discord_post_ref: Optional[str], not_posted: bool,
                    expected: str = POST_PENDING) -> bool:
    """Close the claimed row this send wrote, in place. One row per decision."""
    key = (str(claim.get("id") or ""), str(claim.get("created_at") or ""))
    try:
        with _Lock(path):
            records = _load(path)
            for row in records:
                if _row_key(row) != key or str(row.get("post_status") or "") != expected:
                    continue
                row["post_status"] = post_status
                row["not_posted"] = bool(not_posted)
                if discord_post_ref:
                    row["discord_post_ref"] = _structural_id(discord_post_ref, "") or None
                _atomic_write(path, records)
                _rotate_if_needed(path)
                return True
            # The claim row is gone (rotated away, or the store was replaced):
            # record the outcome rather than losing the post from the inbox.
            if any(_row_key(row) == key for row in records):
                return False  # already finalised by another owner
            row = dict(claim.get("record") or {})
            if not row:
                return False
            row["post_status"] = post_status
            row["not_posted"] = bool(not_posted)
            row["discord_post_ref"] = _structural_id(discord_post_ref, "") or None
            _append_record(path, row)
            return True
    except OSError as exc:
        logger.debug("alert inbox claim finalise failed (post already made): %s", exc)
        return False


def finish_send(plan: Optional[dict], result: Any) -> None:
    """Record the outcome of a send that actually went to the platform."""
    if not plan:
        return
    if plan.get("decision") == "duplicate" or plan.get("decision_action") == "skip":
        # The policy already holds a record for this decision; no second line.
        return
    delivered = isinstance(result, dict) and bool(result.get("success"))
    ref = _post_ref(str(plan.get("platform") or ""), plan.get("chat_id"), result) if delivered else None
    claim = plan.get("claim")
    if claim:
        expected = str(claim.get("expected") or POST_PENDING)
        if not delivered:
            status = POST_FAILED
        elif expected == POST_PENDING_MIRROR:
            # A mirrored legacy duplicate keeps its reason ("duplicate-mirror")
            # and gains the reference of the post it actually made.
            status = POST_DUPLICATE_MIRROR
        else:
            status = POST_POSTED
        _finalize_claim(Path(plan.get("path") or inbox_path()), claim,
                        post_status=status, discord_post_ref=ref, not_posted=not delivered,
                        expected=expected)
        return
    status = POST_POSTED if delivered else POST_FAILED
    if plan.get("final"):
        return
    # No claim (the store was unavailable when the decision was taken): append the
    # outcome so a delivered post is never invisible in the inbox.
    commit_plan(plan, post_status=status, discord_post_ref=ref, not_posted=not delivered)


__all__ = [
    "CLAIM_TTL_SECONDS",
    "DEDUPE_WINDOW_SECONDS",
    "DEFAULT_RELATIVE_PATH",
    "DISABLE_ENV",
    "MAX_BYTES",
    "MAX_RECORDS",
    "PATH_ENV",
    "POST_CLAIM_FAILED",
    "POST_DIGEST",
    "POST_DRY_RUN",
    "POST_DUPLICATE",
    "POST_DUPLICATE_MIRROR",
    "POST_PENDING",
    "POST_PENDING_MIRROR",
    "POST_RECORD_ONLY",
    "STATUS_ACK",
    "STATUS_OPEN",
    "STATUS_RESOLVED",
    "build_record",
    "classify_message",
    "commit_plan",
    "decide_alert",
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
