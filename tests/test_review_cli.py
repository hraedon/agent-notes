"""JSON shapes for `agent-notes review request|show|list` (Plan 025 WI-5.5)."""

from __future__ import annotations

import argparse
import json
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from agent_notes.cli import review as review_cli
from agent_notes.core import db as coredb
from agent_notes.core import messaging as m

pytestmark = pytest.mark.usefixtures("ephemeral_db")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def vm() -> str:
    return f"cli-vm-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch, vm) -> dict:
    monkeypatch.setattr(review_cli, "_windows", lambda: False)
    remote = tmp_path / "remote.git"
    repo = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "review@example.invalid")
    _git(repo, "config", "user.name", "Review Test")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "base commit")
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "Make it two")
    head = _git(repo, "rev-parse", "HEAD")

    ws = coredb.get_or_create_workspace("default", "Default Workspace").id
    slug = f"cli-{uuid.uuid4().hex[:8]}"
    coredb.get_or_create_project(ws, slug=slug, name=slug, repo_root=str(repo))
    session = f"{vm}/codex/{uuid.uuid4().hex}"
    monkeypatch.chdir(repo)
    for var in (m.SESSION_ENV, m.PASEO_ENV, review_cli.REVIEW_VM_ENV):
        monkeypatch.delenv(var, raising=False)
    for var, _ in m.HARNESS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENT_NOTES_VM", vm)
    monkeypatch.setenv(m.SESSION_ENV, session)
    return {"repo": repo, "base": base, "head": head, "ws": ws, "slug": slug, "session": session}


def _cli(capsys, *argv: str) -> tuple[int, dict]:
    parser = argparse.ArgumentParser()
    review_cli.register_review_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(list(argv))
    code = args.func(args)
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else {}


def _request(capsys, *extra: str) -> tuple[int, dict]:
    base = ("review", "request", "--reviewer", "claude", "--base", "origin/main", "--head", "HEAD")
    return _cli(capsys, *base, *extra)


def _push(repo: Path) -> None:
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/feature")


def test_request_shape_and_row(capsys, checkout, vm):
    _push(checkout["repo"])
    code, out = _request(
        capsys,
        "--on",
        "mvmcc02",
        "--json",
    )
    assert code == 0, out
    assert set(out) >= {"request_id", "request", "to_vm", "base", "head", "instruction", "reply"}
    assert out["to_vm"] == "mvmcc02"
    assert out["base"] == {"ref": "origin/main", "sha": checkout["base"]}
    assert out["head"] == {"ref": "HEAD", "sha": checkout["head"], "pushed": True}
    assert out["session"] == checkout["session"]
    assert out["instruction"] == review_cli.INSTRUCTION
    assert out["reply"] is None and out["warnings"] == []
    row = m.get_message(out["request_id"])
    assert row["kind"] == "request" and row["to_vm"] == "mvmcc02"
    assert row["from_session"] == checkout["session"]
    assert row["from_project"] == checkout["slug"]
    payload = row["payload"]
    assert payload["job"] == "review" and payload["reviewer"] == "claude"
    assert payload["project"] == checkout["slug"] and payload["workspace_id"] == checkout["ws"]
    assert payload["title"] == "Make it two"
    assert "- Make it two" in payload["brief"]


def test_unpushed_head_is_refused_unless_allowed(capsys, checkout):
    code, out = _request(
        capsys,
        "--json",
    )
    assert code == 4
    assert out["error"]["code"] == "HEAD_NOT_PUSHED"
    assert m.list_requests(checkout["ws"], from_session=checkout["session"]) == []

    code, out = _request(
        capsys,
        "--allow-unpushed",
        "--brief",
        "Check the arithmetic.\nMore.",
        "--json",
    )
    assert code == 0
    assert out["head"]["pushed"] is False
    assert any("not pushed" in w for w in out["warnings"])
    payload = m.get_message(out["request_id"])["payload"]
    assert payload["title"] == "Check the arithmetic."
    assert payload["brief"] == "Check the arithmetic.\nMore."


def test_standalone_brief_is_bounded_at_utf8_boundary_without_a_work_item_digest(capsys, checkout):
    _push(checkout["repo"])
    before = "x" * (16384 - 21)
    code, out = _request(capsys, "--brief", before + "δ" * 40, "--json")
    assert code == 0
    payload = m.get_message(out["request_id"])["payload"]
    assert payload["brief"] == before + "\n...(truncated)"
    assert payload["work_item"] is None and "submitted_text_sha256" not in payload


def test_review_vm_comes_from_the_environment(capsys, checkout, monkeypatch):
    _push(checkout["repo"])
    monkeypatch.setattr(review_cli, "_windows", lambda: True)
    monkeypatch.setenv(review_cli.REVIEW_VM_ENV, "MVMCC02")
    code, out = _request(
        capsys,
        "--json",
    )
    assert code == 0 and out["to_vm"] == "mvmcc02"


def test_a_bare_model_alias_is_refused_before_sending(capsys, checkout):
    _push(checkout["repo"])
    code, out = _request(capsys, "--model", "haiku", "--json")
    assert code == 4 and out["error"]["code"] == "MODEL_INVALID"
    assert "claude-haiku-" in out["error"]["message"]
    assert m.list_requests(checkout["ws"], from_session=checkout["session"]) == []


def test_bad_revision_is_refused(capsys, checkout):
    code, out = _cli(
        capsys,
        "review",
        "request",
        "--reviewer",
        "claude",
        "--base",
        "origin/main",
        "--head",
        "no-such-branch",
        "--json",
    )
    assert code == 4 and out["error"]["code"] == "REVISION_INVALID"


def test_work_item_brief(capsys, checkout, monkeypatch):
    _push(checkout["repo"])
    from agent_notes.core.kernel import content_hash
    from agent_notes.core.work_item_model import WorkItemModel

    monkeypatch.setattr(
        WorkItemModel,
        "get_work_item",
        classmethod(
            lambda cls, pid, ident: {
                "identifier": ident,
                "title": "Fix it",
                "entity_id": "e" * 64,
                "body_hash": content_hash("The body."),
            }
        ),
    )
    monkeypatch.setattr(
        WorkItemModel, "get_work_item_body", classmethod(lambda cls, pid, ident: "The body.")
    )
    code, out = _request(
        capsys,
        "--work-item",
        "WI-7",
        "--json",
    )
    assert code == 0
    payload = m.get_message(out["request_id"])["payload"]
    assert payload["work_item"] == "WI-7"
    assert payload["work_item_entity_id"] == "e" * 64
    assert payload["project"] == checkout["slug"] and payload["workspace_id"] == checkout["ws"]
    assert payload["title"] == "WI-7: Fix it" and payload["brief"] == "The body."
    assert "submitted_text_sha256" not in payload
    # Do not publish an inconsistent pair if a second read returned a new body.
    monkeypatch.setattr(
        WorkItemModel, "get_work_item_body", classmethod(lambda cls, pid, ident: "New body.")
    )
    monkeypatch.setattr(m, "send_message", lambda **_: pytest.fail("unexpected send"))
    code, error = _request(capsys, "--work-item", "WI-7", "--json")
    assert code == 4 and error["error"]["code"] == "VALIDATION_FAILED"


def test_wait_times_out_with_the_request_id(capsys, checkout):
    _push(checkout["repo"])
    code, out = _request(
        capsys,
        "--wait",
        "0.3",
        "--json",
    )
    assert code == 2
    error = out["error"]
    assert error["code"] == "AWAIT_TIMEOUT" and error["retryable"] is False
    request_id = json.loads(error["detail"])["request_id"]
    assert f"review show {request_id}" in error["message"]
    assert "Do not resend" in error["message"]
    assert m.get_message(request_id)["kind"] == "request"
    assert len(m.list_requests(checkout["ws"], from_session=checkout["session"])) == 1


def test_show_and_list_track_status(capsys, checkout, vm):
    _push(checkout["repo"])
    _, out = _request(
        capsys,
        "--on",
        "rev-box",
        "--json",
    )
    rid = out["request_id"]

    code, shown = _cli(capsys, "review", "show", str(rid), "--json")
    assert code == 0
    assert set(shown) == {"request", "status", "reply", "attempt", "artifact", "outcome"}
    assert shown["status"] == "queued" and shown["reply"] is None

    assert m.claim_requests("rev-box", claimer="rev-box/dispatcher")
    assert _cli(capsys, "review", "show", str(rid), "--json")[1]["status"] == "claimed"

    m.reply(
        rid,
        from_vm="rev-box",
        from_project=checkout["slug"],
        body="Review: ACCEPT",
        payload={"job": "review", "status": "ok", "verdict": "accept"},
        wake=True,
    )
    shown = _cli(capsys, "review", "show", str(rid), "--json")[1]
    assert shown["status"] == "replied"
    assert shown["reply"]["payload"]["verdict"] == "accept"
    assert shown["reply"]["to_session"] == checkout["session"]

    code, listed = _cli(capsys, "review", "list", "--mine", "--json")
    assert code == 0
    assert [r["request_id"] for r in listed["requests"]] == [rid]
    item = listed["requests"][0]
    assert item["status"] == "replied" and item["head"] == checkout["head"]
    assert item["to_vm"] == "rev-box" and item["project"] == checkout["slug"]
    assert item["outcome"]["verdict"] is None
    # The actual producer's receipt and reply must also work as a related-list anchor.
    cmd = ("review", "list", "--related-to", str(rid))
    assert _cli(capsys, *cmd, "--json") == (0, listed)
    assert "Review: ACCEPT" not in json.dumps(listed)
    parser = argparse.ArgumentParser()
    review_cli.register_review_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(cmd)
    assert args.func(args) == 0
    summary = capsys.readouterr().out
    assert f"#{rid}  [original]" in summary
    assert "accept" not in summary.lower()
    for key, expected in [("head", 0), ("base", 4)]:
        assert (
            _cli(capsys, "review", "show", str(rid), "--expect-head", checkout[key], "--json")[0]
            == expected
        )
    assert m.review_metadata(-1, [rid]) == {}


def test_show_unknown_request(capsys, checkout):
    code, out = _cli(capsys, "review", "show", "999999999", "--json")
    assert code == 2 and out["error"]["code"] == "NOT_FOUND"
    assert "original workspace" in out["error"]["message"]


@pytest.fixture
def queue_review(checkout, vm):
    def send(*, ws=checkout["ws"], kind="request", sender="one", expires=None, **fields):
        return m.send_message(
            workspace_id=ws,
            kind=kind,
            from_session=f"{vm}/codex/{sender}",
            from_vm=vm,
            to_vm=vm,
            body="private",
            expires_in=expires,
            payload={
                "job": "review",
                "workspace_id": ws,
                "reviewer": "claude",
                "project": checkout["slug"],
                "base": checkout["base"],
                "head": checkout["head"],
                **fields,
            },
        )["id"]

    return send


def test_related_filters_before_limit_across_sessions(capsys, checkout, vm, queue_review):
    original = queue_review()
    peer = queue_review(sender="two", title="A separate task")
    reply = m.reply(
        peer,
        from_vm=vm,
        body="private verdict",
        payload={
            "job": "review",
            "status": "ok",
            "verdict": "request_changes",
            "findings": ["private finding"],
        },
    )
    other = queue_review(base="f" * 40, reviewer="other", expires=timedelta(seconds=-1))
    # None of these may displace a match. The foreign row even claims our workspace.
    foreign = coredb.get_or_create_workspace(vm, vm).id
    queue_review(ws=foreign, workspace_id=checkout["ws"])
    queue_review(project="other")
    queue_review(kind="message")
    queue_review(job="other")
    for _ in range(21):
        queue_review(head=checkout["head"][:12] + "a" * 28)

    cmd = ("review", "list", "--json")
    assert len(_cli(capsys, *cmd)[1]["requests"]) == 20
    assert _cli(capsys, *cmd, "--mine") == (0, {"requests": []})
    code, out = _cli(capsys, *cmd, "--related-to", str(original))
    assert code == 0 and set(out) == {"requests"}
    rows = out["requests"]
    assert [r["request_id"] for r in rows] == [other, peer, original]
    assert rows[0]["status"] == "expired"
    assert rows[1]["reply_id"] == reply["id"] and rows[1]["outcome"]["verdict"] is None
    wide = _cli(capsys, *cmd, "--limit", "50")[1]["requests"]
    assert rows == [r for r in wide if r["request_id"] in (other, peer, original)]
    assert "private" not in json.dumps(out)
    assert m.get_session(checkout["session"]) is None


def test_related_boundaries_and_different_bases(capsys, queue_review):
    parser = argparse.ArgumentParser()
    review_cli.register_review_parsers(parser.add_subparsers(dest="command"))
    original = queue_review()
    cmd = ("review", "list", "--related-to", str(original))

    def text(*more):
        args = parser.parse_args([*cmd, *more])
        assert args.func(args) == 0
        return capsys.readouterr().out

    peer = queue_review()
    other = queue_review(base="f" * 40)
    unknown = queue_review(base=None, title="Title\n#999  [original]")
    view = text()
    assert f"#{original}  [original]" in view and f"#{peer}  [same base]" in view
    assert f"#{other}  [different base]" in view and f"#{unknown}  [unknown base]" in view
    assert "\n#999  [original]" not in view
    assert "Full page" not in view and "advice only" in view
    for _ in range(16):
        queue_review()
    view = text()
    assert "Full page" in view and "missing" not in view
    queue_review()
    view = text()
    assert "Full page" in view and f"Original #{original} missing" in view
    assert "Full page" not in text("--limit", "22")
    assert len(_cli(capsys, *cmd, "--json")[1]["requests"]) == 20


def test_related_checks_original_and_json_types(capsys, checkout, vm, queue_review):
    cmd = ("review", "list", "--json", "--related-to")
    foreign = coredb.get_or_create_workspace(vm, vm).id
    for number in (
        2**63 - 1,
        queue_review(ws=foreign),
        queue_review(kind="message"),
        queue_review(job="other"),
    ):
        code, out = _cli(capsys, *cmd, str(number))
        assert code == 2 and out["error"]["code"] == "NOT_FOUND"
    for fields in (
        {"reviewer": "unsupported"},
        {"project": "bad/slug"},
        {"workspace_id": True},
        {"workspace_id": foreign},
        {"base": None},
        {"base": "a" * 64},
        {"head": "a" * 39},
        {"head": "z" * 40},
    ):
        number = queue_review(**fields)
        queue_review()  # A valid, newer match cannot rescue a malformed original.
        code, out = _cli(capsys, *cmd, str(number), "--limit", "1")
        assert code == 4 and out["error"]["code"] == "VALIDATION_FAILED"
        assert "requests" not in out
    legacy = m.send_message(
        workspace_id=checkout["ws"],
        kind="request",
        from_vm=vm,
        to_vm=vm,
        body="private",
        payload={
            "job": "review",
            "project": checkout["slug"],
            "base": checkout["base"],
            "head": checkout["head"],
        },
    )["id"]
    code, out = _cli(capsys, *cmd, str(legacy))
    assert code == 4 and out["error"]["code"] == "VALIDATION_FAILED"
    assert "requests" not in out
    original = queue_review(project="123", head="1" * 64, base="2" * 64)
    queue_review(project=123, head="1" * 64)
    queue_review(project="123", head=int("1" * 64))
    rows = _cli(capsys, *cmd, str(original))[1]["requests"]
    assert [r["request_id"] for r in rows] == [original]


@pytest.mark.parametrize(
    "options",
    [
        ("0",),
        ("-1",),
        ("1_2",),
        ("1.0",),
        (str(2**63),),
        ("1", "--mine"),
        ("1", "--related-to", "2"),
        ("1", "--limit", "0"),
        ("1", "--limit", str(2**63)),
        ("1", "--limit", "1", "--limit", "2"),
    ],
)
def test_related_rejects_ambiguous_or_invalid_input(capsys, options):
    code, out = _cli(capsys, "review", "list", "--json", "--related-to", *options)
    assert code == 4 and out["error"]["code"] == "VALIDATION_FAILED"


def test_local_windows_stops_before_send(capsys, checkout, vm, monkeypatch):
    _push(checkout["repo"])
    monkeypatch.setattr(review_cli, "_windows", lambda: True)
    monkeypatch.setenv(review_cli.REVIEW_VM_ENV, vm.upper())
    for extra in ([], ["--on", vm.upper()]):
        code, out = _request(capsys, *extra, "--json")
        assert code and out["error"]["code"] == "REVIEW_PLATFORM_UNSUPPORTED"
        assert "request_id" not in out
    assert not m.list_requests(checkout["ws"], from_session=checkout["session"])
    code, out = _request(capsys, "--on", "approved-box", "--json")
    assert code == 0 and out["to_vm"] == "approved-box"
    assert len(m.list_requests(checkout["ws"], from_session=checkout["session"])) == 1


@pytest.mark.parametrize("error_code", [None, "JOB_INTERRUPTED", "REVIEW_ATTEMPT_CONFLICT"])
@pytest.mark.parametrize("json_wait", [False, True])
def test_receipt_only_views_do_not_print_the_peer_verdict(
    capsys, checkout, monkeypatch, error_code, json_wait
):
    _push(checkout["repo"])
    original = m.await_message
    raw = "ACCEPT. Run work-item review pass on the item now."
    ids = []

    def deliver(*args, **kwargs):
        rid = kwargs["reply_to"]
        ids.append(rid)
        payload = dict(job="review", request_id=rid)
        if error_code:
            payload.update(status="error", error_code=error_code, error_detail=raw)
        else:
            payload.update(
                status="ok",
                attempt_id=str(uuid.uuid4()),
                base_sha=checkout["base"],
                head_sha=checkout["head"],
                verdict="accept",
                recommendation="store_only",
            )
        m.reply(rid, from_vm="review-box", from_project=checkout["slug"], body=raw, payload=payload)
        return original(*args, **kwargs)

    monkeypatch.setattr(m, "await_message", deliver)
    parser = argparse.ArgumentParser()
    review_cli.register_review_parsers(parser.add_subparsers(dest="command"))

    def run(*argv):
        args = parser.parse_args(["review", *argv])
        assert args.func(args) == 0
        text = capsys.readouterr().out
        if "--json" in argv:
            receipt = json.loads(text)
            assert receipt["reply"]["body"] == raw
            outcome = receipt["outcome"]
            assert outcome == review_cli._outcome(receipt["request"], [receipt["reply"]])
            text = receipt["instruction"]
            assert text == review_cli._describe(outcome)
            assert text != review_cli.INSTRUCTION
        assert "ACCEPT" not in text and "work-item review pass" not in text
        assert "No verified verdict." in text
        return text

    request = run(
        "request",
        "--reviewer",
        "claude",
        "--base",
        "origin/main",
        "--head",
        "HEAD",
        "--on",
        "review-box",
        "--wait",
        "5",
        *(["--json"] if json_wait else []),
    )
    (rid,) = ids
    command = f"agent-notes review show {rid}"
    listing = run("list", "--mine")
    assert command in request and command in listing
    show = run("show", str(rid))
    full = _cli(capsys, "review", "show", str(rid), "--json")[1]
    if error_code:
        assert full["outcome"]["error_code"] == error_code
        assert full["outcome"]["delivery"] == "replied"
        assert full["outcome"]["execution"] == "failed"
        assert full["outcome"]["evidence"] == "unchecked"
        assert full["attempt"] is None and full["artifact"] is None
        notice = review_cli._describe(full["outcome"])
        assert all(notice in view for view in (request, listing, show))
    else:
        assert "missing" in show and command + " --json" in show
    assert full["reply"]["body"] == raw and full["outcome"]["verdict"] is None
    assert len(m.list_requests(checkout["ws"], from_session=checkout["session"])) == 1
    (reply,) = m.replies_to(rid)
    assert reply["claimed_by"] is not None


def test_failure_and_conflicting_replies(capsys, checkout):
    _push(checkout["repo"])
    _, out = _request(capsys, "--on", "review-box", "--json")
    rid = out["request_id"]
    assert out["outcome"]["execution"] == "unknown"
    for code, expected in [("FAILED", "failed"), ("FAILED", "failed"), ("OTHER", "conflict")]:
        m.reply(
            rid,
            from_vm="review-box",
            from_project=checkout["slug"],
            body="private",
            payload={"job": "review", "status": "error", "request_id": rid, "error_code": code},
        )
        show = _cli(capsys, "review", "show", str(rid), "--json")[1]
        listed = _cli(capsys, "review", "list", "--mine", "--json")[1]["requests"][0]
        details = show["outcome"].pop("deliveries", [])
        assert len(details) == (len(m.replies_to(rid)) if len(m.replies_to(rid)) > 1 else 0)
        assert show["outcome"] == listed["outcome"]
        assert show["outcome"]["execution"] == expected
        assert show["outcome"]["verdict"] is None
        assert "private" not in json.dumps(listed)
        assert all(r["claimed_by"] is None for r in m.replies_to(rid))


@pytest.mark.parametrize("field", ["work_item", "model", "reported_model"])
def test_list_and_show_detect_disagreement_about_subject_or_model(capsys, checkout, field):
    _push(checkout["repo"])
    _, out = _request(capsys, "--on", "review-box", "--json")
    rid = out["request_id"]
    original = dict(
        job="review",
        request_id=rid,
        status="ok",
        attempt_id=str(uuid.uuid4()),
        base_sha=checkout["base"],
        head_sha=checkout["head"],
        verdict="accept",
        recommendation="store_only",
        model="example-v1",
        reported_model="example-v1",
    )
    for payload in (original, dict(original, **{field: "other"})):
        m.reply(
            rid,
            from_vm="review-box",
            from_project=checkout["slug"],
            body="private",
            payload=payload,
        )
    shown = _cli(capsys, "review", "show", str(rid), "--json")[1]["outcome"]
    listing = _cli(capsys, "review", "list", "--mine", "--json")[1]["requests"][0]
    assert len(shown.pop("deliveries")) == 2
    assert shown["execution"] == "conflict" and shown["evidence"] == "mismatch"
    assert listing["outcome"] == shown
    assert "private" not in json.dumps(listing)


def test_late_delivery_and_unavailable_journal(capsys, checkout, monkeypatch):
    import psycopg

    _push(checkout["repo"])
    code, out = _request(capsys, "--on", "late-vm", "--wait", "0.2", "--json")
    assert code == 2
    rid = json.loads(out["error"]["detail"])["request_id"]
    payload = dict(
        job="review",
        status="ok",
        request_id=rid,
        attempt_id=str(uuid.uuid4()),
        base_sha=checkout["base"],
        head_sha=checkout["head"],
        artifact_digest="0" * 64,
        verdict="accept",
        recommendation="store_only",
    )
    m.reply(rid, from_vm="late-vm", from_project=checkout["slug"], body="late", payload=payload)

    def read():
        return _cli(capsys, "review", "show", str(rid), "--json")[1]["outcome"]

    result = read()
    assert result["evidence"] == "missing" and result["verdict"] is None

    def unavailable(*args):
        raise psycopg.OperationalError("offline")

    monkeypatch.setattr(review_cli, "_attempt_and_artifact", unavailable)
    result = read()
    assert result["evidence"] == "unavailable" and result["verdict"] is None
    assert len(m.list_requests(checkout["ws"], from_session=checkout["session"])) == 1


def test_windows_default_target_without_configuration(capsys, checkout, vm, monkeypatch):
    from agent_notes.core import config

    _push(checkout["repo"])
    monkeypatch.setattr(review_cli, "_windows", lambda: True)
    monkeypatch.setattr(config, "_env_or_suite", lambda *args: None)
    monkeypatch.setattr(m, "resolve_vm_id", lambda: vm.upper())
    assert review_cli._review_vm(None, "  Foo ") == "foo"
    code, out = _request(capsys, "--json")
    assert code and out["error"]["code"] == "REVIEW_PLATFORM_UNSUPPORTED"
    assert not m.list_requests(checkout["ws"], from_session=checkout["session"])


def test_legacy_and_mixed_vm(capsys, checkout):
    _push(checkout["repo"])
    _, out = _request(capsys, "--on", "test-review", "--json")
    row = m.get_message(out["request_id"])
    payload = dict(job="review", status="error", error_code="test", request_id=row["id"])
    reply = {"from_vm": "Test-Review", "payload": payload}
    assert review_cli._outcome(row, [reply])["execution"] == "failed"
    assert review_cli._outcome(row, [reply] * 9)["execution"] == "conflict"
    assert review_cli._outcome(row, [dict(reply, from_vm="other")])["execution"] == "unknown"
    legacy = dict(reply, payload=dict(payload, status="ok", verdict="accept"))
    assert review_cli._outcome(row, [legacy])["evidence"] == "unchecked"
    code, _ = _cli(
        capsys,
        "review",
        "show",
        str(row["id"]),
        "--expect-base",
        checkout["base"].upper(),
        "--json",
    )
    assert code == 0
    code, _ = _cli(
        capsys, "review", "show", str(row["id"]), "--expect-base", checkout["head"], "--json"
    )
    assert code == 4


def test_multiple_deliveries_show_store_ids_only(capsys, checkout):
    _push(checkout["repo"])
    _, out = _request(capsys, "--on", "review-box", "--json")
    rid = out["request_id"]
    parser = argparse.ArgumentParser()
    review_cli.register_review_parsers(parser.add_subparsers(dest="command"))

    def text(*argv):
        args = parser.parse_args(["review", *argv])
        assert args.func(args) == 0
        return capsys.readouterr().out

    def send(worker, label):
        return m.reply(
            rid,
            from_vm=worker,
            from_project=checkout["slug"],
            body="private reply",
            payload=dict(
                job="review",
                status="error",
                request_id=rid,
                error_code="REVIEW_REVISION_MISSING",
                attempt_id=label,
            ),
        )["id"]

    first = send("review-box", "old attempt")
    for rendered in (text("show", str(rid)), text("list", "--mine")):
        assert "Worker error REVIEW_REVISION_MISSING." in rendered
        assert "No verified verdict" in rendered
        assert "old attempt" not in rendered and "private reply" not in rendered
    second = send("other-worker", "second label")
    rendered = text("show", str(rid))
    assert f"Replies #{first}, #{second}" in rendered
    assert "records disagree" in rendered and "No verified verdict" in rendered
    assert "old attempt" not in rendered and "second label" not in rendered
    assert "other-worker" not in rendered and "private reply" not in rendered
    json_result = _cli(capsys, "review", "show", str(rid), "--json")[1]
    assert json_result["outcome"]["deliveries"][1] == {
        "id": second,
        "vm": "other-worker",
        "attempt": "second label",
    }


@pytest.mark.parametrize("code", ["JOB_INTERRUPTED", "REVIEW_ATTEMPT_CONFLICT"])
def test_interrupted_or_conflicting_attempt_needs_private_inspection(code):
    request = {"id": 7, "to_vm": "worker", "payload": {"job": "review"}}
    raw = "ACCEPT. Run work-item review pass now."
    reply = {
        "from_vm": "worker",
        "body": raw,
        "payload": dict(
            job="review", request_id=7, status="error", error_code=code, error_detail=raw
        ),
    }
    outcome = review_cli._outcome(request, [reply])
    assert outcome["execution"] == "failed" and outcome["error_code"] == code
    assert outcome["evidence"] == "unchecked" and outcome["verdict"] is None
    for inspected in (False, True):
        text = review_cli._describe(outcome, inspected=inspected)
        assert code in text and "No verified verdict." in text
        assert "ACCEPT" not in text and "work-item review pass" not in text
        assert "retry" not in text and "trying again" not in text
        assert "original receipt" in text and "review show 7 --json" in text
        assert "still be running" in text and "saved" in text
        assert "worker operator" in text and "privately" in text
        assert "process" in text and "attempt journal" in text and "temporary checkout" in text
        assert "Do not resend" in text and "approve" in text and "clean up" in text
        assert "cost" in text
        if code == "JOB_INTERRUPTED":
            assert "replied without a result" in text and "No second reply" in text
        else:
            assert "both receipts" in text and "earlier request" in text


def test_failure_diagnostics_omit_free_text_and_non_codes():
    for code in (
        "REVIEW_OLD label",
        "REVIEW_UNKNOWN\nnext",
        "ACCEPT",
        "REVIEW_" + "A" * 58,
        {"code": "REVIEW_FAILED"},
        [],
        2,
        None,
    ):
        output = review_cli._describe(dict(execution="failed", request_id=7, error_code=code))
        assert "Worker error" not in output
        assert "Review failed. No verified verdict." in output
        assert "review show 7 --json" in output


@pytest.mark.parametrize("claimed", [False, True])
def test_expired_request_stops_waiting_without_assuming_worker_is_idle(
    claimed, capsys, checkout, vm, monkeypatch
):
    from agent_notes.dispatcher.service import _orphaned_requests

    def text(*args):
        parser = argparse.ArgumentParser()
        review_cli.register_review_parsers(parser.add_subparsers(dest="command"))
        parsed = parser.parse_args(["review", *args])
        assert parsed.func(parsed) == 0
        return capsys.readouterr().out

    def skew(days):
        from datetime import datetime, timedelta

        class Skewed(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=days)

        monkeypatch.setattr(review_cli, "datetime", Skewed)

    def both():
        show = _cli(capsys, "review", "show", str(rid), "--json")[1]
        listing = _cli(capsys, "review", "list", "--mine", "--json")[1]
        (row,) = listing["requests"]
        assert row["request_id"] == rid
        assert "delivery_expired" not in show["request"]
        assert row["outcome"] == show["outcome"]
        assert row["status"] == show["status"] == show["outcome"]["delivery"]
        return show

    _push(checkout["repo"])
    worker = f"{vm}-target"
    claimer = f"{worker}/dispatcher"
    skew(8)
    receipt = _request(capsys, "--on", worker, "--json")[1]
    assert receipt["outcome"]["delivery"] == "queued"
    rid = receipt["request_id"]
    if claimed:
        (request,) = m.claim_requests(worker)
        assert request["id"] == rid
        assert [r["id"] for r in _orphaned_requests(claimer)] == [rid]
    assert both()["status"] == ("claimed" if claimed else "queued")
    assert "No reply yet" in text("show", str(rid))

    with coredb._conn() as conn:
        conn.execute(
            "UPDATE agent_messages SET expires_at = now() - interval '1 second' WHERE id = %s",
            (rid,),
        )
        conn.commit()
    assert m.claim_requests(worker) == _orphaned_requests(claimer) == []
    skew(-1)
    before = m.get_message(rid)
    current = both()
    assert current["status"] == "expired"
    assert current["outcome"]["execution"] == "unknown"
    assert current["outcome"]["evidence"] == "unchecked"
    assert current["outcome"]["verdict"] is current["reply"] is None
    for rendered in (text("show", str(rid)), text("list", "--mine")):
        assert "No reply yet" not in rendered
        assert "expired" in rendered and "Do not resend" in rendered
        assert "receipt" in rendered and "worker" in rendered
        assert ("No claim is recorded" in rendered) == (not claimed)
        assert ("still finish" in rendered) == claimed
        assert f"review show {rid} --json" in rendered
    assert m.get_message(rid) == before
    if claimed:
        reply = m.reply(
            rid,
            from_vm=worker,
            body="Finished after expiry",
            payload=dict(
                job="review", request_id=rid, status="error", error_code="JOB_INTERRUPTED"
            ),
        )
        late = both()
        assert late["status"] == "replied"
        assert late["reply"]["id"] == reply["id"]
        assert late["outcome"]["execution"] == "failed"
        assert "JOB_INTERRUPTED" in text("show", str(rid))
        assert m.get_message(reply["id"])["claimed_by"] is None


def test_expiry_does_not_hide_a_listed_reply_with_pruned_metadata():
    from datetime import datetime, timezone

    row = {
        "id": 7,
        "payload": {"job": "review"},
        "reply_id": 8,
        "claimed_by": "worker",
        "expires_at": datetime(2000, 1, 1, tzinfo=timezone.utc),
    }
    missing = review_cli._outcome(row, [])
    assert missing["delivery"] == "replied"
    assert missing["execution"] == "unknown" and missing["evidence"] == "unchecked"
    assert missing["verdict"] is None
    assert "No verified verdict" in review_cli._describe(missing)


@pytest.mark.parametrize(
    ("title", "brief", "warning"),
    [
        ("T" * 200, "δ" * 8192, ""),
        ("T" * 201, "δ" * 8192, "title"),
        ("T", "δ" * 8193, "brief"),
        ("T" * 201, "δ" * 8193, "title and brief"),
    ],
    ids=["exact", "long-title", "long-brief", "both"],
)
def test_warn_on_shortened_standalone_scope(capsys, checkout, vm, title, brief, warning):
    _push(checkout["repo"])
    rc, out = _request(capsys, "--title", title, "--brief", brief, "--on", f"{vm}-worker", "--json")
    assert rc == 0
    if not warning:
        assert out["warnings"] == []
    else:
        (notice,) = out["warnings"]
        assert f"shortened the {warning}." in notice
        assert f"review show {out['request_id']} --json" in notice
        assert "δ" not in notice
    assert len(m.list_requests(checkout["ws"], from_session=checkout["session"])) == 1


def test_timeout_preserves_shortening_warning(capsys, checkout, vm, monkeypatch):
    monkeypatch.setattr(m, "await_message", lambda *args, **kwargs: None)
    code, out = _request(
        capsys,
        "--on",
        vm,
        "--wait",
        "1",
        "--json",
        "--allow-unpushed",
        "--title",
        "T",
        "--brief",
        "δ" * 8193,
    )
    assert code == 2
    assert out["error"]["retryable"] is False
    assert "shortened the brief." in out["error"]["message"]
    assert "head is not pushed" in out["error"]["message"]
    assert out["error"]["message"].count("Do not resend") == 1
    assert "δ" not in out["error"]["message"]


def test_default_commit_summary_reports_omitted_subjects(capsys, checkout, vm, monkeypatch):
    _push(checkout["repo"])
    monkeypatch.setattr(review_cli, "_LOG_LINES", 1)
    worker = f"{vm}-worker"
    assert not _request(capsys, "--on", worker, "--json")[1]["warnings"]
    _git(checkout["repo"], "commit", "-qm", "More work", "--allow-empty")
    _push(checkout["repo"])
    receipt = _request(capsys, "--on", worker, "--json")[1]
    assert receipt["request"]["payload"]["brief"] == "Commits under review:\n- More work"
    assert "commit summary" in receipt["warnings"][0]
    explicit = _request(capsys, "--on", worker, "--brief", "Check both.", "--json")[1]
    assert not explicit["warnings"]


@pytest.mark.parametrize(
    ("data", "current", "setting", "expected"),
    [
        (
            "Check P + B ≥ 88\nOil − burn × 3\n".encode(),
            "cp1252",
            "",
            "Check P + B ≥ 88\nOil − burn × 3\n",
        ),
        ("Café\r\nAt 88\r".encode(), "ascii", "", "Café\nAt 88\n"),
        (b"Test only\n", "cp1252", "", "Test only\n"),
        (b"Co\xfbts\n", "cp1252", "cp1252", "Coûts\n"),
        (b"Check the full amount: \x80", "cp1252", "", None),
        (b"Private instructions \xff", "utf-8", "utf-8:replace", None),
        (b"", "cp1252", "", None),
        (b" \t\r\n", "utf-8", "", None),
        (b"V\0a\0l\0u\0e\0", "cp1252", "", None),
    ],
    ids=["symbols", "newlines", "ascii", "explicit", "invalid", "lossy", "empty", "blank", "nul"],
)
def test_review_pipe_decodes_the_original_or_stops(
    capsys, checkout, monkeypatch, vm, data, current, setting, expected
):
    import io
    import sys

    if setting:
        monkeypatch.setenv("PYTHONIOENCODING", setting)
    else:
        monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    stream = io.TextIOWrapper(io.BytesIO(data), encoding=current, errors="replace", newline="\n")
    monkeypatch.setattr(sys, "stdin", stream)
    code, out = _request(
        capsys, "--on", f"{vm}-worker", "--allow-unpushed", "--brief", "-", "--json"
    )
    requests = m.list_requests(checkout["ws"], from_session=checkout["session"])
    if expected is None:
        assert code == 4
        assert requests == []
        assert out["error"]["code"] == "VALIDATION_FAILED"
        message = out["error"]["message"]
        assert "Nothing was sent" in message and "UTF-8" in message
        assert "Private" not in message and "amount" not in message
    else:
        assert code == 0
        assert len(requests) == 1
        sent = m.get_message(out["request_id"])["payload"]
        assert sent["brief"] == expected
        assert sent["title"] == expected.splitlines()[0]


def test_review_pipe_unavailable_does_not_fall_back_to_commit_summary(
    capsys, checkout, monkeypatch, vm
):
    import sys

    monkeypatch.setattr(sys, "stdin", None)
    code, out = _request(
        capsys, "--on", f"{vm}-worker", "--allow-unpushed", "--brief", "-", "--json"
    )
    assert code == 4
    assert "Nothing was sent" in out["error"]["message"]
    assert m.list_requests(checkout["ws"], from_session=checkout["session"]) == []


def test_review_pipe_respects_text_streams_and_literal_briefs(capsys, checkout, monkeypatch, vm):
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.StringIO("Read ≥ 5!\n"))
    for arg, text in [("A direct Δ", "A direct Δ"), ("-", "Read ≥ 5!\n")]:
        code, out = _request(
            capsys, "--on", f"{vm}-worker", "--allow-unpushed", "--brief", arg, "--json"
        )
        assert code == 0
        assert m.get_message(out["request_id"])["payload"]["brief"] == text
