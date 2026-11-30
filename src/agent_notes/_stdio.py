"""Make redirected stdout/stderr UTF-8 (WI-094).

On Windows a redirected stream (a pipe, a file, a harness capturing hook
output) gets the ANSI code page, usually cp1252. Help text with an arrow then
crashes with ``UnicodeEncodeError``, and hook and orient text reaches the
harness with every non-cp1252 character mangled. A real console is already
UTF-8 (PEP 528) and is left alone, as is an explicit ``PYTHONIOENCODING``.
Python 3.15 makes UTF-8 the default (PEP 686); this applies it early.

Kept import-light: the hook entry point calls it on every prompt.
"""

from __future__ import annotations

import os
import sys


def use_utf8_stdio() -> None:
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        encoding = (
            (getattr(stream, "encoding", None) or "").lower().replace("-", "").replace("_", "")
        )
        if encoding == "utf8":
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (
            ValueError,
            OSError,
        ):  # pragma: no cover - a stream already written in another encoding
            pass
