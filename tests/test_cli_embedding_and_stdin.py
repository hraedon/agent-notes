"""Regression tests for work-item CLI embedding stripping, diagnose sanitization,
and stdin ('-') body reading across work-item, breadcrumb, and memory commands.
"""

from __future__ import annotations

import argparse
import io
import json
from unittest.mock import MagicMock, patch

import pytest

from agent_notes.cli import breadcrumbs, common, memory, work_items


def _fake_wi(**overrides):
    row = {
        "id": 42,
        "identifier": "WI-042",
        "title": "Sample work item",
        "kind": "task",
        "status": "open",
        "severity": "medium",
        "diagnostic_keys": {"embedding": "caller-kept-nested-value"},
        "attributes": {"embedding": [1, 2, 3]},
        "embedding": "[0.1, 0.2, 0.3]",
        "created_at": "2026-11-29 00:00:00+00:00",
        "updated_at": "2026-11-29 00:00:00+00:00",
    }
    row.update(overrides)
    return row


def _fake_embed_vec():
    vec = MagicMock()
    vec.tolist.return_value = [0.1, 0.2, 0.3]
    return vec


def test_strip_work_item_embedding_preserves_nested_caller_keys() -> None:
    row = _fake_wi()
    cleaned = common.strip_work_item_embedding(row)
    assert "embedding" not in cleaned
    assert cleaned["diagnostic_keys"] == {"embedding": "caller-kept-nested-value"}
    assert cleaned["attributes"] == {"embedding": [1, 2, 3]}
    # Original input dict is not mutated.
    assert "embedding" in row


def test_work_item_write_envelopes_omit_embedding(capsys) -> None:
    """Every write-path work-item command (plus heartbeat) emits clean JSON."""
    fake_model = MagicMock()
    fake_model.file_work_item.return_value = _fake_wi()
    fake_model.update_work_item.return_value = _fake_wi(status="in_progress")
    fake_model.close_work_item.return_value = _fake_wi(status="done")
    fake_model.attest_gate.return_value = _fake_wi(status="in_review")
    fake_model.review_transition.return_value = _fake_wi(status="in_human_review")
    fake_model.claim_work_item.return_value = _fake_wi(status="in_progress")
    fake_model.release_work_item.return_value = _fake_wi(status="open")
    fake_model.heartbeat_work_item.return_value = {
        "identifier": "WI-042",
        "expires_at": "2026-11-29T01:00:00+00:00",
        "heartbeat_count": 2,
    }

    with (
        patch.object(work_items, "_resolve", return_value=(1, 10, "default", "demo")),
        patch("agent_notes.core.embed.embed", return_value=_fake_embed_vec()),
        patch("agent_notes.core.work_item_model.WorkItemModel", fake_model),
    ):
        # 1. file
        rc = work_items.cmd_wi_file(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                title="T",
                body="B",
                identifier=None,
                type="task",
                status="open",
                severity="medium",
                external_refs=None,
                diagnostic_keys=None,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert "embedding" not in payload["work_item"]
        assert payload["work_item"]["diagnostic_keys"]["embedding"] == "caller-kept-nested-value"

        # 2. update
        rc = work_items.cmd_wi_update(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
                title=None,
                body=None,
                append_body=None,
                type=None,
                status="in_progress",
                severity=None,
                force=False,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert "embedding" not in payload["work_item"]
        assert payload["work_item"]["status"] == "in_progress"

        # 3. close
        rc = work_items.cmd_wi_close(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
                force=False,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert "embedding" not in payload["work_item"]

        # 4. attest-gate
        rc = work_items.cmd_wi_attest_gate(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
                reason="verified",
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert "embedding" not in payload["work_item"]

        # 5-8. all four review transitions: pass, accept, reject, request-changes
        for fn in (
            work_items.cmd_wi_review_pass,
            work_items.cmd_wi_review_accept,
            work_items.cmd_wi_review_reject,
            work_items.cmd_wi_review_request_changes,
        ):
            rc = fn(
                argparse.Namespace(
                    workspace=None,
                    project=None,
                    path=None,
                    json=True,
                    identifier="WI-042",
                    note="reviewed",
                    same_lineage_acknowledged=None,
                    attempt=None,
                )
            )
            assert rc == 0
            payload = json.loads(capsys.readouterr().out)
            assert "embedding" not in payload["work_item"]
            assert payload["work_item"]["attributes"]["embedding"] == [1, 2, 3]

        # 9. claim
        rc = work_items.cmd_wi_claim(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
                ttl=300,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert "embedding" not in payload["work_item"]

        # 10. release
        rc = work_items.cmd_wi_release(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert "embedding" not in payload["work_item"]

        # 11. heartbeat (returns lease envelope, no embedding field)
        rc = work_items.cmd_wi_heartbeat(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
                ttl=300,
            )
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["lease"]["heartbeat_count"] == 2
        assert "embedding" not in payload["lease"]


def test_diagnose_sanitizes_embedding_without_mutating_ops(capsys) -> None:
    raw_op_payload = {"title": "T", "embedding": [0.5, 0.6]}
    raw_result = {
        "work_item": _fake_wi(),
        "ops": [{"op_type": "create", "lamport": 1, "payload": raw_op_payload}],
        "recent_changes": [],
    }
    fake_model = MagicMock()
    fake_model.diagnose.return_value = raw_result

    with (
        patch.object(work_items, "_resolve", return_value=(1, 10, "default", "demo")),
        patch("agent_notes.core.work_item_model.WorkItemModel", fake_model),
    ):
        rc = work_items.cmd_wi_diagnose(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=True,
                identifier="WI-042",
            )
        )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "embedding" not in payload["work_item"]
    assert payload["ops"][0]["payload"]["embedding"] == "<omitted>"
    # Underlying stored op dict was not mutated.
    assert raw_op_payload["embedding"] == [0.5, 0.6]


def test_broken_pipe_propagates_cleanly() -> None:
    fake_model = MagicMock()
    fake_model.claim_work_item.return_value = _fake_wi()
    with (
        patch.object(work_items, "_resolve", return_value=(1, 10, "default", "demo")),
        patch("agent_notes.core.work_item_model.WorkItemModel", fake_model),
        patch("builtins.print", side_effect=BrokenPipeError),
    ):
        with pytest.raises(BrokenPipeError):
            work_items.cmd_wi_claim(
                argparse.Namespace(
                    workspace=None,
                    project=None,
                    path=None,
                    json=True,
                    identifier="WI-042",
                    ttl=300,
                )
            )


def test_stdin_body_multiline_unicode_and_quotes(monkeypatch) -> None:
    sample = "Line 1: \"quoted\" & 'single'\nLine 2: café — arrow → ok\nLine 3: end"
    fake_model = MagicMock()
    fake_model.file_work_item.return_value = _fake_wi()
    fake_model.get_work_item.return_value = _fake_wi()
    fake_model.get_work_item_body.return_value = "Existing body"
    fake_model.update_work_item.return_value = _fake_wi()

    with (
        patch.object(work_items, "_resolve", return_value=(1, 10, "default", "demo")),
        patch.object(breadcrumbs, "_resolve", return_value=(1, 10, "default", "demo")),
        patch("agent_notes.core.embed.embed", return_value=_fake_embed_vec()),
        patch("agent_notes.core.work_item_model.WorkItemModel", fake_model),
    ):
        # work-item file --body -
        monkeypatch.setattr("sys.stdin", io.StringIO(sample))
        rc = work_items.cmd_wi_file(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=False,
                title="Multi",
                body="-",
                identifier=None,
                type="task",
                status="open",
                severity="medium",
                external_refs=None,
                diagnostic_keys=None,
            )
        )
        assert rc == 0
        assert fake_model.file_work_item.call_args.kwargs["body"] == sample

        # work-item update --append-body -
        monkeypatch.setattr("sys.stdin", io.StringIO(sample))
        rc = work_items.cmd_wi_update(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=False,
                identifier="WI-042",
                title=None,
                body=None,
                append_body="-",
                type=None,
                status=None,
                severity=None,
                force=False,
            )
        )
        assert rc == 0
        assert fake_model.update_work_item.call_args.kwargs["body"] == f"Existing body\n\n{sample}"

        # breadcrumb file --body -
        monkeypatch.setattr("sys.stdin", io.StringIO(sample))
        rc = breadcrumbs.cmd_bc_file(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=False,
                title="Multi BC",
                body="-",
                identifier=None,
                type="todo",
                status="open",
                severity="medium",
                external_refs=None,
                diagnostic_keys=None,
            )
        )
        assert rc == 0
        assert fake_model.file_work_item.call_args.kwargs["body"] == sample

        # breadcrumb update --append-body -
        monkeypatch.setattr("sys.stdin", io.StringIO(sample))
        rc = breadcrumbs.cmd_bc_update(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=False,
                identifier="WI-042",
                title=None,
                body=None,
                append_body="-",
                type=None,
                status=None,
                severity=None,
                force=False,
            )
        )
        assert rc == 0
        assert fake_model.update_work_item.call_args.kwargs["body"] == f"Existing body\n\n{sample}"


def test_memory_update_stdin_body(monkeypatch) -> None:
    sample = 'First "line"\nSecond line — 日本語'
    monkeypatch.setattr("sys.stdin", io.StringIO(sample))
    fake_target = MagicMock(ws_id=1, proj_id=10, scope="repo", scope_key="demo")
    fake_update = MagicMock(return_value={"id": 7, "name": "m1", "body": sample})
    fake_warn = MagicMock(return_value=None)

    with (
        patch.object(memory, "_target", return_value=fake_target),
        patch("agent_notes.core.memory_model.update_memory", fake_update),
        patch("agent_notes.core.memory_model.size_warning", fake_warn),
    ):
        rc = memory.cmd_mem_update(
            argparse.Namespace(
                workspace=None,
                project=None,
                path=None,
                json=False,
                name="m1",
                body="-",
                attributes=None,
            )
        )
    assert rc == 0
    assert fake_update.call_args.kwargs["body"] == sample
    assert fake_warn.call_args.args[1] == sample


# --- stdin bytes (real pipe, not a StringIO) --------------------------------
#
# The StringIO tests above never decode bytes. A real pipe on Windows is
# decoded with the ANSI code page, so these run a subprocess and force that
# code page with PYTHONIOENCODING, which reproduces it on any OS.

_READ_BODY_SCRIPT = (
    "import sys\n"
    "from agent_notes.cli.common import read_body_arg\n"
    "text = read_body_arg('-', use_json='--json' in sys.argv)\n"
    "sys.stdout.buffer.write(text.encode('utf-8', 'surrogateescape'))\n"
)


def _pipe_body(data: bytes, *extra: str):
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONUTF8"] = "0"
    return subprocess.run(
        [sys.executable, "-c", _READ_BODY_SCRIPT, *extra],
        input=data,
        capture_output=True,
        env=env,
        timeout=60,
    )


@pytest.mark.parametrize(
    "text",
    [
        "café — arrow → ok",
        "ŁÓDŹ: bytes 0x81/0x8D/0x8F/0x90/0x9D are undefined in cp1252",
        "日本語 and 🚀\nsecond line",
    ],
)
def test_stdin_body_decodes_utf8_bytes_regardless_of_console_code_page(text) -> None:
    proc = _pipe_body(text.encode("utf-8"))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert proc.stdout.decode("utf-8") == text


def test_stdin_body_drops_a_utf8_bom() -> None:
    proc = _pipe_body(b"\xef\xbb\xbfhello \xe2\x86\x92")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert proc.stdout.decode("utf-8") == "hello →"


def test_stdin_body_that_is_not_utf8_fails_with_an_envelope() -> None:
    proc = _pipe_body(b"caf\xe9\n", "--json")  # cp1252/latin-1 bytes, not UTF-8
    assert proc.returncode != 0
    envelope = json.loads(proc.stdout.decode("utf-8"))
    assert envelope["error"]["code"] == "VALIDATION_FAILED"


def test_stdin_body_normalizes_line_endings_like_the_text_layer_did() -> None:
    proc = _pipe_body(b"one\r\ntwo\rthree\n")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert proc.stdout.decode("utf-8") == "one\ntwo\nthree\n"
