-- Plan 026 Phase 4 (D5), step 2 of 2: drop the regista mirror columns.
--
-- Drops `work_items.regista_work_item_id` / `pending_sync` and
-- `memories.regista_note_id` / `pending_sync` (migrations 810 and 830) with
-- their four partial indexes. Nothing writes them since Plan 026 D1.
--
-- Apply only after 870 and after every host runs code that reads
-- `regista_provenance` instead of the columns (the seal and the knowledge
-- provider). Rollout: apply 870, deploy everywhere, apply 871.
--
-- Both tables are locked first, in a fixed order, so no writer can change a
-- row between the checks, the copy and the drop. `lock_timeout` makes a long
-- reader fail the migration instead of queueing every query behind it; just
-- re-run. Then:
--   1. D5's precondition: refuse if any row has `pending_sync = true`;
--   2. a top-up copy into `regista_provenance` (870 already copied; this
--      catches any id set in between);
--   3. the drops.
-- A refusal rolls the runner's transaction back and changes nothing.
--
-- Forward-only and idempotent: each step is guarded on its column still
-- existing. The `imported_from_regista` marker lives in `change_log` payloads
-- and is untouched.

SET LOCAL lock_timeout = '5s';

LOCK TABLE work_items, memories IN ACCESS EXCLUSIVE MODE;

DO $$
DECLARE
    _pending BIGINT;
BEGIN
    IF to_regclass('regista_provenance') IS NULL THEN
        RAISE EXCEPTION '871: regista_provenance is missing; apply 870 first';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'work_items'::regclass
                 AND attname = 'pending_sync' AND NOT attisdropped) THEN
        EXECUTE 'SELECT count(*) FROM work_items WHERE pending_sync' INTO _pending;
        IF _pending > 0 THEN
            RAISE EXCEPTION
                '871: % work_items row(s) have pending_sync = true; Plan 026 D5 requires zero before the drop',
                _pending;
        END IF;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_attribute
               WHERE attrelid = 'memories'::regclass
                 AND attname = 'pending_sync' AND NOT attisdropped) THEN
        EXECUTE 'SELECT count(*) FROM memories WHERE pending_sync' INTO _pending;
        IF _pending > 0 THEN
            RAISE EXCEPTION
                '871: % memories row(s) have pending_sync = true; Plan 026 D5 requires zero before the drop',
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
