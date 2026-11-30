-- Plan 026 Phase 4 (D5), step 1 of 2: keep the regista ids as provenance.
--
-- Migrations 810 and 830 added `work_items.regista_work_item_id` and
-- `memories.regista_note_id` for the regista write-through, which Plan 026 D1
-- deleted. Migration 871 drops those columns. The ids are provenance, so this
-- migration first copies every non-null one into `regista_provenance`, keyed
-- by the row's stable local identity: `work_items.entity_id` (the op-log
-- identity) and `memories.id`.
--
-- This step is additive. Code that still reads the columns keeps working, and
-- code that reads this table works whether or not 871 has run. Rollout order:
-- apply 870, deploy the code that reads this table to every host, then apply
-- 871. An old seal running after 871 would read a null regista id and write
-- append-only ops that differ from the ones it should have written.
--
-- Why a side table: it sits outside the `work_items` cache, so neither a
-- fold, `fold_all_work_items`, `rebuild-cache` nor the verifier can rewrite
-- or flag it, and the copy only reads the source tables, so no trigger fires
-- (`wi_status_changed`, `memories_updated_at`) and no `change_log` or
-- `updated_at` changes. The seal (`core/work_item/_seal.py`) and the knowledge
-- provider read it.
--
-- Idempotent: the copy is guarded on the columns existing and skips rows
-- already recorded.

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
BEGIN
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
