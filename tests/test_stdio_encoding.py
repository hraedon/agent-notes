"""WI-094: redirected CLI output is UTF-8 whatever the console code page.

A pipe on Windows gets cp1252, and `work-item review --help` (which shows
U+2192 arrows) crashed with UnicodeEncodeError. The subprocess forces a
non-UTF-8 stdio encoding on any OS: the C locale without coercion on POSIX,
the ANSI code page on Windows.
"""

from __future__ import annotations

import codecs
import os
import subprocess
import sys

import pytest


def _non_utf8_env(**extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PYTHONIOENCODING", "PYTHONUTF8", "LC_ALL", "LC_CTYPE", "LANG")
    }
    env.update(PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C", **extra)
    return env


def _probe_encoding(env: dict[str, str]) -> str:
    return subprocess.run(
        [sys.executable, "-c", "import sys; print(sys.stdout.encoding)"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    ).stdout.strip()


def _require_non_utf8_child() -> None:
    # A Windows host whose ANSI code page is 65001 already pipes UTF-8, and
    # the tests below would pass without the fix. Skip rather than pass.
    encoding = _probe_encoding(_non_utf8_env())
    if codecs.lookup(encoding).name == "utf-8":
        pytest.skip(f"child stdio is already UTF-8 ({encoding}); nothing to reproduce")


def test_review_help_survives_a_non_utf8_pipe() -> None:
    _require_non_utf8_child()
    proc = subprocess.run(
        [sys.executable, "-m", "agent_notes.cli", "work-item", "review", "--help"],
        capture_output=True,
        env=_non_utf8_env(),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-2000:]
    out = proc.stdout.decode("utf-8")
    assert "→" in out


def test_explicit_pythonioencoding_is_respected() -> None:
    script = (
        "import sys\n"
        "from agent_notes._stdio import use_utf8_stdio\n"
        "use_utf8_stdio()\n"
        "print(sys.stdout.encoding)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=_non_utf8_env(PYTHONIOENCODING="latin-1"),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().lower().replace("-", "") in ("latin1", "iso88591")


def test_isolated_mode_ignores_an_inherited_pythonioencoding() -> None:
    """The hook re-runs itself with -I, where Python ignores PYTHONIOENCODING;
    the helper must not defer to a setting the interpreter didn't apply."""
    _require_non_utf8_child()
    script = (
        "import sys\n"
        "from agent_notes._stdio import use_utf8_stdio\n"
        "use_utf8_stdio()\n"
        "print(sys.stdout.encoding)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=_non_utf8_env(PYTHONIOENCODING="utf-8"),
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert codecs.lookup(proc.stdout.strip()).name == "utf-8"


def test_review_brief_from_a_real_pipe() -> None:
    """POSIX stdin can leave CR in the text even with a UTF-8 codec."""
    program = (
        "from agent_notes.cli.review import _review_brief\n"
        "import sys\n"
        "sys.stdout.buffer.write(_review_brief('-').encode('utf-8'))"
    )
    with_cr = "P + B ≥ 88\r\nOil − burn × 3\r"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", program],
        env=_non_utf8_env(),
        input=with_cr.encode(),
        capture_output=True,
        check=True,
        timeout=60,
    )
    assert proc.stdout == "P + B ≥ 88\nOil − burn × 3\n".encode()
