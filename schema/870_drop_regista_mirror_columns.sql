-- Plan 026 Phase 4 (D5): drop the regista mirror columns.
--
-- Migrations 810 and 830 added `regista_work_item_id` / `pending_sync` to
-- `work_items` and `regista_note_id` / `pending_sync` to `memories`, with one
-- partial index each, for the regista write-through. That path was deleted in
-- Plan 026 D1; nothing writes these columns any more.
--
-- The regista ids are provenance, so they are moved, not discarded. Before the
-- drop, every non-null id is copied into `regista_provenance`, keyed by the
-- row's stable local identity: `work_items.entity_id` (the op-log identity)
-- and `memories.id`. The table sits outside the `work_items` cache, so neither
-- a fold, `fold_all_work_items`, `rebuild-cache` nor the verifier can rewrite
-- or flag it, and the copy fires no trigger (`wi_status_changed` and
-- `memories_updated_at` are on the source tables, which are only read). The
-- seal (`core/work_item/_seal.py`) reads it, so a regista-era row sealed after
-- this migration still gets the `{identifier, regista_work_item_id}` create
-- stub whose op_id is the row's entity_id.
--
-- D5 requires `pending_sync = true` on zero rows before the drop. The
-- migration checks it and refuses otherwise; the transaction then rolls back
-- and nothing changes.
--
-- Forward-only and idempotent: each step is guarded on the column still
-- existing, so a re-run is a no-op. The `imported_from_regista` marker lives
-- in `change_log` payloads and is untouched.

-- Dropping a column takes ACCESS EXCLUSIVE on the table. Fail fast instead of
-- queueing every reader behind a long-running transaction; just re-run.
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS regista_provenance (
    entity_kind  TEXT        NOT NULL,  -- 'work_item' | 'memory'
    local_id     TEXT        NOT NULL,  -- work_items.entity_id | memories.id
    regista_id   UUID        NOT NULL,  -- regista work-item id | note entity id
    project_id   INTEGER     NOT NULL,  -- for lookup; no FK, provenance outlives rows
    label        TEXT        NOT NULL,  -- work-item identifier | memory name, when copied
    recorded_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (entity_kind, local_id)
);

DO $$
DECLARE
    _pending BIGINT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'work_items'::regclass
                 AND attname = 'pending_sync' AND NOT attisdropped) THEN
        EXECUTE 'SELECT count(*) FROM work_items WHERE pending_sync' INTO _pending;
        IF _pending > 0 THEN
            RAISE EXCEPTION
                '870: % work_items row(s) have pending_sync = true; Plan 026 D5 requires zero before the drop',
                _pending;
        END IF;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'memories'::regclass
                 AND attname = 'pending_sync' AND NOT attisdropped) THEN
        EXECUTE 'SELECT count(*) FROM memories WHERE pending_sync' INTO _pending;
        IF _pending > 0 THEN
            RAISE EXCEPTION
                '870: % memories row(s) have pending_sync = true; Plan 026 D5 requires zero before the drop',
                _pending;
        END IF;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'work_items'::regclass
                 AND attname = 'regista_work_item_id' AND NOT attisdropped) THEN
        EXECUTE $sql$
            INSERT INTO regista_provenance (entity_kind, local_id, regista_id, project_id, label)
            SELECT 'work_item', entity_id, regista_work_item_id, project_id, identifier
            FROM work_items
            WHERE regista_work_item_id IS NOT NULL
            ON CONFLICT (entity_kind, local_id) DO NOTHING
        $sql$;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'memories'::regclass
                 AND attname = 'regista_note_id' AND NOT attisdropped) THEN
        EXECUTE $sql$
            INSERT INTO regista_provenance (entity_kind, local_id, regista_id, project_id, label)
            SELECT 'memory', id::text, regista_note_id, project_id, name
            FROM memories
            WHERE regista_note_id IS NOT NULL
            ON CONFLICT (entity_kind, local_id) DO NOTHING
        $sql$;
    END IF;
END $$;

DROP INDEX IF EXISTS idx_work_items_regista_id;
DROP INDEX IF EXISTS idx_work_items_pending_sync;
DROP INDEX IF EXISTS idx_memories_regista_note_id;
DROP INDEX IF EXISTS idx_memories_pending_sync;

ALTER TABLE work_items
    DROP COLUMN IF EXISTS regista_work_item_id,
    DROP COLUMN IF EXISTS pending_sync;

ALTER TABLE memories
    DROP COLUMN IF EXISTS regista_note_id,
    DROP COLUMN IF EXISTS pending_sync;
