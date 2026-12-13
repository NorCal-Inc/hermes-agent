"""Tests for the canonical local alert inbox (``hermes_cli.alert_inbox``).

No network, no gateway: every test points ``HERMES_ALERT_INBOX_PATH`` at a tmp
file, so the live ``~/.hermes/state/alert-inbox`` is never touched.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

from hermes_cli import alert_inbox as inbox


@pytest.fixture(autouse=True)
def _isolated_inbox(tmp_path, monkeypatch):
    monkeypatch.setenv(inbox.PATH_ENV, str(tmp_path / "inbox.jsonl"))
    monkeypatch.delenv(inbox.DISABLE_ENV, raising=False)
    return tmp_path / "inbox.jsonl"


def _lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _record(**overrides):
    payload = dict(
        entity="orion_formation_services",
        code="disk_space_low",
        severity=2,
        summary="Disk usage on hermes-core-01 crossed 90 percent",
        company_lane="orion_formation_services",
        source="hermes-send:discord",
        evidence_pointer="fingerprint:abc123",
        recommended_action="Free space on /srv before the next backup window",
    )
    payload.update(overrides)
    return inbox.record_alert(**payload)


# ---------------------------------------------------------------------------
# Schema and id stability
# ---------------------------------------------------------------------------


def test_record_has_every_required_field(_isolated_inbox):
    result = _record()
    assert result["recorded"] is True
    record = _lines(_isolated_inbox)[-1]
    for field in ("id", "created_at", "severity", "entity", "company_lane", "source", "summary",
                  "evidence_pointer", "recommended_action", "status", "ack_at", "resolved_at",
                  "discord_post_ref"):
        assert field in record, field
    assert record["status"] == "open"
    assert record["ack_at"] is None and record["resolved_at"] is None
    assert record["discord_post_ref"] is None
    assert datetime.fromisoformat(record["created_at"]).tzinfo is not None
    assert record["severity"] == 2


def test_stable_id_is_mechanical_across_the_same_day():
    morning = datetime(2026, 12, 13, 8, 0, tzinfo=UTC)
    evening = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    assert inbox.stable_id("orion", "disk_space_low", 2, morning) == \
        inbox.stable_id("orion", "disk_space_low", 2, evening)
    tomorrow = morning + timedelta(days=1)
    assert inbox.stable_id("orion", "disk_space_low", 2, morning) != \
        inbox.stable_id("orion", "disk_space_low", 2, tomorrow)
    assert inbox.stable_id("orion", "disk_space_low", 2, morning) != \
        inbox.stable_id("orion", "disk_space_low", 3, morning)


# ---------------------------------------------------------------------------
# 24h suppression parity (doctrine/discord_policy.md v2.2)
# ---------------------------------------------------------------------------


def test_duplicate_within_24h_is_suppressed(_isolated_inbox):
    first = _record()
    second = _record()
    assert first["recorded"] is True
    assert second["recorded"] is False and second["suppressed"] is True
    assert second["id"] == first["id"]
    assert len(_lines(_isolated_inbox)) == 1


def test_level_change_re_emits(_isolated_inbox):
    _record(severity=2)
    escalated = _record(severity=3, summary="Disk still full; backup window is at risk")
    assert escalated["recorded"] is True
    assert len(_lines(_isolated_inbox)) == 2


def test_same_issue_after_24h_re_emits(_isolated_inbox):
    started = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    _record(when=started)
    later = _record(when=started + timedelta(hours=25))
    assert later["recorded"] is True
    assert later["id"] != inbox.stable_id("orion_formation_services", "disk_space_low", 2, started)


def test_resolved_issue_that_recurs_re_emits(_isolated_inbox):
    first = _record()
    inbox.set_status(first["id"], inbox.STATUS_RESOLVED)
    again = _record(summary="Disk full again after cleanup")
    assert again["recorded"] is True  # doctrine: re-post once the status changed
    assert len(_lines(_isolated_inbox)) == 2


# ---------------------------------------------------------------------------
# Read path / status
# ---------------------------------------------------------------------------


def test_read_open_only_and_limit(_isolated_inbox):
    _record(code="a", summary="first")
    _record(code="b", summary="second")
    _record(code="c", summary="third")
    open_records = inbox.read_records(open_only=True, limit=2)
    assert [r["code"] for r in open_records] == ["b", "c"]
    inbox.set_status(open_records[-1]["id"], inbox.STATUS_RESOLVED)
    remaining = inbox.read_records(open_only=True)
    assert [r["code"] for r in remaining] == ["a", "b"]


def test_ack_and_resolve_stamp_times(_isolated_inbox):
    record_id = _record()["id"]
    acked = inbox.set_status(record_id, inbox.STATUS_ACK)
    assert acked["status"] == "ack" and acked["ack_at"]
    resolved = inbox.set_status(record_id, inbox.STATUS_RESOLVED)
    assert resolved["status"] == "resolved" and resolved["resolved_at"]
    assert resolved["ack_at"] == acked["ack_at"]


def test_read_path_survives_a_torn_line(_isolated_inbox):
    _record()
    with open(_isolated_inbox, "a", encoding="utf-8") as fh:
        fh.write('{"id": "broken"\n')
    records = inbox.read_records()
    assert len(records) == 1


# ---------------------------------------------------------------------------
# Safety: redaction, pointers, no raw content
# ---------------------------------------------------------------------------


def test_credential_shaped_values_are_redacted(_isolated_inbox):
    _record(
        summary="Webhook token sk-ant-api03-SECRETSECRETSECRET leaked in logs",
        evidence_pointer="Bearer abcdefghijklmnopqrstuvwxyz012345",
        recommended_action="Rotate api_key=deadbeefdeadbeefdeadbeef now",
    )
    line = _isolated_inbox.read_text()
    assert "SECRETSECRET" not in line
    assert "abcdefghijklmnopqrstuvwxyz012345" not in line
    assert "deadbeefdeadbeefdeadbeef" not in line
    record = _lines(_isolated_inbox)[-1]
    assert "<redacted-key>" in record["summary"]
    assert "<redacted>" in record["recommended_action"]


def test_customer_email_and_account_number_are_masked(_isolated_inbox):
    record = _record(summary="Invoice to jane.doe@example.com for account 123456789012",
                     evidence_pointer="mail:jane.doe@example.com")
    assert "jane.doe@example.com" not in json.dumps(record["record"])
    assert "123456789012" not in record["record"]["summary"]
    assert "j***@example.com" in record["record"]["evidence_pointer"]


def test_summary_is_one_bounded_sentence(_isolated_inbox):
    record = _record(summary="First line is the summary\nsecond line has raw log detail " + "x" * 400)
    assert "\n" not in record["record"]["summary"]
    assert len(record["record"]["summary"]) <= 240
    assert record["record"]["summary"].startswith("First line is the summary")


def test_evidence_pointer_never_carries_a_body(_isolated_inbox):
    record = _record(evidence_pointer="traceback line 1\nTraceback (most recent call last): boom")
    assert "\n" not in record["record"]["evidence_pointer"]
    assert record["record"]["evidence_pointer"] == "traceback line 1"


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


def test_rotation_never_drops_open_alerts(_isolated_inbox, monkeypatch):
    monkeypatch.setattr(inbox, "MAX_RECORDS", 10)
    monkeypatch.setattr(inbox, "ROTATE_KEEP_FRACTION", 0.5)
    for index in range(6):
        _record(code=f"open_{index}", summary=f"open alert {index}")
    for index in range(6):
        record_id = _record(code=f"closed_{index}", summary=f"closed alert {index}")["id"]
        inbox.set_status(record_id, inbox.STATUS_RESOLVED)
    _record(code="open_last", summary="open alert after rotation")

    records = inbox.read_records()
    open_ids = {r["code"] for r in records if r["status"] != "resolved"}
    assert {"open_0", "open_5", "open_last"} <= open_ids
    assert len(records) <= 12  # bound enforced (kept-open + newest closed)
    archived = _isolated_inbox.with_name("inbox.archive.jsonl")
    assert archived.exists()


def test_disable_switch_stops_writes(_isolated_inbox, monkeypatch):
    monkeypatch.setenv(inbox.DISABLE_ENV, "1")
    result = _record()
    assert result["recorded"] is False
    assert not _isolated_inbox.exists()
    assert inbox.plan_for_send({"alert": {"level": 2, "entity": "orion"}}, "discord", "1", None, "x") is None


# ---------------------------------------------------------------------------
# Classification (legacy producers: no caller change)
# ---------------------------------------------------------------------------


def test_policy_format_is_recognised():
    meta = inbox.classify_message(
        "[ORION] | Level 3 | Backup window missed\nEvidence: /logs/backup.log\nAction: rerun\n")
    assert meta["severity"] == 3
    assert meta["entity"] == "ORION"
    assert meta["summary"].startswith("Backup window missed")


def test_health_controller_subject_is_recognised():
    meta = inbox.classify_message(
        "[health] disk_space DEGRADED\n\ninvariant: disk_space\nsubject: hermes-core-01\n"
        "signature: 95% used\nfingerprint: d41d8cd98f00b204\ntries: 3\n")
    assert meta["severity"] == 3
    assert meta["code"] == "disk_space"
    assert meta["entity"] == "hermes-core-01"
    assert meta["company_lane"] == "hermes"  # shared/executive lane, not a company
    assert meta["summary"] == "disk_space DEGRADED — hermes-core-01"
    assert meta["evidence_pointer"] == "fingerprint:d41d8cd98f00b204"


def test_health_resolved_is_lower_severity():
    meta = inbox.classify_message("[health] disk_space RESOLVED\n\ninvariant: disk_space\n")
    assert meta["severity"] == 2


def test_plain_chat_is_not_an_alert():
    assert inbox.classify_message("Good morning, the build finished.") is None
    assert inbox.classify_message("[basketcase] new blog draft ready") is None


# ---------------------------------------------------------------------------
# Choke-point behaviour
# ---------------------------------------------------------------------------


def _plan(level=2, dry_run=False, **meta):
    payload = {"level": level, "entity": "orion_formation_services", "code": "disk_space_low",
               "summary": "Disk usage crossed 90 percent", "dry_run": dry_run, **meta}
    return inbox.plan_for_send({"alert": payload}, "discord", "1560498522803937310", None,
                               "[ORION] | Level 2 | Disk usage crossed 90 percent")


def test_opt_in_level2_plans_a_send(_isolated_inbox):
    plan = _plan()
    assert plan["decision_action"] == "send"
    inbox.finish_send(plan, {"success": True, "message_id": "m42"})
    record = _lines(_isolated_inbox)[-1]
    assert record["post_status"] == "posted"
    assert record["not_posted"] is False
    assert record["discord_post_ref"] == "discord:1560498522803937310:m42"


def test_opt_in_level1_is_recorded_not_posted(_isolated_inbox):
    plan = _plan(level=1)
    assert plan["decision_action"] == "skip"
    result = inbox.skip_result(plan)
    assert result["skipped"] is True and result["reason"] == inbox.POST_DIGEST
    record = _lines(_isolated_inbox)[-1]
    assert record["severity"] == 1
    assert record["not_posted"] is True
    assert record["post_status"] == inbox.POST_DIGEST
    assert record["discord_post_ref"] is None


def test_dry_run_records_without_posting(_isolated_inbox):
    plan = _plan(dry_run=True)
    assert plan["decision_action"] == "skip"
    inbox.skip_result(plan)
    record = _lines(_isolated_inbox)[-1]
    assert record["post_status"] == inbox.POST_DRY_RUN
    assert record["not_posted"] is True
    assert record["dry_run"] is True


def test_opt_in_duplicate_skips_the_post(_isolated_inbox):
    first = _plan()
    inbox.finish_send(first, {"success": True, "message_id": "m1"})
    second = _plan()
    assert second["decision_action"] == "skip"
    result = inbox.skip_result(second)
    assert result["reason"] == inbox.POST_DUPLICATE
    assert len(_lines(_isolated_inbox)) == 1


def test_level_change_re_emits_on_the_send_path(_isolated_inbox):
    inbox.finish_send(_plan(), {"success": True, "message_id": "m1"})
    escalated = _plan(level=4)
    assert escalated["decision_action"] == "send"
    inbox.finish_send(escalated, {"success": True, "message_id": "m2"})
    assert [r["severity"] for r in _lines(_isolated_inbox)] == [2, 4]


def test_legacy_health_alert_is_mirrored_without_changing_the_send(_isolated_inbox):
    message = ("[health] disk_space DEGRADED\n\ninvariant: disk_space\nsubject: hermes-core-01\n"
               "signature: 95% used\nfingerprint: d41d8cd98f00b204\n")
    plan = inbox.plan_for_send({"action": "send", "target": "discord"}, "discord", "1560498522803937310",
                               None, message)
    assert plan["decision_action"] == "mirror"  # never withholds a legacy post
    inbox.finish_send(plan, {"success": True, "message_id": "m9"})
    record = _lines(_isolated_inbox)[-1]
    assert record["code"] == "disk_space"
    assert record["entity"] == "hermes-core-01"
    assert record["post_status"] == "posted"
    assert record["not_posted"] is False


def test_plain_message_plans_nothing(_isolated_inbox):
    assert inbox.plan_for_send({"action": "send"}, "discord", "1", None, "hello there") is None
    assert not _isolated_inbox.exists()


# ---------------------------------------------------------------------------
# CLI: `hermes send` keeps its outbound args byte-identical
# ---------------------------------------------------------------------------


def _run_send(monkeypatch, argv, payload=None):
    """Run ``hermes send`` with the tool stubbed; return (captured_args, exit_code)."""
    import argparse
    from hermes_cli import send_cmd
    import tools.send_message_tool as real_tool

    captured = {}

    def fake_tool(args, **_kw):
        captured.update(args)
        return json.dumps(payload if payload is not None else {"success": True, "message_id": "m1"})

    monkeypatch.setattr(real_tool, "send_message_tool", fake_tool)
    monkeypatch.setattr(send_cmd, "_load_hermes_env", lambda: None, raising=False)

    parser = argparse.ArgumentParser(prog="hermes")
    subparsers = parser.add_subparsers(dest="command")
    send_cmd.register_send_subparser(subparsers)
    args = parser.parse_args(["send", *argv])
    code = 0
    try:
        send_cmd.cmd_send(args)
    except SystemExit as exc:  # cmd_send always exits
        code = int(exc.code or 0)
    return captured, code


def test_send_without_alert_flags_is_byte_identical(monkeypatch, _isolated_inbox):
    captured, code = _run_send(monkeypatch, ["--to", "discord:#alerts", "-s", "[health] x DEGRADED", "body"])
    assert code == 0
    assert captured == {"action": "send", "target": "discord:#alerts",
                        "message": "[health] x DEGRADED\n\nbody"}
    assert not _isolated_inbox.exists()  # no inbox side effect for a plain send? (see below)


def test_send_with_alert_flags_leaves_target_and_message_alone(monkeypatch, _isolated_inbox):
    message = "[ORION] | Level 2 | Disk usage crossed 90 percent\nEvidence: /logs/disk.log"
    captured, code = _run_send(
        monkeypatch,
        ["--to", "discord:#alerts", "--alert-level", "2", "--alert-entity", "orion",
         "--alert-code", "disk_space_low", "--alert-dry-run", message],
        payload={"success": True, "skipped": True, "reason": "dry-run"},
    )
    assert code == 0
    assert captured["target"] == "discord:#alerts"
    assert captured["message"] == message  # exactly what the caller passed
    assert captured["alert"]["level"] == 2 and captured["alert"]["dry_run"] is True


def test_send_alert_flag_requires_entity(monkeypatch, _isolated_inbox):
    captured, code = _run_send(monkeypatch, ["--to", "discord:#alerts", "--alert-level", "2", "body"])
    assert code == 2
    assert captured == {}
