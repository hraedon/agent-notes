-- WI-090: a work-item lease belongs to the session that claimed it.
--
-- `work-item claim` records the claiming session's key ('<vm>/<harness>/<id>',
-- the same key as `agent_sessions.session_key`) on the lease. Heartbeat and
-- release then require that session (and the claiming actor); a lease with a
-- NULL session_key -- every lease written before this migration, and a claim
-- made where no session resolves -- falls back to the claiming actor alone.
--
-- No foreign key to agent_sessions: sessions are reaped after a day, and a
-- reaped session must still own its lease until the lease is released, swept
-- or taken over by a claim after it expires.
--
-- Forward-only and idempotent: existing leases keep a NULL session and their
-- current actor-only ownership.

ALTER TABLE work_item_leases ADD COLUMN IF NOT EXISTS session_key TEXT;
