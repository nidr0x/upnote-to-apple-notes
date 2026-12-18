from __future__ import annotations

import json
import os
import selectors
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import ExportManifest

TRANSIENT_JXA_PATTERNS = (
    "-1712",
    "-600",
    "-609",
    "appleevent timed out",
    "connection is invalid",
    "application isn't running",
)


class JxaTimeoutError(RuntimeError):
    """Raised when an osascript / Apple Notes invocation exceeds its timeout."""


def is_transient_jxa_error(message: str) -> bool:
    lowered = message.lower()
    return any(pattern in lowered for pattern in TRANSIENT_JXA_PATTERNS)


def build_jxa_payload(
    manifest: ExportManifest,
    export_root: Path,
    account_name: str | None = None,
    destination_ids: dict[str, str] | None = None,
    include_source_footer: bool = True,
) -> dict[str, object]:
    def resolve_path(path: Path) -> str:
        return str(export_root / path) if not path.is_absolute() else str(path)

    notes_payload: list[dict[str, object]] = []
    for note in manifest.notes:
        entry: dict[str, object] = {
            "source_id": note.source_id,
            "title": note.title,
            "folder": note.notebook_path,
            "html_path": str(export_root / note.html_path),
            "created_at": note.created_at,
            "updated_at": note.updated_at,
            "tags": note.tags,
            "marker": note.provenance_marker,
            "attachment_paths": [resolve_path(path) for path in note.attachment_paths],
        }
        if note.inline_image_paths:
            entry["inline_image_paths"] = [
                resolve_path(path) for path in note.inline_image_paths
            ]
        if destination_ids is not None:
            dest_id = destination_ids.get(str(note.source_id))
            if dest_id:
                entry["destination_id"] = dest_id
        notes_payload.append(entry)

    payload: dict[str, object] = {
        "account_name": account_name,
        "notes": notes_payload,
    }
    if destination_ids:
        payload["known_destination_ids"] = list(destination_ids.values())
    if not include_source_footer:
        payload["include_source_footer"] = False
    return payload


def _serialize_jxa_payload(payload: dict[str, object]) -> str:
    return json.dumps(payload)


def _run_jxa_once(
    script_path: Path, payload: dict[str, object], timeout_seconds: float
) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["osascript", "-l", "JavaScript", str(script_path)],
            input=_serialize_jxa_payload(payload),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        raise JxaTimeoutError(
            f"JXA import timed out after {timeout_seconds}s"
        ) from error

    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip() or "JXA import failed"
        raise RuntimeError(
            f"JXA import failed with exit code {result.returncode}: {message}"
        )
    if not result.stdout.strip():
        raise RuntimeError("JXA import returned no output")
    parsed = json.loads(result.stdout)
    parsed.setdefault("returncode", result.returncode)
    return parsed


def run_jxa_import(
    script_path: Path,
    payload: dict[str, object],
    *,
    timeout_seconds: float = 120.0,
    max_retries: int = 2,
) -> dict[str, Any]:
    operation = payload.get("operation")
    is_idempotent = operation in {"accounts", "verify"}
    attempts = 1 + max(0, max_retries)
    last_error: Exception | None = None

    for attempt in range(attempts):
        try:
            return _run_jxa_once(script_path, payload, timeout_seconds)
        except Exception as error:
            last_error = error
            can_retry = attempt + 1 < attempts and (
                is_idempotent or is_transient_jxa_error(str(error))
            )
            if not can_retry:
                raise
            time.sleep(float(2**attempt))

    assert last_error is not None
    raise last_error


def run_jxa_import_stream(
    script_path: Path,
    payload: dict[str, object],
    on_note_result: Callable[[dict[str, Any]], None],
    *,
    timeout_seconds: float = 120.0,
) -> list[dict[str, Any]]:
    stream_payload = dict(payload)
    stream_payload["stream_jsonl"] = True

    proc = subprocess.Popen(
        ["osascript", "-l", "JavaScript", str(script_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    try:
        proc.stdin.write(_serialize_jxa_payload(stream_payload).encode("utf-8"))
        proc.stdin.close()
    except BrokenPipeError:
        pass

    results: list[dict[str, Any]] = []
    selector = selectors.DefaultSelector()
    stdout_fd = proc.stdout.fileno()
    selector.register(stdout_fd, selectors.EVENT_READ)
    last_activity = time.monotonic()
    buffer = bytearray()

    def process_line(raw_line: bytes) -> None:
        stripped = raw_line.decode("utf-8", errors="replace").strip()
        if not stripped:
            return
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError as error:
            stderr_output = proc.stderr.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"JXA streaming output was invalid JSON ({stripped!r}): {stderr_output or error}"
            ) from error
        if event.get("type") == "note_result" and isinstance(event.get("note"), dict):
            note_result = event["note"]
            results.append(note_result)
            on_note_result(note_result)

    try:
        while True:
            remaining = timeout_seconds - (time.monotonic() - last_activity)
            if remaining <= 0:
                proc.kill()
                proc.wait()
                raise JxaTimeoutError(
                    f"JXA streaming import timed out after {timeout_seconds}s"
                )

            events = selector.select(timeout=remaining)
            if not events:
                proc.kill()
                proc.wait()
                raise JxaTimeoutError(
                    f"JXA streaming import timed out after {timeout_seconds}s"
                )

            chunk = os.read(stdout_fd, 65536)
            if not chunk:
                break
            last_activity = time.monotonic()
            buffer.extend(chunk)
            while True:
                newline_index = buffer.find(b"\n")
                if newline_index == -1:
                    break
                line_bytes = bytes(buffer[:newline_index])
                del buffer[: newline_index + 1]
                process_line(line_bytes)
        if buffer:
            process_line(bytes(buffer))
    finally:
        selector.close()

    stderr_output = proc.stderr.read().decode("utf-8", errors="replace").strip()
    returncode = proc.wait()
    if returncode != 0:
        message = stderr_output or f"JXA import failed with exit code {returncode}"
        raise RuntimeError(
            f"JXA import failed with exit code {returncode}: {message}"
        )
    return results
