"""WI-094: redirected CLI output is UTF-8 whatever the console code page.

A pipe on Windows gets cp1252, and `work-item review --help` (which shows
U+2192 arrows) crashed with UnicodeEncodeError. The subprocess forces a
non-UTF-8 stdio encoding on any OS: the C locale without coercion on POSIX,
the ANSI code page on Windows.
"""

from __future__ import annotations

import os
import subprocess
import sys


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


def test_the_probe_environment_really_is_not_utf8() -> None:
    assert _probe_encoding(_non_utf8_env()).lower().replace("-", "") != "utf8"


def test_review_help_survives_a_non_utf8_pipe() -> None:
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
