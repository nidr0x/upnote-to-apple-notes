from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from upnote_to_apple_notes.apple_notes import build_jxa_payload, run_jxa_import
from upnote_to_apple_notes.models import ExportManifest, ExportNoteRecord


def test_build_jxa_payload_includes_folder_path_and_provenance_marker_for_a_note(
    tmp_path: Path,
):
    manifest = ExportManifest(
        notes=[
            ExportNoteRecord(
                source_id=42,
                title="Imported note",
                notebook_path=["Work", "Project X"],
                tags=["alpha"],
                created_at="2024-01-01T00:00:00Z",
                updated_at="2024-01-02T00:00:00Z",
                html_path=Path("notes") / "note-42.html",
                raw_path=Path("raw") / "note-42.json",
                fingerprint="abc123",
                provenance_marker="upnote:42",
            )
        ],
        counts={"notes": 1, "notebooks": 1},
    )

    payload = build_jxa_payload(manifest, tmp_path)

    assert payload == {
        "account_name": None,
        "notes": [
            {
                "source_id": 42,
                "title": "Imported note",
                "folder": ["Work", "Project X"],
                "html_path": str(tmp_path / "notes" / "note-42.html"),
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-02T00:00:00Z",
                "tags": ["alpha"],
                "marker": "upnote:42",
                "attachment_paths": [],
            }
        ]
    }


def test_build_jxa_payload_can_omit_source_footer(tmp_path: Path):
    manifest = ExportManifest(
        notes=[
            ExportNoteRecord(
                source_id=42,
                title="Imported note",
                notebook_path=["Work"],
                tags=[],
                created_at="2024-01-01T00:00:00Z",
                updated_at="2024-01-02T00:00:00Z",
                html_path=Path("notes") / "note-42.html",
                raw_path=Path("raw") / "note-42.json",
                fingerprint="abc123",
                provenance_marker="upnote:42",
            )
        ],
        counts={"notes": 1, "notebooks": 1},
    )

    payload = build_jxa_payload(manifest, tmp_path, include_source_footer=False)

    assert payload["include_source_footer"] is False


def test_build_jxa_payload_includes_empty_folder_path_for_root_note(tmp_path: Path):
    manifest = ExportManifest(
        notes=[
            ExportNoteRecord(
                source_id="root-note",
                title="Root note",
                notebook_path=[],
                tags=[],
                created_at="2024-01-01T00:00:00Z",
                updated_at="2024-01-02T00:00:00Z",
                html_path=Path("notes") / "note-root.html",
                raw_path=Path("raw") / "note-root.json",
                fingerprint="root123",
                provenance_marker="upnote:root-note",
            )
        ],
        counts={"notes": 1, "notebooks": 0},
    )

    payload = build_jxa_payload(manifest, tmp_path)

    assert payload["notes"][0]["folder"] == []


def test_run_jxa_import_raises_when_launcher_fails_without_stdout(monkeypatch: pytest.MonkeyPatch):
    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=1,
            stdout="",
            stderr="execution error",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="execution error"):
        run_jxa_import(Path("import_notes.js"), {"notes": []})


def test_jxa_script_uses_a_persistent_plain_text_provenance_marker() -> None:
    script = (
        Path(__file__).parents[1]
        / "src"
        / "upnote_to_apple_notes"
        / "jxa"
        / "import_notes.js"
    ).read_text(encoding="utf-8")

    assert "UpNote source:" in script
    assert "<!-- ${escapeHtml(marker)} -->" not in script
    assert "collectImportedNotes(" in script
    assert "payload.known_destination_ids" in script
    assert "Destination note was edited after import" in script


def test_jxa_script_uses_valid_regexes_for_timestamps_and_tags() -> None:
    script = (
        Path(__file__).parents[1]
        / "src"
        / "upnote_to_apple_notes"
        / "jxa"
        / "import_notes.js"
    ).read_text(encoding="utf-8")

    assert r"/^-?\d+(?:\.\d+)?$/" in script
    assert r'.replace(/\s+/g, "-")' in script


def test_jxa_failure_result_tracks_a_note_created_before_a_later_error() -> None:
    script = (
        Path(__file__).parents[1]
        / "src"
        / "upnote_to_apple_notes"
        / "jxa"
        / "import_notes.js"
    ).read_text(encoding="utf-8")

    assert "let created = null;" in script
    assert "partialResult.destination_id = String(created.id());" in script
    assert "partialResult.created_by_importer = true;" in script


def test_run_jxa_import_raises_timeout_error_when_subprocess_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from upnote_to_apple_notes.apple_notes import JxaTimeoutError

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(JxaTimeoutError, match="timed out"):
        run_jxa_import(
            Path("import_notes.js"),
            {"notes": []},
            timeout_seconds=1.5,
            max_retries=0,
        )


def test_run_jxa_import_retries_transient_error_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    calls = {"count": 0}
    sleeps: list[float] = []

    def fake_run(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return subprocess.CompletedProcess(
                args=args[0],
                returncode=1,
                stdout="",
                stderr="execution error: Notes got an error: AppleEvent timed out. (-1712)",
            )
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout='{"notes": [{"source_id": "1", "status": "created"}]}',
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(time, "sleep", lambda sec: sleeps.append(sec))

    result = run_jxa_import(
        Path("import_notes.js"),
        {"notes": []},
        max_retries=2,
    )

    assert calls["count"] == 2
    assert sleeps == [1.0]
    assert result["notes"][0]["status"] == "created"


def test_run_jxa_import_stream_invokes_callback_per_line_and_preserves_progress_on_crash(
    tmp_path: Path,
) -> None:
    import sys
    from upnote_to_apple_notes.apple_notes import run_jxa_import_stream

    helper = tmp_path / "fake_stream.py"
    helper.write_text(
        "\n".join(
            [
                "import sys",
                "sys.stdin.read()",
                'print(\'{"type":"note_result","note":{"source_id":"n1","status":"created","destination_id":"d1"}}\', flush=True)',
                'sys.stderr.write("boom\\n")',
                "sys.exit(1)",
            ]
        ),
        encoding="utf-8",
    )

    # Monkeypatch subprocess.Popen inside apple_notes via wrapper to run python helper
    import upnote_to_apple_notes.apple_notes as apple_notes_mod

    orig_popen = subprocess.Popen

    def fake_popen(cmd, **kwargs):
        return orig_popen([sys.executable, str(helper)], **kwargs)

    seen: list[dict[str, object]] = []
    apple_notes_mod.subprocess.Popen = fake_popen
    try:
        with pytest.raises(RuntimeError, match="boom"):
            run_jxa_import_stream(
                tmp_path / "ignored.js",
                {"notes": []},
                seen.append,
                timeout_seconds=5.0,
            )
    finally:
        apple_notes_mod.subprocess.Popen = orig_popen

    assert seen == [{"source_id": "n1", "status": "created", "destination_id": "d1"}]
