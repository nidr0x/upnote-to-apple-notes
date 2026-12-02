from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest

from upnote_to_apple_notes.cli import (
    _script_path,
    run_import,
    run_preflight,
    run_rollback,
    run_verify,
)
from upnote_to_apple_notes.models import ExtractionResult, NoteRecord
from upnote_to_apple_notes.normalize import write_export_tree
from upnote_to_apple_notes.state import state_path_for_account

pytestmark = pytest.mark.macos_live


@pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("RUN_MACOS_LIVE_TESTS") != "1",
    reason="Live Apple Notes test requires macOS and RUN_MACOS_LIVE_TESTS=1",
)
def test_live_apple_notes_on_my_mac_roundtrip(tmp_path: Path) -> None:
    account = os.environ.get("MACOS_LIVE_NOTES_ACCOUNT", "On My Mac")
    folder_name = f"_upnote_test_{uuid.uuid4().hex[:8]}"
    source_root = tmp_path / "source"
    (source_root / "images").mkdir(parents=True)
    # 1x1 transparent PNG
    (source_root / "images" / "pixel.png").write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
            "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae"
            "426082"
        )
    )

    export_root = tmp_path / "export"
    note_id = f"live-{uuid.uuid4().hex[:8]}"
    extraction = ExtractionResult(
        notebooks=[],
        notes=[
            NoteRecord(
                source_id=note_id,
                notebook_id=None,
                title="Live Test Note",
                raw_content='<p>Body text</p><img src="http://localhost:9425/images/pixel.png">',
                created_at="2024-01-01T10:00:00Z",
                updated_at="2024-01-02T10:00:00Z",
                tags=["live-test"],
            )
        ],
    )
    # Place inside temporary folder so user notes stay clean
    from upnote_to_apple_notes.models import NotebookRecord

    extraction = ExtractionResult(
        notebooks=[NotebookRecord(source_id="nb-live", name=folder_name)],
        notes=[
            NoteRecord(
                source_id=note_id,
                notebook_id="nb-live",
                title="Live Test Note",
                raw_content='<p>Body text</p><img src="http://localhost:9425/images/pixel.png">',
                created_at="2024-01-01T10:00:00Z",
                updated_at="2024-01-02T10:00:00Z",
                tags=["live-test"],
            )
        ],
    )
    write_export_tree(extraction, export_root, source_root)
    assert run_preflight(export_root)["ready"] is True

    state_path = state_path_for_account(export_root, account)
    session_id = str(uuid.uuid4())
    try:
        rc = run_import(
            export_root,
            _script_path(),
            state_path,
            "skip-existing",
            account_name=account,
            session_id=session_id,
        )
        assert rc == 0

        verify_report = run_verify(export_root, _script_path(), account)
        assert verify_report["ready"] is True
    finally:
        run_rollback(state_path, _script_path(), account, session_id, apply=True)
