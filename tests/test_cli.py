"""CLI subprocess tests (Plan 004 Phase 9a, decision 59).

Tests the noun/verb argparse surface via subprocess.run against ephemeral Postgres.
Keeps existing model-layer tests intact; these test the CLI wiring.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from agent_notes.core import db as coredb
from tests.cli_harness import run_cli

# ephemeral_db is session-scoped from conftest
from tests.conftest import ephemeral_db  # noqa: F401

pytestmark = pytest.mark.usefixtures("ephemeral_db")


def _run(*args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """Run the CLI in a hermetic environment (WI-030); see tests.cli_harness."""
    return run_cli(*args, env=env, check=check)


@pytest.fixture
def default_project():
    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    proj = coredb.get_or_create_project(
        ws.id, slug="sf2", name="sf2", repo_root=os.path.abspath("/projects/sf2")
    )
    return proj


def test_help():
    result = _run("--help", check=False)
    assert result.returncode == 0
    assert "agent-notes" in result.stdout.lower()


def test_init_creates_project():
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "myrepo"
        repo.mkdir()
        (repo / ".git").mkdir()
        result = _run("init", str(repo), check=False)
        assert result.returncode == 0
        assert "registered" in result.stdout.lower()


def test_init_explicit_slug_overrides_basename(default_project):
    """`init --slug` registers under the given slug, not the basename (WI-049)."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "some-directory-name"
        repo.mkdir()
        (repo / ".git").mkdir()
        result = _run("init", str(repo), "--slug", "chosen-slug", check=False)
        assert result.returncode == 0
        assert "Project 'chosen-slug' registered" in result.stdout
        assert "some-directory-name" not in result.stdout.split("registered")[0]


def _session_orient_cmds(settings: dict) -> list[str]:
    return [
        h["command"]
        for entry in settings.get("hooks", {}).get("SessionStart", [])
        for h in entry.get("hooks", [])
    ]


def _stop_reconcile_cmds(settings: dict) -> list[str]:
    return [
        h["command"]
        for entry in settings.get("hooks", {}).get("Stop", [])
        for h in entry.get("hooks", [])
    ]


def test_init_no_longer_writes_a_per_repo_session_hook():
    """Plan 025 Phase 4: orientation moved to the user-level hook
    (`install-harness claude`), so init leaves .claude/settings.json alone."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        (repo / ".claude").mkdir(parents=True)
        (repo / ".git").mkdir()
        (repo / ".claude" / "settings.json").write_text(json.dumps({"model": "x"}))
        assert _run("init", str(repo), check=False).returncode == 0
        settings = json.loads((repo / ".claude" / "settings.json").read_text())
        assert settings == {"model": "x"}


def test_init_no_hooks_skips_settings():
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo2"
        repo.mkdir()
        (repo / ".git").mkdir()
        assert _run("init", str(repo), "--no-hooks", check=False).returncode == 0
        assert not (repo / ".claude" / "settings.json").exists()


def test_init_keeps_old_orient_hook_and_removes_reconcile_hook():
    """A per-repo orient hook from an older init is left alone (with a note
    that the user-level hook supersedes it), and the retired outbox reconcile
    Stop hook is removed while other Stop hooks survive."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo3"
        (repo / ".claude").mkdir(parents=True)
        (repo / ".git").mkdir()
        old_orient = f"agent-notes orient --path {repo} 2>/dev/null || true"
        old_reconcile = "agent-notes outbox reconcile >/dev/null || true"
        (repo / ".claude" / "settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [{"hooks": [{"type": "command", "command": old_orient}]}],
                        "Stop": [
                            {"hooks": [{"type": "command", "command": old_reconcile}]},
                            {"hooks": [{"type": "command", "command": "user-stop-hook"}]},
                        ],
                    }
                }
            )
        )
        result = _run("init", str(repo), check=False)
        assert result.returncode == 0
        assert "still runs `agent-notes orient`" in result.stdout
        settings = json.loads((repo / ".claude" / "settings.json").read_text())
        orient_cmds = _session_orient_cmds(settings)
        reconcile_cmds = _stop_reconcile_cmds(settings)
        assert orient_cmds == [old_orient]
        assert reconcile_cmds == ["user-stop-hook"]


def test_reconcile_cleanup_removes_only_commands_init_wrote(tmp_path):
    """Codex finding 11: a prefix match deleted user-owned compound commands."""
    from agent_notes.cli import _remove_claude_stop_reconcile_hook

    (tmp_path / ".claude").mkdir()
    compound = "agent-notes outbox reconcile && ./my-own-stop.sh"
    flagged = "agent-notes outbox reconcile --json > ~/reconcile.log"
    settings = {
        "hooks": {
            "Stop": [
                {"hooks": [{"type": "command", "command": "agent-notes outbox reconcile"}]},
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "agent-notes outbox reconcile >/dev/null || true",
                        },
                        {"type": "command", "command": compound},
                    ]
                },
                {"hooks": [{"type": "command", "command": flagged}, {"type": "x"}]},
                {"hooks": [{"type": "command", "command": ["not", "a", "string"]}]},
            ]
        }
    }
    path = tmp_path / ".claude" / "settings.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    _path, changed, left = _remove_claude_stop_reconcile_hook(str(tmp_path))
    assert changed
    assert left == [compound, flagged]
    after = json.loads(path.read_text(encoding="utf-8"))["hooks"]["Stop"]
    assert after == [
        {"hooks": [{"type": "command", "command": compound}]},
        {"hooks": [{"type": "command", "command": flagged}, {"type": "x"}]},
        {"hooks": [{"type": "command", "command": ["not", "a", "string"]}]},
    ]
    # Nothing left that init wrote: no change, but the user's commands are reported.
    assert _remove_claude_stop_reconcile_hook(str(tmp_path))[1:] == (False, [compound, flagged])


def test_resolve_not_configured():
    with tempfile.TemporaryDirectory() as td:
        result = _run("resolve", "--path", td, "--json", check=False)
        assert result.returncode == 3  # EXIT_NOT_CONFIGURED
        data = json.loads(result.stdout)
        assert data["ok"] is False
        assert data["error"]["code"] == "PROJECT_NOT_RESOLVED"


def test_resolve_reports_resolved_via():
    """resolve_via distinguishes an exact project-root match from an 'ancestor'
    match (path inside a registered project / broad librarian root) so an
    unregistered project can't masquerade as an exact match."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "myrepo"
        (repo / "sub" / "deep").mkdir(parents=True)
        (repo / ".git").mkdir()
        # --relocate because the slug is the basename ("myrepo") while the temp
        # path differs every run: this genuinely re-points the same project.
        # Without it, init would attach this path as a per-VM checkout and
        # leave the registered root alone (WI-2.6) — see test_project_checkouts.
        assert _run("init", str(repo), "--relocate", check=False).returncode == 0
        exact = json.loads(_run("resolve", "--path", str(repo), "--json", check=False).stdout)
        assert exact["resolved_via"] == "exact"
        anc = json.loads(
            _run("resolve", "--path", str(repo / "sub" / "deep"), "--json", check=False).stdout
        )
        assert anc["resolved_via"] == "ancestor"
        assert anc["project"] == exact["project"]


@pytest.mark.parametrize(
    "subcmd",
    [
        ["breadcrumb", "find"],
        ["breadcrumb", "get", "X"],
        ["memory", "list"],
        ["memory", "get", "X"],
        ["memory", "search", "q"],
        ["search", "all", "q"],
    ],
)
def test_resolve_failure_is_structured_not_silent(subcmd):
    """Contract: a command whose project resolution fails must emit a structured
    error (parseable JSON, exit 3) — never empty stdout. Empty-stdout-as-success
    in --json mode is how a caller misreads 'not configured' as 'no results' and
    files a duplicate."""
    with tempfile.TemporaryDirectory() as td:
        result = _run(*subcmd, "--path", td, "--json", check=False)
        assert result.returncode == 3, result.stderr
        data = json.loads(result.stdout)  # must be parseable JSON, not empty
        assert data["ok"] is False
        assert data["error"]["code"] == "PROJECT_NOT_RESOLVED"
        assert "PROJECT_NOT_REGISTERED" in data["error"]["message"]


def test_export_unregistered_path_emits_json_error():
    """export is JSON-native (no --json flag); a resolution failure must still be
    parseable JSON on stdout, not empty."""
    with tempfile.TemporaryDirectory() as td:
        result = _run("export", "--path", td, check=False)
        assert result.returncode == 3, result.stderr
        envelope = json.loads(result.stdout)
        assert "PROJECT_NOT_REGISTERED" in envelope["error"]["message"]


@pytest.mark.parametrize(
    "argv",
    [
        ["vocabulary", "list", "--workspace", "no-such-ws", "--json"],
        ["changes", "since", "not-a-timestamp", "--json"],
        ["link", "trace", "bogus-ref-no-colon", "--json"],
    ],
)
def test_bad_input_emits_parseable_json_error(argv):
    """Contract: in --json mode every failure path returns parseable JSON with an
    'error' key — never plain text and never a traceback."""
    result = _run(*argv, check=False)
    assert result.returncode != 0, result.stdout
    assert "error" in json.loads(result.stdout)


def test_link_add_bad_ref_does_not_traceback():
    """link add has no --json; a malformed ref must be a clean error on stderr
    (exit !=0, empty stdout), never an uncaught traceback."""
    result = _run(
        "link",
        "add",
        "--from",
        "bad",
        "--to",
        "k:w/p/i",
        "--type",
        "relates_to",
        check=False,
    )
    assert result.returncode != 0
    assert result.stdout.strip() == ""
    assert "Error" in result.stderr and "Traceback" not in result.stderr


@pytest.mark.slow
def test_breadcrumb_file(default_project):
    result = _run(
        "breadcrumb",
        "file",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--title",
        "CLI test BC",
        "--type",
        "bug",
        "--status",
        "new",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["breadcrumb"]["title"] == "CLI test BC"


def test_file_without_canonical_actor_emits_a_named_error(default_project):
    """A write without ambient v6 identity fails before it reaches storage."""
    result = run_cli(
        "work-item",
        "file",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--identifier",
        "WI-NOLIN-01",
        "--title",
        "should not be filed",
        "--json",
        strip_keys=("AGENT_NOTES_ACTOR_ID", "REGISTA_PRINCIPAL_ID"),
        check=False,
    )
    assert result.returncode != 0
    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert data["error"]["code"] == "ACTOR_ID_NOT_CONFIGURED"
    assert "AGENT_NOTES_ACTOR_ID" in data["error"]["message"]
    assert "Traceback" not in result.stderr

    # ...and the write really did not happen.
    got = _run(
        "work-item",
        "get",
        "WI-NOLIN-01",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert got.returncode != 0

    # With the actor declared, the same command succeeds.
    ok = run_cli(
        "work-item",
        "file",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--identifier",
        "WI-NOLIN-02",
        "--title",
        "filed with a declared lineage",
        "--json",
        check=False,
    )
    assert ok.returncode == 0, ok.stderr


def test_claim_then_start_and_submit_for_review(default_project):
    """WI-086: a claimed item still follows the canonical workflow, unforced."""
    from agent_notes.core.work_item_model import WorkItemModel

    WorkItemModel.file_work_item(
        project_id=default_project.id,
        identifier="WI-CLI-CLAIM",
        title="claim then review",
        status="open",
        embedding=[0.0] * 768,
    )
    scope = ("--workspace", "default", "--project", "sf2", "--json")

    def wi(*args: str) -> dict:
        result = _run("work-item", *args, *scope, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)

    claimed = wi("claim", "WI-CLI-CLAIM", "--ttl", "14400")
    assert claimed["work_item"]["status"] == "open"
    claimable = wi("claimable")["ready_work_items"]
    assert "WI-CLI-CLAIM" not in {r["identifier"] for r in claimable}

    started = wi("update", "WI-CLI-CLAIM", "--status", "in_progress")
    assert started["work_item"]["status"] == "in_progress"
    assert wi("heartbeat", "WI-CLI-CLAIM", "--ttl", "600")["lease"]["actor_id"] == "agent:worker"
    submitted = wi("update", "WI-CLI-CLAIM", "--status", "in_review")
    assert submitted["work_item"]["status"] == "in_review"
    assert wi("release", "WI-CLI-CLAIM")["work_item"]["status"] == "in_review"


def test_breadcrumb_get(default_project):
    from agent_notes.core.work_item_model import WorkItemModel

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-CLI-001",
        title="Get me",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    result = _run(
        "breadcrumb",
        "get",
        "BC-CLI-001",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["breadcrumb"]["identifier"] == "BC-CLI-001"


def test_breadcrumb_find(default_project):
    from agent_notes.core.work_item_model import WorkItemModel

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-CLI-002",
        title="Findable BC",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    result = _run(
        "breadcrumb",
        "find",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--status",
        "open",
        "--json",
        check=False,
    )
    assert result.returncode == 0
    data = json.loads(result.stdout)
    identifiers = {r["identifier"] for r in data["breadcrumbs"]}
    assert "BC-CLI-002" in identifiers


@pytest.mark.slow
def test_memory_add(default_project):
    result = _run(
        "memory",
        "add",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--name",
        "cli-memory-1",
        "--body",
        "A memory from the CLI.",
        "--type",
        "note",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["memory"]["name"] == "cli-memory-1"


def test_memory_get(default_project):
    from agent_notes.core.memory_model import add_memory

    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="cli-memory-get",
        memory_type="note",
        body="Retrievable via CLI.",
        embedding=[0.0] * 768,
    )
    result = _run(
        "memory",
        "get",
        "cli-memory-get",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["memory"]["name"] == "cli-memory-get"


def test_link_trace_all(default_project):
    """`link trace --all` should walk across kinds (breadcrumb + memory)."""
    from agent_notes.core import links as lnk
    from agent_notes.core.memory_model import add_memory
    from agent_notes.core.work_item_model import WorkItemModel

    ws = coredb.get_or_create_workspace("default", "Default Workspace")

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-TRACE-ALL-1",
        title="Trace start",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-TRACE-ALL-2",
        title="Trace mid",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="mem-trace-all-1",
        memory_type="note",
        body="Linked memory.",
        embedding=[0.0] * 768,
    )

    # breadcrumb -> breadcrumb -> memory (cross-kind)
    lnk.add_link(
        from_kind="breadcrumb",
        from_workspace=ws.id,
        from_project=default_project.id,
        from_identifier="BC-TRACE-ALL-1",
        to_kind="breadcrumb",
        to_workspace=ws.id,
        to_project=default_project.id,
        to_identifier="BC-TRACE-ALL-2",
        relationship="relates_to",
    )
    lnk.add_link(
        from_kind="breadcrumb",
        from_workspace=ws.id,
        from_project=default_project.id,
        from_identifier="BC-TRACE-ALL-2",
        to_kind="memory",
        to_workspace=ws.id,
        to_project=default_project.id,
        to_identifier="mem-trace-all-1",
        relationship="relates_to",
    )

    result = _run(
        "link",
        "trace",
        "breadcrumb:default/sf2/BC-TRACE-ALL-1",
        "--all",
        "--depth",
        "5",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    identifiers = {n["identifier"] for n in data["nodes"]}
    kinds = {n["kind"] for n in data["nodes"]}
    assert "BC-TRACE-ALL-2" in identifiers
    assert "mem-trace-all-1" in identifiers
    # cross-kind traversal: both breadcrumb and memory should appear
    assert "breadcrumb" in kinds
    assert "memory" in kinds


def test_install_skills_claude_dry_run():
    """install-skills --target claude --dry-run reports what would happen, writes nothing."""
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "skills"
        dest = Path(td) / "claude-skills"
        # Build a small fixture skill tree
        skill_dir = src / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\n---\nbody\n")
        # opencode subtree must be skipped, even if it contains a SKILL.md
        oc = src / "opencode" / "demo"
        oc.mkdir(parents=True)
        (oc / "SKILL.md").write_text("opencode\n")

        result = _run(
            "install-skills",
            "--target",
            "claude",
            "--dry-run",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--json",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        names = {s["name"] for s in data["skills"]}
        assert names == {"demo-skill"}
        assert data["dry_run"] is True
        assert data["skills"][0]["status"] == "created"
        # Dry run must not write
        assert not (dest / "demo-skill" / "SKILL.md").exists()


def test_install_skills_claude_idempotent():
    """Second run on identical content reports unchanged."""
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "skills"
        dest = Path(td) / "claude-skills"
        skill_dir = src / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\n---\nbody\n")

        common = [
            "install-skills",
            "--target",
            "claude",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--json",
        ]
        first = _run(*common, check=False)
        assert first.returncode == 0
        assert (dest / "demo-skill" / "SKILL.md").is_file()
        data1 = json.loads(first.stdout)
        assert data1["skills"][0]["status"] == "created"

        second = _run(*common, check=False)
        assert second.returncode == 0
        data2 = json.loads(second.stdout)
        assert data2["skills"][0]["status"] == "unchanged"


def test_install_skills_claude_updates_changed_content():
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "skills"
        dest = Path(td) / "claude-skills"
        skill_dir = src / "demo-skill"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("v1\n")

        common = [
            "install-skills",
            "--target",
            "claude",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--json",
        ]
        _run(*common, check=False)
        skill_file.write_text("v2\n")
        result = _run(*common, check=False)
        assert result.returncode == 0
        data = json.loads(result.stdout)
        assert data["skills"][0]["status"] == "updated"
        installed = (dest / "demo-skill" / "SKILL.md").read_text()
        assert installed == "v2\n"


def test_vocabulary_add_creates_and_is_idempotent(default_project):
    """vocabulary add inserts a new entry; running again upserts without error."""
    result = _run(
        "vocabulary",
        "add",
        "--workspace",
        "default",
        "memory_type",
        "reflection",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["vocabulary"]["kind_namespace"] == "memory_type"
    assert data["vocabulary"]["name"] == "reflection"

    # Idempotent: re-running upserts.
    result2 = _run(
        "vocabulary",
        "add",
        "--workspace",
        "default",
        "memory_type",
        "reflection",
        "--json",
        check=False,
    )
    assert result2.returncode == 0

    # And appears in list.
    listed = _run(
        "vocabulary",
        "list",
        "--workspace",
        "default",
        "--kind",
        "memory_type",
        "--json",
        check=False,
    )
    assert listed.returncode == 0
    names = {v["name"] for v in json.loads(listed.stdout)["vocabulary"]}
    assert "reflection" in names


def test_install_skills_opencode_strips_name_and_writes_flat():
    """install-skills --target opencode writes <name>.md without the name: frontmatter line."""
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "skills"
        dest = Path(td) / "opencode-command"
        skill_dir = src / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: do a thing\n---\n# Body\n\ncontent\n"
        )

        result = _run(
            "install-skills",
            "--target",
            "opencode",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--json",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["target"] == "opencode"
        assert data["skills"][0]["name"] == "demo-skill"
        assert data["skills"][0]["status"] == "created"
        installed = (dest / "demo-skill.md").read_text()
        assert installed == "---\ndescription: do a thing\n---\n# Body\n\ncontent\n"


def test_install_skills_opencode_idempotent():
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "skills"
        dest = Path(td) / "opencode-command"
        skill_dir = src / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: x\n---\nbody\n")
        common = [
            "install-skills",
            "--target",
            "opencode",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--json",
        ]
        first = _run(*common, check=False)
        assert first.returncode == 0
        second = _run(*common, check=False)
        data2 = json.loads(second.stdout)
        assert data2["skills"][0]["status"] == "unchanged"


def test_install_skills_opencode_skips_opencode_subdir():
    """The legacy skills/opencode/ placeholder must not be installed as a skill."""
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "skills"
        dest = Path(td) / "opencode-command"
        skill_dir = src / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\n---\nbody\n")
        oc = src / "opencode"
        oc.mkdir(parents=True)
        (oc / "SKILL.md").write_text("---\nname: opencode\n---\nshould-be-skipped\n")

        result = _run(
            "install-skills",
            "--target",
            "opencode",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--json",
            check=False,
        )
        assert result.returncode == 0
        data = json.loads(result.stdout)
        names = {s["name"] for s in data["skills"]}
        assert names == {"demo-skill"}


@pytest.mark.slow
def test_breadcrumb_update_append_body(default_project):
    from agent_notes.core.work_item_model import WorkItemModel

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-APPEND-1",
        title="Append target",
        body="initial line",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    result = _run(
        "breadcrumb",
        "update",
        "BC-APPEND-1",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--append-body",
        "added context",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["breadcrumb"]["body"] == "initial line\n\nadded context"

    # And --body still replaces.
    result = _run(
        "breadcrumb",
        "update",
        "BC-APPEND-1",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--body",
        "replaced",
        "--json",
        check=False,
    )
    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["breadcrumb"]["body"] == "replaced"

    # Mutual exclusion.
    result = _run(
        "breadcrumb",
        "update",
        "BC-APPEND-1",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--body",
        "x",
        "--append-body",
        "y",
        "--json",
        check=False,
    )
    assert result.returncode == 4  # EXIT_CONFLICT


def test_breadcrumb_find_scopes(default_project):
    from agent_notes.core import db as _db
    from agent_notes.core.work_item_model import WorkItemModel

    ws = _db.get_or_create_workspace("default", "Default Workspace")
    other_proj = _db.get_or_create_project(
        ws.id, slug="other", name="other", repo_root=os.path.abspath("/projects/other")
    )

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-SCOPE-PROJ",
        title="Scope proj",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    WorkItemModel.file_work_item(
        other_proj.id,
        identifier="BC-SCOPE-OTHER",
        title="Scope other",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )

    # project scope: only sees sf2's BC
    r = _run(
        "breadcrumb",
        "find",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--scope",
        "project",
        "--status",
        "open",
        "--json",
        check=False,
    )
    assert r.returncode == 0
    ids = {b["identifier"] for b in json.loads(r.stdout)["breadcrumbs"]}
    assert "BC-SCOPE-PROJ" in ids
    assert "BC-SCOPE-OTHER" not in ids

    # workspace scope: sees both
    r = _run(
        "breadcrumb",
        "find",
        "--workspace",
        "default",
        "--scope",
        "workspace",
        "--status",
        "open",
        "--json",
        check=False,
    )
    assert r.returncode == 0, r.stderr
    ids = {b["identifier"] for b in json.loads(r.stdout)["breadcrumbs"]}
    assert "BC-SCOPE-PROJ" in ids
    assert "BC-SCOPE-OTHER" in ids

    # global scope: sees both (no --workspace required)
    r = _run(
        "breadcrumb",
        "find",
        "--scope",
        "global",
        "--status",
        "open",
        "--json",
        check=False,
    )
    assert r.returncode == 0, r.stderr
    ids = {b["identifier"] for b in json.loads(r.stdout)["breadcrumbs"]}
    assert {"BC-SCOPE-PROJ", "BC-SCOPE-OTHER"}.issubset(ids)


@pytest.mark.parametrize(
    "noun,key,ident",
    [("work-item", "work_items", "WI-7102"), ("breadcrumb", "breadcrumbs", "WI-7103")],
)
def test_exact_id_lookup_outside_project_scope_returns_every_project(
    default_project, noun, key, ident
):
    """WI-102: an identifier is unique per project, so workspace/global scope
    must return each project's item, not an arbitrary one of them."""
    from agent_notes.core import db as _db
    from agent_notes.core.work_item_model import WorkItemModel

    ws = _db.get_or_create_workspace("default", "Default Workspace")
    other_proj = _db.get_or_create_project(
        ws.id, slug="other", name="other", repo_root=os.path.abspath("/projects/other")
    )
    for proj, title in ((default_project, "In sf2"), (other_proj, "In other")):
        WorkItemModel.file_work_item(
            proj.id,
            identifier=ident,
            title=title,
            kind="task",
            status="open",
            embedding=[0.0] * 768,
        )

    for scope_args in (("--scope", "workspace", "--workspace", "default"), ("--scope", "global")):
        r = _run(noun, "find", "--text", ident, *scope_args, "--json", check=False)
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)[key]
        assert {(row["project_slug"], row["identifier"]) for row in rows} == {
            ("sf2", ident),
            ("other", ident),
        }, scope_args

    r = _run(
        noun, "find", "--text", ident, "--scope", "workspace", "--workspace", "default", check=False
    )
    assert r.returncode == 0, r.stderr
    assert f"sf2/{ident}" in r.stdout and f"other/{ident}" in r.stdout

    # project scope still returns the single local item
    r = _run(
        noun,
        "find",
        "--text",
        ident,
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert [row["title"] for row in json.loads(r.stdout)[key]] == ["In sf2"]


def test_workspace_list(default_project):
    r = _run("workspace", "list", "--json", check=False)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    slugs = {w["slug"] for w in data["workspaces"]}
    assert "default" in slugs
    default_entry = next(w for w in data["workspaces"] if w["slug"] == "default")
    assert "id" in default_entry
    assert "name" in default_entry
    assert default_entry["project_count"] >= 1


def test_changes_since(default_project):
    result = _run(
        "changes",
        "since",
        "2000-01-01T00:00:00",
        "--json",
        check=False,
    )
    # Should succeed even if empty
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert "changes" in data


# ---------------------------------------------------------------------------
# search all / breadcrumb / memory
# ---------------------------------------------------------------------------


@pytest.mark.slow
def test_search_all(default_project):
    from agent_notes.core.memory_model import add_memory
    from agent_notes.core.work_item_model import WorkItemModel

    ws = coredb.get_or_create_workspace("default", "Default Workspace")

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-SEARCH-CLI-1",
        title="PostgreSQL connection pooling",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="search-cli-mem-1",
        memory_type="note",
        body="A searchable memory.",
        embedding=[0.0] * 768,
    )

    result = _run(
        "search",
        "all",
        "connection pooling",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert "results" in data
    identifiers = {r["identifier"] for r in data["results"]}
    assert "BC-SEARCH-CLI-1" in identifiers


@pytest.mark.slow
def test_search_breadcrumb_only(default_project):
    from agent_notes.core.memory_model import add_memory
    from agent_notes.core.work_item_model import WorkItemModel

    ws = coredb.get_or_create_workspace("default", "Default Workspace")

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-SEARCH-ONLY",
        title="Unique search term alpha",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="mem-search-only",
        memory_type="note",
        body="Unique search term alpha memory.",
        embedding=[0.0] * 768,
    )

    result = _run(
        "search",
        "breadcrumb",
        "unique search term alpha",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    for r in data["results"]:
        assert r["kind"] == "breadcrumb"


@pytest.mark.slow
def test_search_memory_only(default_project):
    from agent_notes.core.memory_model import add_memory

    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="mem-search-term",
        memory_type="note",
        body="Unique memory search term beta.",
        embedding=[0.0] * 768,
    )

    result = _run(
        "search",
        "memory",
        "unique memory search term beta",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    for r in data["results"]:
        assert r["kind"] == "memory"


# ---------------------------------------------------------------------------
# export / import round-trip
# ---------------------------------------------------------------------------


def test_export_produces_valid_json(default_project):
    from agent_notes.core.memory_model import add_memory
    from agent_notes.core.work_item_model import WorkItemModel

    ws = coredb.get_or_create_workspace("default", "Default Workspace")

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-EXPORT-1",
        title="Exportable BC",
        body="Body text",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="export-mem-1",
        memory_type="note",
        body="Exportable memory.",
        embedding=[0.0] * 768,
    )

    result = _run("export", "--path", "/projects/sf2", check=False)
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert "exported_at" in data
    assert len(data["projects"]) >= 1

    proj = data["projects"][0]
    wi_ids = {b["identifier"] for b in proj["work_items"]}
    mem_names = {m["name"] for m in proj["memories"]}
    assert "BC-EXPORT-1" in wi_ids
    assert "export-mem-1" in mem_names


@pytest.mark.slow
def test_import_round_trip(default_project):
    """Export, delete the original, re-import, verify data survives."""
    from agent_notes.core.memory_model import add_memory, delete_memory
    from agent_notes.core.work_item_model import WorkItemModel

    ws = coredb.get_or_create_workspace("default", "Default Workspace")

    WorkItemModel.file_work_item(
        default_project.id,
        identifier="BC-RT-1",
        title="Round trip BC",
        body="Round trip body",
        kind="observation",
        status="open",
        embedding=[0.0] * 768,
    )
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="rt-mem-1",
        memory_type="note",
        body="Round trip memory.",
        embedding=[0.0] * 768,
    )

    # Export
    export_result = _run("export", "--path", "/projects/sf2", check=False)
    assert export_result.returncode == 0, export_result.stderr

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write(export_result.stdout)
        export_path = f.name

    try:
        # Soft-delete the originals so re-import creates new rows
        WorkItemModel.delete_work_item(
            project_id=default_project.id,
            identifier="BC-RT-1",
        )
        delete_memory(ws.id, default_project.id, "rt-mem-1")

        # Re-import (same workspace/project slugs in the export file)
        import_result = _run("import", export_path, check=False)
        assert import_result.returncode == 0, import_result.stderr
        assert "Imported" in import_result.stdout

        # Verify the data landed (a new active row for the memory)
        from agent_notes.core.memory_model import get_memory

        mem = get_memory(ws.id, default_project.id, "rt-mem-1")
        assert mem is not None
        assert mem["body"] == "Round trip memory."
    finally:
        os.unlink(export_path)


# ---------------------------------------------------------------------------
# memory list / memory search
# ---------------------------------------------------------------------------


def test_memory_list(default_project):
    from agent_notes.core.memory_model import add_memory

    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="list-test-mem",
        memory_type="note",
        body="Listable.",
        embedding=[0.0] * 768,
    )

    result = _run(
        "memory",
        "list",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    names = {m["name"] for m in data["memories"]}
    assert "list-test-mem" in names


@pytest.mark.slow
def test_memory_search(default_project):
    from agent_notes.core.memory_model import add_memory

    ws = coredb.get_or_create_workspace("default", "Default Workspace")
    add_memory(
        workspace_id=ws.id,
        project_id=default_project.id,
        name="search-cli-mem",
        memory_type="note",
        body="Searchable via CLI subprocess.",
        embedding=[0.0] * 768,
    )

    result = _run(
        "memory",
        "search",
        "searchable CLI subprocess",
        "--workspace",
        "default",
        "--project",
        "sf2",
        "--json",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    names = {m["name"] for m in data["memories"]}
    assert "search-cli-mem" in names


# ---------------------------------------------------------------------------
# breadcrumb export-index gitignore guard (WI-011/WI-012)
# ---------------------------------------------------------------------------


def _git_init(repo: Path) -> None:
    """Initialise a real git repo so `git check-ignore` behaves as in production."""
    subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, check=True)


def _register_repo_project(ws_id: int, repo: Path, slug: str):
    """Register a project whose repo_root is *repo* and return it."""
    return coredb.get_or_create_project(ws_id, slug=slug, name=slug, repo_root=str(repo))


def test_export_index_refuses_unignored_repo_root(default_project):
    """WI-011/WI-012: the default repo-root index must not be written when
    OPEN_WORK_ITEMS.txt is not gitignored — a `git add -A` would otherwise
    commit a churning STALE banner. The command refuses with exit 1 and a
    structured JSON error, and leaves no file behind."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        _git_init(repo)
        # No .gitignore entry for OPEN_WORK_ITEMS.txt.
        _register_repo_project(default_project.workspace_id, repo, "expidx-unguarded")

        result = _run(
            "breadcrumb",
            "export-index",
            "--path",
            str(repo),
            "--json",
            check=False,
        )
        assert result.returncode == 1, result.stderr
        data = json.loads(result.stdout)
        assert "gitignored" in data["error"]
        assert data["path"] == str(repo / "OPEN_WORK_ITEMS.txt")
        assert "gitignore" in data["hint"]
        # Refusal must not have side-effects: no file written.
        assert not (repo / "OPEN_WORK_ITEMS.txt").exists()


def test_export_index_writes_when_gitignored(default_project):
    """When OPEN_WORK_ITEMS.txt IS gitignored, the guard passes and the file is
    written to the repo root with exit 0."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        _git_init(repo)
        (repo / ".gitignore").write_text("OPEN_WORK_ITEMS.txt\n", encoding="utf-8")
        _register_repo_project(default_project.workspace_id, repo, "expidx-guarded")

        result = _run(
            "breadcrumb",
            "export-index",
            "--path",
            str(repo),
            "--json",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["path"] == str(repo / "OPEN_WORK_ITEMS.txt")
        assert (repo / "OPEN_WORK_ITEMS.txt").is_file()


def test_export_index_output_flag_bypasses_guard(default_project):
    """An explicit --output is the operator's choice; the gitignore guard is
    skipped even when the repo root is unignored, writing wherever --output
    points."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        _git_init(repo)
        # Unignored repo root — would be refused by the default-path guard.
        _register_repo_project(default_project.workspace_id, repo, "expidx-output")
        out_file = Path(td) / "elsewhere.txt"

        result = _run(
            "breadcrumb",
            "export-index",
            "--path",
            str(repo),
            "--output",
            str(out_file),
            "--json",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert out_file.is_file()
        # And the repo root was not touched.
        assert not (repo / "OPEN_WORK_ITEMS.txt").exists()


def test_export_index_no_git_repo_no_guard(default_project):
    """When repo_root is not inside a git repo, there is no tree to pollute;
    the guard is skipped and the file is written to the repo root."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "repo"
        repo.mkdir()
        # Deliberately NOT a git repo (no `git init`).
        _register_repo_project(default_project.workspace_id, repo, "expidx-nogit")

        result = _run(
            "breadcrumb",
            "export-index",
            "--path",
            str(repo),
            "--json",
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert (repo / "OPEN_WORK_ITEMS.txt").is_file()


def test_export_index_refuses_when_repo_root_missing(default_project):
    """WI-011/WI-012: when the project has no repo_root, the default path
    cannot be gitignore-checked, so the command refuses rather than write to an
    arbitrary CWD unguarded. The operator must pass --output explicitly."""
    coredb.get_or_create_project(
        default_project.workspace_id,
        slug="expidx-noroot",
        name="expidx-noroot",
        repo_root=None,
    )
    result = _run(
        "breadcrumb",
        "export-index",
        "--workspace",
        "default",
        "--project",
        "expidx-noroot",
        "--json",
        check=False,
    )
    assert result.returncode == 1, result.stderr
    data = json.loads(result.stdout)
    assert "repo root" in data["error"]["message"].lower()


def test_write_parsers_reject_identity_override_flags():
    """Identity is ambient v6 configuration, never a CLI override."""
    import argparse

    from agent_notes.cli import work_items as wi_cli

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    wi_cli.register_work_item_parsers(sub)

    with pytest.raises(SystemExit):
        parser.parse_args(["work-item", "file", "--title", "x", "--actor-id", "agent:worker"])
    with pytest.raises(SystemExit):
        parser.parse_args(["work-item", "file", "--title", "x", "--model-lineage", "glm"])


def test_outbox_is_no_longer_a_command(monkeypatch):
    """The hidden ``outbox`` no-op went once every per-repo Stop hook calling
    it was cleared (Plan 026 Phase 3): it is an unknown subcommand again."""
    import agent_notes.cli as cli_mod

    monkeypatch.setattr(sys, "argv", ["agent-notes", "outbox", "reconcile"])
    with pytest.raises(SystemExit) as exc:
        cli_mod.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("noun", ["work-item", "breadcrumb"])
def test_custom_id_lookup_names_the_workspace_in_global_scope(default_project, noun):
    """WI-102 review: a custom identifier is looked up exactly (no embedding),
    and global labels carry the workspace, since two workspaces can each have
    a project with the same slug."""
    from agent_notes.core import db as _db
    from agent_notes.core.work_item_model import WorkItemModel

    ident = f"RETRY-{noun.upper()}"
    lab = _db.get_or_create_workspace("lab", "Lab Workspace")
    lab_sf2 = _db.get_or_create_project(
        lab.id, slug="sf2", name="sf2", repo_root=os.path.abspath("/projects/lab-sf2")
    )
    # Vocabularies are per workspace and only `default` is seeded; copy them.
    with _db.get_pool().connection() as conn:
        conn.execute(
            """
            INSERT INTO vocabularies
                (workspace_id, kind_namespace, name, is_terminal, is_open, sort_order)
            SELECT %s, kind_namespace, name, is_terminal, is_open, sort_order
            FROM vocabularies WHERE workspace_id = %s
            ON CONFLICT DO NOTHING
            """,
            (lab.id, default_project.workspace_id),
        )
    for proj in (default_project, lab_sf2):
        WorkItemModel.file_work_item(
            proj.id,
            identifier=ident,
            title=f"Custom ID {noun}",
            kind="task",
            status="open",
            embedding=[0.0] * 768,
        )

    r = _run(noun, "find", "--text", ident, "--scope", "global", check=False)
    assert r.returncode == 0, r.stderr
    assert f"default/sf2/{ident}" in r.stdout
    assert f"lab/sf2/{ident}" in r.stdout


def test_plain_word_matching_an_identifier_stays_a_text_search(default_project):
    """WI-102 review: an item whose identifier is a plain word must not hide
    text matches, so only identifier-shaped queries take the exact path."""
    from agent_notes.cli.common import looks_like_identifier

    assert looks_like_identifier("WI-102")
    assert looks_like_identifier("BC-025")
    assert looks_like_identifier("WI-RETRY")
    assert looks_like_identifier("42")
    assert not looks_like_identifier("retry")
    assert not looks_like_identifier("add retry")
