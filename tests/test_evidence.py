"""Exercise the real CLI in separate processes without a production store."""

import json
import subprocess
import sys

import pytest

from agent_notes.core import evidence


def run(repo, *args, data=None, reason=None):
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_notes.cli",
            "evidence",
            *args,
            "--baseline",
            "HEAD",
            "--project",
            "relay",
            "--json",
        ],
        cwd=repo,
        input=data,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert not proc.stderr, proc.stderr
    out = json.loads(proc.stdout)
    if reason:
        assert proc.returncode != 0
        assert json.loads(out["error"]["detail"])["reason"] == reason
    else:
        assert proc.returncode == 0, out
    return out


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def sender(tmp_path, monkeypatch):
    repo = tmp_path / "sender"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "test")
    (repo / "one [1].md").write_text("first")
    (repo / "two.md").write_text("second")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "shared")
    return repo


def test_transfer(sender, tmp_path):
    receiver = tmp_path / "receiver"
    git(sender, "clone", "-q", "--no-local", str(sender), str(receiver))
    packet = run(sender, "create", "--rev", "HEAD", "--file", "one [1].md")
    (receiver / "one [1].md").write_text("dirty")
    assert run(receiver, "verify", data=json.dumps(packet))["status"] == "verified"
    for field, value, reason in [
        ("commit", "1" * 40, "missing_revision"),
        ("path", "absent", "missing_path"),
        ("path", "two.md", "mismatch"),
        ("project", "wrong", "wrong_project"),
        ("blob", "1" * 40, "mismatch"),
        ("commit", "HEAD", "invalid"),
    ]:
        run(receiver, "verify", data=json.dumps(dict(packet, **{field: value})), reason=reason)
    for data in ["null", '{"a":1,"a":2}', "x" * 8193]:
        run(receiver, "verify", data=data, reason="invalid")


def test_untrusted_path_and_link(sender):
    for path in ["../outside", "/abs", "a:b", "x\\y", "./two.md", "x\n", "a//b"]:
        with pytest.raises(evidence.EvidenceError, match="relative"):
            evidence.reference("HEAD", "relay", rev="HEAD", path=path)
    blob = git(sender, "rev-parse", "HEAD:two.md")
    git(sender, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    git(sender, "commit", "-qm", "link")
    run(sender, "create", "--rev", "HEAD", "--file", "link", reason="invalid")
    with pytest.raises(evidence.EvidenceError, match="history"):
        evidence.reference("HEAD~1", "relay", rev="HEAD", path="two.md")


def test_shallow_and_missing_blob(sender, tmp_path, monkeypatch):
    packet = run(sender, "create", "--rev", "HEAD", "--file", "two.md")
    git(sender, "commit", "--allow-empty", "-qm", "second")
    reader = tmp_path / "shallow"
    git(sender, "clone", "--depth=1", "--no-local", str(sender), str(reader))
    run(reader, "verify", data=json.dumps(packet), reason="missing_revision")
    git(reader, "fetch", "--depth=1", "origin", packet["commit"])
    run(reader, "verify", data=json.dumps(packet), reason="unproven_ancestry")
    oid = packet["blob"]
    obj = sender / ".git" / "objects" / oid[:2] / oid[2:]
    obj.rename(tmp_path / "withheld-blob")
    with pytest.raises(evidence.EvidenceError, match="contents"):
        evidence.reference("HEAD", "relay", packet=packet)
