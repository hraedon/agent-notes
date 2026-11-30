"""Which session a work-item lease belongs to (WI-090).

A lease's owner session comes only from an identity the invocation itself
supplies: ``AGENT_NOTES_SESSION`` (the explicit override), or the harness's own
session variable. Nothing is inferred from the working directory: a cwd match
can pick a peer's session, go ambiguous when a second session registers there,
or stop matching once a presence row ages out. With no explicit identity the
lease is held by the actor alone, which is the contract's actor fallback.

When more than one harness session variable is set and they disagree (a Codex
shell launched from a Claude session inherits ``CLAUDE_CODE_SESSION_ID``), the
session is unidentified rather than guessed, and the result carries a warning.

Resolution runs before the write path opens its connection, so a lookup (a
bare ``AGENT_NOTES_SESSION`` id is looked up in ``agent_sessions``) never
borrows a second pool connection while the item is locked. A failed lookup is
an error of its own, never a NULL session or an ownership refusal.

The producer block (``_independence.resolve_producer``) still resolves a
session, cwd included, for provenance; it does not decide ownership.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

import psycopg

from agent_notes.core import messaging
from agent_notes.core.config import VmIdError
from agent_notes.core.errors import AgentNotesError, ErrorCode


@dataclass(frozen=True)
class LeaseSession:
    """The caller's lease identity: a session key, or None (actor-owned)."""

    session_key: str | None
    # "explicit" (AGENT_NOTES_SESSION), "harness", "none" or "conflict".
    source: str
    warnings: tuple[str, ...] = ()


class LeaseSessionError(AgentNotesError, ValueError):
    """The caller's session identity was supplied but could not be resolved."""


def resolve_lease_session(env: Mapping[str, str] | None = None) -> LeaseSession:
    """Resolve the session a lease write acts as, from the environment only."""
    env = os.environ if env is None else env

    explicit = (env.get(messaging.SESSION_ENV) or "").strip()
    if explicit:
        if messaging.is_session_key(explicit):
            return LeaseSession(explicit, "explicit")
        try:
            resolved = messaging.resolve_session(explicit, env=env)
        except messaging.AmbiguousSessionError as exc:
            raise LeaseSessionError(
                ErrorCode.AMBIGUOUS_SESSION,
                f"{messaging.SESSION_ENV}: {exc}",
                {"candidates": list(exc.candidates)},
            ) from exc
        except messaging.SessionNotFoundError as exc:
            raise LeaseSessionError(
                ErrorCode.SESSION_NOT_FOUND, f"{messaging.SESSION_ENV}: {exc}"
            ) from exc
        except VmIdError as exc:
            raise LeaseSessionError(ErrorCode.VM_ID_UNRESOLVED, str(exc)) from exc
        except messaging.MessagingError as exc:
            raise LeaseSessionError(
                ErrorCode.INVALID_ARGUMENT, f"{messaging.SESSION_ENV}: {exc}"
            ) from exc
        except psycopg.Error as exc:
            raise LeaseSessionError(
                ErrorCode.STORE_UNAVAILABLE,
                f"could not look up {messaging.SESSION_ENV}={explicit!r}: {exc}",
            ) from exc
        if resolved is None:  # pragma: no cover - an explicit ref never resolves to None
            raise LeaseSessionError(
                ErrorCode.SESSION_NOT_FOUND, f"{messaging.SESSION_ENV}={explicit!r} not found"
            )
        return LeaseSession(resolved.session_key, "explicit")

    found: dict[tuple[str, str], list[str]] = {}
    for var, harness in messaging.HARNESS_ENV_VARS:
        sid = (env.get(var) or "").strip()
        if sid:
            found.setdefault((harness, sid), []).append(var)
    if not found:
        return LeaseSession(None, "none")
    if len(found) > 1:
        names = ", ".join(sorted(var for names in found.values() for var in names))
        return LeaseSession(
            None,
            "conflict",
            (
                f"harness session variables disagree ({names}), so the session is "
                "unidentified and the lease is held by the actor alone; set "
                f"{messaging.SESSION_ENV} to name the session",
            ),
        )
    ((harness, sid),) = found
    try:
        vm = messaging.resolve_vm_id()
    except VmIdError as exc:
        raise LeaseSessionError(ErrorCode.VM_ID_UNRESOLVED, str(exc)) from exc
    return LeaseSession(messaging.session_key(vm, harness, sid), "harness")
