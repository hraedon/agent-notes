"""The dispatcher's ``review`` job end to end with a fake runner (Plan 025 WI-5.2).

A requester clone pushes to a bare remote; the reviewing VM's checkout is a
separate clone that only sees the head after the job fetches. Real Postgres,
real git, fake reviewer.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from functools import partial
from pathlib import Path

import pytest

from agent_notes.core import db as coredb
from agent_notes.core import messaging as m
from agent_notes.core.work_item._delegated_review import ReviewProcessResult
from agent_notes.dispatcher import review_job as rj
from agent_notes.dispatcher.jobs import JobContext
from agent_notes.dispatcher.service import Dispatcher

pytestmark = pytest.mark.usefixtures("ephemeral_db")

MODEL = "fake-reviewer-1"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _identity(repo: Path) -> None:
    _git(repo, "config", "user.email", "review@example.invalid")
    _git(repo, "config", "user.name", "Review Test")


class Repos:
    def __init__(self, root: Path) -> None:
        self.remote = root / "remote.git"
        self.requester = root / "requester"
        self.checkout = root / "checkout"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        subprocess.run(
            ["git", "clone", "-q", str(self.remote), str(self.requester)],
            check=True,
            capture_output=True,
        )
        _identity(self.requester)
        (self.requester / "code.py").write_text("value = 1\n", encoding="utf-8")
        _git(self.requester, "add", "code.py")
        _git(self.requester, "commit", "-qm", "base")
        _git(self.requester, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.base = _git(self.requester, "rev-parse", "HEAD")
        subprocess.run(
            ["git", "clone", "-q", str(self.remote), str(self.checkout)],
            check=True,
            capture_output=True,
        )
        (self.requester / "code.py").write_text("value = 2\n", encoding="utf-8")
        _git(self.requester, "commit", "-qam", "head")
        self.head = _git(self.requester, "rev-parse", "HEAD")

    def push(self) -> None:
        _git(self.requester, "push", "-q", "origin", "HEAD:refs/heads/feature")


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path)


@pytest.fixture
def ws() -> int:
    return coredb.get_or_create_workspace("default", "Default Workspace").id


@pytest.fixture
def vm() -> str:
    return f"rev-vm-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def project(ws, repos, vm) -> str:
    from agent_notes.core.checkouts import register_checkout

    slug = f"rev-{uuid.uuid4().hex[:8]}"
    proj = coredb.get_or_create_project(ws, slug=slug, name=slug, repo_root="/elsewhere/" + slug)
    register_checkout(proj.id, vm, str(repos.checkout))
    return slug


@pytest.fixture(autouse=True)
def _posix_anywhere(monkeypatch):
    # The fake runner needs no process group, so the job itself runs on Windows too.
    monkeypatch.setattr(rj, "platform_supported", lambda: True)


def _document(verdict: str = "accept", blocking: list | None = None) -> bytes:
    return json.dumps(
        {
            "schema_version": 1,
            "verdict": verdict,
            "summary": "Reviewed the exact change.",
            "blocking_findings": blocking or [],
            "non_blocking_risks": [],
            "reviewed_paths": ["code.py"],
        },
        separators=(",", ":"),
    ).encode()


class FakeRunner:
    def __init__(
        self,
        document: bytes | None = None,
        *,
        error: Exception | None = None,
        model: str = MODEL,
    ) -> None:
        self.document = document or _document()
        self.error = error
        self.model = model
        self.prompt = ""
        self.timeout = 0.0

    def run(self, *, prompt: str, cwd: Path, timeout_seconds: float) -> ReviewProcessResult:
        self.prompt = prompt
        self.timeout = timeout_seconds
        assert (cwd / "code.py").read_text(encoding="utf-8") == "value = 2\n"
        if self.error is not None:
            raise self.error
        return ReviewProcessResult(
            exit_code=0,
            structured_outputs=(self.document,),
            harness="claude",
            harness_version="9.9.9",
            requested_model=self.model,
            reported_model=self.model,
            session_id="session-1",
            started_at="2026-10-28T00:00:00Z",
            ended_at="2026-10-28T00:00:01Z",
        )


def _request(ws: int, vm: str, slug: str, repos: Repos, **payload) -> tuple[dict, str]:
    requester = m.register_session("winbox", "codex", uuid.uuid4().hex, workspace_id=ws)
    values = {
        "job": "review",
        "reviewer": "claude",
        "workspace_id": ws,
        "project": slug,
        "base": repos.base,
        "head": repos.head,
        "head_ref": "feature",
        "title": "Bump the value",
        "brief": "Check the bump.",
        "model": MODEL,
    }
    values.update(payload)
    msg = m.send_message(
        workspace_id=ws,
        from_session=requester["session_key"],
        from_vm="winbox",
        from_project=slug,
        to_vm=vm,
        kind="request",
        body="review please",
        payload=values,
    )
    return msg, requester["session_key"]


def _run(vm: str, runner: FakeRunner, resolver=None) -> None:
    handler = partial(
        rj.run_review_job,
        env={},
        runner_factory=lambda model, env: runner,
        checkout_resolver=resolver,
    )
    Dispatcher(vm=vm, waker=None, handlers={"review": handler}).run_once()


def _reply(request_id: int) -> dict:
    replies = m.replies_to(request_id)
    assert len(replies) == 1, replies
    return replies[0]


def test_review_job_replies_with_the_verdict(ws, vm, project, repos):
    repos.push()
    (repos.checkout / "local-notes.txt").write_text("operator edits", encoding="utf-8")
    req, requester = _request(ws, vm, project, repos)
    runner = FakeRunner()

    _run(vm, runner)

    reply = _reply(req["id"])
    assert reply["to_session"] == requester and reply["wake"] is True
    assert reply["from_project"] == project
    payload = reply["payload"]
    assert payload["status"] == "ok" and payload["verdict"] == "accept"
    assert payload["base_sha"] == repos.base and payload["head_sha"] == repos.head
    assert payload["recommendation"] == "store_only"
    assert len(payload["artifact_digest"]) == 64
    assert f"agent-notes review show {req['id']}" in reply["body"]
    assert "ACCEPT" in reply["body"]
    assert runner.prompt.startswith("Perform an adversarial code review for this change.")
    assert f"Request: agent-message-{req['id']}" in runner.prompt
    assert runner.timeout == rj.DEFAULT_TIMEOUT
    with coredb._conn() as conn:
        attempt = conn.execute(
            "SELECT status, work_item_entity_id, repository_identity FROM "
            "review_delegation_attempts WHERE attempt_id = %s",
            (uuid.UUID(payload["attempt_id"]),),
        ).fetchone()
    assert attempt["status"] == "result_validated"
    assert attempt["work_item_entity_id"] == f"brief:agent-message-{req['id']}"
    assert attempt["repository_identity"] == f"default/{project}"
    from agent_notes.cli.review import _attempt_and_artifact, _outcome

    outcome = _outcome(req, [reply])
    assert outcome["verdict"] is None
    _attempt_and_artifact(req, reply, outcome)
    assert outcome["evidence"] == "matched" and outcome["verdict"] == "accept"
    assert outcome["recommendation"] == "store_only"
    for field, value in (("artifact_digest", "0" * 64), ("verdict", "request_changes")):
        altered = dict(reply, payload=dict(payload, **{field: value}))
        outcome = _outcome(req, [altered])
        _attempt_and_artifact(req, altered, outcome)
        assert outcome["evidence"] == "mismatch" and outcome["verdict"] is None
    stale = dict(reply, payload=dict(payload, head_sha="1" * 40))
    assert _outcome(req, [stale])["execution"] == "conflict"
    assert m.get_message(req["id"])["claimed_by"] == f"{vm}/dispatcher"


def test_request_changes_reply_lists_bounded_findings(ws, vm, project, repos):
    repos.push()
    findings = [{"title": f"Bug {i}", "detail": "x" * 3000, "paths": ["code.py"]} for i in range(5)]
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner(_document("request_changes", findings)))
    reply = _reply(req["id"])
    assert reply["payload"]["verdict"] == "request_changes"
    from agent_notes.cli.review import _attempt_and_artifact, _outcome

    outcome = _outcome(req, [reply])
    _attempt_and_artifact(req, reply, outcome)
    assert outcome["evidence"] == "matched" and outcome["verdict"] == "request_changes"
    assert reply["payload"]["blocking_findings"] == 5
    assert "Blocking findings (5):" in reply["body"]
    assert "more in the full artifact" in reply["body"]
    assert len(reply["body"]) < 8000


def test_unpushed_head_is_refused(ws, vm, project, repos):
    req, _ = _request(ws, vm, project, repos)
    runner = FakeRunner()
    _run(vm, runner)
    reply = _reply(req["id"])
    assert reply["wake"] is True
    assert reply["payload"]["status"] == "error"
    assert reply["payload"]["error_code"] == rj.REVISION_MISSING
    assert repos.head[:12] in reply["body"]
    assert runner.prompt == ""


def test_runner_timeout_is_reported(ws, vm, project, repos):
    repos.push()
    req, _ = _request(ws, vm, project, repos, timeout_seconds=45)
    runner = FakeRunner(error=TimeoutError("slow"))
    _run(vm, runner)
    reply = _reply(req["id"])
    assert reply["payload"]["error_code"] == "REVIEW_RUNNER_TIMEOUT"
    assert runner.timeout == 45
    with coredb._conn() as conn:
        row = conn.execute(
            "SELECT status, error_code FROM review_delegation_attempts "
            "WHERE work_item_entity_id = %s",
            (f"brief:agent-message-{req['id']}",),
        ).fetchone()
    assert row["status"] == "failed" and row["error_code"] == "REVIEW_RUNNER_TIMEOUT"


def test_runner_error_is_reported(ws, vm, project, repos):
    repos.push()
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner(error=RuntimeError("claude crashed")))
    assert _reply(req["id"])["payload"]["error_code"] == "REVIEW_RUNNER_FAILED"


def test_no_checkout_on_this_vm(ws, vm, project, repos):
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner(), resolver=lambda ws_id, slug, vm_id: None)
    assert _reply(req["id"])["payload"]["error_code"] == rj.NO_CHECKOUT


def test_windows_refuses_with_a_reply(ws, vm, project, repos, monkeypatch):
    monkeypatch.setattr(rj, "platform_supported", lambda: False)
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner())
    reply = _reply(req["id"])
    assert reply["payload"]["error_code"] == rj.PLATFORM_UNSUPPORTED
    assert "--on" in reply["body"]


@pytest.mark.parametrize(
    "payload,code",
    [
        ({"reviewer": "codex"}, rj.REVIEWER_UNSUPPORTED),
        ({"head": "main"}, rj.REQUEST_INVALID),
        ({"model": "--dangerously"}, rj.REQUEST_INVALID),
        ({"model": "haiku"}, rj.REQUEST_INVALID),
        ({"project": "../etc"}, rj.REQUEST_INVALID),
    ],
)
def test_malformed_payloads_are_refused(ws, vm, project, repos, payload, code):
    req, _ = _request(ws, "vm-x", project, repos, **payload)
    reply = rj.run_review_job(
        m.get_message(req["id"]),
        JobContext(vm="vm-x"),
        env={},
        runner_factory=lambda model, env: FakeRunner(),
    )
    assert reply.payload["error_code"] == code


def test_default_resolver_uses_this_vms_checkout(ws, vm, project, repos):
    assert rj.default_checkout_resolver(ws, project, vm) == str(repos.checkout)
    assert rj.default_checkout_resolver(ws, project, "another-vm") is None
    assert rj.default_checkout_resolver(ws, "no-such-project", vm) is None


def test_unregistered_checkout_replies_no_checkout(ws, vm, project, repos):
    req, _ = _request(ws, "vm-without-checkout", project, repos)
    _run("vm-without-checkout", FakeRunner())
    reply = _reply(req["id"])
    assert reply["payload"]["error_code"] == rj.NO_CHECKOUT
    assert "checkout scan" in reply["body"]


def test_model_and_credentials_come_from_the_environment(monkeypatch):
    pytest.importorskip("agent_notes.core.work_item._review_runners")
    runner = rj.default_runner_factory(
        "claude-haiku-5-5",
        {
            rj.CREDENTIAL_ENV: "CLAUDE_CODE_OAUTH_TOKEN, MISSING_ONE",
            "CLAUDE_CODE_OAUTH_TOKEN": "not-a-real-token",
            rj.CLAUDE_BIN_ENV: "/opt/claude",
        },
    )
    assert runner.requested_model == "claude-haiku-5-5"
    assert runner.executable == "/opt/claude"
    assert runner.credentials == {"CLAUDE_CODE_OAUTH_TOKEN": "not-a-real-token"}


def _review_cli(capsys, *argv):
    import argparse

    from agent_notes.cli.review import register_review_parsers

    parser = argparse.ArgumentParser()
    register_review_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["review", *argv, "--json"])
    rc = args.func(args)
    output = capsys.readouterr().out
    assert rc == 0, output
    return json.loads(output)


def test_review_show_returns_the_stored_artifact(ws, vm, project, repos, capsys):
    import argparse

    from agent_notes.cli.review import register_review_parsers

    repos.push()
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner())
    parser = argparse.ArgumentParser()
    register_review_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["review", "show", str(req["id"]), "--json"])
    assert args.func(args) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "replied"
    assert shown["attempt"]["status"] == "result_validated"
    assert shown["attempt"]["head_sha"] == repos.head
    assert shown["artifact"]["result"]["verdict"] == "accept"
    assert shown["artifact"]["git"]["repository_identity"] == f"default/{project}"


# ---------------------------------------------------------------------------
# Work-item reviews bind to the real item (WI-087)
# ---------------------------------------------------------------------------

CLAUDE = "claude-opus-5-5"
GPT = "gpt-6.1-sol"
GEMINI = "gemini-4-argon-medium"


@pytest.fixture
def act_as(monkeypatch):
    from agent_notes.core.work_item import _independence

    for name in (
        *_independence.MODEL_ENVS,
        *_independence.HARNESS_ENVS,
        m.SESSION_ENV,
        *(var for var, _ in m.HARNESS_ENV_VARS),
    ):
        monkeypatch.delenv(name, raising=False)

    def act(actor: str, model: str) -> None:
        monkeypatch.setenv("AGENT_NOTES_ACTOR_ID", actor)
        monkeypatch.setenv("AGENT_NOTES_MODEL", model)

    return act


def _project_id(ws: int, slug: str) -> int:
    return coredb.get_project(ws, slug).id


def _in_review(ws: int, slug: str, identifier: str) -> dict:
    from agent_notes.core.work_item_model import WorkItemModel

    pid = _project_id(ws, slug)
    WorkItemModel.file_work_item(
        project_id=pid,
        identifier=identifier,
        title="Bump the value",
        body="value must become 2",
        status="open",
        embedding=[0.0] * 768,
    )
    WorkItemModel.update_work_item(project_id=pid, identifier=identifier, status="in_progress")
    WorkItemModel.update_work_item(project_id=pid, identifier=identifier, status="in_review")
    return WorkItemModel.get_work_item(pid, identifier)


def _work_item_request(ws, vm, slug, repos, wi: dict, **payload) -> dict:
    values = {
        "work_item": wi["identifier"],
        "work_item_entity_id": wi["entity_id"],
        "title": f"{wi['identifier']}: {wi['title']}",
        "brief": "captured at request time",
        "model": CLAUDE,
    }
    values.update(payload)
    req, _ = _request(ws, vm, slug, repos, **values)
    return req


def _attempt_row(attempt_id: str) -> dict:
    with coredb._conn() as conn:
        return conn.execute(
            "SELECT * FROM review_delegation_attempts WHERE attempt_id = %s",
            (uuid.UUID(attempt_id),),
        ).fetchone()


def _max_lamport(entity_id: str) -> int:
    with coredb._conn() as conn:
        return conn.execute(
            "SELECT max(lamport) AS l FROM op_log WHERE entity_id = %s", (entity_id,)
        ).fetchone()["l"]


def _reviewed(ws, vm, project, repos, identifier: str) -> tuple[dict, str]:
    wi = _in_review(ws, project, identifier)
    repos.push()
    req = _work_item_request(ws, vm, project, repos, wi)
    _run(vm, FakeRunner(model=CLAUDE))
    payload = _reply(req["id"])["payload"]
    assert payload["status"] == "ok", payload
    return wi, payload["attempt_id"]


def test_show_rejects_an_earlier_run_for_the_same_item_and_commits(
    ws, vm, project, repos, act_as, capsys
):
    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-77")
    repos.push()
    # Payloads cannot choose what the dispatcher binds into the stored artifact.
    first = _work_item_request(ws, vm, project, repos, wi, source_message_id=42)
    _run(vm, FakeRunner(model=CLAUDE))
    original = _reply(first["id"])
    assert original["payload"]["status"] == "ok"
    checked = _review_cli(capsys, "show", str(first["id"]))
    assert checked["outcome"]["evidence"] == "matched"
    assert checked["artifact"]["source_message_id"] == first["id"]

    second = _work_item_request(ws, vm, project, repos, wi)
    m.reply(
        second["id"],
        from_vm=vm,
        from_project=project,
        body="Replay the first receipt on a later request",
        payload=dict(original["payload"], request_id=second["id"]),
    )
    shown = _review_cli(capsys, "show", str(second["id"]))
    assert shown["outcome"]["evidence"] == "mismatch"
    assert shown["outcome"]["verdict"] is shown["attempt"] is shown["artifact"] is None


@pytest.mark.parametrize(
    ("mode", "verdict", "expected"),
    [
        ("legacy", "accept", None),
        ("attested", "accept", "would_adversarial_pass"),
        ("attested", "request_changes", "would_request_changes"),
    ],
)
def test_show_checks_the_recorded_recommendation_and_keeps_legacy_findings(
    ws, vm, project, repos, act_as, capsys, monkeypatch, mode, verdict, expected
):
    from dataclasses import replace

    from agent_notes.core.work_item._delegated_review import IdentityAssurance

    # Simulate two dispatcher capabilities, keeping the evaluator, artifact,
    # journal, message and reader real. Normal dispatch uses asserted identity.
    original = rj._work_item_request

    def build(*args):
        request = original(*args)
        if mode == "legacy":
            return replace(request, source_message_id=None)
        return replace(
            request,
            identity_assurance=IdentityAssurance.ATTESTED,
            evidence_ref="fixture:attested-run",
        )

    monkeypatch.setattr(rj, "_work_item_request", build)
    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-78")
    repos.push()
    req = _work_item_request(ws, vm, project, repos, wi)
    blocking = [{"title": "Check", "detail": "Revisit the change", "paths": ["code.py"]}]
    doc = _document(verdict, blocking if verdict == "request_changes" else [])
    _run(vm, FakeRunner(doc, model=CLAUDE))
    result = _review_cli(capsys, "show", str(req["id"]))
    assert result["artifact"]["result"]["verdict"] == verdict
    outcome = result["outcome"]
    assert outcome["recommendation"] == expected
    if mode == "legacy":
        assert "source_message_id" not in result["artifact"]
        assert outcome["execution"] == "unknown" and outcome["evidence"] == "unchecked"
        assert outcome["verdict"] is None
    else:
        assert outcome["evidence"] == "matched" and outcome["verdict"] == verdict
        assert result["reply"]["payload"]["recommendation"] == expected


@pytest.mark.parametrize(
    ("brief", "expected"),
    [
        ("value must become 2", "matches the request"),
        ("value must become 3", "Hold this review"),
        ("", "Hold this review"),
    ],
)
def test_show_compares_dispatch_requirements_without_changing_the_journal(
    ws, vm, project, repos, act_as, capsys, brief, expected
):
    import argparse

    from agent_notes.cli.review import register_review_parsers

    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-79")
    repos.push()
    req = _work_item_request(ws, vm, project, repos, wi, brief=brief, dispatch_text_sha256="0" * 64)
    _run(vm, FakeRunner(model=CLAUDE))
    result = _review_cli(capsys, "show", str(req["id"]))
    assert result["outcome"]["evidence"] == "matched"
    assert result["outcome"]["verdict"] == "accept"
    assert result["artifact"]["dispatch_text_sha256"] != "0" * 64
    parser = argparse.ArgumentParser()
    register_review_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["review", "show", str(req["id"])])
    assert args.func(args) == 0
    output = capsys.readouterr().out
    assert expected in output
    assert ("Verdict: accept" in output) == (expected == "matches the request")
    assert "value must become" not in output
    assert _attempt_row(result["attempt"]["attempt_id"])["status"] == "result_validated"


def test_work_item_review_binds_the_item_and_applies_with_attempt(
    ws, vm, project, repos, act_as, capsys
):
    from agent_notes.core.work_item_model import WorkItemModel

    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-1")
    repos.push()
    req = _work_item_request(ws, vm, project, repos, wi)
    runner = FakeRunner(model=CLAUDE)

    _run(vm, runner)

    reply = _reply(req["id"])
    payload = reply["payload"]
    assert payload["status"] == "ok", reply["body"]
    assert payload["work_item"] == "RJ-1"
    from agent_notes.cli.review import _attempt_and_artifact, _outcome

    outcome = _outcome(req, [reply])
    _attempt_and_artifact(req, reply, outcome)
    assert outcome["evidence"] == "matched" and outcome["verdict"] == "accept"
    for change in ({"work_item_entity_id": "d" * 64}, {"work_item": "other"}):
        wrong = dict(req, payload=dict(req["payload"], **change))
        outcome = _outcome(wrong, [reply])
        assert _attempt_and_artifact(wrong, reply, outcome) == (None, None)
        assert outcome["execution"] == "conflict" and outcome["verdict"] is None
    assert payload["recommendation"] == "store_only"
    assert f"Check the stored review with agent-notes review show {req['id']}" in reply["body"]
    assert "a separate decision by an eligible reviewer" in reply["body"]
    assert "work-item review" not in reply["body"] and "--attempt" not in reply["body"]
    assert runner.prompt.startswith("Perform an adversarial code review for this work item.")
    assert "Work item: RJ-1" in runner.prompt
    assert "value must become 2" in runner.prompt
    # The queued brief is "captured at request time". The worker reviewed the live body.
    checked = _review_cli(capsys, "show", str(req["id"]))
    rendered = b'{"brief":"value must become 2","title":"RJ-1: Bump the value"}'
    assert checked["artifact"]["dispatch_text_sha256"] == hashlib.sha256(rendered).hexdigest()
    attempt = _attempt_row(payload["attempt_id"])
    assert attempt["work_item_entity_id"] == wi["entity_id"]
    assert attempt["work_item_identifier"] == "RJ-1"
    assert attempt["project_id"] == _project_id(ws, project)
    assert attempt["item_lamport"] == _max_lamport(wi["entity_id"])

    pid = _project_id(ws, project)
    WorkItemModel.review_transition(
        pid, "RJ-1", "adversarial_pass", "Claude accepted", attempt_id=payload["attempt_id"]
    )
    assert WorkItemModel.get_work_item(pid, "RJ-1")["status"] == "in_human_review"
    assert _attempt_row(payload["attempt_id"])["status"] == "transition_applied"

    # A later lookup must not imply the previously applied transition never happened.
    import argparse

    from agent_notes.cli.review import register_review_parsers

    parser = argparse.ArgumentParser()
    register_review_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["review", "show", str(req["id"])])
    capsys.readouterr()
    assert args.func(args) == 0
    text = capsys.readouterr().out
    assert "transition_applied" in text and "Review evidence matched" in text
    assert "This lookup does not change work-item state." in text
    assert "No work item changed." not in text and "work-item review pass" not in text


def test_work_item_review_attempt_can_accept(ws, vm, project, repos, act_as):
    from agent_notes.core.work_item_model import WorkItemModel

    act_as("agent:codex", GPT)
    _, attempt_id = _reviewed(ws, vm, project, repos, "RJ-2")
    pid = _project_id(ws, project)
    act_as("agent:gemini", GEMINI)
    WorkItemModel.review_transition(pid, "RJ-2", "adversarial_pass", "Gemini passed")
    act_as("agent:codex", GPT)
    WorkItemModel.review_transition(pid, "RJ-2", "accept", "Claude accepted", attempt_id=attempt_id)
    assert WorkItemModel.get_work_item(pid, "RJ-2")["status"] == "done"


def test_same_lineage_work_item_attempt_is_still_refused(ws, vm, project, repos, act_as):
    from agent_notes.core.work_item._independence import IndependenceError
    from agent_notes.core.work_item_model import WorkItemModel

    act_as("agent:claude-impl", "claude-sonnet-5-5")
    _, attempt_id = _reviewed(ws, vm, project, repos, "RJ-3")
    with pytest.raises(IndependenceError, match="shares the reviewer's model lineage"):
        WorkItemModel.review_transition(
            _project_id(ws, project), "RJ-3", "adversarial_pass", "x", attempt_id=attempt_id
        )


def test_work_item_attempt_is_stale_after_a_content_edit(ws, vm, project, repos, act_as):
    from agent_notes.core.work_item._independence import IndependenceError
    from agent_notes.core.work_item_model import WorkItemModel

    act_as("agent:codex", GPT)
    _, attempt_id = _reviewed(ws, vm, project, repos, "RJ-4")
    pid = _project_id(ws, project)
    WorkItemModel.update_work_item(project_id=pid, identifier="RJ-4", body="changed")
    with pytest.raises(IndependenceError, match="changed after review attempt"):
        WorkItemModel.review_transition(pid, "RJ-4", "adversarial_pass", "x", attempt_id=attempt_id)


def test_unknown_work_item_fails_instead_of_becoming_a_brief(ws, vm, project, repos):
    repos.push()
    req, _ = _request(ws, vm, project, repos, work_item="RJ-404", model=CLAUDE)
    runner = FakeRunner(model=CLAUDE)
    _run(vm, runner)
    reply = _reply(req["id"])
    assert reply["payload"]["status"] == "error"
    assert reply["payload"]["error_code"] == rj.WORK_ITEM_NOT_FOUND
    assert "RJ-404" in reply["body"]
    assert runner.prompt == ""
    with coredb._conn() as conn:
        count = conn.execute(
            "SELECT count(*) AS n FROM review_delegation_attempts WHERE work_item_entity_id = %s",
            (f"brief:agent-message-{req['id']}",),
        ).fetchone()["n"]
    assert count == 0


def test_a_refiled_work_item_is_not_the_one_requested(ws, vm, project, repos, act_as):
    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-5")
    repos.push()
    req = _work_item_request(ws, vm, project, repos, wi, work_item_entity_id="f" * 64)
    runner = FakeRunner(model=CLAUDE)
    _run(vm, runner)
    assert _reply(req["id"])["payload"]["error_code"] == rj.WORK_ITEM_NOT_FOUND
    assert runner.prompt == ""


def test_work_item_not_in_review_is_refused(ws, vm, project, repos, act_as):
    from agent_notes.core.work_item_model import WorkItemModel

    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-6")
    WorkItemModel.update_work_item(
        project_id=_project_id(ws, project), identifier="RJ-6", status="in_progress"
    )
    repos.push()
    req = _work_item_request(ws, vm, project, repos, wi)
    runner = FakeRunner(model=CLAUDE)
    _run(vm, runner)
    assert _reply(req["id"])["payload"]["error_code"] == "REVIEW_DELEGATION_STATE_INVALID"
    assert runner.prompt == ""


def test_old_shape_work_item_request_binds_by_identifier(ws, vm, project, repos, act_as):
    """A request queued before WI-087 carries no entity id; the identifier suffices."""
    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-7")
    repos.push()
    req, _ = _request(ws, vm, project, repos, work_item="RJ-7", model=CLAUDE)
    _run(vm, FakeRunner(model=CLAUDE))
    payload = _reply(req["id"])["payload"]
    assert payload["status"] == "ok"
    assert _attempt_row(payload["attempt_id"])["work_item_entity_id"] == wi["entity_id"]


def test_the_journal_never_records_a_watermark_newer_than_the_read(ws, project, act_as):
    """The lower of the caller's lamport and the plan-time lamport is kept."""
    from agent_notes.core.work_item._delegated_review import ReviewRequest
    from agent_notes.core.work_item._review_git import ResolvedGitTarget
    from agent_notes.core.work_item._review_journal import plan_attempt

    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-9")
    current = _max_lamport(wi["entity_id"])
    target = ResolvedGitTarget(
        repository_root=Path("/repository"),
        base_sha="a" * 40,
        head_sha="b" * 40,
        merge_base_sha="a" * 40,
        changed_paths=("code.py",),
    )
    recorded = {}
    for read_at in (current - 1, current + 5, None):
        request = ReviewRequest(
            work_item_entity_id=wi["entity_id"],
            work_item_identifier="RJ-9",
            work_item_title="t",
            work_item_body="b",
            work_item_status="in_review",
            repository_identity="default/x",
            repository_root=Path("/repository"),
            base_revision="a" * 40,
            head_revision="b" * 40,
            harness="claude",
            requested_model=CLAUDE,
            item_lamport=read_at,
        )
        with coredb._conn() as conn:
            row = plan_attempt(
                conn,
                project_id=_project_id(ws, project),
                request=request,
                target=target,
                prompt_digest=uuid.uuid4().hex * 2,
            )
            conn.commit()
        recorded[read_at] = row["item_lamport"]
    assert recorded == {current - 1: current - 1, current + 5: current, None: current}


@pytest.mark.parametrize(
    "payload",
    [{"work_item": 7}, {"work_item": "  "}, {"work_item": "RJ-8", "work_item_entity_id": 5}],
)
def test_malformed_work_item_is_refused(ws, vm, project, repos, payload):
    req, _ = _request(ws, "vm-x", project, repos, **payload)
    reply = rj.run_review_job(
        m.get_message(req["id"]),
        JobContext(vm="vm-x"),
        env={},
        runner_factory=lambda model, env: FakeRunner(),
    )
    assert reply.payload["error_code"] == rj.REQUEST_INVALID


def test_bound_recommendation():
    from agent_notes.cli.review import _recommendation

    row = dict(
        work_item_entity_id="brief:agent-message-1",
        identity_assurance="attested",
        evidence_ref="attestation",
    )
    assert _recommendation(row, "accept") == "store_only"
    row["work_item_entity_id"] = "1" * 64
    assert _recommendation(row, "accept") == "would_adversarial_pass"
    assert _recommendation(row, "request_changes") == "would_request_changes"
    for assurance in ("asserted", "degraded"):
        assert _recommendation(dict(row, identity_assurance=assurance), "accept") == "store_only"


def test_show_reads_bound_attempt_and_filters_workspace(
    ws, vm, project, repos, capsys, monkeypatch
):
    import argparse
    import json
    from types import SimpleNamespace

    from agent_notes.cli import review

    repos.push()
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner())
    args = argparse.Namespace(
        id=req["id"], json=True, expect_head=repos.head, expect_base=repos.base
    )
    monkeypatch.setattr(review, "resolve_caller", lambda *a, **kw: SimpleNamespace(workspace_id=ws))
    assert review.cmd_review_show(args) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["outcome"]["evidence"] == "matched"
    assert shown["artifact"]["result"]["verdict"] == shown["outcome"]["verdict"] == "accept"
    monkeypatch.setattr(review, "resolve_caller", lambda *a, **kw: SimpleNamespace(workspace_id=-1))
    assert review.cmd_review_show(args) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("legacy", ["reply", "work-item", "minimal"])
def test_historical_findings_remain_readable_without_verdict(
    ws, vm, project, repos, act_as, capsys, monkeypatch, legacy
):
    act_as("agent:codex", GPT)
    repos.push()
    if legacy == "work-item":
        _in_review(ws, project, "RJ-88")
        req, _ = _request(ws, vm, project, repos, work_item="RJ-88", model=CLAUDE)
    else:
        req, _ = _request(ws, vm, project, repos, model=CLAUDE)
    _run(vm, FakeRunner(model=CLAUDE))
    reply = _reply(req["id"])
    assert reply["payload"]["status"] == "ok"
    if legacy == "reply":
        for field in ("base_sha", "head_sha"):
            del reply["payload"][field]
    elif legacy == "minimal":
        reply["payload"] = {"attempt_id": reply["payload"]["attempt_id"]}
    monkeypatch.setattr(m, "replies_to", lambda _id: [reply])
    shown = _review_cli(capsys, "show", str(req["id"]))
    assert shown["outcome"]["evidence"] == "unchecked"
    assert shown["outcome"]["verdict"] is shown["outcome"]["recommendation"] is None
    assert shown["artifact"]["result"]["verdict"] == "accept"
    assert shown["attempt"]["head_sha"] == repos.head
    if legacy == "minimal":
        import argparse

        from agent_notes.cli.review import register_review_parsers
        from agent_notes.core.work_item import _review_journal

        parser = argparse.ArgumentParser()
        register_review_parsers(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["review", "show", str(req["id"])])
        assert args.func(args) == 0
        historical_text = capsys.readouterr().out
        assert (
            "Historical findings only" in historical_text
            and "No verified verdict." in historical_text
        )
        assert "Verdict: accept" not in historical_text
        assert "ACCEPT" not in historical_text
        get_attempt = _review_journal.get_attempt
        for mismatch in [
            {"status": "failed"},
            {"project_id": -1},
            {"work_item_entity_id": "brief:other"},
            {"head_sha": repos.base, "artifact_digest": None},
        ]:
            with monkeypatch.context() as patch:
                patch.setattr(
                    _review_journal,
                    "get_attempt",
                    lambda *a, override=mismatch: dict(get_attempt(*a), **override),
                )
                held = _review_cli(capsys, "show", str(req["id"]))
                assert held["attempt"] is held["artifact"] is None
                assert held["outcome"]["evidence"] == "mismatch"
    original = reply["payload"].copy()
    for changes in (
        {"error_code": "incomplete"},
        {"head_sha": repos.base},
        {"verdict": "request_changes"},
        {"recommendation": "would_adversarial_pass"},
        {"work_item": "different"},
        {"model": "another-model"},
        {"reported_model": "another-model"},
    ):
        reply["payload"] = dict(original, **changes)
        refused = _review_cli(capsys, "show", str(req["id"]))
        assert refused["outcome"]["evidence"] == "mismatch" and refused["artifact"] is None
    reply["payload"] = original
    monkeypatch.setattr(m, "replies_to", lambda _id: [reply] * 9)
    flood = _review_cli(capsys, "show", str(req["id"]))
    assert flood["outcome"]["execution"] == "conflict" and flood["artifact"] is None
    monkeypatch.setattr(m, "replies_to", lambda _id: [reply])
    reply["payload"]["artifact_digest"] = "0" * 64
    refused = _review_cli(capsys, "show", str(req["id"]))
    assert refused["outcome"]["evidence"] == "mismatch"
    assert refused["artifact"] is None and refused["outcome"]["verdict"] is None
    reply["from_vm"] = "other"
    assert _review_cli(capsys, "show", str(req["id"]))["artifact"] is None


def test_request_item_through_dispatch_and_show(
    ws, vm, project, repos, act_as, capsys, monkeypatch
):
    act_as("agent:codex", GPT)
    wi = _in_review(ws, project, "RJ-89")
    repos.push()
    # A base tip that advanced independently from this feature.
    _git(repos.requester, "checkout", "-qb", "other-base", repos.base)
    (repos.requester / "unrelated").write_text("new on main")
    _git(repos.requester, "add", "unrelated")
    _git(repos.requester, "commit", "-qm", "unrelated change")
    tip = _git(repos.requester, "rev-parse", "HEAD")
    _git(repos.requester, "checkout", "--detach", repos.head)
    monkeypatch.chdir(repos.requester)
    monkeypatch.setenv("AGENT_NOTES_VM", "requestbox")
    monkeypatch.setenv(m.SESSION_ENV, f"requestbox/codex/{uuid.uuid4().hex}")
    receipt = _review_cli(
        capsys,
        "request",
        "--project",
        project,
        "--on",
        vm,
        "--work-item",
        wi["identifier"],
        "--base",
        tip,
        "--head",
        "HEAD",
        "--reviewer",
        "claude",
        "--model",
        CLAUDE,
    )
    request = m.get_message(receipt["request_id"])
    assert request["payload"]["work_item_entity_id"] == wi["entity_id"]
    assert receipt["base"]["sha"] == repos.base != tip
    _run(vm, FakeRunner(model=CLAUDE))
    shown = _review_cli(
        capsys, "show", str(receipt["request_id"]), "--expect-base", receipt["base"]["sha"]
    )
    assert shown["outcome"]["evidence"] == "matched", shown["reply"]["body"]
    assert shown["outcome"]["verdict"] == "accept"
    assert shown["outcome"]["recommendation"] == "store_only"
    assert "Review is advisory" in shown["reply"]["body"]
    assert "work-item review" not in shown["reply"]["body"]
    assert "No work item was advanced" in shown["reply"]["body"]
    assert shown["attempt"]["status"] == "result_validated"
    from agent_notes.core.work_item_model import WorkItemModel

    assert (
        WorkItemModel.get_work_item(_project_id(ws, project), wi["identifier"])["status"]
        == "in_review"
    )


def test_dispatch_failure_has_no_verified_verdict(ws, vm, project, repos, capsys):
    req, _ = _request(ws, vm, project, repos, work_item=7)
    _run(vm, FakeRunner())
    shown = _review_cli(capsys, "show", str(req["id"]))
    assert shown["outcome"]["execution"] == "failed", shown["reply"]["body"]
    assert shown["outcome"]["error_code"] == rj.REQUEST_INVALID
    assert shown["outcome"]["verdict"] is shown["artifact"] is None


@pytest.mark.parametrize(
    ("title", "body", "change", "same"),
    [
        ("Empty body", "", None, True),
        ("Newly short", "δ" * 9000, "Short", False),
        ("Newly long", "Short", "δ" * 9000, False),
        ("A space at the end ", "Brief", None, True),
        ("Plan " + "é" * 201, "Brief", None, True),
        ("The full plan", "δ" * 9000 + " four", None, True),
        ("Keep the ending", "δ" * 9000 + " four", "δ" * 9000 + " five", False),
    ],
)
def test_requirement_is_compared_in_full(
    ws, vm, project, repos, act_as, capsys, monkeypatch, title, body, change, same
):
    from agent_notes.cli.review import _requirements_match
    from agent_notes.core.work_item_model import WorkItemModel

    act_as("agent:codex", GPT)
    item = "RJ-91"
    _in_review(ws, project, item)
    pid = _project_id(ws, project)
    WorkItemModel.update_work_item(pid, item, title=title, body=body)
    repos.push()
    monkeypatch.chdir(repos.requester)
    monkeypatch.setenv("AGENT_NOTES_VM", "requestbox")
    monkeypatch.setenv(m.SESSION_ENV, f"requestbox/codex/{uuid.uuid4().hex}")
    receipt = _review_cli(
        capsys,
        "request",
        "--project",
        project,
        "--on",
        vm,
        "--work-item",
        item,
        "--base",
        repos.base,
        "--head",
        "HEAD",
        "--reviewer",
        "claude",
        "--model",
        CLAUDE,
    )
    payload = receipt["request"]["payload"]
    raw = json.dumps(
        {"title": f"{item}: {title}", "brief": body},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    shortened = (payload["title"], payload["brief"]) != (f"{item}: {title}", body)
    if shortened:
        assert payload["submitted_text_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    else:
        assert "submitted_text_sha256" not in payload
    assert len(payload["title"]) <= 200 and len(payload["brief"].encode()) <= 16384
    if change:
        WorkItemModel.update_work_item(pid, item, body=change)
    _run(vm, FakeRunner(model=CLAUDE))
    shown = _review_cli(capsys, "show", str(receipt["request_id"]))
    assert shown["outcome"]["evidence"] == "matched", shown["reply"]["body"]
    artifact = shown["artifact"]
    assert _requirements_match(payload, artifact) is same
    if "dispatch_preview_sha256" in artifact:
        assert artifact["dispatch_preview_sha256"] != artifact["dispatch_text_sha256"]
    if title == "Keep the ending":
        visible = dict(title=payload["title"], brief=payload["brief"])
        display = json.dumps(visible, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert artifact["dispatch_preview_sha256"] == hashlib.sha256(display.encode()).hexdigest()
        assert artifact["dispatch_text_sha256"] != payload["submitted_text_sha256"]
    assert _requirements_match(dict(payload, title="Other"), artifact) is False
    assert _requirements_match(dict(payload, submitted_text_sha256=None), artifact) is False
    assert _requirements_match(payload, dict(artifact, dispatch_preview_sha256=None)) is False
    legacy = {k: v for k, v in payload.items() if k != "submitted_text_sha256"}
    assert _requirements_match(legacy, artifact) is (same and not shortened)
    assert WorkItemModel.get_work_item(pid, item)["status"] == "in_review"


def test_later_request_expiry_preserves_a_verified_review(ws, vm, project, repos, capsys):
    repos.push()
    req, _ = _request(ws, vm, project, repos)
    _run(vm, FakeRunner())

    def inspect():
        return _review_cli(capsys, "show", str(req["id"]))

    initial = inspect()
    assert initial["outcome"]["evidence"] == "matched"
    with coredb._conn() as conn:
        conn.execute(
            "UPDATE agent_messages SET expires_at = now() - interval '1 second' WHERE id = %s",
            (req["id"],),
        )
        conn.commit()
    later = inspect()
    assert later["status"] == "replied"
    for key in ("outcome", "reply", "attempt", "artifact"):
        assert later[key] == initial[key]
