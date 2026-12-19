"""`agent-notes review ...`: ask another harness for a code review (Plan 025 §6a).

``review request`` inserts a ``request`` row for a VM's dispatcher, which runs
one bounded Claude review (Plan 023's runner) and replies directly to the
requesting session with ``wake=true``. ``review show`` and ``review list`` read
the request, its reply and the stored artifact. Distinct from
``work-item review``, which drives the lifecycle review gate.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, TypeGuard

from agent_notes.cli.common import (
    EXIT_CONFLICT,
    EXIT_NOT_CONFIGURED,
    EXIT_NOT_FOUND,
    EXIT_SUCCESS,
    emit_error,
)
from agent_notes.cli.msg import (
    EXIT_TIMEOUT,
    _guarded,
    _message_out,
    _print_json,
    add_as_argument,
    resolve_caller,
)
from agent_notes.core import messaging

REVIEW_VM_ENV = "AGENT_NOTES_REVIEW_VM"
REVIEWERS = ("claude",)
INSTRUCTION = "You can keep working. Check the review result when a reply arrives."
_LOG_LINES = 50


class _GitError(Exception):
    pass


def _windows() -> bool:
    return os.name == "nt"


def _review_vm(explicit: str | None, current: str) -> str:
    if explicit:
        return explicit.strip().lower()
    from agent_notes.core.config import _env_or_suite
    from agent_notes.core.suite_env import load_suite_env

    configured = _env_or_suite(REVIEW_VM_ENV, load_suite_env())
    return (configured or current).strip().lower()


def _git(cwd: str, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _GitError(f"git {args[0]} failed: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        lines = (proc.stderr or "").strip().splitlines()
        raise _GitError(lines[-1] if lines else f"git {args[0]} exited {proc.returncode}")
    return proc.stdout


def _resolve_rev(cwd: str, rev: str) -> str:
    if not rev or rev.startswith("-"):
        raise _GitError(f"not a revision: {rev!r}")
    return _git(cwd, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()


def _review_brief(value: str) -> str:
    """Read redirected requirements before deriving a title or shortening the brief."""
    if value != "-":
        return value
    stream = sys.stdin
    if stream is None:
        raise ValueError("no input")
    if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
        # Python on Windows can silently decode a UTF-8 pipe using the ANSI code page.
        # Respect an explicit input codec, but never replace or discard unreadable bytes.
        codec = os.environ.get("PYTHONIOENCODING", "").partition(":")[0]
        explicit = codec and not sys.flags.ignore_environment
        stream.reconfigure(
            encoding=stream.encoding if explicit else "utf-8", errors="strict", newline=None
        )
    text = stream.read()
    if not text.strip() or "\0" in text:
        raise ValueError("empty or invalid piped brief")
    return text


def _default_subject(cwd: str, base_sha: str, head_sha: str) -> tuple[str, str, bool]:
    title = _git(cwd, "log", "-1", "--format=%s", head_sha).strip() or head_sha[:12]
    log = _git(
        cwd, "log", f"--max-count={_LOG_LINES + 1}", "--format=- %s", f"{base_sha}..{head_sha}"
    )
    subjects = log.rstrip("\n").split("\n")
    preview = "\n".join(subjects[:_LOG_LINES]).strip()
    return title, f"Commits under review:\n{preview}" if preview else "", len(subjects) > _LOG_LINES


# ---------------------------------------------------------------------------
# review request
# ---------------------------------------------------------------------------


@_guarded
def cmd_review_request(args: argparse.Namespace) -> int:
    use_json = args.json
    caller = resolve_caller(args)
    project = args.project or caller.project
    if project is None:
        return emit_error(
            "PROJECT_NOT_RESOLVED",
            "run inside a registered project checkout, or pass --project",
            use_json=use_json,
            exit_code=EXIT_NOT_CONFIGURED,
        )
    from agent_notes.core import db as coredb

    project_row = coredb.get_project(caller.workspace_id, project)
    if project_row is None:
        return emit_error(
            "NOT_FOUND",
            f"project {project!r} is not registered",
            use_json=use_json,
            exit_code=EXIT_NOT_FOUND,
        )

    if args.model:
        from agent_notes.dispatcher.review_job import model_alias_refusal

        if refusal := model_alias_refusal(args.model):
            return emit_error("MODEL_INVALID", refusal, use_json=use_json, exit_code=EXIT_CONFLICT)

    cwd = os.getcwd()
    try:
        head_sha = _resolve_rev(cwd, args.head)
        base_tip = _resolve_rev(cwd, args.base)
        base_sha = _git(cwd, "merge-base", base_tip, head_sha).strip()
        pushed = bool(_git(cwd, "branch", "-r", "--contains", head_sha).strip())
        derived_title, derived_brief, limited = _default_subject(cwd, base_sha, head_sha)
    except _GitError as exc:
        return emit_error("REVISION_INVALID", str(exc), use_json=use_json, exit_code=EXIT_CONFLICT)
    if not pushed and not args.allow_unpushed:
        return emit_error(
            "HEAD_NOT_PUSHED",
            f"head {head_sha[:12]} is on no remote-tracking branch; push it first (the "
            "reviewing VM fetches it), or pass --allow-unpushed",
            use_json=use_json,
            exit_code=EXIT_CONFLICT,
        )

    from agent_notes.core.work_item._delegated_review import (
        MAX_REQUEST_TITLE_CHARS,
        request_preview,
        review_text_digest,
    )

    work_item = work_item_entity_id = None
    if args.work_item:
        from agent_notes.core.kernel import content_hash
        from agent_notes.core.work_item_model import WorkItemModel

        wi = WorkItemModel.get_work_item(project_row.id, args.work_item)
        if wi is None:
            return emit_error(
                "NOT_FOUND",
                f"work item {args.work_item!r} not found in {project}",
                use_json=use_json,
                exit_code=EXIT_NOT_FOUND,
            )
        work_item = wi["identifier"]
        work_item_entity_id = wi.get("entity_id")
        title = f"{wi['identifier']}: {wi['title']}"
        body = WorkItemModel.get_work_item_body(project_row.id, args.work_item)
        if body is None or content_hash(body) != wi.get("body_hash"):
            return emit_error(
                "VALIDATION_FAILED",
                "Could not confirm the work-item body for the title just read. "
                "Nothing was sent. Check for edits and read the item again.",
                use_json=use_json,
                exit_code=EXIT_CONFLICT,
            )
        brief = body
    elif args.brief is not None:
        try:
            brief = _review_brief(args.brief)
        except (OSError, ValueError, LookupError):
            return emit_error(
                "VALIDATION_FAILED",
                "Could not read the review brief. Nothing was sent. "
                "Pipe non-empty UTF-8 text without NULs, or set PYTHONIOENCODING to the source "
                "encoding. Omit --brief to use the commit summary.",
                use_json=use_json,
                exit_code=EXIT_CONFLICT,
            )
        first = next((line.strip() for line in brief.splitlines() if line.strip()), "")
        title = first or derived_title
    else:
        title, brief = derived_title, derived_brief
    if args.title and not args.work_item:
        title = args.title
    full = (title, brief)
    title, brief = request_preview(*full)
    title = title or head_sha[:12]

    to_vm = _review_vm(args.on, caller.vm)
    if _windows() and to_vm == caller.vm.strip().lower():
        return emit_error(
            "REVIEW_PLATFORM_UNSUPPORTED",
            f"Review cannot run on this Windows machine ({to_vm}). Nothing was sent. "
            "Choose an approved Linux or Mac worker and retry with --on WORKER.",
            detail={"to_vm": to_vm},
            use_json=use_json,
            exit_code=EXIT_CONFLICT,
        )
    payload: dict[str, Any] = {
        "job": "review",
        "reviewer": args.reviewer,
        "workspace_id": caller.workspace_id,
        "project": project,
        "base": base_sha,
        "head": head_sha,
        "base_ref": args.base,
        "head_ref": args.head,
        "title": title,
        "brief": brief,
        "work_item": work_item,
        # The job binds the attempt to this entity, in this project (WI-087).
        "work_item_entity_id": work_item_entity_id,
        "model": args.model,
        "timeout_seconds": args.timeout,
    }
    if work_item is not None and full != (title, brief):
        payload["submitted_text_sha256"] = review_text_digest(*full)
    body = (
        f"Review request: {args.reviewer} to review {project} {base_sha[:12]}..{head_sha[:12]} "
        f"({args.base}..{args.head}).\n{title}"
    )
    msg = messaging.send_message(
        workspace_id=caller.workspace_id,
        from_session=caller.key,
        from_vm=caller.vm,
        from_project=project,
        to_vm=to_vm,
        kind="request",
        subject=f"Review: {title}"[:MAX_REQUEST_TITLE_CHARS],
        body=body,
        payload=payload,
    )
    warnings: list[str] = []
    if work_item is None:
        # A standalone reviewer gets only the bounded fields in this message.
        shortened = []
        if title != full[0].strip():
            shortened.append("title")
        if brief != full[1]:
            shortened.append("brief")
        if args.brief is None and limited:
            shortened.append("commit summary")
        if shortened:
            warnings.append(
                f"The sender shortened the {' and '.join(shortened)}. "
                f"Check agent-notes review show {msg['id']} --json privately. Compare the "
                "queued title and brief with the intended scope before using the findings."
            )
    if caller.key is None:
        warnings.append(
            f"no session resolved: the reply goes to the {project} inbox and can't wake you"
        )
    if not pushed:
        warnings.append("head is not pushed; the review fails unless the reviewing VM has it")

    def output(reply: dict | None) -> None:
        # This receipt describes submission. The database just queued the request.
        outcome = _outcome(dict(msg, delivery_expired=False), [reply] if reply else [])
        if use_json:
            _print_json(
                {
                    "request_id": msg["id"],
                    "request": _message_out(msg),
                    "to_vm": to_vm,
                    "base": {"ref": args.base, "sha": base_sha},
                    "head": {"ref": args.head, "sha": head_sha, "pushed": pushed},
                    "session": caller.key,
                    "instruction": INSTRUCTION if reply is None else _describe(outcome),
                    "reply": reply,
                    "warnings": warnings,
                    "outcome": outcome,
                }
            )
        else:
            for warning in warnings:
                print(f"Warning: {warning}", file=sys.stderr)
            print(
                f"Review request #{msg['id']} queued for {to_vm} "
                f"({args.reviewer}, {base_sha[:12]}..{head_sha[:12]})."
            )
            if reply is None:
                print(INSTRUCTION)
            else:
                print()
                print(_describe(outcome))
        sys.stdout.flush()

    if not args.wait:
        output(None)
        return EXIT_SUCCESS
    # Emit the receipt before its claim commits. The full reply stays
    # available through show --json, claimed or not.
    reply = messaging.await_message(
        caller.key,
        reply_to=msg["id"],
        timeout=args.wait,
        vm=caller.vm,
        project=project,
        workspace_id=caller.workspace_id,
        emit=output,
    )
    if reply is None:
        return emit_error(
            "AWAIT_TIMEOUT",
            f"Request #{msg['id']} was sent but has no reply after {args.wait:g}s. "
            f"Do not resend. Check later with `agent-notes review show {msg['id']}`."
            + "".join(f" {warning.rstrip('.')}." for warning in warnings),
            use_json=use_json,
            detail={"request_id": msg["id"]},
            # Repeating the request could start a second paid job. Retry only the lookup.
            retryable=False,
            exit_code=EXIT_TIMEOUT,
        )
    return EXIT_SUCCESS


# ---------------------------------------------------------------------------
# review show / list
# ---------------------------------------------------------------------------


def _status(request: dict, reply_id: int | None) -> str:
    if reply_id is not None:
        return "replied"
    # The dispatcher neither claims nor recovers expired requests. An
    # existing claim is history, not evidence that a worker is still active.
    expired = request.get("delivery_expired")
    if expired is None:
        expired = request["expires_at"] <= datetime.now(timezone.utc)
    if expired:
        return "expired"
    if request["claimed_by"] is not None:
        return "claimed"
    return "queued"


def _vm_name(value: object) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _outcome(request: dict, replies: list[dict]) -> dict:
    spec = messaging.payload_of(request)
    result = dict(
        version=1,
        request_id=request["id"],
        # A list row can retain its reply ID after the metadata was pruned.
        delivery=_status(request, 1 if replies else request.get("reply_id")),
        execution="unknown",
        verdict=None,
        recommendation=None,
        evidence="unchecked",
        target=request.get("to_vm"),
        base_sha=spec.get("base"),
        head_sha=spec.get("head"),
        attempt_id=None,
        artifact_digest=None,
        error_code=None,
    )
    if not replies:
        return result

    def signature(row):
        data = messaging.payload_of(row)
        # Python equality alone equates true, 1 and 1.0. Compare JSON types too.
        values = [data.get(k) for k in messaging.REVIEW_REPLY_FIELDS]
        return _vm_name(row.get("from_vm")), json.dumps(values, sort_keys=True)

    if len(replies) > 8 or any(signature(row) != signature(replies[0]) for row in replies[1:]):
        return dict(result, execution="conflict", evidence="mismatch")
    data = messaging.payload_of(replies[0])
    if (
        spec.get("job") != "review"
        or data.get("job") != "review"
        or type(data.get("request_id")) is not int
        or data["request_id"] != request["id"]
        or not _vm_name(request.get("to_vm"))
        or _vm_name(replies[0].get("from_vm")) != _vm_name(request.get("to_vm"))
    ):
        return result
    if data.get("status") == "error":
        return dict(result, execution="failed", error_code=data.get("error_code"))
    if data.get("status") != "ok":
        return result
    if not all(data.get(k) for k in ("base_sha", "head_sha")) or (
        spec.get("work_item") and not spec.get("work_item_entity_id")
    ):
        # Older dispatchers omitted bindings. We cannot verify these records.
        return result
    if any(data.get(key + "_sha") != spec.get(key) for key in ("base", "head")):
        return dict(result, execution="conflict", evidence="mismatch")
    if data.get("verdict") not in ("accept", "request_changes") or data.get(
        "recommendation"
    ) not in ("store_only", "would_adversarial_pass", "would_request_changes"):
        return result
    try:
        uuid.UUID(str(data.get("attempt_id")))
    except ValueError:
        return dict(result, evidence="missing")
    return dict(
        result,
        execution="succeeded",
        attempt_id=data["attempt_id"],
        artifact_digest=data.get("artifact_digest"),
    )


def _describe(outcome: dict, *, inspected: bool = False, claimed: bool = False) -> str:
    """Lead with the evidence status. A peer message is never a gate decision."""
    show = f"agent-notes review show {outcome['request_id']}"
    details = f"Full record in {show} --json."
    if outcome["execution"] == "failed":
        code = outcome["error_code"]
        if code in ("JOB_INTERRUPTED", "REVIEW_ATTEMPT_CONFLICT"):
            notice = (
                "JOB_INTERRUPTED. The worker replied without a result. No second reply will follow."
                if code == "JOB_INTERRUPTED"
                else "REVIEW_ATTEMPT_CONFLICT. Keep both receipts and find the earlier request."
            )
            return (
                f"{notice} No verified verdict. The review may still be running, have stopped "
                "partway or have a saved result. Keep the original receipt and request ID. "
                "Ask the worker operator to check the process, attempt journal and temporary "
                "checkout privately. Do not resend, approve or clean up. A new review may cost "
                f"extra. Use {show} --json for this request."
            )
        label = ""
        if isinstance(code, str) and re.fullmatch(r"REVIEW_[A-Z0-9_]{1,57}", code):
            label = f" Worker error {code}."
        return (
            f"Review failed.{label} No verified verdict. "
            f"Check the error and original request. {details}"
        )
    if outcome["execution"] == "conflict":
        return f"Review records disagree. No verified verdict. Hold for inspection. {details}"
    if outcome["evidence"] == "matched":
        recommendation = (
            "Findings only."
            if outcome["recommendation"] == "store_only"
            else "Any change requires a separate eligibility check."
        )
        return (
            f"Review evidence matched the journal for this request. {recommendation} "
            "This lookup does not change work-item state."
        )
    if outcome["delivery"] == "expired":
        if claimed:
            next_step = (
                "The worker might still finish or have saved a result. Ask its operator "
                "to check the process and attempt journal privately."
            )
        else:
            next_step = (
                "No claim is recorded. Check the target worker and its availability. "
                "Confirm there is no active or saved review before considering a new request."
            )
        return (
            f"The request expired without a recorded reply. No verified verdict. {next_step} "
            f"Keep the receipt. Do not resend automatically. {details}"
        )
    if outcome["delivery"] != "replied":
        return f"No reply yet. No verified verdict. Check the request with {show}."
    if not inspected:
        return f"Reply received. No verified verdict. Check the stored evidence with {show}."
    if outcome["evidence"] == "unchecked":
        return (
            "No verified verdict. The reply or stored review lacks a verifiable connection "
            f"to this request. {details}"
        )
    return f"Evidence {outcome['evidence']}. No verified verdict. {details}"


def _recommendation(attempt: dict, verdict: str) -> str:
    """Dispatcher requests never opt into accepting asserted identity as attested."""
    if (
        str(attempt["work_item_entity_id"]).startswith("brief:")
        or attempt["identity_assurance"] != "attested"
        or not attempt.get("evidence_ref")
    ):
        return "store_only"
    return "would_adversarial_pass" if verdict == "accept" else "would_request_changes"


def _attempt_and_artifact(
    request: dict, reply: dict, outcome: dict
) -> tuple[dict | None, dict | None]:
    payload = messaging.payload_of(reply or {})
    attempt_id = payload.get("attempt_id")
    if not attempt_id:
        return None, None
    try:
        attempt_uuid = uuid.UUID(str(attempt_id))
    except ValueError:
        return None, None
    from agent_notes.core import db, kernel
    from agent_notes.core.db import _conn
    from agent_notes.core.work_item._review_journal import get_attempt

    spec = messaging.payload_of(request)
    historical = outcome["execution"] == "unknown"
    if historical:
        # A partial historical reply may point to findings. Never turn it
        # into a verdict or follow a contradicted/cross-project pointer.
        if (
            spec.get("job") != "review"
            or payload.get("job", "review") != "review"
            or type(payload.get("request_id", request["id"])) is not int
            or payload.get("request_id", request["id"]) != request["id"]
            or payload.get("status", "ok") != "ok"
            or not _vm_name(request.get("to_vm"))
            or _vm_name(reply.get("from_vm")) != _vm_name(request["to_vm"])
        ):
            return None, None
    if (
        not isinstance(spec.get("project"), str)
        or spec.get("workspace_id") != request["workspace_id"]
        or (spec.get("work_item_entity_id") and not spec.get("work_item"))
        or (not historical and spec.get("work_item") and not spec.get("work_item_entity_id"))
    ):
        outcome.update(execution="conflict", evidence="mismatch")
        return None, None
    project = db.get_project(request["workspace_id"], spec["project"])
    subject = spec.get("work_item_entity_id") or f"brief:agent-message-{request['id']}"
    if historical and spec.get("work_item") and not spec.get("work_item_entity_id"):
        from agent_notes.core.work_item_model import WorkItemModel

        if not project or not isinstance(spec["work_item"], str):
            return None, None
        item = WorkItemModel.get_work_item(project.id, spec["work_item"])
        if not item or not item.get("entity_id"):
            return None, None
        subject = item["entity_id"]
    if not historical:
        outcome["evidence"] = "missing"
    with _conn() as conn:
        attempt = get_attempt(conn, attempt_uuid)
        if attempt and (
            not project
            or attempt["project_id"] != project.id
            or attempt["status"]
            not in ("result_validated", "transition_pending", "transition_applied")
            or payload.get("error_code") is not None
            or (spec.get("model") is not None and spec["model"] != attempt["model_identity"])
            or payload.get("model", attempt["model_identity"]) != attempt["model_identity"]
            or payload.get("reported_model", attempt["reported_model_identity"])
            != attempt["reported_model_identity"]
            or payload.get("work_item", spec.get("work_item")) != spec.get("work_item")
            or any(
                not outcome[k]
                or attempt[k] != outcome[k]
                or payload.get(k, attempt[k]) != attempt[k]
                for k in ("base_sha", "head_sha")
            )
            or str(attempt["work_item_entity_id"]) != str(subject)
            or attempt["work_item_identifier"]
            != (spec.get("work_item") or f"agent-message-{request['id']}")
        ):
            outcome.update(execution="conflict", evidence="mismatch")
            return None, None
        artifact_text = None
        if attempt and attempt.get("artifact_digest"):
            artifact_text = kernel.get_blob(conn, attempt["artifact_digest"])
    keep = (
        "attempt_id",
        "status",
        "harness",
        "model_identity",
        "reported_model_identity",
        "harness_session_id",
        "identity_assurance",
        "base_sha",
        "head_sha",
        "merge_base_sha",
        "artifact_digest",
        "error_code",
        "error_detail",
        "created_at",
        "started_at",
        "result_validated_at",
        "completed_at",
    )
    attempt_out = {k: attempt.get(k) for k in keep} if attempt else None
    if not attempt or not artifact_text:
        return attempt_out, None
    try:
        artifact = json.loads(artifact_text)
    except ValueError:
        artifact = None
    if not isinstance(artifact, dict) or not isinstance(artifact.get("result"), dict):
        outcome.update(execution="conflict", evidence="mismatch")
        return None, None

    def agrees(record: dict, key: str, expected: object) -> bool:
        # Historical records may omit a binding, never contradict one.
        if historical and key not in record:
            return True
        return record.get(key) == expected

    verdict = artifact["result"].get("verdict")
    git = artifact.get("git", {})
    runner = artifact.get("runner", {})
    # Brief subjects are already unique per request. An old work-item
    # artifact has no such proof, even with the same project and commits.
    bound = "source_message_id" in artifact
    if (
        verdict not in ("accept", "request_changes")
        or not isinstance(git, dict)
        or not isinstance(runner, dict)
        or (
            bound
            and (
                type(artifact["source_message_id"]) is not int
                or artifact["source_message_id"] != request["id"]
            )
        )
        or not agrees(runner, "requested_model", attempt["model_identity"])
        or not agrees(runner, "reported_model", attempt["reported_model_identity"])
        or not agrees(runner, "harness", attempt["harness"])
        or kernel.content_hash(artifact_text) != attempt["artifact_digest"]
        or not agrees(payload, "artifact_digest", attempt["artifact_digest"])
        or not agrees(payload, "verdict", verdict)
        or not agrees(payload, "recommendation", _recommendation(attempt, verdict))
        or not all(agrees(git, k, attempt[k]) for k in ("base_sha", "head_sha"))
        or not all(
            agrees(artifact, k, attempt.get(k))
            for k in ("prompt_digest", "identity_assurance", "evidence_ref")
        )
    ):
        outcome.update(execution="conflict", evidence="mismatch")
        return None, None
    if spec.get("work_item") and not bound:
        outcome.update(execution="unknown", evidence="unchecked")
    elif not historical:
        outcome.update(
            evidence="matched", verdict=verdict, recommendation=_recommendation(attempt, verdict)
        )
    return attempt_out, artifact


def _requirements_match(payload: dict, artifact: dict) -> bool | None:
    """Compare the full work item at dispatch with the possibly shortened request."""
    from agent_notes.core.work_item._delegated_review import (
        DelegatedReviewError,
        review_text_digest,
    )

    if "dispatch_text_sha256" not in artifact:
        return False if "dispatch_preview_sha256" in artifact else None
    title, body = payload.get("title"), payload.get("brief")
    if not isinstance(title, str) or not isinstance(body, str):
        return False
    try:
        expected = review_text_digest(title, body)
    except DelegatedReviewError:
        return False
    if "submitted_text_sha256" in payload or "dispatch_preview_sha256" in artifact:
        # The full text and the visible fields must agree independently.
        full = payload.get("submitted_text_sha256")
        return bool(
            isinstance(full, str)
            and re.fullmatch(r"[0-9a-f]{64}", full)
            and full != expected
            and artifact["dispatch_text_sha256"] == full
            and artifact.get("dispatch_preview_sha256") == expected
        )
    return bool(artifact["dispatch_text_sha256"] == expected)


def _print_artifact(artifact: dict, *, verified: bool = True) -> None:
    result = artifact.get("result") or {}
    if verified:
        print(f"Verdict: {result.get('verdict')}")
    print(f"Summary: {result.get('summary')}")
    for label, key in (("Blocking findings", "blocking_findings"), ("Risks", "non_blocking_risks")):
        items = result.get(key) or []
        if not items:
            continue
        print(f"\n{label} ({len(items)}):")
        for index, finding in enumerate(items, 1):
            paths = ", ".join(finding.get("paths") or [])
            print(f"{index}. {finding.get('title')}" + (f" [{paths}]" if paths else ""))
            print(f"   {finding.get('detail')}")


@_guarded
def cmd_review_show(args: argparse.Namespace) -> int:
    request = messaging.get_message(args.id, with_expiry=True)
    if (
        request is None
        or request["kind"] != "request"
        or request["workspace_id"] != resolve_caller(args, register=False).workspace_id
    ):
        return emit_error(
            "NOT_FOUND",
            f"no request #{args.id} in this workspace. Check the number and original workspace. "
            "An expired request may have been removed. Keep the receipt and check the worker's "
            "review history before deciding what to do. Do not resend.",
            use_json=args.json,
            exit_code=EXIT_NOT_FOUND,
        )
    replies = [
        r for r in messaging.replies_to(args.id) if r["workspace_id"] == request["workspace_id"]
    ]
    reply = replies[0] if replies else None
    outcome = _outcome(request, replies)
    status = outcome["delivery"]
    request.pop("delivery_expired", None)  # Keep the original message shape in JSON.
    if len(replies) > 1:
        outcome["deliveries"] = [
            {
                "id": row["id"],
                "vm": row["from_vm"],
                "attempt": messaging.payload_of(row).get("attempt_id"),
            }
            for row in replies
        ]
    if any(
        expected is not None and expected.lower() != outcome[f"{side}_sha"]
        for side, expected in (("head", args.expect_head), ("base", args.expect_base))
    ):
        return emit_error(
            "VALIDATION_FAILED",
            "Review revisions differ. Check the full head and merge base (request base.sha).",
            use_json=args.json,
            exit_code=EXIT_CONFLICT,
        )
    attempt = artifact = None
    if reply and outcome["execution"] in ("succeeded", "unknown"):
        import psycopg

        try:
            attempt, artifact = _attempt_and_artifact(request, reply, outcome)
        except psycopg.Error:
            outcome["evidence"] = "unavailable"
    if args.json:
        _print_json(
            {
                "request": request,
                "status": status,
                "outcome": outcome,
                "reply": reply,
                "attempt": attempt,
                "artifact": artifact,
            }
        )
        return EXIT_SUCCESS
    payload = messaging.payload_of(request)
    print(
        f"Request #{request['id']} ({payload.get('job')}, {payload.get('reviewer')}) "
        f"to {request['to_vm']}: {status}"
    )
    print(
        f"From {messaging.sender_label(request)}, project {payload.get('project')}, "
        f"{str(payload.get('base'))[:12]}..{str(payload.get('head'))[:12]}"
    )
    if payload.get("title"):
        print("Title: " + " ".join(str(payload["title"]).split()))
    if request["claimed_by"]:
        print(f"Claimed by {request['claimed_by']} at {request['claimed_at']}")
    # A raw reply can suggest a work-item transition even when the
    # journal contradicts it. Preserve that peer content in JSON only.
    print(_describe(outcome, inspected=True, claimed=request["claimed_by"] is not None))
    verified = outcome["evidence"] == "matched"
    if artifact is not None and payload.get("work_item") and verified:
        text_match = _requirements_match(payload, artifact)
        verified = text_match is True
        if text_match:
            print(
                "The work-item text sent to the reviewer matches the request. "
                "Check for later edits before using this review."
            )
            if "submitted_text_sha256" in payload:
                print("The request shows a shortened copy. Both full texts were compared.")
        elif text_match is None:
            print(
                "This worker did not record which requirements it read. Check the original "
                "request and the work item at review time before relying on the findings."
            )
        else:
            print(
                "Hold this review for the original request. The worker rereads the work item. "
                "Its text may have changed or the sender may have shortened it. Compare the "
                "full title and body at review time with the intended requirements."
            )
    if outcome.get("deliveries"):
        # The store assigns the message ID. Claimed worker names and attempt
        # labels come from peers and may contain arbitrary text.
        print("Replies " + ", ".join(f"#{row['id']}" for row in outcome["deliveries"]))
    if attempt is not None:
        print()
        print(f"Attempt {attempt['attempt_id']}: {attempt['status']}")
    if artifact is not None:
        print()
        if outcome["evidence"] != "matched":
            print("Historical findings only. The stored review is unverified.")
        _print_artifact(artifact, verified=verified)
    return EXIT_SUCCESS


def _full_commit(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value))


def _related_base(rows: list[dict], workspace_id: int, number: int) -> str:
    """Check the original's identity even when newer requests fill the page."""
    if not rows:
        raise LookupError(
            f"No usable review request #{number} in this workspace. Check the original "
            "receipt and workspace. A request may have been removed. Do not resend."
        )
    row = rows[0]
    # The join requires the original's exact project and head on every row.
    target = messaging.payload_of(row)
    project, head, base = target.get("project"), target.get("head"), row["original_base"]
    if (
        type(row["original_workspace"]) is not int
        or row["original_workspace"] != workspace_id
        or row["original_reviewer"] not in REVIEWERS
        or not isinstance(project, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", project)
        or not _full_commit(base)
        or not _full_commit(head)
        or len(base) != len(head)
    ):
        raise messaging.MessagingError(
            f"Cannot use review #{number}. Check its workspace, reviewer, project and "
            "both full commit IDs against the original receipt."
        )
    return base


@_guarded
def cmd_review_list(args: argparse.Namespace) -> int:
    number = None
    limit = args.limit[-1] if args.limit else 20
    if args.related_to:
        if args.mine or len(args.related_to) != 1:
            raise messaging.MessagingError("Use --related-to once and omit --mine.")
        raw = args.related_to[0]
        if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
            raise messaging.MessagingError("--related-to needs a positive request number.")
        if not 0 < limit < 2**63 or (args.limit and len(args.limit) != 1):
            raise messaging.MessagingError("Use one positive --limit with --related-to.")
        number = int(raw)
    caller = resolve_caller(args, register=False)
    if args.mine and caller.key is None:
        return emit_error(
            "NO_SESSION",
            "--mine needs a session: pass --as, set AGENT_NOTES_SESSION, or run in a harness",
            use_json=args.json,
            exit_code=EXIT_NOT_FOUND,
        )
    rows = messaging.list_requests(
        caller.workspace_id,
        job="review",
        from_session=caller.key if args.mine else None,
        related_to=number,
        limit=limit,
        with_expiry=True,
    )
    base = _related_base(rows, caller.workspace_id, number) if number is not None else None
    metadata = messaging.review_metadata(
        caller.workspace_id, [r["id"] for r in rows if r["reply_id"]]
    )
    items = []
    for row in rows:
        payload = messaging.payload_of(row)
        outcome = _outcome(row, metadata.get(row["id"], []))
        items.append(
            {
                "request_id": row["id"],
                "status": outcome["delivery"],
                "reply_id": row["reply_id"],
                "outcome": outcome,
                "from_session": row["from_session"],
                "to_vm": row["to_vm"],
                "project": payload.get("project"),
                "reviewer": payload.get("reviewer"),
                "base": payload.get("base"),
                "head": payload.get("head"),
                "title": payload.get("title"),
                "created_at": row["created_at"],
            }
        )
    if args.json:
        _print_json({"requests": items})
        return EXIT_SUCCESS
    if not items:
        print("No review requests.")
        return EXIT_SUCCESS
    if number is not None:
        print(
            f"Same project and reviewed commit as #{number}. Check each task, base and "
            "findings with review show. This list cannot prove agreement. "
            "Recommendations are advice only."
        )
        if len(items) == limit:
            print("Full page. Hold and increase --limit or check saved request numbers.")
        if not any(item["request_id"] == number for item in items):
            print(f"Original #{number} missing from this page. Hold and check the receipt.")
    for item, row in zip(items, rows, strict=True):
        label = ""
        worker, title = item["to_vm"], item["title"] or ""
        if base is not None:
            # A peer title or VM label must not be able to draw another result line.
            worker, title = ascii(worker), ascii(title)
            if item["request_id"] == number:
                label = "[original] "
            elif item["base"] == base:
                label = "[same base] "
            elif _full_commit(item["base"]) and len(item["base"]) == len(base):
                label = "[different base] "
            else:
                label = "[unknown base] "
        print(
            f"#{item['request_id']}  {label}{item['status']:<8} {item['project']}  "
            f"{str(item['head'])[:12]} -> {worker}  {title}"
        )
        if item["reply_id"] or item["status"] == "expired":
            print(_describe(item["outcome"], claimed=row["claimed_by"] is not None))
    return EXIT_SUCCESS


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def register_review_parsers(sub: argparse._SubParsersAction) -> None:
    review = sub.add_parser(
        "review", help="Ask another harness to review a branch (Plan 025 review jobs)"
    )
    review_sub = review.add_subparsers(dest="review_cmd")

    req = review_sub.add_parser("request", help="Queue a review and receive a reply")
    req.add_argument("--reviewer", required=True, choices=REVIEWERS)
    req.add_argument("--base", required=True, help="Base revision (the merge base is used)")
    req.add_argument("--head", required=True, help="Head revision; must be pushed")
    subject = req.add_mutually_exclusive_group()
    subject.add_argument(
        "--work-item",
        default=None,
        metavar="ID",
        help="The worker reads the current title and body. The item must be in_review at dispatch.",
    )
    subject.add_argument(
        "--brief",
        default=None,
        help="What to review for ('-' reads stdin, UTF-8 for pipes by default)",
    )
    req.add_argument("--title", default=None, help="Short title (default: from the brief/head)")
    req.add_argument("--project", default=None, help="Project slug (default: from the cwd)")
    req.add_argument("--on", default=None, metavar="VM", help=f"Reviewing VM ({REVIEW_VM_ENV})")
    req.add_argument("--model", default=None, help="Reviewer model (AGENT_NOTES_REVIEW_MODEL)")
    req.add_argument(
        "--timeout", type=float, default=None, help="Reviewer timeout in seconds (default 600)"
    )
    req.add_argument(
        "--wait",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Wait for a reply, which can be an error. Check the result with review show.",
    )
    req.add_argument("--allow-unpushed", action="store_true", help="Skip the pushed-head check")
    req.add_argument("--json", action="store_true")
    add_as_argument(req)
    req.set_defaults(func=cmd_review_request)

    show = review_sub.add_parser(
        "show",
        help="Show a review request, its reply and artifact",
        description=(
            "Use the number from the request receipt. A reply can contain an error. "
            "Look for matched evidence and read the verdict before relying on a review. "
            "This command never changes a work item."
        ),
        epilog=(
            "For scripts, check outcome.evidence and outcome.verdict in the JSON. "
            "For work items, compare artifact.dispatch_text_sha256 and any shortened copy "
            "with the original request. Check for later edits. Exit zero means the lookup worked. "
            "See agent_notes/docs/review-handoffs.md "
            "in the installed package."
        ),
    )
    show.add_argument("id", type=int)
    show.add_argument(
        "--expect-base", help="Require the full merge-base SHA (base.sha in the request output)"
    )
    show.add_argument("--expect-head", help="Require this full reviewed commit SHA")
    show.add_argument("--json", action="store_true")
    show.set_defaults(func=cmd_review_show)

    lst = review_sub.add_parser(
        "list",
        help="Recent review requests in this workspace",
        epilog=(
            "Related requests may have different bases or tasks. Check each with review show. "
            "In JSON, hold if the requests array fills the limit or omits the original ID. "
            "A list cannot prove agreement or authorize approval."
        ),
    )
    lst.add_argument("--mine", action="store_true", help="Only this session's requests")
    lst.add_argument(
        "--related-to",
        action="append",
        metavar="REQUEST_ID",
        help="Same project and full reviewed commit across sessions. Omit --mine.",
    )
    lst.add_argument(
        "--limit", type=int, action="append", help="Newest matches to show (default 20)"
    )
    lst.add_argument("--json", action="store_true")
    add_as_argument(lst)
    lst.set_defaults(func=cmd_review_list)

    review.set_defaults(func=lambda args: (review.print_help(), EXIT_SUCCESS)[1])
