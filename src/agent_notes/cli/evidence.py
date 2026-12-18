"""Offline evidence locators for cross-checkout handoffs."""

import argparse
import json
import sys

from agent_notes.cli.common import EXIT_CONFLICT, emit_error
from agent_notes.core.evidence import EvidenceError, reference


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def run(args):
    try:
        if args.action == "create":
            result = reference(args.baseline, args.project, rev=args.rev, path=args.file)
        else:
            raw = sys.stdin.buffer.read(8193)
            if len(raw) > 8192:
                raise ValueError("oversize")
            packet = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
            if not isinstance(packet, dict):
                raise ValueError("object required")
            result = {
                "status": "verified",
                "reference": reference(args.baseline, args.project, packet=packet),
            }
    except (ValueError, RecursionError) as exc:
        reason, message = (
            (exc.reason, str(exc))
            if isinstance(exc, EvidenceError)
            else ("invalid", "Supply one UTF-8 JSON reference up to 8192 bytes.")
        )
        return emit_error(
            "VALIDATION_FAILED",
            message,
            detail={"reason": reason},
            use_json=args.json,
            exit_code=EXIT_CONFLICT,
        )
    if args.action == "verify" and not args.json:
        print("File and history verified here. Authorship and permissions are separate.")
    else:
        print(json.dumps(result))
    return 0


def register_evidence_parsers(sub: argparse._SubParsersAction):
    actions = sub.add_parser(
        "evidence", help="Check portable Git references offline"
    ).add_subparsers(dest="action", required=True)
    for name, help_text in [
        ("create", "Describe a committed file"),
        ("verify", "Read a reference from stdin"),
    ]:
        parser = actions.add_parser(
            name,
            help=help_text,
            description=(
                "Use a shared Git commit or branch you already trust as the baseline. "
                "If the checkout folders have different names, give both commands the "
                "same --project. Verification checks the local file and history only. "
                "It never fetches a file or grants permission."
            ),
        )
        parser.add_argument(
            "--baseline", required=True, help="Trusted HEAD, full ref or full commit ID"
        )
        parser.add_argument(
            "--project", help="Expected project slug (default checkout directory name)"
        )
        parser.add_argument("--json", action="store_true")
        if name == "create":
            parser.add_argument("--rev", required=True)
            parser.add_argument("--file", required=True)
        parser.set_defaults(func=run)
