"""WI-090: a work-item lease belongs to the session that claimed it.

``heartbeat_work_item`` and ``release_work_item`` used to match the lease by
``entity_id`` alone, so any actor or session could renew or drop another
worker's lease and let the item run twice. The contract now is:

- a lease that records a session may be heartbeated or released only by that
  session (and the actor that claimed it);
- a lease with no session (written before migration 862, or claimed by a
  caller with no resolvable session) falls back to the claiming actor;
- a refusal mutates nothing: no op, event, change_log row or lease change,
  and the CLI renders it as a ``LEASE_NOT_OWNED`` envelope.

Every test pins the caller's session through ``AGENT_NOTES_SESSION`` (a full
``<vm>/<harness>/<id>`` key) and runs from an empty directory, so neither the
harness running the suite nor a session another test registered can leak in.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time

import pytest
from psycopg.rows import dict_row

from agent_notes.cli import common, work_items
from agent_notes.core import db as coredb
from agent_notes.core import messaging
from agent_notes.core.db import _conn
from agent_notes.core.errors import AgentNotesError, ErrorCode
from agent_notes.core.work_item_model import WorkItemModel

# Import the fixture so pytest discovers it
from tests.conftest import ephemeral_db  # noqa: F401

pytestmark = pytest.mark.usefixtures("ephemeral_db")

OWNER = "agent:lease-owner"
OTHER = "agent:other-worker"
S1 = "testvm/claude/session-one"
S2 = "testvm/claude/session-two"


@pytest.fixture
def project():
    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    return coredb.get_or_create_project(
        ws.id, slug="wi090", name="wi090", repo_root=os.path.abspath("/projects/wi090")
    )


@pytest.fixture(autouse=True)
def _isolated_session(monkeypatch, tmp_path):
    """No ambient session: no harness variable, no cwd match."""
    for var, _harness in messaging.HARNESS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv(messaging.SESSION_ENV, raising=False)
    monkeypatch.delenv(messaging.PASEO_ENV, raising=False)
    monkeypatch.setenv("AGENT_NOTES_VM", "testvm")
    monkeypatch.chdir(tmp_path)


def _as(monkeypatch, actor: str, session: str | None) -> None:
    monkeypatch.setenv("AGENT_NOTES_ACTOR_ID", actor)
    if session is None:
        monkeypatch.delenv(messaging.SESSION_ENV, raising=False)
    else:
        monkeypatch.setenv(messaging.SESSION_ENV, session)


def _file(project_id: int, identifier: str) -> dict:
    return WorkItemModel.file_work_item(
        project_id=project_id,
        identifier=identifier,
        title=identifier,
        status="open",
        embedding=[0.0] * 768,
    )


def _lease(entity_id: str) -> dict | None:
    with _conn() as conn:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute("SELECT * FROM work_item_leases WHERE entity_id = %s", (entity_id,))
        row = cur.fetchone()
        return dict(row) if row is not None else None


def _snapshot(entity_id: str, identifier: str) -> dict:
    """Everything a lease write may touch, for a byte-for-byte comparison."""
    with _conn() as conn:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            "SELECT op_id FROM op_log WHERE entity_id = %s ORDER BY lamport, op_id",
            (entity_id,),
        )
        ops = [r["op_id"] for r in cur.fetchall()]
        cur.execute(
            "SELECT count(*) AS n FROM op_log_events e JOIN op_log o ON o.op_id = e.op_id "
            "WHERE o.entity_id = %s",
            (entity_id,),
        )
        events = cur.fetchone()["n"]
        cur.execute(
            "SELECT id FROM change_log WHERE kind = 'work_item' AND identifier = %s ORDER BY id",
            (identifier,),
        )
        changes = [r["id"] for r in cur.fetchall()]
        cur.execute("SELECT * FROM work_items WHERE entity_id = %s", (entity_id,))
        item = dict(cur.fetchone())
    return {
        "ops": ops,
        "events": events,
        "changes": changes,
        "lease": _lease(entity_id),
        "item": item,
    }


def _claimed(monkeypatch, project_id: int, identifier: str, actor: str, session: str | None):
    wi = _file(project_id, identifier)
    _as(monkeypatch, actor, session)
    WorkItemModel.claim_work_item(project_id, identifier, 600)
    return wi


def _assert_refused(project_id: int, identifier: str, entity_id: str) -> None:
    before = _snapshot(entity_id, identifier)
    with pytest.raises(AgentNotesError) as hb:
        WorkItemModel.heartbeat_work_item(project_id, identifier, 900)
    assert hb.value.code == ErrorCode.LEASE_NOT_OWNED
    assert _snapshot(entity_id, identifier) == before
    with pytest.raises(AgentNotesError) as rel:
        WorkItemModel.release_work_item(project_id, identifier)
    assert rel.value.code == ErrorCode.LEASE_NOT_OWNED
    assert _snapshot(entity_id, identifier) == before


# ---------------------------------------------------------------------------
# Claim records the session
# ---------------------------------------------------------------------------


def test_claim_records_the_claiming_session(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-01", OWNER, S1)
    lease = _lease(wi["entity_id"])
    assert lease["actor_id"] == OWNER
    assert lease["session_key"] == S1


def test_claim_without_a_session_records_none(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-02", OWNER, None)
    lease = _lease(wi["entity_id"])
    assert lease["actor_id"] == OWNER
    assert lease["session_key"] is None


# ---------------------------------------------------------------------------
# Session-owned leases
# ---------------------------------------------------------------------------


def test_same_session_heartbeats_and_releases(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-03", OWNER, S1)
    before = _lease(wi["entity_id"])

    lease = WorkItemModel.heartbeat_work_item(project.id, "WI090-03", 900)
    assert lease["heartbeat_count"] == before["heartbeat_count"] + 1
    assert lease["expires_at"] > before["expires_at"]
    assert lease["session_key"] == S1

    released = WorkItemModel.release_work_item(project.id, "WI090-03")
    assert released["status"] == "open"
    assert _lease(wi["entity_id"]) is None


def test_other_session_same_actor_is_refused(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-04", OWNER, S1)
    _as(monkeypatch, OWNER, S2)
    _assert_refused(project.id, "WI090-04", wi["entity_id"])


def test_same_actor_without_a_session_is_refused(monkeypatch, project):
    """A session-owned lease can't be renewed from a context with no session."""
    wi = _claimed(monkeypatch, project.id, "WI090-05", OWNER, S1)
    _as(monkeypatch, OWNER, None)
    _assert_refused(project.id, "WI090-05", wi["entity_id"])


def test_other_actor_is_refused(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-06", OWNER, S1)
    _as(monkeypatch, OTHER, S2)
    _assert_refused(project.id, "WI090-06", wi["entity_id"])


def test_other_actor_in_the_same_session_is_refused(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-07", OWNER, S1)
    _as(monkeypatch, OTHER, S1)
    _assert_refused(project.id, "WI090-07", wi["entity_id"])


def test_refusal_names_the_owner(monkeypatch, project):
    _claimed(monkeypatch, project.id, "WI090-08", OWNER, S1)
    _as(monkeypatch, OWNER, S2)
    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.heartbeat_work_item(project.id, "WI090-08", 900)
    detail = exc.value.detail
    assert detail["identifier"] == "WI090-08"
    assert detail["lease_actor_id"] == OWNER
    assert detail["lease_session_key"] == S1
    assert detail["caller_actor_id"] == OWNER
    assert detail["caller_session_key"] == S2
    # Library callers that catch ValueError for lease refusals still do.
    assert isinstance(exc.value, ValueError)


# ---------------------------------------------------------------------------
# Legacy (session-less) leases: actor fallback
# ---------------------------------------------------------------------------


def _legacy_lease(project_id: int, identifier: str, actor: str) -> dict:
    """A lease row as written before migration 862: no session column value."""
    wi = _file(project_id, identifier)
    with _conn() as conn:
        conn.execute(
            "INSERT INTO work_item_leases (entity_id, actor_id, expires_at) "
            "VALUES (%s, %s, now() + interval '1 hour')",
            (wi["entity_id"], actor),
        )
        conn.commit()
    return wi


def test_legacy_lease_same_actor_any_session_succeeds(monkeypatch, project):
    wi = _legacy_lease(project.id, "WI090-09", OWNER)
    _as(monkeypatch, OWNER, S2)
    lease = WorkItemModel.heartbeat_work_item(project.id, "WI090-09", 900)
    assert lease["heartbeat_count"] == 1
    _as(monkeypatch, OWNER, None)
    WorkItemModel.release_work_item(project.id, "WI090-09")
    assert _lease(wi["entity_id"]) is None


def test_legacy_lease_other_actor_is_refused(monkeypatch, project):
    wi = _legacy_lease(project.id, "WI090-10", OWNER)
    _as(monkeypatch, OTHER, S1)
    _assert_refused(project.id, "WI090-10", wi["entity_id"])


def test_sessionless_claim_falls_back_to_actor(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-11", OWNER, None)
    _as(monkeypatch, OTHER, None)
    _assert_refused(project.id, "WI090-11", wi["entity_id"])
    _as(monkeypatch, OWNER, S1)
    WorkItemModel.heartbeat_work_item(project.id, "WI090-11", 900)
    WorkItemModel.release_work_item(project.id, "WI090-11")
    assert _lease(wi["entity_id"]) is None


# ---------------------------------------------------------------------------
# Expired leases
# ---------------------------------------------------------------------------


def _expire(entity_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE work_item_leases SET expires_at = now() - interval '1 second' "
            "WHERE entity_id = %s",
            (entity_id,),
        )
        conn.commit()


def test_owner_can_renew_its_expired_lease(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-12", OWNER, S1)
    _expire(wi["entity_id"])
    lease = WorkItemModel.heartbeat_work_item(project.id, "WI090-12", 900)
    assert lease["session_key"] == S1
    assert _lease(wi["entity_id"])["expires_at"] == lease["expires_at"]


def test_expired_lease_is_still_owned(monkeypatch, project):
    """Expiry makes a lease claimable; it doesn't hand it to a heartbeat or release."""
    wi = _claimed(monkeypatch, project.id, "WI090-13", OWNER, S1)
    _expire(wi["entity_id"])
    _as(monkeypatch, OTHER, S2)
    _assert_refused(project.id, "WI090-13", wi["entity_id"])


def test_expired_lease_taken_over_by_claim(monkeypatch, project):
    """Another session may claim an expired lease; the old owner then loses it."""
    wi = _claimed(monkeypatch, project.id, "WI090-14", OWNER, S1)
    _expire(wi["entity_id"])

    _as(monkeypatch, OWNER, S2)
    WorkItemModel.claim_work_item(project.id, "WI090-14", 600)
    lease = _lease(wi["entity_id"])
    assert lease["session_key"] == S2

    _as(monkeypatch, OWNER, S1)
    _assert_refused(project.id, "WI090-14", wi["entity_id"])

    _as(monkeypatch, OWNER, S2)
    WorkItemModel.release_work_item(project.id, "WI090-14")
    assert _lease(wi["entity_id"]) is None


def test_live_lease_still_refuses_a_second_claim(monkeypatch, project):
    _claimed(monkeypatch, project.id, "WI090-15", OWNER, S1)
    _as(monkeypatch, OWNER, S2)
    with pytest.raises(ValueError, match="already claimed"):
        WorkItemModel.claim_work_item(project.id, "WI090-15", 600)


def test_expired_lease_is_swept(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-16", OWNER, S1)
    _expire(wi["entity_id"])
    with _conn() as conn:
        conn.execute("SELECT sweep_expired_leases()")
        conn.commit()
    assert _lease(wi["entity_id"]) is None


# ---------------------------------------------------------------------------
# Races: the ownership check and the write see the same lease
# ---------------------------------------------------------------------------


def test_heartbeat_waits_for_a_concurrent_takeover(monkeypatch, project):
    """A takeover that commits while a heartbeat waits is seen by the heartbeat."""
    wi = _claimed(monkeypatch, project.id, "WI090-17", OWNER, S1)
    entity_id = wi["entity_id"]
    before = _snapshot(entity_id, "WI090-17")

    result: dict = {}

    def heartbeat() -> None:
        try:
            result["lease"] = WorkItemModel.heartbeat_work_item(project.id, "WI090-17", 900)
        except Exception as exc:  # noqa: BLE001 - reported to the main thread
            result["error"] = exc

    with _conn() as holder:
        # Hold the lease row the way a concurrent claim would, and hand it to
        # another session inside that transaction.
        holder.execute("SELECT 1 FROM work_items WHERE entity_id = %s FOR UPDATE", (entity_id,))
        holder.execute(
            "UPDATE work_item_leases SET session_key = %s WHERE entity_id = %s",
            (S2, entity_id),
        )
        worker = threading.Thread(target=heartbeat)
        worker.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with _conn() as probe:
                waiting = probe.execute(
                    "SELECT count(*) AS n FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                ).fetchone()["n"]
            if waiting:
                break
            time.sleep(0.05)
        else:
            holder.rollback()
            worker.join()
            pytest.fail("heartbeat never blocked on the held row")
        holder.commit()
    worker.join(timeout=30)

    assert "lease" not in result
    assert isinstance(result.get("error"), AgentNotesError)
    assert result["error"].code == ErrorCode.LEASE_NOT_OWNED
    after = _snapshot(entity_id, "WI090-17")
    assert after["ops"] == before["ops"]
    assert after["changes"] == before["changes"]
    assert after["lease"]["heartbeat_count"] == before["lease"]["heartbeat_count"]
    assert after["lease"]["session_key"] == S2


# ---------------------------------------------------------------------------
# CLI envelope
# ---------------------------------------------------------------------------


def _ns(identifier: str, **extra) -> argparse.Namespace:
    return argparse.Namespace(
        workspace="default", project="wi090", path=None, json=True, identifier=identifier, **extra
    )


@pytest.mark.parametrize(
    ("command", "extra"),
    [(work_items.cmd_wi_heartbeat, {"ttl": 900}), (work_items.cmd_wi_release, {})],
)
def test_cli_renders_lease_not_owned(monkeypatch, project, capsys, command, extra):
    identifier = f"WI090-CLI-{command.__name__}"
    wi = _claimed(monkeypatch, project.id, identifier, OWNER, S1)
    capsys.readouterr()
    _as(monkeypatch, OTHER, S2)
    before = _snapshot(wi["entity_id"], identifier)

    rc = command(_ns(identifier, **extra))

    assert rc == common.EXIT_CONFLICT
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "LEASE_NOT_OWNED"
    detail = json.loads(envelope["error"]["detail"])
    assert detail["lease_session_key"] == S1
    assert detail["caller_actor_id"] == OTHER
    assert _snapshot(wi["entity_id"], identifier) == before
