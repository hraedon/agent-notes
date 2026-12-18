"""Read only locally available, regular Git blobs in an operator-selected checkout."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import BinaryIO


class EvidenceError(ValueError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _git_exe() -> str:
    """Use an explicit PATH installation even on Windows. Never search the checkout."""
    name = "git.exe" if os.name == "nt" else "git"
    for directory in os.get_exec_path():
        candidate = Path(directory.strip('"')) / name
        if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise EvidenceError("unavailable", "Install Git on an absolute PATH entry.")


def git(*args: str, optional: bool = False, output: BinaryIO | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_LITERAL_PATHSPECS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
    )
    try:
        result = subprocess.run(
            [_git_exe(), "-c", "core.warnAmbiguousRefs=true", *args],
            env=env,
            stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EvidenceError(
            "unavailable", "Cannot inspect this checkout. Check Git and the repository."
        ) from exc
    if result.returncode and not optional:
        raise EvidenceError(
            "unavailable", "Cannot read the required Git history. Check the local checkout."
        )
    if not result.returncode and args[0] == "rev-parse" and result.stderr:
        raise EvidenceError(
            "ambiguous_revision", "Git warned about this revision. Use a full commit ID."
        )
    return (
        ""
        if result.returncode or output is not None
        else result.stdout.decode("utf-8").rstrip("\n")
    )


def resolve(ref: str) -> str:
    if not ref or len(ref) > 256 or ref.startswith("-") or re.search(r"[\x00-\x20:]", ref):
        raise EvidenceError("invalid", "Supply a local revision or ref.")
    oid = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}", optional=True)
    if not oid:
        raise EvidenceError(
            "missing_revision", "The cited revision is unavailable. Ask for a shared commit."
        )
    return oid


def trusted_baseline(ref: str) -> str:
    """A local policy choice. Never let a tag shadow a tracking branch."""
    if ref == "HEAD":
        return resolve(ref)
    if re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", ref):
        oid = resolve(ref)
        if oid != ref.lower():
            raise EvidenceError("invalid", "The baseline must be a commit.")
        return oid
    if ref.startswith("origin/"):
        # Compatibility with the first published recipe. Explicitly name the
        # tracking ref, even when it only exists under a different namespace.
        if any(
            git("show-ref", "--verify", "--hash", prefix + ref, optional=True)
            for prefix in ("refs/heads/", "refs/tags/")
        ):
            raise EvidenceError("ambiguous_revision", "Use refs/remotes/origin/... explicitly.")
        ref = "refs/remotes/" + ref
    if not ref.startswith(("refs/remotes/", "refs/heads/", "refs/tags/")) or len(ref) > 256:
        raise EvidenceError("invalid", "Choose HEAD, a full commit ID or a fully qualified ref.")
    oid = git("show-ref", "--verify", "--hash", ref, optional=True)
    if not oid:
        raise EvidenceError(
            "missing_revision", "The named baseline is absent. Check the local ref."
        )
    return resolve(oid)


def reference(
    baseline: str, project: str | None, *, rev: str = "", path: str = "", packet: dict | None = None
) -> dict:
    root = Path(git("rev-parse", "--show-toplevel"))
    project = project or root.name
    anchor = trusted_baseline(baseline)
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
    # Reading only the object header can succeed for a truncated blob. Stream
    # binary content through Git's own object hash, without checkout filters.
    _verify_blob(blob)
    return dict(version=1, project=project, commit=oid, path=path, blob=blob)


def _verify_blob(blob: str) -> None:
    import hashlib
    import tempfile

    size = git("cat-file", "-s", blob, optional=True)
    if not size.isdecimal():
        raise EvidenceError("unavailable", "File contents are not available in this checkout.")
    digest = hashlib.sha256() if len(blob) == 64 else hashlib.sha1(usedforsecurity=False)
    digest.update(f"blob {size}\0".encode())
    with tempfile.TemporaryFile() as buf:
        git("cat-file", "blob", blob, output=buf)
        buf.seek(0)
        while data := buf.read(1 << 20):
            digest.update(data)
    if digest.hexdigest() != blob:
        raise EvidenceError(
            "mismatch", "The local file failed its content check. Restore a clean copy."
        )
