"""Native op-log write path for work items (the default; Plan 025 D7).

These functions implement the work-item mutations against the local op-log
and ``work_items`` cache directly. They are the only write path: regista
write-through was retired (Plan 025 D7) and deleted (Plan 026 D1). Each
preserves the behavior of the original ``WorkItemModel`` native branches
unless noted.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row

from agent_notes.core import actor as core_actor
from agent_notes.core import kernel
from agent_notes.core.change_log import write_change
from agent_notes.core.db import _conn
from agent_notes.core.errors import AgentNotesError, ErrorCode
from agent_notes.core.lifecycle import (
    is_open,
    is_terminal,
)
from agent_notes.core.lifecycle import (
    transition_for as _lifecycle_transition_for,
)

from . import _common, _independence, _lease, _seal
from ._lease import LeaseSession

KIND = "work_item"
ENTITY_TYPE = "work_item"

_REVIEW_TRANSITION_TO_STATUS: dict[str, str] = {
    "adversarial_pass": "in_human_review",
    "accept": "done",
    "reject": "in_progress",
    "request_changes": "in_progress",
}


def file_work_item(
    project_id: int,
    identifier: str | None,
    title: str,
    body: str,
    kind: str,
    status: str,
    severity: str,
    external_refs: dict | None,
    diagnostic_keys: dict | None,
    embedding: Any | None,
    frontmatter_version: int,
) -> dict:
    actor_id = core_actor.write_actor().actor_id
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        _common.require_repo_project(conn, project_id)
        _common.validate_vocab(conn, workspace_id, "wi_kind", kind)
        _common.validate_vocab(conn, workspace_id, "wi_status", status)
        _common.validate_vocab(conn, workspace_id, "wi_severity", severity)

        if identifier is None:
            cur = conn.cursor(row_factory=psycopg.rows.tuple_row)
            cur.execute("SELECT allocate_work_item_identifier(%s)", (project_id,))
            identifier = cur.fetchone()[0]

        # Store body as content-addressed blob.
        body_hash = kernel.store_blob(conn, body)

        # Build the create op payload.
        payload = {
            "project_id": project_id,
            "identifier": identifier,
            "title": title,
            "body_hash": body_hash,
            "kind": kind,
            "status": status,
            "severity": severity,
            "external_refs": external_refs or {},
            "diagnostic_keys": diagnostic_keys or {},
            "embedding": embedding,
            "frontmatter_version": frontmatter_version,
        }
        payload = _independence.authored(payload, _independence.resolve_producer(conn))

        # The entity_id is the hash of the create op itself.
        entity_id = kernel._make_op_id(ENTITY_TYPE, "create", payload, [])

        # Commit the create op.
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="create",
            payload=payload,
            actor_id=actor_id,
        )

        # Fold into cache.
        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after create op")

        # Write change_log for backward compatibility.
        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="filed",
            payload={"title": title, "kind": kind, "status": status},
        )

        # Emit event for the post-commit hook surface.
        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.created",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "project_id": project_id,
            },
        )

        conn.commit()
        return dict(folded)


def update_work_item(
    conn: psycopg.Connection,
    project_id: int,
    identifier: str,
    title: str | None = None,
    body: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    severity: str | None = None,
    external_refs: dict | None = None,
    diagnostic_keys: dict | None = None,
    embedding: Any | None = None,
    frontmatter_version: int | None = None,
    force: bool = False,
) -> dict:
    """Apply field / status changes to a work item on the caller's transaction.

    Takes the connection so a caller can compose several updates atomically
    (WI-020): it writes ops, folds the cache, and writes the change_log row but
    never commits — the caller owns the transaction boundary.
    """
    actor_id = core_actor.write_actor().actor_id
    workspace_id = _common.resolve_workspace_for_project(conn, project_id)
    _seal.seal_for_write(conn, project_id, identifier, actor_id)
    producer = _independence.resolve_producer(conn)
    cur = conn.cursor(row_factory=dict_row)
    cur.execute(
        "SELECT * FROM work_items WHERE project_id = %s AND identifier = %s",
        (project_id, identifier),
    )
    old = cur.fetchone()
    if old is None:
        raise ValueError(f"Work item not found: {identifier!r} in project {project_id}")

    entity_id = old["entity_id"]
    old_body_hash = old["body_hash"]
    old_body = kernel.get_blob(conn, old_body_hash) or ""

    if kind is not None:
        _common.validate_vocab(conn, workspace_id, "wi_kind", kind)
    if status is not None:
        _common.validate_vocab(conn, workspace_id, "wi_status", status)
    if severity is not None:
        _common.validate_vocab(conn, workspace_id, "wi_severity", severity)

    # Build payload for the set_field op, diffing each field against
    # the item's current values so an unchanged re-import writes no op
    # (WI-008/WI-009 — op-log bloat on breadcrumb re-sync).
    payload: dict = {}
    if title is not None and title != old["title"]:
        payload["title"] = title
    if body is not None:
        body_hash = kernel.store_blob(conn, body)
        if body_hash != old["body_hash"]:
            payload["body_hash"] = body_hash
    if kind is not None and kind != old["kind"]:
        payload["kind"] = kind
    if severity is not None and severity != old["severity"]:
        payload["severity"] = severity
    if external_refs is not None and old.get("external_refs") != external_refs:
        payload["external_refs"] = external_refs
    if diagnostic_keys is not None and old.get("diagnostic_keys") != diagnostic_keys:
        payload["diagnostic_keys"] = diagnostic_keys
    if embedding is not None and not _common.embedding_equal(embedding, old.get("embedding")):
        payload["embedding"] = embedding
    if frontmatter_version is not None and frontmatter_version != old.get("frontmatter_version"):
        payload["frontmatter_version"] = frontmatter_version
    # If status changed, write a separate set_status op.
    status_changed = False
    if status is not None and status != old["status"]:
        # Plan 013 WI-5: pre-flight transition check on the native path.
        # Both paths (regista + native) now reject the same illegal
        # transitions. ``force=True`` is the explicit admin escape hatch.
        # Plan 025 D7: native is the authority, so ``accept`` (in_human_review
        # → done) is an ordinary transition here; Plan 014 WI-2's block assumed
        # regista would run the gate.
        if not force:
            _lifecycle_transition_for(old["status"], status)
        # ``changed_at`` keeps the op_id unique when a status is revisited
        # (op_ids are content hashes), e.g. resubmitting for review after a
        # bounce; ``close`` does the same with ``closed_at``.
        status_payload: dict = {
            "status": status,
            "changed_at": datetime.now(timezone.utc).isoformat(),
        }
        # Plan 026 D2.4: a move out of review is a review verdict, whichever
        # command makes it. It's marked as one, so it never counts its author
        # as an implementer, and a bounce back to in_progress resets them.
        verdict = _independence.review_transition_for(old["status"], status)
        if verdict is not None:
            status_payload["review_transition"] = verdict
        if _independence.gated(old["status"], status):
            if payload:
                raise _independence.IndependenceError(
                    "approving review work and editing the item in one update isn't "
                    "allowed: make the edit first, then approve it separately"
                )
            status_payload["independence"] = _independence.check(
                conn, entity_id, _independence.process_reviewer(conn, actor_id)
            )
        status_op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="set_status",
            payload=_independence.authored(status_payload, producer),
            parent_op_ids=[old["entity_id"]],  # simplistic parent chaining
            actor_id=actor_id,
        )
        kernel.emit_event(
            conn,
            op_id=status_op["op_id"],
            event_type="item.status_changed",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "old_status": old["status"],
                "new_status": status,
            },
        )
        status_changed = True

    # Write the set_field op if any non-status fields changed.
    if payload:
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="set_field",
            payload=_independence.authored(payload, producer),
            parent_op_ids=[entity_id],
            actor_id=actor_id,
        )
        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.updated",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "fields": list(payload.keys()),
            },
        )

    # Nothing changed (no status op, no set_field op): skip the fold
    # and change_log entirely, returning the current state as-is
    # (WI-008/WI-009).
    if not payload and not status_changed:
        return dict(old)

    # Fold into cache.
    folded = kernel.fold_work_item(conn, entity_id)
    if folded is None:
        raise RuntimeError("fold_work_item returned None after update op")

    # Backward-compat change_log — only when something actually changed.
    # ``folded`` is the work_items cache row (no ``body`` column — only
    # ``body_hash``), so resolve the new body from the blob for the diff,
    # matching the shape the old regista path logged.
    new_body = kernel.get_blob(conn, folded["body_hash"]) or ""
    cl_payload: dict = {}
    for field in ("title", "kind", "status", "severity"):
        old_val = old.get(field)
        new_val = folded.get(field)
        if old_val != new_val:
            cl_payload[field] = {"from": old_val, "to": new_val}
    if old_body != new_body:
        cl_payload["body"] = {"from": old_body, "to": new_body}
    if external_refs is not None and old.get("external_refs") != external_refs:
        cl_payload["external_refs"] = external_refs
    if diagnostic_keys is not None and old.get("diagnostic_keys") != diagnostic_keys:
        cl_payload["diagnostic_keys"] = diagnostic_keys

    if cl_payload:
        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="updated",
            payload=cl_payload,
        )

    return dict(folded)


_CLOSABLE = frozenset({"open", "in_progress", "claimed", "in_review", "in_human_review"})


def close_work_item(
    project_id: int,
    identifier: str,
) -> dict:
    """Native close: complete the work item (``done``) in one transaction.

    Plan 025 D7: native Postgres is the authority, so ``close`` completes the
    item directly instead of deferring to ``in_review``. Review stays an
    explicit workflow (``work-item review`` or ``--status in_review``); closing
    an item that is in review completes it. Terminal, blocked, and deferred
    items are refused. Any lease on the item is released with the close.
    """
    from datetime import datetime, timezone

    actor_id = core_actor.write_actor().actor_id
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        _seal.seal_for_write(conn, project_id, identifier, actor_id)
        old = _common.load_work_item_row(conn, project_id, identifier)
        state = old["status"]
        if is_terminal(state):
            raise ValueError(f"Work item {identifier!r} is already done; reopen first")
        if state == "blocked":
            raise ValueError(f"Work item {identifier!r} is blocked; unblock before closing")
        if state == "deferred":
            raise ValueError(f"Work item {identifier!r} is deferred; resume before closing")
        if state not in _CLOSABLE:
            raise ValueError(f"Work item {identifier!r} cannot be closed from {state!r}")

        entity_id = old["entity_id"]
        # ``closed_at`` keeps the op_id unique when an item is reopened and
        # closed again (op_ids are content hashes of payload + parents).
        close_payload: dict = {
            "status": "done",
            "transition": "close",
            "closed_at": datetime.now(timezone.utc).isoformat(),
        }
        if _independence.gated(state, "done"):
            # Plan 026 D2.4: closing an item in review completes the review.
            close_payload["review_transition"] = "accept"
            close_payload["independence"] = _independence.check(
                conn, entity_id, _independence.process_reviewer(conn, actor_id)
            )
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="set_status",
            payload=_independence.authored(close_payload, _independence.resolve_producer(conn)),
            parent_op_ids=[entity_id],
            actor_id=actor_id,
        )
        cur = conn.cursor()
        cur.execute("DELETE FROM work_item_leases WHERE entity_id = %s", (entity_id,))

        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after close op")

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.closed",
            payload={"entity_id": entity_id, "identifier": identifier},
        )
        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="status_changed",
            payload={"old_status": state, "new_status": "done"},
            actor=actor_id,
        )
        conn.commit()
        return dict(folded)


def close_work_item_force(
    project_id: int,
    identifier: str,
) -> dict:
    """Native force-close: writes the legacy terminal ``close`` op (admin/repair)."""
    actor_id = core_actor.write_actor().actor_id
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        _seal.seal_for_write(conn, project_id, identifier, actor_id)
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            "SELECT * FROM work_items WHERE project_id = %s AND identifier = %s",
            (project_id, identifier),
        )
        old = cur.fetchone()
        if old is None:
            raise ValueError(f"Work item not found: {identifier!r} in project {project_id}")

        entity_id = old["entity_id"]
        force_close_payload: dict = {"reason": "manual_close"}
        if _independence.gated(old["status"], "closed"):
            # Plan 026 D2.4: forcing doesn't skip the review gate.
            force_close_payload["review_transition"] = "accept"
            force_close_payload["independence"] = _independence.check(
                conn, entity_id, _independence.process_reviewer(conn, actor_id)
            )
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="close",
            payload=_independence.authored(
                force_close_payload, _independence.resolve_producer(conn)
            ),
            parent_op_ids=[entity_id],
            actor_id=actor_id,
        )

        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after close op")

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.closed",
            payload={"entity_id": entity_id, "identifier": identifier},
        )

        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="status_changed",
            payload={"old_status": old["status"], "new_status": "closed"},
        )

        conn.commit()
        return dict(folded)


def attest_gate_waiver(
    project_id: int,
    identifier: str,
    reason: str,
) -> dict:
    """Record that the review gate was retroactively waived (Plan 014 WI-4)."""
    from datetime import datetime, timezone

    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        _seal.lock_row(conn, project_id, identifier)
        old = _common.load_work_item_row(conn, project_id, identifier)
        entity_id = old["entity_id"]
        status = old["status"]
        canonical = "done" if status == "closed" else status
        if not is_terminal(canonical):
            raise ValueError(
                f"Work item {identifier!r} is not terminal (status={status!r}); "
                "gate attestation applies only to completed items."
            )

        # Only op-log (native-path) items can be attested — regista-path
        # items have no op-chain and are gate-verified by construction.
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM op_log WHERE entity_id = %s AND op_type = 'create'",
            (entity_id,),
        )
        if cur.fetchone() is None:
            raise ValueError(
                f"Work item {identifier!r} has no op-chain (regista-path item); "
                "it is gate-verified by construction and needs no attestation."
            )

        actor = core_actor.write_actor()
        attestation = {
            "status": "waived",
            "reason": reason,
            "actor_id": actor.actor_id,
            "waived_at": datetime.now(timezone.utc).isoformat(),
        }
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="set_field",
            payload=_independence.authored(
                {"diagnostic_keys": {"gate_attestation": attestation}},
                _independence.resolve_producer(conn),
            ),
            parent_op_ids=[entity_id],
            actor_id=actor.actor_id,
        )

        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after attest op")

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.gate_attested",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "attestation": attestation,
            },
        )

        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="gate_attested",
            payload={"attestation": attestation},
            actor=actor.actor_id,
        )

        conn.commit()
        return dict(folded)


def review_transition(
    project_id: int,
    identifier: str,
    transition_name: str,
    review_note: str,
    acknowledgement: str | None = None,
    attempt_id: str | None = None,
) -> dict:
    """Native review transition — stores the note and moves the status.

    Positive verdicts (``adversarial_pass``, ``accept``) run the reviewer
    independence check (Plan 026 D2). The reviewer is the running process, or
    a validated delegated review when ``attempt_id`` is given (D2.7), which
    is then consumed. ``acknowledgement`` is the recorded same-lineage
    override (D2.6). Negative verdicts are findings and stay ungated.

    The status transition is written as a ``set_status`` op whose payload
    includes the ``review_note`` (making the op_id unique — the op-log
    content-addresses ops by ``(entity_type, op_type, payload,
    parent_op_ids)``, so a bare ``{"status": "in_progress"}`` collides
    when the same status is revisited, e.g. ``reject`` → ``in_progress``
    after ``start`` → ``in_progress``). ``accept`` completes the item
    (Plan 025 D7; Plan 014 WI-2 blocked it while regista ran the gate).
    """
    from datetime import datetime, timezone

    actor = core_actor.write_actor()
    target_status = _REVIEW_TRANSITION_TO_STATUS[transition_name]

    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        _seal.seal_for_write(conn, project_id, identifier, actor.actor_id)
        old = _common.load_work_item_row(conn, project_id, identifier)
        entity_id = old["entity_id"]

        if old["status"] == target_status:
            raise ValueError(
                f"{identifier!r} is already in {target_status!r}; "
                f"'{transition_name}' would be a no-op."
            )

        _lifecycle_transition_for(old["status"], target_status)

        producer = _independence.resolve_producer(conn)
        # Write the set_status op with review_note in the payload so the
        # op_id is unique (avoids collision on revisited statuses).
        status_payload: dict = {
            "status": target_status,
            "review_transition": transition_name,
            "review_note": review_note,
        }
        reviewer = None
        if transition_name in _independence.POSITIVE_TRANSITIONS:
            if attempt_id:
                reviewer = _independence.attempt_reviewer(
                    conn, attempt_id, project_id=project_id, entity_id=entity_id
                )
            else:
                reviewer = {"actor_id": actor.actor_id, **producer}
            status_payload["independence"] = _independence.check(
                conn, entity_id, reviewer, acknowledgement=acknowledgement
            )
        elif attempt_id:
            raise ValueError("--attempt applies only to pass and accept")
        status_op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="set_status",
            payload=_independence.authored(status_payload, producer),
            parent_op_ids=[entity_id],
            actor_id=actor.actor_id,
        )
        if reviewer is not None:
            _independence.consume_attempt(conn, reviewer, transition_name, status_op["op_id"])
        kernel.emit_event(
            conn,
            op_id=status_op["op_id"],
            event_type="item.status_changed",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "old_status": old["status"],
                "new_status": target_status,
                "review_transition": transition_name,
            },
        )

        # Stamp the review note into diagnostic_keys.
        old_diag = old.get("diagnostic_keys") or {}
        if not isinstance(old_diag, dict):
            old_diag = {}
        review_notes = list(old_diag.get("review_notes") or [])
        review_notes.append(
            {
                "transition": transition_name,
                "note": review_note,
                "actor_id": actor.actor_id,
                "at": datetime.now(timezone.utc).isoformat(),
            }
        )
        merged_diag = {**old_diag, "review_notes": review_notes}
        kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="set_field",
            payload=_independence.authored(
                {"diagnostic_keys": merged_diag, "review_transition": transition_name},
                producer,
            ),
            parent_op_ids=[entity_id],
            actor_id=actor.actor_id,
        )

        # Fold into cache.
        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after review transition")

        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="status_changed",
            payload={
                "old_status": old["status"],
                "new_status": target_status,
                "review_transition": transition_name,
                "review_note": review_note,
            },
            actor=actor.actor_id,
        )

        conn.commit()
        return dict(folded)


class LeaseNotOwnedError(AgentNotesError, ValueError):
    """Heartbeat or release of a lease the caller doesn't hold (WI-090).

    Also a ``ValueError``, so library callers that caught the other lease
    refusals as ``ValueError`` still catch this one.
    """


def _lock_lease(conn: psycopg.Connection, entity_id: str) -> dict | None:
    """Lock and return the item's lease row for the rest of the transaction."""
    cur = conn.cursor(row_factory=dict_row)
    cur.execute(
        "SELECT * FROM work_item_leases WHERE entity_id = %s FOR UPDATE",
        (entity_id,),
    )
    row = cur.fetchone()
    return dict(row) if row is not None else None


def _require_lease_owner(
    lease: dict,
    *,
    identifier: str,
    action: str,
    actor_id: str,
    caller: LeaseSession,
) -> None:
    """Refuse ``action`` unless the caller holds ``lease`` (WI-090).

    A lease that records a session belongs to that session and its actor; a
    lease with no session (written before migration 862, or claimed with no
    explicit session identity) belongs to its actor. Expiry doesn't change the
    owner: an expired lease is claimable, and only a claim takes it over.
    """
    owner_session = lease.get("session_key")
    if lease["actor_id"] == actor_id and owner_session in (None, caller.session_key):
        return
    owner = (
        f"session {owner_session!r} ({lease['actor_id']})"
        if owner_session is not None
        else f"actor {lease['actor_id']!r}"
    )
    raise LeaseNotOwnedError(
        ErrorCode.LEASE_NOT_OWNED,
        f"Work item {identifier!r} is leased by {owner}; only the lease holder can "
        f"{action} it (claim it once the lease expires)",
        {
            "identifier": identifier,
            "action": action,
            "lease_actor_id": lease["actor_id"],
            "lease_session_key": owner_session,
            "lease_expires_at": lease["expires_at"].isoformat(),
            "caller_actor_id": actor_id,
            "caller_session_key": caller.session_key,
            "caller_session_source": caller.source,
        },
    )


def claim_work_item(
    project_id: int,
    identifier: str,
    ttl_seconds: int,
    lease_session: LeaseSession | None = None,
) -> dict:
    """Claim the item; the lease belongs to ``lease_session`` (WI-090).

    ``lease_session`` defaults to :func:`_lease.resolve_lease_session`; the CLI
    resolves it itself so it can report the recorded key.
    """
    stamped_actor = core_actor.write_actor().actor_id
    # Session identity first: no lookup runs while the item is locked, and an
    # unresolvable bare AGENT_NOTES_SESSION fails before anything is written.
    if lease_session is None:
        lease_session = _lease.resolve_lease_session()
    lease_session = lease_session.for_claim()
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        # Provenance only (it may match by cwd); resolved before any row lock.
        producer = _independence.resolve_producer(conn)
        _seal.seal_for_write(conn, project_id, identifier, stamped_actor)
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            "SELECT * FROM work_items WHERE project_id = %s AND identifier = %s",
            (project_id, identifier),
        )
        old = cur.fetchone()
        if old is None:
            raise ValueError(f"Work item not found: {identifier!r} in project {project_id}")

        entity_id = old["entity_id"]
        status = old["status"]

        # A lease is a separate axis from the lifecycle (WI-086, Plan 010
        # WI-2): only active, unfinished work can be leased (``open``,
        # ``in_progress`` and a legacy ``claimed`` row), and the claim never
        # moves the status.
        if not is_open(status):
            raise ValueError(
                f"Cannot claim: status is {status!r} (must be 'open' or 'in_progress')"
            )

        # Check if already leased
        cur.execute(
            "SELECT 1 FROM work_item_leases WHERE entity_id = %s AND expires_at > now()",
            (entity_id,),
        )
        if cur.fetchone() is not None:
            raise ValueError(f"Work item {identifier!r} is already claimed")

        # Write claim op
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="claim",
            payload=_independence.authored(
                {
                    "actor_id": stamped_actor,
                    "ttl_seconds": ttl_seconds,
                    # Unique op_id when the same actor claims again later.
                    "claimed_at": datetime.now(timezone.utc).isoformat(),
                },
                producer,
            ),
            parent_op_ids=[entity_id],
            actor_id=stamped_actor,
        )

        # The lease belongs to the claiming session (WI-090); None leaves it
        # actor-owned. The upsert always sets session_key, NULL included, so a
        # takeover never inherits the previous holder's session.
        cur.execute(
            """
            INSERT INTO work_item_leases (entity_id, actor_id, session_key, expires_at)
            VALUES (%s, %s, %s, now() + make_interval(secs => %s))
            ON CONFLICT (entity_id) DO UPDATE SET
                actor_id = EXCLUDED.actor_id,
                session_key = EXCLUDED.session_key,
                acquired_at = now(),
                expires_at = EXCLUDED.expires_at,
                heartbeat_count = work_item_leases.heartbeat_count + 1
            """,
            (entity_id, stamped_actor, lease_session.session_key, ttl_seconds),
        )

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="claim.granted",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "actor_id": stamped_actor,
            },
        )

        # Fold into cache
        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after claim op")

        # Audit trail (BC-027): mirror the regista path's change_log row.
        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="claimed",
            payload={
                "actor_id": stamped_actor,
                "ttl_seconds": ttl_seconds,
                # The lease owner (WI-090); the op's producer block is provenance.
                "lease_session_key": lease_session.session_key,
            },
            actor=stamped_actor,
        )

        conn.commit()
        return dict(folded)


def release_work_item(
    project_id: int,
    identifier: str,
    lease_session: LeaseSession | None = None,
) -> dict:
    stamped_actor = core_actor.write_actor().actor_id
    # Session identity first: no lookup runs while the item is locked.
    if lease_session is None:
        lease_session = _lease.resolve_lease_session()
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        # Provenance only (it may match by cwd); resolved before any row lock.
        producer = _independence.resolve_producer(conn)
        locked = _seal.lock_row(conn, project_id, identifier)
        if locked is None:
            raise ValueError(f"Work item not found: {identifier!r} in project {project_id}")
        entity_id = locked["entity_id"]

        # Only the lease holder may release it (WI-090). Checked under the row
        # locks and before the seal, so a refusal writes nothing. With no
        # lease there is nothing to take from anyone.
        lease = _lock_lease(conn, entity_id)
        caller = lease_session.for_lease(lease)
        if lease is not None:
            _require_lease_owner(
                lease,
                identifier=identifier,
                action="release",
                actor_id=stamped_actor,
                caller=caller,
            )

        _seal.seal(conn, locked, stamped_actor)
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            "SELECT * FROM work_items WHERE project_id = %s AND identifier = %s",
            (project_id, identifier),
        )
        old = cur.fetchone()

        # Write release op
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="release",
            payload=_independence.authored(
                {
                    "actor_id": stamped_actor,
                    "released_at": datetime.now(timezone.utc).isoformat(),
                },
                producer,
            ),
            parent_op_ids=[entity_id],
            actor_id=stamped_actor,
        )

        # Delete lease
        cur.execute(
            "DELETE FROM work_item_leases WHERE entity_id = %s",
            (entity_id,),
        )

        # Releasing gives up a claim; claims no longer move the status
        # (WI-086). It never reopens an item that has moved on (in progress,
        # in review, done): that would let an implementer take an item out of
        # review and close it ungated (Plan 026 D2.4). Only a legacy
        # ``claimed`` row, written by the old claim path, goes back to open.
        if old["status"] == "claimed":
            kernel.commit_op(
                conn,
                entity_id=entity_id,
                entity_type=ENTITY_TYPE,
                op_type="set_status",
                payload=_independence.authored({"status": "open"}, producer),
                parent_op_ids=[op["op_id"]],
                actor_id=stamped_actor,
            )

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="claim.released",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "actor_id": stamped_actor,
            },
        )

        folded = kernel.fold_work_item(conn, entity_id)
        if folded is None:
            raise RuntimeError("fold_work_item returned None after release op")

        # Audit trail (BC-027): mirror the regista path's change_log row.
        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="released",
            payload={"actor_id": stamped_actor},
            actor=stamped_actor,
        )

        conn.commit()
        return dict(folded)


def heartbeat_work_item(
    project_id: int,
    identifier: str,
    ttl_seconds: int,
    lease_session: LeaseSession | None = None,
) -> dict:
    stamped_actor = core_actor.write_actor().actor_id
    # Session identity first: no lookup runs while the item is locked.
    if lease_session is None:
        lease_session = _lease.resolve_lease_session()
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        cur = conn.cursor(row_factory=dict_row)
        old = _seal.lock_row(conn, project_id, identifier)
        if old is None:
            raise ValueError(f"Work item not found: {identifier!r} in project {project_id}")

        entity_id = old["entity_id"]

        # Only the lease holder may renew it (WI-090), expired or not; the
        # lease row stays locked from the check to the update.
        lease = _lock_lease(conn, entity_id)
        if lease is None:
            raise ValueError(f"Work item {identifier!r} is not claimed — cannot heartbeat")
        _require_lease_owner(
            lease,
            identifier=identifier,
            action="heartbeat",
            actor_id=stamped_actor,
            caller=lease_session.for_lease(lease),
        )

        cur.execute(
            """
            UPDATE work_item_leases
            SET expires_at = now() + make_interval(secs => %s),
                heartbeat_count = heartbeat_count + 1
            WHERE entity_id = %s
            RETURNING *
            """,
            (ttl_seconds, entity_id),
        )
        row = cur.fetchone()

        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="heartbeat",
            payload={
                "actor_id": stamped_actor,
                "ttl_seconds": ttl_seconds,
            },
            parent_op_ids=[entity_id],
            actor_id=stamped_actor,
        )

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.heartbeat",
            payload={
                "entity_id": entity_id,
                "identifier": identifier,
                "actor_id": stamped_actor,
            },
        )

        # Audit trail (BC-027): record the lease heartbeat in change_log so the
        # degrade-mode lease lifecycle is visible in the sole audit source
        # (decision 7), matching the claim/release rows above.
        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="heartbeat",
            payload={
                "actor_id": stamped_actor,
                "ttl_seconds": ttl_seconds,
            },
            actor=stamped_actor,
        )

        conn.commit()
        return dict(row)


def delete_work_item(
    project_id: int,
    identifier: str,
) -> bool:
    """Native soft-delete via snapshot op with tombstone. Removes from cache."""
    actor_id = core_actor.write_actor().actor_id
    with _conn() as conn:
        workspace_id = _common.resolve_workspace_for_project(conn, project_id)
        cur = conn.cursor(row_factory=dict_row)
        old = _seal.lock_row(conn, project_id, identifier)
        if old is None:
            return False

        entity_id = old["entity_id"]
        op = kernel.commit_op(
            conn,
            entity_id=entity_id,
            entity_type=ENTITY_TYPE,
            op_type="snapshot",
            payload={"tombstone": True},
            parent_op_ids=[entity_id],
            actor_id=actor_id,
        )

        # Delete leases first to avoid FK violation (BC-028).
        cur.execute(
            "DELETE FROM work_item_leases WHERE entity_id = %s",
            (entity_id,),
        )

        # Delete from cache.
        cur.execute(
            "DELETE FROM work_items WHERE project_id = %s AND identifier = %s",
            (project_id, identifier),
        )

        kernel.emit_event(
            conn,
            op_id=op["op_id"],
            event_type="item.deleted",
            payload={"entity_id": entity_id, "identifier": identifier},
        )

        write_change(
            conn,
            kind=KIND,
            workspace_id=workspace_id,
            project_id=project_id,
            identifier=identifier,
            event="deleted",
            payload={"title": old["title"]},
            actor=actor_id,
        )

        conn.commit()
        return True
