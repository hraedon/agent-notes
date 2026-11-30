"""Which session a work-item lease belongs to (WI-090).

A lease's owner session comes only from an identity the invocation itself
supplies: ``AGENT_NOTES_SESSION`` (the explicit override), or the harness's own
session variable. Nothing is inferred from the working directory: a cwd match
can pick a peer's session, go ambiguous when a second session registers there,
or stop matching once a presence row ages out. With no session identity at all
the lease is held by the actor alone, which is the contract's actor fallback.

Harness session variables that disagree (a Codex shell launched from a Claude
session inherits ``CLAUDE_CODE_SESSION_ID``) are refused with
``AMBIGUOUS_SESSION`` rather than guessed or downgraded to the actor fallback,
which would let any same-actor peer renew or drop the lease.

A bare ``AGENT_NOTES_SESSION`` ID is looked up in ``agent_sessions``. Presence
rows are pruned after a day while a lease can live longer, so on heartbeat and
release a bare ID that no longer resolves still matches a held lease whose
stored key is ``<this vm>/<any harness>/<that id>`` (the ownership check then
requires the claiming actor as usual). A claim with an unresolvable bare ID
fails.

Resolution runs before the write path opens its connection, so a lookup never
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


class LeaseSessionError(AgentNotesError, ValueError):
    """The caller's session identity was supplied but could not be resolved."""


@dataclass(frozen=True)
class LeaseSession:
    """The caller's lease identity: a session key, or None (actor-owned).

    ``source`` is ``explicit`` (``AGENT_NOTES_SESSION``), ``harness``, ``none``
    or ``unresolved``: a bare ``AGENT_NOTES_SESSION`` ID with no presence row,
    usable only against a lease that already holds a matching key
    (:meth:`for_lease`).
    """

    session_key: str | None
    source: str
    bare_id: str | None = None
    vm: str | None = None
    lookup_error: str | None = None

    def _not_found(self) -> LeaseSessionError:
        return LeaseSessionError(
            ErrorCode.SESSION_NOT_FOUND,
            f"{messaging.SESSION_ENV}: {self.lookup_error}",
        )

    def for_claim(self) -> LeaseSession:
        """The identity a new lease records; an unresolved bare ID is an error."""
        if self.source == "unresolved":
            raise self._not_found()
        return self

    def for_lease(self, lease: Mapping | None) -> LeaseSession:
        """The identity to check against ``lease`` (heartbeat and release).

        An unresolved bare ID stands for the held lease's session when that
        key is on this VM and ends in the same ID; otherwise the lookup failure
        is raised as ``SESSION_NOT_FOUND``.
        """
        if self.source != "unresolved":
            return self
        held = (lease or {}).get("session_key")
        if held and messaging.is_session_key(held):
            vm, _harness, sid = messaging.parse_session_key(held)
            if vm == self.vm and sid == self.bare_id:
                return LeaseSession(held, "explicit", bare_id=self.bare_id, vm=self.vm)
        raise self._not_found()


def _harness_sessions(env: Mapping[str, str]) -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = {}
    for var, harness in messaging.HARNESS_ENV_VARS:
        sid = (env.get(var) or "").strip()
        if sid:
            found.setdefault((harness, sid), []).append(var)
    return found


def _vm_id() -> str:
    try:
        return messaging.resolve_vm_id()
    except VmIdError as exc:
        raise LeaseSessionError(ErrorCode.VM_ID_UNRESOLVED, str(exc)) from exc


def resolve_lease_session(env: Mapping[str, str] | None = None) -> LeaseSession:
    """Resolve the session a lease write acts as, from the environment only."""
    env = os.environ if env is None else env

    explicit = (env.get(messaging.SESSION_ENV) or "").strip()
    if explicit:
        if messaging.is_session_key(explicit):
            return LeaseSession(explicit, "explicit")
        vm = _vm_id()
        try:
            resolved = messaging.resolve_session(explicit, env=env, vm=vm)
        except messaging.AmbiguousSessionError as exc:
            raise LeaseSessionError(
                ErrorCode.AMBIGUOUS_SESSION,
                f"{messaging.SESSION_ENV}: {exc}",
                {"candidates": list(exc.candidates)},
            ) from exc
        except messaging.SessionNotFoundError as exc:
            return LeaseSession(None, "unresolved", bare_id=explicit, vm=vm, lookup_error=str(exc))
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
            return LeaseSession(
                None, "unresolved", bare_id=explicit, vm=vm, lookup_error="not found"
            )
        return LeaseSession(resolved.session_key, "explicit", bare_id=explicit, vm=vm)

    found = _harness_sessions(env)
    if not found:
        return LeaseSession(None, "none")
    if len(found) > 1:
        names = sorted(var for names in found.values() for var in names)
        raise LeaseSessionError(
            ErrorCode.AMBIGUOUS_SESSION,
            f"harness session variables disagree ({', '.join(names)}), so this "
            f"session can't be identified; set {messaging.SESSION_ENV} to the full "
            "'<vm>/<harness>/<session_id>' key of the session that holds the lease",
            {
                "variables": names,
                "harness_sessions": sorted(f"{h}/{sid}" for h, sid in found),
            },
        )
    ((harness, sid),) = found
    return LeaseSession(messaging.session_key(_vm_id(), harness, sid), "harness")
