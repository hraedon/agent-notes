"""WI-090: a work-item lease belongs to the session that claimed it.

``heartbeat_work_item`` and ``release_work_item`` used to match the lease by
``entity_id`` alone, so any actor or session could renew or drop another
worker's lease and let the item run twice. The contract now is:

- a lease that records a session may be heartbeated or released only by that
  session (and the actor that claimed it);
- the owner session comes only from an identity the invocation supplies:
  ``AGENT_NOTES_SESSION``, or one harness session variable. Never from a cwd
  match; harness variables that disagree are ``AMBIGUOUS_SESSION``, and a
  pruned bare ID still matches the lease it holds;
- a lease with no session (written before migration 862, or claimed with no
  explicit session identity) falls back to the claiming actor;
- a refusal mutates nothing: no op, event, change_log row or lease change,
  and the CLI renders it as a ``LEASE_NOT_OWNED`` envelope. A session lookup
  that fails is its own error, raised before any row is locked.

Every test pins the caller's session through ``AGENT_NOTES_SESSION`` (a full
``<vm>/<harness>/<id>`` key) or a harness variable it sets itself, and runs
from an empty directory, so neither the harness running the suite nor a
session another test registered can leak in.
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
from agent_notes.core.work_item import _lease as _lease_mod
from agent_notes.core.work_item import _seal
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
    assert detail["caller_session_source"] == "explicit"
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


# ---------------------------------------------------------------------------
# Where the owner session comes from (review of e94bef5)
# ---------------------------------------------------------------------------


def _register(project, session_id: str, cwd) -> str:
    row = messaging.register_session(
        "testvm", "claude", session_id, workspace_id=project.workspace_id, cwd=str(cwd)
    )
    return row["session_key"]


def _claim_op(entity_id: str) -> dict:
    with _conn() as conn:
        cur = conn.cursor(row_factory=dict_row)
        cur.execute(
            "SELECT * FROM op_log WHERE entity_id = %s AND op_type = 'claim' "
            "ORDER BY lamport DESC LIMIT 1",
            (entity_id,),
        )
        return dict(cur.fetchone())


def test_one_session_at_the_cwd_never_owns_the_lease(monkeypatch, project, tmp_path):
    """A cwd match may stamp provenance; it never picks the lease owner."""
    key = _register(project, "cwd-only", tmp_path)
    wi = _claimed(monkeypatch, project.id, "WI090-CWD1", OWNER, None)

    assert _lease(wi["entity_id"])["session_key"] is None
    # The producer block still names the cwd session, as provenance.
    assert _claim_op(wi["entity_id"])["payload"]["producer"]["session_key"] == key

    # An unidentified peer of the same actor in that directory: the lease is
    # actor-owned, so it may renew it; another actor still may not.
    WorkItemModel.heartbeat_work_item(project.id, "WI090-CWD1", 900)
    _as(monkeypatch, OTHER, None)
    _assert_refused(project.id, "WI090-CWD1", wi["entity_id"])


def test_two_sessions_at_the_cwd_leave_the_lease_actor_owned(monkeypatch, project, tmp_path):
    _register(project, "cwd-a", tmp_path)
    _register(project, "cwd-b", tmp_path)
    wi = _claimed(monkeypatch, project.id, "WI090-CWD2", OWNER, None)

    assert _lease(wi["entity_id"])["session_key"] is None
    WorkItemModel.heartbeat_work_item(project.id, "WI090-CWD2", 900)
    WorkItemModel.release_work_item(project.id, "WI090-CWD2")
    assert _lease(wi["entity_id"]) is None


def test_harness_variable_names_the_session(monkeypatch, project):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "harness-one")
    wi = _claimed(monkeypatch, project.id, "WI090-H1", OWNER, None)
    assert _lease(wi["entity_id"])["session_key"] == "testvm/claude/harness-one"

    WorkItemModel.heartbeat_work_item(project.id, "WI090-H1", 900)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "harness-two")
    _assert_refused(project.id, "WI090-H1", wi["entity_id"])


def test_two_variables_for_one_codex_session_agree(monkeypatch, project):
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-1")
    monkeypatch.setenv("CODEX_SESSION_ID", "thread-1")
    session = _lease_mod.resolve_lease_session()
    assert session == _lease_mod.LeaseSession("testvm/codex/thread-1", "harness")


def _conflicting_variables(monkeypatch) -> None:
    """A Codex shell launched from a Claude session inherits both variables."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-parent")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-child")


def test_conflicting_harness_variables_are_ambiguous(monkeypatch, project):
    _conflicting_variables(monkeypatch)
    with pytest.raises(AgentNotesError) as exc:
        _lease_mod.resolve_lease_session()
    assert exc.value.code == ErrorCode.AMBIGUOUS_SESSION
    assert "CLAUDE_CODE_SESSION_ID" in exc.value.message
    assert "CODEX_THREAD_ID" in exc.value.message
    assert "AGENT_NOTES_SESSION" in exc.value.message
    assert "full" in exc.value.message
    assert exc.value.detail["variables"] == ["CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"]


def test_conflicting_harness_variables_fail_claim_without_writing(monkeypatch, project, capsys):
    wi = _file(project.id, "WI090-CONFLICT")
    before = _snapshot(wi["entity_id"], "WI090-CONFLICT")
    _as(monkeypatch, OWNER, None)
    _conflicting_variables(monkeypatch)

    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.claim_work_item(project.id, "WI090-CONFLICT", 600)
    assert exc.value.code == ErrorCode.AMBIGUOUS_SESSION

    capsys.readouterr()
    rc = work_items.cmd_wi_claim(_ns("WI090-CONFLICT", ttl=600))
    assert rc == common.EXIT_CONFLICT
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["error"]["code"] == "AMBIGUOUS_SESSION"
    assert "CODEX_THREAD_ID" in envelope["error"]["message"]
    assert _snapshot(wi["entity_id"], "WI090-CONFLICT") == before


@pytest.mark.parametrize("owner_session", [S1, None])
def test_conflicting_harness_variables_fail_heartbeat_and_release(
    monkeypatch, project, capsys, owner_session
):
    """Session-owned or actor-owned, the lease is left alone, not downgraded."""
    identifier = f"WI090-CONFLICT-{owner_session is None}"
    wi = _claimed(monkeypatch, project.id, identifier, OWNER, owner_session)
    before = _snapshot(wi["entity_id"], identifier)
    _as(monkeypatch, OWNER, None)
    _conflicting_variables(monkeypatch)

    for call in (
        lambda: WorkItemModel.heartbeat_work_item(project.id, identifier, 900),
        lambda: WorkItemModel.release_work_item(project.id, identifier),
    ):
        with pytest.raises(AgentNotesError) as exc:
            call()
        assert exc.value.code == ErrorCode.AMBIGUOUS_SESSION
    for command, extra in (
        (work_items.cmd_wi_heartbeat, {"ttl": 900}),
        (work_items.cmd_wi_release, {}),
    ):
        capsys.readouterr()
        assert command(_ns(identifier, **extra)) == common.EXIT_CONFLICT
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "AMBIGUOUS_SESSION"
    assert _snapshot(wi["entity_id"], identifier) == before


def test_no_session_identity_keeps_the_actor_fallback(monkeypatch, project, capsys):
    _file(project.id, "WI090-NOSESSION")
    _as(monkeypatch, OWNER, None)
    capsys.readouterr()
    assert work_items.cmd_wi_claim(_ns("WI090-NOSESSION", ttl=600)) == common.EXIT_SUCCESS
    out = json.loads(capsys.readouterr().out)
    assert out["lease_session_key"] is None
    assert _lease(out["work_item"]["entity_id"])["session_key"] is None


def test_agent_notes_session_overrides_harness_variables(monkeypatch, project, capsys):
    _file(project.id, "WI090-OVERRIDE")
    _as(monkeypatch, OWNER, S1)
    _conflicting_variables(monkeypatch)

    capsys.readouterr()
    rc = work_items.cmd_wi_claim(_ns("WI090-OVERRIDE", ttl=600))
    assert rc == common.EXIT_SUCCESS
    out = json.loads(capsys.readouterr().out)
    assert out["lease_session_key"] == S1
    assert _lease(out["work_item"]["entity_id"])["session_key"] == S1
    WorkItemModel.heartbeat_work_item(project.id, "WI090-OVERRIDE", 900)
    WorkItemModel.release_work_item(project.id, "WI090-OVERRIDE")


def _drop_presence(session_key: str) -> None:
    """What ``msg prune`` does to a session row after a day."""
    with _conn() as conn:
        conn.execute("DELETE FROM agent_sessions WHERE session_key = %s", (session_key,))
        conn.commit()


def test_bare_session_id_survives_presence_pruning(monkeypatch, project, tmp_path, capsys):
    key = _register(project, "bare-pruned", tmp_path)
    wi = _file(project.id, "WI090-PRUNED")
    _as(monkeypatch, OWNER, "bare-pruned")

    capsys.readouterr()
    assert work_items.cmd_wi_claim(_ns("WI090-PRUNED", ttl=600)) == common.EXIT_SUCCESS
    # The claim reports the full key, so the caller can keep it.
    assert json.loads(capsys.readouterr().out)["lease_session_key"] == key
    assert _lease(wi["entity_id"])["session_key"] == key

    _drop_presence(key)

    # Another bare ID, or the same one as another actor, is still refused.
    _as(monkeypatch, OWNER, "bare-other")
    before = _snapshot(wi["entity_id"], "WI090-PRUNED")
    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.heartbeat_work_item(project.id, "WI090-PRUNED", 900)
    assert exc.value.code == ErrorCode.SESSION_NOT_FOUND
    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.release_work_item(project.id, "WI090-PRUNED")
    assert exc.value.code == ErrorCode.SESSION_NOT_FOUND
    _as(monkeypatch, OTHER, "bare-pruned")
    _assert_refused(project.id, "WI090-PRUNED", wi["entity_id"])
    assert _snapshot(wi["entity_id"], "WI090-PRUNED") == before

    # The holder, by its bare ID, still renews and releases its live lease.
    _as(monkeypatch, OWNER, "bare-pruned")
    lease = WorkItemModel.heartbeat_work_item(project.id, "WI090-PRUNED", 900)
    assert lease["session_key"] == key
    WorkItemModel.release_work_item(project.id, "WI090-PRUNED")
    assert _lease(wi["entity_id"]) is None


def test_pruned_bare_id_still_cannot_claim(monkeypatch, project, tmp_path):
    key = _register(project, "bare-gone", tmp_path)
    _drop_presence(key)
    wi = _file(project.id, "WI090-GONE")
    before = _snapshot(wi["entity_id"], "WI090-GONE")
    _as(monkeypatch, OWNER, "bare-gone")
    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.claim_work_item(project.id, "WI090-GONE", 600)
    assert exc.value.code == ErrorCode.SESSION_NOT_FOUND
    assert _snapshot(wi["entity_id"], "WI090-GONE") == before


def test_pruned_bare_id_matches_only_this_vm(monkeypatch, project):
    """A held key on another VM with the same session ID isn't this caller's."""
    wi = _claimed(monkeypatch, project.id, "WI090-OTHERVM", OWNER, "othervm/claude/shared-id")
    _as(monkeypatch, OWNER, "shared-id")
    before = _snapshot(wi["entity_id"], "WI090-OTHERVM")
    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.heartbeat_work_item(project.id, "WI090-OTHERVM", 900)
    assert exc.value.code == ErrorCode.SESSION_NOT_FOUND
    assert _snapshot(wi["entity_id"], "WI090-OTHERVM") == before


def test_bare_agent_notes_session_is_looked_up(monkeypatch, project, tmp_path):
    key = _register(project, "bare-id", tmp_path)
    wi = _claimed(monkeypatch, project.id, "WI090-BARE", OWNER, "bare-id")
    assert _lease(wi["entity_id"])["session_key"] == key


def test_unknown_session_fails_claim_without_writing(monkeypatch, project):
    wi = _file(project.id, "WI090-UNKNOWN")
    before = _snapshot(wi["entity_id"], "WI090-UNKNOWN")
    _as(monkeypatch, OWNER, "no-such-session")
    with pytest.raises(AgentNotesError) as exc:
        WorkItemModel.claim_work_item(project.id, "WI090-UNKNOWN", 600)
    assert exc.value.code == ErrorCode.SESSION_NOT_FOUND
    assert _snapshot(wi["entity_id"], "WI090-UNKNOWN") == before


def test_unknown_session_is_not_an_ownership_refusal(monkeypatch, project, capsys):
    wi = _claimed(monkeypatch, project.id, "WI090-UNKNOWN2", OWNER, S1)
    before = _snapshot(wi["entity_id"], "WI090-UNKNOWN2")
    _as(monkeypatch, OWNER, "no-such-session")

    for call in (
        lambda: WorkItemModel.heartbeat_work_item(project.id, "WI090-UNKNOWN2", 900),
        lambda: WorkItemModel.release_work_item(project.id, "WI090-UNKNOWN2"),
    ):
        with pytest.raises(AgentNotesError) as exc:
            call()
        assert exc.value.code == ErrorCode.SESSION_NOT_FOUND
    assert _snapshot(wi["entity_id"], "WI090-UNKNOWN2") == before

    capsys.readouterr()
    rc = work_items.cmd_wi_heartbeat(_ns("WI090-UNKNOWN2", ttl=900))
    assert rc == common.EXIT_NOT_FOUND
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "SESSION_NOT_FOUND"
    assert _snapshot(wi["entity_id"], "WI090-UNKNOWN2") == before


def test_sessionless_takeover_clears_the_previous_session(monkeypatch, project):
    wi = _claimed(monkeypatch, project.id, "WI090-CLEAR", OWNER, S1)
    _expire(wi["entity_id"])
    _as(monkeypatch, OWNER, None)
    WorkItemModel.claim_work_item(project.id, "WI090-CLEAR", 600)
    assert _lease(wi["entity_id"])["session_key"] is None


@pytest.mark.parametrize("action", ["claim", "heartbeat", "release"])
def test_session_lookups_finish_before_any_row_lock(monkeypatch, project, tmp_path, action):
    """No session lookup (it may borrow a pool connection) runs under the item lock."""
    identifier = f"WI090-ORDER-{action}"
    _register(project, "order", tmp_path)
    if action == "claim":
        _file(project.id, identifier)
        _as(monkeypatch, OWNER, "order")
    else:
        _claimed(monkeypatch, project.id, identifier, OWNER, "order")

    events: list[str] = []
    real_resolve = messaging.resolve_session
    real_lock = _seal.lock_row

    def resolve(*args, **kwargs):
        events.append("resolve")
        return real_resolve(*args, **kwargs)

    def lock(*args, **kwargs):
        events.append("lock")
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(messaging, "resolve_session", resolve)
    monkeypatch.setattr(_seal, "lock_row", lock)

    if action == "claim":
        WorkItemModel.claim_work_item(project.id, identifier, 600)
    elif action == "heartbeat":
        WorkItemModel.heartbeat_work_item(project.id, identifier, 900)
    else:
        WorkItemModel.release_work_item(project.id, identifier)

    assert "lock" in events and "resolve" in events
    assert max(i for i, e in enumerate(events) if e == "resolve") < events.index("lock")
