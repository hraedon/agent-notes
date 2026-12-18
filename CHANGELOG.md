# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- Message-backed work-item reviews record a digest of the title and body
  used to assemble the review prompt. The text view of `review show` flags changed or
  missing requirements evidence. Shortened requests support a separate
  comparison of the full text. If a title and body cannot be confirmed
  together the request stops before enqueue. The review gate is unchanged.
- [Review handoffs](docs/review-handoffs.md) include separate delivery,
  execution and evidence fields, optional exact commit checks on
  `review show`, and local Git file references with
  `agent-notes evidence create` and `agent-notes evidence verify`.
- **`--body -` / `--append-body -` read the body from stdin** on `work-item`
  and `breadcrumb` `file`/`update`, `work-item request`, and `memory`
  `add`/`update` (WI-100). The bytes are decoded as UTF-8 whatever the
  console code page (a BOM is dropped, line endings become LF); a body that
  isn't UTF-8 fails with `VALIDATION_FAILED` before anything is written.
- **`confer-plan` skill:** a read-only, multi-lineage plan conferral before
  high-risk or multi-repo work (WI-100).

### Changed

- A review targeting the same Windows machine stops before enqueue.
  Reviewers still check their own platform. Text views keep unverified
  peer instructions out of the verdict. A work-item review from an older
  worker can lack the request number needed for verification. Upgrade
  readers first and check the installed artifact before relying on it.
- **Work-item JSON output omits the generated `embedding` vector** on every
  write and read path, `work-item diagnose --json` included (WI-100).
- **CLI JSON on stdout is ASCII-escaped.** `msg`, `checkout`, `contract`,
  `export` and the common output helper wrote raw non-ASCII, which crashed on
  a cp1252 pipe or was misread by a consumer decoding with another code page
  (PowerShell's `ConvertFrom-Json`). Escaped JSON parses the same everywhere.
- **`suite.env` parsing matches agent-capability-broker's `cred_vault`.** An
  unquoted value loses a trailing ` # comment` (a `#` with no whitespace
  before it, as in a URL fragment, is kept); a quoted value ends at its
  closing quote. Both repos test against the same
  `tests/fixtures/suite_env_vectors.json` (WI-098).

### Fixed

- **A work-item lease belongs to the session that claimed it (WI-090).**
  `work-item heartbeat` and `release` matched the lease by item alone, so
  another actor or another session could renew or drop someone else's lease
  and let the item run twice. `claim` now records the claiming session in
  `work_item_leases.session_key`, and heartbeat and release need that session
  and the claiming actor. The session comes only from `AGENT_NOTES_SESSION`
  (inherited by child processes) or the harness's own session variable, never
  from the working directory. Harness variables that disagree (and no
  `AGENT_NOTES_SESSION`) fail claim, heartbeat and release with
  `AMBIGUOUS_SESSION`, naming the variables. `claim --json` reports the
  recorded key as `lease_session_key`; a bare `AGENT_NOTES_SESSION` ID keeps
  working for heartbeat and release after its presence row is pruned. A
  lease with no session (written before this change, or claimed with no
  session identity at all) is held by its actor. An expired lease keeps its owner
  until a claim takes it over. A refusal writes nothing and returns the new
  `LEASE_NOT_OWNED` error code (exit 4), with the holder and the caller in
  `detail`; a session that can't be looked up fails with `SESSION_NOT_FOUND`
  (or `AMBIGUOUS_SESSION`, `VM_ID_UNRESOLVED`) instead. Apply migration `862`,
  and run the new code on **every host before relying on session ownership**:
  a claim by older code that takes over an expired lease keeps the previous
  holder's session on it.
- **An exact-ID `find` outside project scope returns every match** (WI-102).
  Identifiers are unique only within a project, but `work-item find` and
  `breadcrumb find` with `--scope workspace` or `--scope global` asked for one
  row, so `--text WI-001` silently showed an arbitrary project's WI-001. They
  now return all of them (up to the query cap of 200), and the text output
  names where each one lives: `sf2/WI-001` in a workspace, `default/sf2/WI-001`
  globally. JSON rows already carried `project_slug` and `workspace_id`. An
  identifier-shaped query (`WI-102`, `BC-025`, a custom `WI-RETRY`) is tried
  as an exact identifier first, so it needs no embedding; a plain word stays a
  text search. An explicit `--limit` caps the cross-project lookup, and a
  note on stderr says when the cap may have dropped matches.
- **Redirected output is UTF-8 on Windows** (WI-094). A pipe or file got the
  ANSI code page (cp1252), so `work-item review --help` crashed on its arrows
  and hook, orient and `work-item get` text reached harnesses with non-cp1252
  characters mangled. The CLI and `agent-notes-hook` now switch redirected
  stdout/stderr to UTF-8 at startup. An interactive console and an explicit
  `PYTHONIOENCODING` (when Python honours it) are left alone. Text captured
  by Windows PowerShell is decoded with `[Console]::OutputEncoding`; set it
  to UTF-8 to read non-ASCII text output.
- **The OpenCode plugin decodes CLI output as a stream.** A per-chunk
  `toString()` turned a UTF-8 character split across two pipe chunks into
  replacement characters, after the mailbox message had been claimed.
- **Repeated work-item ops no longer collide.** An `op_id` was a pure content
  hash and every native op parents the entity, so a second identical
  heartbeat (same actor and TTL), a field set back to an earlier value, a
  repeated force-close or the same review note twice hit the `op_log.op_id`
  unique constraint and failed. Every op but `create` now hashes its own
  lamport (`op_seq` in the payload); `verify` checks it matches the stored
  `lamport`. Existing ops verify unchanged. Root ops (`request`, `wait`,
  `add_link`) are named by their own op_id, so an entity is still the hash of
  its first op and a repeated link is a new entity, not a second root.
- **Concurrent memory attribute updates keep each other's keys.**
  `memory update --attributes` and `mark_gaps_filed` lock the row before
  their read-merge-write; two concurrent updates used to drop one side's keys.
- **Mailbox delivery is at-least-once.** Harness hooks (both
  `agent-notes-hook` and the older `agent-notes codex-hook`), `msg inbox
  --claim` and `msg await` commit a claim only after the messages are written
  out. A hook killed, timed out or cut off before its output leaves the
  messages for the next prompt instead of claimed and never shown; a commit
  that fails after the write shows them again (`msg` prints a warning on
  stderr, keeping stdout one document). `review request --wait` prints the
  verdict the same way. The dispatcher waits up to 5 s for a reader holding a
  wake message, so a reader that rolls back doesn't lose the wake; the Stop
  hook skips a held row.
- **An unreachable mailbox is reported.** Hooks still fail open, but a
  session whose hook can't reach Postgres (connect, auth, capacity or pool
  timeout failures) is told once, in the injected context, until a hook for it
  reaches the mailbox again. Stop hooks stay silent. Query timeouts,
  deadlocks and hook bugs are logged as before, not reported as outages.
- Work-item readiness keeps dependents blocked while prerequisites are in
  progress, deferred, blocked or under review. Apply migration `861`.
- Memory body updates refresh their search embedding atomically and record the
  changed audit fields; metadata-only edits preserve the existing embedding.
- Doctor tests isolate operator harness state and check the resolved Codex path.
- Declare the `python-frontmatter` dependency required by the shipped
  `agent-notes-import-reflections` command.

### Added

- **Warm embedding service:** `agent-notes-embed-server` keeps the model
  loaded (127.0.0.1:8766). With `AGENT_NOTES_EMBED_URL` set (env or suite.env)
  every embedding call uses it, so `search`, `memory search|recall` and writes
  drop from ~9s to ~0.5s. Vectors are identical to in-process; an unreachable
  service falls back to in-process with a warning, and a service on another
  model fails the call. `doctor` reports `embedding_service`. The shared
  deployment is k8s (`deploy/k8s/embed/`: image, manifests, build script)
  behind the internal ingress with `AGENT_NOTES_EMBED_TOKEN` as a bearer
  token; per-host units are `deploy/agent-notes-embed.service` and
  `deploy/windows/agent-notes-embed.ps1`.
- **Memory tiers (Plan 025 Phase 2):** memories now live at `repo`, `vm`, or
  `global` scope. `memory add|get|update|delete --scope repo|vm|global [--vm ID]`;
  `memory list|search|recall --scope ...|composed` (`search` and the new `recall`
  default to `composed`: one similarity query over repo, vm, and global, repo >
  vm > global on name collisions, hidden entries in `shadows`). `--scope vm|global`
  works outside a registered repo. VM ID: `--vm`, then `AGENT_NOTES_VM`
  (env or suite.env), then the short hostname; generated hostnames (pods,
  containers, `localhost`) are refused. `doctor` reports the resolved ID.
- **orient:** additive `memories_vm` / `memories_global` sections (cap 3 each,
  `--full` / `--limit` as for the other sections), `vm`, and `--vm`. Outside a
  registered repo, orient succeeds with just those sections (`project` is null).
- **Schema 850:** `projects.kind` (`repo`|`vm`|`global`). Run the migration
  before upgrading clients. The synthetic rows are excluded from every project
  listing (`workspace list`, web UI, export `projects`, project resolution by slug
  or path); `export` carries them separately under `memory_scopes`.

### Removed

- **Regista write-through (Plan 026 D1).** The native op-log is the only write
  path. Removed the `outbox`, `projection`, `migrate-to-regista`,
  `memory rebuild-from-regista` and `memory check-drift` commands. A hidden
  `agent-notes outbox ...` no-op briefly kept old per-repo Stop hooks from
  exiting 2; it was removed in Phase 3 (below).
  `AGENT_NOTES_REGISTA_WRITES` / `regista.writes_enabled` now makes every write
  fail with `RETIRED_SETTING`. `REGISTA_DSN`, `REGISTA_KEY_PATH` and
  `REGISTA_REQUIRE_SSL` are no longer read. `doctor --json` drops its `regista`
  block and never reports `degraded`; a new `retired_settings` check fails
  while the writes setting is on, and `legacy_outbox` fails while the old
  outbox directory still holds queued files (archive them).
- **Hindsight memory engine (Plan 026 D6).** Native is the only memory engine.
  The `memory-provider` command is gone, and `AGENT_NOTES_MEMORY_ENGINE` set to
  anything but `native` is an error rather than a silent fallback.
- **The `regista-hraedon` dependency (Plan 026 D3).** agent-notes no longer
  installs or imports regista. The principal grammar is vendored into
  `core/actor.py` and the error-envelope codes into `core/errors.py`
  (`ErrorCode`, `AgentNotesError`); `--json` error envelopes are byte-identical
  to 1.1.1's, pinned per code by `tests/test_error_envelope.py`. Removed with it:
  - `SUITE.lock`, `scripts/dev-install.py`, `scripts/suite_lock.py`,
    `scripts/check_suite_lock.py`, the `DEV_AGAINST` / `check-suite-lock`
    Makefile targets and `docs/develop-against-lock.md`. `make dev` is a plain
    `uv pip install -e ".[test]"`; CI installs the same way.
  - **Action delegation.** `AGENT_NOTES_ACTION_DELEGATION_PATHS` is ignored; no
    host set it, and nothing used the credentials once regista writes were gone.
  - **Secret-backend DSN refs.** A DSN of the form `env:`, `file:`, `literal:`,
    `vault:` or `azure:` now fails with `RETIRED_SETTING`; set a literal DSN.
    No host used a ref.
  - The structlog-to-stderr setup at CLI entry (only regista logged through it).
  - Not removed: the `REGISTA_PRINCIPAL_ID` and `REGISTA_PRODUCER_*` names.
- **The hidden `agent-notes outbox ...` no-op.** All 51 per-repo Claude Stop
  hooks that called it were cleared on 2026-10-29, so `outbox` is an unknown
  subcommand again (exit 2). `agent-notes init <repo>` still removes the old
  hook if a copy resurfaces, and `doctor`'s `legacy_outbox` check stays.
- **The regista mirror columns (Plan 026 Phase 4, migrations `870` and
  `871`).** Two steps, in this order, after a backup:
  1. Apply `870_regista_provenance.sql` on its own
     (`agent-notes-migrate --file <checkout>/schema/870_regista_provenance.sql`;
     `--all` and `agent-notes-setup` would also apply 871). It is additive:
     it creates `regista_provenance` (`entity_kind`, `local_id` = `work_items.entity_id`
     or `memories.id`, `regista_id`, `project_id`, `label`) and copies every
     non-null `work_items.regista_work_item_id` and `memories.regista_note_id`
     into it. Code that still reads the columns is unaffected.
  2. Deploy this release to every host. The seal and the knowledge provider
     read the regista ids from `regista_provenance` from now on.
  3. Apply `871_drop_regista_mirror_columns.sql` (`agent-notes-migrate --all`,
     which re-runs 870 as a no-op and records both). It locks `work_items` and
     `memories` (ACCESS EXCLUSIVE, 5 s lock timeout), refuses while any row
     has `pending_sync = true` or `regista_provenance` is missing, tops up the
     copy, then drops `work_items.regista_work_item_id`,
     `work_items.pending_sync`, `memories.regista_note_id`,
     `memories.pending_sync` and their four indexes.

  An older release must not run against the dropped columns: its seal would
  write a null regista id into append-only ops. JSON output changes once 871
  is applied: work-item and breadcrumb `--json` output that prints the whole
  cache row (`get`, `query`/`find`, `file`, `update`, `close`, `review list`
  and the like) no longer includes `regista_work_item_id` or `pending_sync`.
  The knowledge provider's `agent-notes.knowledge.v1` output does not change:
  `entity_ref`, `authority`, `authority_state`, `signed_records` and
  `native_records` now come from `regista_provenance`, and `pending_sync` is
  always 0 (nothing has set it since the outbox was deleted).
- **`install-harness` cleanup of regista settings.** Earlier releases removed
  the `REGISTA_DSN`, `REGISTA_KEY_PATH`, `REGISTA_REQUIRE_SSL` and
  `AGENT_NOTES_REGISTA_WRITES` entries (and the `regista.*` config keys) they
  had written. That one-release cleanup is deleted; a re-install no longer
  touches them. `AGENT_NOTES_REGISTA_WRITES` still refuses every write
  (`RETIRED_SETTING`), and `doctor`'s `retired_settings` check still fails on
  it.

### Changed

- `PyYAML` is now a declared dependency; `core/bc_files.py` imported it but it
  had arrived only transitively (regista, `huggingface_hub`).

### Fixed

- **`work-item claim` no longer strands the item (WI-086).** A claim records the
  lease and leaves the status alone, so `update --status in_progress` and then
  `in_review` work after a claim without `--force`. Items in `open` or
  `in_progress` can be claimed. `claimable` now excludes items under a live
  lease (it had been an alias for `ready`), and an expired lease makes an item
  claimable again. Rows the old claim left in `claimed` leave it as `open`
  would (`start`, `defer`, close), and `release` still returns them to `open`.
- **Async `review request --work-item` can be applied with `--attempt` (WI-087).**
  The dispatcher journalled every review job as a freeform brief, so `work-item
  review pass|accept --attempt` always refused it as "for a different work
  item". It now binds the attempt to the real work item and its freshness
  watermark. An item that is missing, refiled or not `in_review` fails the job
  instead of falling back to a brief. Attempts already journalled as briefs stay
  unusable; request a fresh review.
- **orient text collapses newlines in stored titles and names.** Hooks inject
  this text (on agy as a system message), so a newline in a work-item title or
  memory name could forge orient lines. The OpenCode plugin does the same.

### Added (Plan 027 Phase 2)

- **`memory hygiene --notify`** posts one "memory curation: N items" notice per
  project with findings, and skips an unchanged report. `--dry-run` previews it.
  The new `curate-memory` skill covers acting on a notice. Systemd units for the
  nightly run are in `deploy/`.
- **orient lists live notices** (Plan 025 D4): id and age in the text, plus the
  subject in `--json`. Read them with `agent-notes msg inbox`.

## [1.1.1] - 2026-10-17

### Fixed

- **OpenCode 2 installer:** `agent-notes install-harness opencode` now installs
  the V2 plugin package to `~/.config/opencode/agent-notes` and registers it in
  `opencode.json` under `plugins` as `./agent-notes`. Existing V1 `plugin`
  entries (`integrations/opencode/index.js`) are removed during install, and
  uninstall removes the copied package. The plugin package is force-included in
  the wheel so artifact-only hosts can install it without a source checkout.

## [1.1.0] - 2026-08-22

### Changed

- **BREAKING (regista configuration):** the write-through face now accepts only
  the canonical `REGISTA_DSN`, `REGISTA_KEY_PATH`, `REGISTA_REQUIRE_SSL`, and
  `AGENT_NOTES_PROJECT` settings. The `config.json` `regista` block uses
  `key_path`; retired aliases and the old key name are ignored. The
  `AGENT_NOTES_REGISTA_WRITES` write-mode gate is unchanged.
- **BREAKING (v6 write path, WI-072):** authored writes now resolve a canonical
  principal from `AGENT_NOTES_ACTOR_ID` (falling back to
  `REGISTA_PRINCIPAL_ID`) and reject missing or malformed IDs before writing.
  Legacy proxy-principal fields, `AGENT_NOTES_MODEL_LINEAGE`, and per-command
  `--actor-id` / `--model-lineage` overrides are no longer accepted.
- **Signed producer provenance (v6, WI-072):** producer and model-lineage
  metadata is resolved by regista from `REGISTA_PRODUCER_*` process settings;
  review transitions validate that the ambient producer has a model and
  canonical lineage, then send only the review note in the payload; optional
  signed action-delegation evidence is loaded from configured credential files.
- **External provisioning (v6, WI-072):** workflow registration and epoch/genesis
  opening are no longer implicit side effects of constructing a face. Projects
  must be provisioned before ordinary writes; the consumer exposes the
  canonical workflow bytes for that provisioning step.

### Added

- **`agent-notes invariants probe` — the genesis-gate session-identity probe (WI-071).** The suite genesis gate (`agent_suite.genesis_gate`) requires a passing `agent_notes.session_identity_resolvable` check from agent-notes before an epoch may open. `agent-notes invariants probe --json` remains read-only and measures the ambient canonical actor configuration through `face_factory.write_actor`, with named failure reasons.

- **Canonical v6 operator skills:** `/start`, `/end`, filing, updating, and
  adversarial-review instructions now configure identity through the process
  environment rather than passing identity overrides on each command.

- **Codex lifecycle integration (Plan 019 / suite Plan 007):** `install-harness codex` installs the canonical skills at `$HOME/.agents/skills` plus hash-owned `SessionStart` orientation and `Stop` reconciliation groups in `$CODEX_HOME/hooks.json`; the bounded `plugins/agent-notes` component bundle carries drift-checked copies of the same skills and hook definitions without packaging the checkout or `.venv`. Hook output is bounded, metadata-only, fail-open, and never requests Stop continuation. Surgical uninstall preserves Cairn, user, duplicated, and locally modified groups. Doctor names plugin, direct, duplicate, stale, absent, and `/hooks` trust-unverified states.
- **Suite-shape `doctor --json` (Plan 017 WI-3.1):** `agent-notes doctor --json` (and `agent-notes-doctor --json`) now emit the suite contract shape — `{component, version, status, regista:{reachable, project, writes_enabled, chain_ok, mode}, checks:[…]}` — so a suite-doctor umbrella can aggregate agent-notes alongside the other components. `status` is three-state: `healthy` / `degraded` (spine absent — coordinator-absent is the default safe mode, non-failing) / `unhealthy`. A configured-but-unreachable regista is a failure; an unconfigured one is `degraded`. The human-readable `doctor` now runs the same suite-layer checks (chain integrity, skills installed, harness wired, regista reachable) so both surfaces agree.
- **`SUITE.lock` + suite install runbook (Plan 017 WI-2.2):** `SUITE.lock` records the regista git SHA + envelope/workflow versions this release is tested against; `deploy/SUITE-INSTALL.md` documents the pin procedure and the embedding-model pre-cache path (HF_HOME) for air-gapped installs.

### Security

- **`doctor` no longer leaks DSN/username into output:** all exception details in health checks are secret-safe (type name only, never `str(exc)`), so a connection failure cannot surface the DSN password or DB user in JSON/logs.

## [1.0.0] — 2026-06-09

### Added

- **Work-log coordination kernel (Plan 008):** op-CRDT operation log (`op_log`), content-addressed blobs (`content_blobs`), deterministic fold into `work_items` cache, fail-safe status lattice (open > claimed > closed > deferred), and standalone verifier CLI.
- **Cross-project coordination (P3):** `request`/`wait` ops, project registry (`log_location`, `wake_channel`), derived cross-project index, export/ingest JSONL interchange, reverse-edge map, and `agent-notes-trigger-loop` daemon for wake routing.
- **Lease and claim system (P4):** `work_item_leases` table, `claim`/`release`/`heartbeat`/`requeue-expired` CLI, `work_items_claimable_v` view excluding leased items.
- **Tier A degrade contract:** `coordinator-absent / local-lease` is the default safe mode; `doctor` reports coordination mode. The regista coordinator is an optional, not-yet-attached L3 layer.
- **Migration script:** `migrate_breadcrumbs_to_work_items.py` — idempotent one-shot migration from `breadcrumbs` table to `work_items` with full status mapping, content-addressed blobs, and `close`/`set_status` ops for terminal items.
- **Opencode enforcement plugin (Plan 007 Piece 2):** `integrations/opencode/index.js` injects orientation into system prompt and reconciliation checklist before compaction.
- **Lifecycle enforcement spine (Plan 007):** `agent-notes init` + `orient` + Claude Code SessionStart hook + opencode plugin.

### Changed

- **CLI is the primary sync surface** (Plan 004): MCP servers removed in favor of `agent-notes` CLI + skills + NOTIFY bridge.
- **Skills updated** to use `work-item` commands and `wi_*` vocabulary (Plan 008 Tier A surface update).
- **Removed dead `query` subcommands** from both `breadcrumb` and `work-item` CLIs — `find` is the superset (BC-018).
- **Pool shutdown:** `_reset_pool` now calls `pool.close()` before dropping the singleton; added public `close_pool()` API (BC-019).

### Fixed

- BC-022: breadcrumb get no longer returns `?` for missing title/status fields.
- BC-025: reflection filename collisions handled by skip-with-message + `ON CONFLICT DO NOTHING` (previously raised UniqueViolation).
- BC-026: `--json` output is clean JSON; human-readable messages go to stderr.
- BC-003: bulk import available via `agent-notes import`.
- `heartbeat_work_item` now writes a `heartbeat` op to `op_log` and emits an `item.heartbeat` event, matching every other mutation's provenance contract.
- `claim_work_item`'s `set_status` op is now a proper child of the `claim` op in the hash chain (was incorrectly chained to the entity root).
- `release_work_item`'s `set_status` op is now a proper child of the `release` op in the hash chain (same bug as claim).
- Lease interval SQL used `interval '%s seconds'` which bound the positional parameter index instead of the value — fixed to `make_interval(secs => %s)`.
- `_check_vocab_references` collapsed duplicate `bc_*`/`wi_*` branches into a single namespace-mapped code path.
- `verify --check-cache` added: compares `work_items` cache against op-log fold to detect cache drift.
- Web viewer: optional bearer-token auth via `AGENT_NOTES_WEB_TOKEN` env var (backward compatible — unset means open).

### Deferred (Tier B — not required for v1.0.0)

- Regista coordinator integration (L3 atomic distributed claims).
- `requeue_expired` as managed daemon timer.
- Causal-stability watermark + archival truncation.
- Keyless/Sigstore signer.
