"""Read only locally available, regular Git blobs in an operator-selected checkout."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


class EvidenceError(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def git(*args: str, optional: bool = False) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_LITERAL_PATHSPECS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
    )
    try:
        result = subprocess.run(["git", *args], env=env, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EvidenceError(
            "unavailable", "Cannot inspect this checkout. Check Git and the repository."
        ) from exc
    if result.returncode and not optional:
        raise EvidenceError(
            "unavailable", "Cannot read the required Git history. Check the local checkout."
        )
    return "" if result.returncode else result.stdout.decode("utf-8").rstrip("\n")


def resolve(ref: str) -> str:
    if not ref or len(ref) > 256 or ref.startswith("-") or re.search(r"[\x00-\x20:]", ref):
        raise EvidenceError("invalid", "Supply a local revision or ref.")
    oid = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}", optional=True)
    if not oid:
        raise EvidenceError(
            "missing_revision", "The cited revision is unavailable. Ask for a shared commit."
        )
    return oid


def reference(
    baseline: str, project: str | None, *, rev: str = "", path: str = "", packet: dict | None = None
) -> dict:
    root = Path(git("rev-parse", "--show-toplevel"))
    project = project or root.name
    anchor = resolve(baseline)
    if packet is not None:
        if (
            not isinstance(packet, dict)
            or set(packet) != {"version", "project", "commit", "path", "blob"}
            or type(packet["version"]) is not int
            or packet["version"] != 1
            or not all(isinstance(packet[k], str) for k in ("project", "commit", "path", "blob"))
            or not all(
                len(packet[k]) == len(anchor) and re.fullmatch("[0-9a-f]+", packet[k])
                for k in ("commit", "blob")
            )
        ):
            raise EvidenceError("invalid", "Expected a version 1 reference with full Git IDs.")
        if packet["project"] != project:
            raise EvidenceError("wrong_project", "Select the intended project checkout.")
        rev, path = packet["commit"], packet["path"]
    if (
        not re.fullmatch(r"[\w.-]{1,128}", project)
        or len(path) > 512
        or re.search(r"[\x00-\x1f\x7f:\\\\]", path)
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise EvidenceError("invalid", "Use a project slug and a repository-relative file path.")
    oid = resolve(rev)
    if packet is not None and oid != rev:
        raise EvidenceError("invalid", "Expected a commit ID.")
    if git("merge-base", anchor, oid, optional=True) != oid:
        raise EvidenceError(
            "unproven_ancestry",
            "Cannot establish shared history. Check the baseline and checkout depth.",
        )
    entry = git("ls-tree", "--full-tree", "-z", oid, "--", path)
    if not entry:
        raise EvidenceError(
            "missing_path", "The file is absent from the cited commit. Ask for a corrected path."
        )
    meta, _, name = entry.partition("\t")
    mode, kind, blob = meta.split()
    if name != path + "\0" or kind != "blob" or mode not in ("100644", "100755"):
        raise EvidenceError("invalid", "Only a regular committed file can be used.")
    if packet is not None and blob != packet["blob"]:
        raise EvidenceError(
            "mismatch", "Contents differ. Hold the handoff and request a corrected reference."
        )
    if git("cat-file", "-t", blob, optional=True) != "blob":
        raise EvidenceError("unavailable", "File contents are not available in this checkout.")
    return dict(version=1, project=project, commit=oid, path=path, blob=blob)
