"""``hermes alerts`` — read and disposition the canonical local alert inbox.

Erika's read path does not need Discord credentials, a shell, or this CLI: the
inbox is a plain append-only JSONL file at

    /home/chris/.hermes/state/alert-inbox/inbox.jsonl

This command mirrors that file for a human/operator with shell access:

    hermes alerts inbox --open --limit 20
    hermes alerts inbox --open --json
    hermes alerts path
    hermes alerts ack <id>
    hermes alerts resolve <id>
    hermes alerts rotate [--force]
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

_STATUS_LABEL = {"open": "OPEN", "ack": "ACK", "resolved": "RESOLVED"}


def _inbox():
    from hermes_cli import alert_inbox
    return alert_inbox


def _format_line(record: dict) -> str:
    return (
        f"[{_STATUS_LABEL.get(str(record.get('status')), 'OPEN')}] "
        f"L{record.get('severity')} {record.get('entity')} · {record.get('summary')}\n"
        f"    id {record.get('id')} · lane {record.get('company_lane')} · "
        f"source {record.get('source')} · {record.get('created_at')}\n"
        f"    evidence {record.get('evidence_pointer')}\n"
        f"    action {record.get('recommended_action')}\n"
        f"    post {record.get('post_status')}"
        f"{' (not posted)' if record.get('not_posted') else ''}"
        f"{' · ref ' + str(record['discord_post_ref']) if record.get('discord_post_ref') else ''}"
    )


def cmd_alerts(args: argparse.Namespace) -> None:
    inbox = _inbox()
    action = getattr(args, "alerts_action", None) or "inbox"

    if action in ("path", "show-path"):
        path = inbox.inbox_path()
        print(str(path))
        print(f"exists: {path.exists()}"
              + (f" ({path.stat().st_size} bytes)" if path.exists() else ""))
        print(f"writes disabled: {inbox.disabled()}")
        return

    if action == "ack" or action == "resolve":
        status = inbox.STATUS_ACK if action == "ack" else inbox.STATUS_RESOLVED
        record = inbox.set_status(args.id, status)
        if record is None:
            print(f"hermes alerts: no record with id {args.id}", file=sys.stderr)
            sys.exit(1)
        print(_format_line(record))
        return

    if action == "rotate":
        result = inbox.rotate(force=bool(getattr(args, "force", False)))
        print(json.dumps(result, indent=2, sort_keys=True))
        return

    if action == "record":
        # One atomic decision: the duplicate check and the row it implies happen
        # under the store lock, so a concurrent `hermes send` for the same id
        # cannot also be told to post.
        result = inbox.record_alert(
            entity=args.entity,
            code=args.code,
            severity=args.level,
            summary=args.summary,
            company_lane=args.lane,
            source=args.source,
            evidence_pointer=args.evidence,
            recommended_action=args.action_text,
            dry_run=bool(getattr(args, "dry_run", False)),
            post_status=(inbox.POST_DIGEST if args.level <= 1 else
                         (inbox.POST_DRY_RUN if getattr(args, "dry_run", False)
                          else inbox.POST_RECORD_ONLY)),
            not_posted=not (args.level >= 2 and not getattr(args, "dry_run", False)),
        )
        if result.get("suppressed"):
            existing = result.get("existing") or {}
            if getattr(args, "json", False):
                print(json.dumps({"recorded": False, "suppressed": True,
                                  "duplicate_of": existing.get("id") or result["id"]},
                                 indent=2, sort_keys=True))
            else:
                print(f"duplicate within 24h suppressed (id {existing.get('id') or result['id']})")
            return
        record = result.get("record") or {}
        if getattr(args, "json", False):
            print(json.dumps(record, indent=2, sort_keys=True))
        else:
            print(_format_line(record))
            print(f"recorded in {inbox.inbox_path()}")
        return

    # default: inbox read
    records = inbox.read_records(
        open_only=bool(getattr(args, "open_only", False)),
        limit=getattr(args, "limit", None),
        min_severity=getattr(args, "min_severity", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(records, indent=2, sort_keys=True))
        return
    path = inbox.inbox_path()
    print(f"# alert inbox: {path}")
    if not records:
        print("(no matching alerts)")
        return
    for record in records:
        print(_format_line(record))
        print()


def build_alerts_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "alerts",
        help="Read the canonical local alert inbox (the file Erika reads).",
        description=("Read, ack and resolve entries in the canonical local alert inbox "
                     "(plain JSONL, one alert per line). Read-only by default; no Discord "
                     "credentials required."),
        epilog=("Examples:\n"
                "  hermes alerts inbox --open --limit 20\n"
                "  hermes alerts inbox --open --json\n"
                "  hermes alerts path\n"
                "  hermes alerts ack 3f9c1a2b4d5e6f70\n"
                "  hermes alerts resolve 3f9c1a2b4d5e6f70\n"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="alerts_action")

    read = sub.add_parser("inbox", help="Show inbox records (default).")
    read.add_argument("--open", dest="open_only", action="store_true",
                      help="Only open/acknowledged alerts (resolved ones omitted).")
    read.add_argument("--limit", type=int, default=None, metavar="N",
                      help="Show at most the newest N records.")
    read.add_argument("--min-severity", dest="min_severity", type=int, default=None,
                      metavar="N", help="Only alerts at severity N or above.")
    read.add_argument("--json", action="store_true", help="Emit JSON records.")

    sub.add_parser("path", help="Print the canonical inbox path and its state.")
    sub.add_parser("show-path", help="Alias for `path`.")

    ack = sub.add_parser("ack", help="Acknowledge one alert by id.")
    ack.add_argument("id", help="Record id from the inbox line.")

    resolve = sub.add_parser("resolve", help="Resolve one alert by id.")
    resolve.add_argument("id", help="Record id from the inbox line.")

    rotate = sub.add_parser("rotate", help="Apply the retention bound now.")
    rotate.add_argument("--force", action="store_true", help="Trim closed history immediately.")

    record = sub.add_parser("record", help="Record an alert without posting (levels 0-1, dry runs).")
    record.add_argument("--level", type=int, required=True, metavar="N", help="Severity 0-4.")
    record.add_argument("--entity", required=True, help="Affected entity or company lane.")
    record.add_argument("--code", required=True, help="Stable issue code (24h dedupe key).")
    record.add_argument("--summary", required=True, help="One-sentence summary.")
    record.add_argument("--lane", default=None, help="company_lane (default: the entity).")
    record.add_argument("--source", default="hermes-alerts-record", help="Source component.")
    record.add_argument("--evidence", default=None, help="Evidence pointer, not content.")
    record.add_argument("--action-text", default=None, help="Recommended action.")
    record.add_argument("--dry-run", action="store_true", help="Mark the record as a dry run.")
    record.add_argument("--json", action="store_true", help="Emit the record as JSON.")

    parser.set_defaults(func=cmd_alerts, alerts_action=None)
    return parser


__all__ = ["build_alerts_parser", "cmd_alerts"]
