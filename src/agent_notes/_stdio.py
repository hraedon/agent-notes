"""Make redirected stdout/stderr UTF-8 (WI-094).

On Windows a redirected stream (a pipe, a file, a harness capturing hook
output) gets the ANSI code page, usually cp1252. Help text with an arrow then
crashes with ``UnicodeEncodeError``, and hook and orient text reaches the
harness with every non-cp1252 character mangled. Python 3.15 makes UTF-8 the
default (PEP 686); this applies it early.

Left alone: an interactive console (already UTF-8 under PEP 528; with
``PYTHONLEGACYWINDOWSSTDIO`` it is a legacy code page that UTF-8 bytes would
garble) and an explicit ``PYTHONIOENCODING``, unless Python itself ignores the
environment (``-I``/``-E``, as the hook's isolated re-run uses).

Kept import-light: the hook entry point calls it on every prompt.
"""

from __future__ import annotations

import codecs
import os
import sys


def _is_utf8(encoding: str | None) -> bool:
    try:
        return codecs.lookup(encoding or "").name == "utf-8"
    except LookupError:
        return False


def use_utf8_stdio() -> None:
    if os.environ.get("PYTHONIOENCODING") and not sys.flags.ignore_environment:
        return
    for stream in (sys.stdout, sys.stderr):
        if stream is None or _is_utf8(getattr(stream, "encoding", None)):
            continue
        try:
            if stream.isatty():
                continue
        except (ValueError, OSError):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (ValueError, OSError):  # pragma: no cover
            pass  # a stream that has already been written to
