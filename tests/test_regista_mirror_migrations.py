"""Migrations 870 and 871 (Plan 026 Phase 4, D5): the regista mirror columns.

870 copies the regista ids into ``regista_provenance`` (additive). 871 locks
both tables, refuses while anything is ``pending_sync``, tops the copy up and
drops the columns. Rollout is 870, then the code that reads the table on every
host, then 871, so this code must work on both schemas.

Each test builds a scratch database in the session's Postgres container from
every migration *before* 870, seeds the row shapes production holds, then
applies the migrations through the real runner. The shapes:

- a regista-era work item that was never sealed (cache row, no op chain);
- a regista-era work item already sealed at the Plan 025 cutover;
- a natively filed item that was mirrored to regista (its op chain folds to the
  cache, so the seal never ran and no op carries its regista id);
- a native item that never had a regista id;
- memories with and without a ``regista_note_id``, active and superseded.

The regista ids must survive the drop, a full refold of the cache, the
cross-project ``rebuild-cache``, and a lazy seal on either schema, and the
knowledge provider's v1 output must not change across 871.
"""

from __future__ import annotations

import os
import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from agent_notes.core import db as coredb
from agent_notes.core import kernel
from agent_notes.core.cross_project import rebuild_cross_project_cache
from agent_notes.core.verifier import verify_cache, verify_entity
from agent_notes.core.work_item import _seal
from agent_notes.core.work_item_model import WorkItemModel
from agent_notes.knowledge_provider import AgentNotesKnowledgeProvider, KnowledgeScope
from agent_notes.scripts import migrate
from tests.conftest import SCHEMA_DIR, ephemeral_db  # noqa: F401

M870 = SCHEMA_DIR / "870_regista_provenance.sql"
M871 = SCHEMA_DIR / "871_drop_regista_mirror_columns.sql"
MIRROR_COLUMNS = {
    ("work_items", "regista_work_item_id"),
    ("work_items", "pending_sync"),
    ("memories", "regista_note_id"),
    ("memories", "pending_sync"),
}
MIRROR_INDEXES = {
    "idx_work_items_regista_id",
    "idx_work_items_pending_sync",
    "idx_memories_regista_note_id",
    "idx_memories_pending_sync",
}


@pytest.fixture
def pre_870_db(ephemeral_db):  # noqa: F811
    """A scratch database at the schema just before 870; the pool points at it."""
    name = f"m870_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(ephemeral_db, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    dsn = make_conninfo(ephemeral_db, dbname=name)
    for path in sorted(SCHEMA_DIR.glob("*.sql")):
        if path.name >= M870.name:
            continue
        with psycopg.connect(dsn) as conn, conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))

    saved_pool, saved_dsn = coredb._pool, os.environ.get("AGENT_NOTES_DSN")
    coredb._pool = None
    os.environ["AGENT_NOTES_DSN"] = dsn
    try:
        yield dsn
    finally:
        if coredb._pool is not None:
            coredb._pool.close()
        coredb._pool = saved_pool
        if saved_dsn is None:
            os.environ.pop("AGENT_NOTES_DSN", None)
        else:
            os.environ["AGENT_NOTES_DSN"] = saved_dsn
        with psycopg.connect(ephemeral_db, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def _connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, row_factory=dict_row)


def _seed(dsn: str) -> dict:
    """Seed the production row shapes; return the expected provenance."""
    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    project = coredb.get_or_create_project(
        ws.id, slug="m870", name="m870", repo_root="/projects/m870"
    )
    coredb.add_vocabulary(ws.id, "memory_type", "note")
    ids = {key: str(uuid.uuid4()) for key in ("A", "B", "C", "M1", "M2")}
    with _connect(dsn) as conn:
        body_hash = kernel.store_blob(conn, "body")

        def cache_row(identifier: str, entity_id: str, regista_id: str | None) -> None:
            conn.execute(
                """
                INSERT INTO work_items
                    (entity_id, project_id, identifier, title, body_hash, kind, status,
                     severity, regista_work_item_id)
                VALUES (%s, %s, %s, %s, %s, 'bug', 'in_progress', 'high', %s)
                """,
                (entity_id, project.id, identifier, f"title {identifier}", body_hash, regista_id),
            )

        def regista_entity_id(identifier: str, regista_id: str) -> str:
            payload = {"identifier": identifier, "regista_work_item_id": regista_id}
            return kernel._make_op_id("work_item", "create", payload, [])

        # A: regista-era, never sealed.
        e_a = regista_entity_id("M870-A", ids["A"])
        cache_row("M870-A", e_a, ids["A"])

        # B: regista-era, sealed at the cutover (the pre-870 seal's two ops).
        e_b = regista_entity_id("M870-B", ids["B"])
        cache_row("M870-B", e_b, ids["B"])
        row_b = conn.execute("SELECT * FROM work_items WHERE entity_id = %s", (e_b,)).fetchone()
        stub = kernel.commit_op(
            conn,
            entity_id=e_b,
            entity_type="work_item",
            op_type="create",
            payload={"identifier": "M870-B", "regista_work_item_id": ids["B"]},
            actor_id="service:test",
        )
        sealed = {f: row_b[f] for f in _seal.SEALED_FIELDS}
        sealed["embedding"] = None
        kernel.commit_op(
            conn,
            entity_id=e_b,
            entity_type="work_item",
            op_type="snapshot",
            payload={
                "sealed_state": sealed,
                "reason": _seal.SEAL_REASON,
                "regista_work_item_id": ids["B"],
                "after_lamport": 0,
            },
            parent_op_ids=[stub["op_id"]],
            actor_id="service:test",
        )

        # C: filed natively, later mirrored to regista; the fold matches.
        create = kernel.commit_op(
            conn,
            entity_id=None,
            entity_type="work_item",
            op_type="create",
            payload={
                "project_id": project.id,
                "identifier": "M870-C",
                "title": "native then mirrored",
                "body_hash": body_hash,
                "kind": "todo",
                "status": "open",
            },
            actor_id="service:test",
        )
        e_c = create["entity_id"]
        kernel.fold_work_item(conn, e_c)
        conn.execute(
            "UPDATE work_items SET regista_work_item_id = %s WHERE entity_id = %s",
            (ids["C"], e_c),
        )

        # D: native only.
        d = kernel.commit_op(
            conn,
            entity_id=None,
            entity_type="work_item",
            op_type="create",
            payload={
                "project_id": project.id,
                "identifier": "M870-D",
                "title": "native only",
                "body_hash": body_hash,
                "kind": "todo",
                "status": "open",
            },
            actor_id="service:test",
        )
        kernel.fold_work_item(conn, d["entity_id"])

        def memory(name: str, active: bool, note_id: str | None) -> int:
            return conn.execute(
                """
                INSERT INTO memories
                    (workspace_id, project_id, name, memory_type, body, active, regista_note_id)
                VALUES (%s, %s, %s, 'note', 'b', %s, %s) RETURNING id
                """,
                (ws.id, project.id, name, active, note_id),
            ).fetchone()["id"]

        m1 = memory("signed-note", True, ids["M1"])
        m2 = memory("signed-old", False, ids["M2"])
        memory("native-note", True, None)
        conn.commit()

        for entity_id in (e_b, e_c, d["entity_id"]):
            row = conn.execute(
                "SELECT * FROM work_items WHERE entity_id = %s", (entity_id,)
            ).fetchone()
            assert _seal.drift(conn, row)[1] == []
        row_a = conn.execute("SELECT * FROM work_items WHERE entity_id = %s", (e_a,)).fetchone()
        assert _seal.drift(conn, row_a)[1] == ["op_chain"]

    return {
        "project": project,
        "entity": {"A": e_a, "B": e_b, "C": e_c, "D": d["entity_id"]},
        "memory": {"M1": str(m1), "M2": str(m2)},
        "provenance": {
            ("work_item", e_a, ids["A"]),
            ("work_item", e_b, ids["B"]),
            ("work_item", e_c, ids["C"]),
            ("memory", str(m1), ids["M1"]),
            ("memory", str(m2), ids["M2"]),
        },
    }


def _provenance(dsn: str) -> set[tuple[str, str, str]]:
    with _connect(dsn) as conn:
        rows = conn.execute(
            "SELECT entity_kind, local_id, regista_id FROM regista_provenance"
        ).fetchall()
    return {(r["entity_kind"], r["local_id"], str(r["regista_id"])) for r in rows}


def _snapshot(dsn: str) -> dict:
    """Everything the migration must not touch on the source tables."""
    with _connect(dsn) as conn:
        return {
            "work_items": conn.execute(
                "SELECT entity_id, title, status, updated_at, closed_at FROM work_items "
                "ORDER BY entity_id"
            ).fetchall(),
            "memories": conn.execute(
                "SELECT id, name, active, updated_at FROM memories ORDER BY id"
            ).fetchall(),
            "change_log": conn.execute("SELECT count(*) AS n FROM change_log").fetchone()["n"],
            "op_log": conn.execute("SELECT count(*) AS n FROM op_log").fetchone()["n"],
        }


def _mirror_columns(dsn: str) -> set[tuple[str, str]]:
    with _connect(dsn) as conn:
        rows = conn.execute(
            """
            SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name IN ('work_items', 'memories')
            """
        ).fetchall()
    return {(r["table_name"], r["column_name"]) for r in rows} & MIRROR_COLUMNS


def _mirror_indexes(dsn: str) -> set[str]:
    with _connect(dsn) as conn:
        rows = conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
        ).fetchall()
    return {r["indexname"] for r in rows} & MIRROR_INDEXES


def _assert_lazy_seal_keeps_the_regista_id(dsn: str, seeded: dict) -> None:
    """The never-sealed item seals on its first native write, with its id."""
    project, entity_a = seeded["project"], seeded["entity"]["A"]
    rid_a = next(r for _k, e, r in seeded["provenance"] if e == entity_a)
    out = WorkItemModel.update_work_item(project.id, "M870-A", severity="low")
    assert out["severity"] == "low"
    assert out["status"] == "in_progress"
    with _connect(dsn) as conn:
        ops = kernel._get_entity_ops(conn, entity_a)
    assert [o["op_type"] for o in ops[:2]] == ["create", "snapshot"]
    # The create stub hashes {identifier, regista_work_item_id}: its op_id is
    # the legacy entity_id only if the seal found the id.
    assert ops[0]["op_id"] == entity_a
    assert ops[0]["payload"]["regista_work_item_id"] == rid_a
    assert ops[1]["payload"]["regista_work_item_id"] == rid_a
    assert verify_entity(entity_a).ok()
    assert verify_cache(entity_id=entity_a).ok()


def test_870_copies_the_ids_and_changes_nothing_else(pre_870_db):
    seeded = _seed(pre_870_db)
    before = _snapshot(pre_870_db)

    migrate._run_file(pre_870_db, M870)

    assert _provenance(pre_870_db) == seeded["provenance"]
    # Additive: the columns and indexes stay for code that still reads them,
    # and no source row, trigger-maintained timestamp, change_log or op_log
    # row changed.
    assert _mirror_columns(pre_870_db) == MIRROR_COLUMNS
    assert _mirror_indexes(pre_870_db) == MIRROR_INDEXES
    assert _snapshot(pre_870_db) == before
    with _connect(pre_870_db) as conn:
        labels = conn.execute(
            "SELECT entity_kind, label FROM regista_provenance ORDER BY entity_kind, label"
        ).fetchall()
    assert [(r["entity_kind"], r["label"]) for r in labels] == [
        ("memory", "signed-note"),
        ("memory", "signed-old"),
        ("work_item", "M870-A"),
        ("work_item", "M870-B"),
        ("work_item", "M870-C"),
    ]


def test_new_code_on_the_870_only_schema(pre_870_db):
    # The state between "apply 870" and "apply 871": the columns still exist,
    # and this code reads the side table instead of them.
    seeded = _seed(pre_870_db)
    migrate._run_file(pre_870_db, M870)

    _assert_lazy_seal_keeps_the_regista_id(pre_870_db, seeded)
    with _connect(pre_870_db) as conn:
        kernel.fold_all_work_items(conn)
        conn.commit()
    for key in ("A", "B", "C", "D"):
        assert verify_cache(entity_id=seeded["entity"][key]).ok()
    assert _provenance(pre_870_db) == seeded["provenance"]

    scope = KnowledgeScope("default", "m870")
    item = AgentNotesKnowledgeProvider().detail(scope, "signed-note").item
    assert item is not None
    rid_m1 = next(r for _k, e, r in seeded["provenance"] if e == seeded["memory"]["M1"])
    assert item.entity_ref == rid_m1


def test_871_tops_up_then_drops(pre_870_db):
    seeded = _seed(pre_870_db)
    migrate._run_file(pre_870_db, M870)
    # An id set after 870 ran (nothing does this now) is caught by the top-up.
    late = str(uuid.uuid4())
    with _connect(pre_870_db) as conn:
        conn.execute(
            "UPDATE work_items SET regista_work_item_id = %s WHERE entity_id = %s",
            (late, seeded["entity"]["D"]),
        )
        conn.commit()
    before = _snapshot(pre_870_db)

    migrate._run_file(pre_870_db, M871)

    assert _mirror_columns(pre_870_db) == set()
    assert _mirror_indexes(pre_870_db) == set()
    assert _provenance(pre_870_db) == seeded["provenance"] | {
        ("work_item", seeded["entity"]["D"], late)
    }
    assert _snapshot(pre_870_db) == before


def test_provenance_survives_rebuilds_and_a_lazy_seal_after_871(pre_870_db):
    seeded = _seed(pre_870_db)
    migrate._run_file(pre_870_db, M870)
    migrate._run_file(pre_870_db, M871)

    # Rebuild the local cache from the op-log, and the cross-project cache.
    with _connect(pre_870_db) as conn:
        kernel.fold_all_work_items(conn)
        conn.commit()
    rebuild_cross_project_cache()
    assert _provenance(pre_870_db) == seeded["provenance"]

    _assert_lazy_seal_keeps_the_regista_id(pre_870_db, seeded)

    # Another full refold changes neither the rows nor the provenance.
    with _connect(pre_870_db) as conn:
        kernel.fold_all_work_items(conn)
        conn.commit()
    assert _provenance(pre_870_db) == seeded["provenance"]
    for key in ("B", "C", "D"):
        assert verify_cache(entity_id=seeded["entity"][key]).ok()


def _provider_output(scope: KnowledgeScope) -> dict:
    """The provider's v1 payloads, minus the per-call ``observed_at`` stamp."""
    provider = AgentNotesKnowledgeProvider()
    out = {
        "browse": provider.browse(scope).to_dict(),
        "detail_signed": provider.detail(scope, "signed-note").to_dict(),
        "detail_native": provider.detail(scope, "native-note").to_dict(),
        "search": provider.search(scope, "note").to_dict(),
        "index": provider.index_health(scope).to_dict(),
    }
    for payload in out.values():
        payload["status"].pop("observed_at")
    return out


def test_knowledge_provider_v1_output_is_the_same_before_and_after_871(pre_870_db):
    seeded = _seed(pre_870_db)
    rid_m1 = next(r for _k, e, r in seeded["provenance"] if e == seeded["memory"]["M1"])
    scope = KnowledgeScope("default", "m870")
    migrate._run_file(pre_870_db, M870)
    before = _provider_output(scope)

    migrate._run_file(pre_870_db, M871)
    after = _provider_output(scope)

    assert after == before
    # It is also what the pre-Phase-4 provider computed from regista_note_id:
    # a regista-linked note names regista, with state unknown (the read does
    # not verify regista's event chain); a native note is current.
    signed = after["detail_signed"]["item"]
    assert signed["entity_ref"] == rid_m1
    assert signed["authority"] == "regista"
    assert signed["authority_state"] == "unknown"
    assert after["detail_signed"]["status"]["state"] == "unknown"
    native = after["detail_native"]["item"]
    assert native["entity_ref"] is None
    assert native["authority"] == "agent-notes-native"
    assert native["authority_state"] == "current"
    # Two active notes, one signed. The superseded signed note is inactive and
    # not counted.
    index = after["index"]["index"]
    assert (index["exact_records"], index["signed_records"], index["native_records"]) == (2, 1, 1)
    assert index["pending_sync"] == 0
    assert after["browse"]["status"]["state"] == "partial"
    assert any("unverified projection" in f for f in after["browse"]["status"]["findings"])


def test_871_refuses_while_a_row_is_pending_sync(pre_870_db):
    seeded = _seed(pre_870_db)
    migrate._run_file(pre_870_db, M870)
    with _connect(pre_870_db) as conn:
        conn.execute("UPDATE memories SET pending_sync = true WHERE name = 'native-note'")
        conn.commit()

    with pytest.raises(psycopg.errors.RaiseException, match="pending_sync"):
        migrate._run_file(pre_870_db, M871)

    # The transaction rolled back: the columns and indexes are intact, and so
    # is 870's copy.
    assert _mirror_columns(pre_870_db) == MIRROR_COLUMNS
    assert _mirror_indexes(pre_870_db) == MIRROR_INDEXES
    assert _provenance(pre_870_db) == seeded["provenance"]


def test_871_refuses_without_870(pre_870_db):
    _seed(pre_870_db)
    with pytest.raises(psycopg.errors.RaiseException, match="apply 870 first"):
        migrate._run_file(pre_870_db, M871)
    assert _mirror_columns(pre_870_db) == MIRROR_COLUMNS


def test_871_fails_fast_while_another_session_holds_a_table(pre_870_db):
    _seed(pre_870_db)
    migrate._run_file(pre_870_db, M870)
    with psycopg.connect(pre_870_db) as holder:
        holder.execute("SELECT 1 FROM memories LIMIT 1")  # ACCESS SHARE until rollback
        with pytest.raises(psycopg.errors.LockNotAvailable):
            migrate._run_file(pre_870_db, M871)
        holder.rollback()
    assert _mirror_columns(pre_870_db) == MIRROR_COLUMNS
    migrate._run_file(pre_870_db, M871)
    assert _mirror_columns(pre_870_db) == set()


def test_reruns_are_no_ops(pre_870_db):
    seeded = _seed(pre_870_db)
    for path in (M870, M871, M870, M871):
        migrate._run_file(pre_870_db, path)
    assert _provenance(pre_870_db) == seeded["provenance"]
    assert _mirror_columns(pre_870_db) == set()
