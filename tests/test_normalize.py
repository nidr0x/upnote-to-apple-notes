from __future__ import annotations

import json
from pathlib import Path
import pytest

from upnote_to_apple_notes.models import (
    ExtractionResult,
    NotebookRecord,
    NoteRecord,
    WorkspaceRecord,
)
from upnote_to_apple_notes.normalize import write_export_tree


def test_write_export_tree_writes_manifest_and_note_html(tmp_path: Path) -> None:
    extraction = ExtractionResult(
        notebooks=[NotebookRecord(source_id=10, name="Personal")],
        notes=[
            NoteRecord(
                source_id=1,
                notebook_id=10,
                title="Note 1",
                raw_content="<p>raw html body</p>",
                created_at="2024-01-01T09:00:00Z",
                updated_at="2024-01-02T09:00:00Z",
                tags=["alpha"],
            )
        ],
    )

    write_export_tree(extraction, tmp_path)

    manifest_path = tmp_path / "manifest.json"
    note_html_path = tmp_path / "notes" / "note-1.html"

    assert manifest_path.exists()
    assert note_html_path.exists()

    manifest = json.loads(manifest_path.read_text())
    assert manifest["counts"]["notes"] == 1
    assert manifest["counts"]["notebooks"] == 1
    assert manifest["notes"][0]["notebook_path"] == ["Personal"]
    assert manifest["notes"][0]["fingerprint"]
    assert note_html_path.read_text() == "<p>raw html body</p>"


def test_write_export_tree_fails_when_note_notebook_is_missing(tmp_path: Path) -> None:
    extraction = ExtractionResult(
        notebooks=[],
        notes=[
            NoteRecord(
                source_id=1,
                notebook_id=10,
                title="Note 1",
                raw_content="<p>raw html body</p>",
                created_at="2024-01-01T09:00:00Z",
                updated_at="2024-01-02T09:00:00Z",
                tags=[],
            )
        ],
    )

    with pytest.raises(ValueError, match="notebook_id 10"):
        write_export_tree(extraction, tmp_path, strict_notebooks=True)

    assert not (tmp_path / "manifest.json").exists()
    assert not (tmp_path / "notes").exists()
    assert not (tmp_path / "raw").exists()


def test_write_export_tree_writes_nested_notebook_path_and_root_note(tmp_path: Path) -> None:
    extraction = ExtractionResult(
        notebooks=[
            NotebookRecord(source_id="root", name="Clients"),
            NotebookRecord(source_id="child", name="Invoices", parent_id="root"),
        ],
        notes=[
            NoteRecord(
                source_id="foldered",
                notebook_id="child",
                title="Invoice",
                raw_content="<p>invoice</p>",
                created_at="1",
                updated_at="2",
                tags=[],
            ),
            NoteRecord(
                source_id="root-note",
                notebook_id=None,
                title="Inbox",
                raw_content="<p>inbox</p>",
                created_at="3",
                updated_at="4",
                tags=[],
            ),
        ],
    )

    manifest = write_export_tree(extraction, tmp_path)

    assert manifest.notes[0].notebook_path == ["Clients", "Invoices"]
    assert manifest.notes[1].notebook_path == []


def test_note_fingerprint_changes_when_notebook_path_changes(tmp_path: Path) -> None:
    fingerprints = []
    for folder_name in ("Personal", "Archive"):
        manifest = write_export_tree(
            ExtractionResult(
                notebooks=[NotebookRecord(source_id="folder-1", name=folder_name)],
                notes=[
                    NoteRecord(
                        source_id="note-1",
                        notebook_id="folder-1",
                        title="Same note",
                        raw_content="<p>same body</p>",
                        created_at="2024-01-01T00:00:00Z",
                        updated_at="2024-01-02T00:00:00Z",
                        tags=["same-tag"],
                    )
                ],
            ),
            tmp_path / folder_name,
        )
        fingerprints.append(manifest.notes[0].fingerprint)

    assert fingerprints[0] != fingerprints[1]


def test_write_export_tree_fails_for_broken_notebook_parent(tmp_path: Path) -> None:
    extraction = ExtractionResult(
        notebooks=[
            NotebookRecord(source_id="child", name="Invoices", parent_id="missing")
        ],
        notes=[],
    )

    with pytest.raises(ValueError, match="missing parent_id missing"):
        write_export_tree(extraction, tmp_path, strict_notebooks=True)


def test_write_export_tree_rewrites_copied_local_image_urls(tmp_path: Path) -> None:
    source_root = tmp_path / "upnote"
    source_image = source_root / "images" / "image.jpg"
    source_image.parent.mkdir(parents=True)
    source_image.write_bytes(b"image")
    extraction = ExtractionResult(
        notebooks=[],
        notes=[
            NoteRecord(
                source_id="note-1",
                notebook_id=None,
                title="Image note",
                raw_content='<img src="http://localhost:9425/images/image.jpg">',
                created_at="2024-01-01T00:00:00Z",
                updated_at="2024-01-02T00:00:00Z",
            )
        ],
    )

    manifest = write_export_tree(extraction, tmp_path / "export", source_root)

    exported_image = tmp_path / "export" / "assets" / "images" / "image.jpg"
    assert exported_image.read_bytes() == b"image"
    assert exported_image.as_uri() in (tmp_path / "export" / "notes" / "note-note-1.html").read_text()
    assert manifest.assets.copied_files == 1


def test_write_export_tree_does_not_delete_existing_assets(tmp_path: Path) -> None:
    source_root = tmp_path / "upnote"
    (source_root / "images").mkdir(parents=True)
    (source_root / "images" / "current.jpg").write_bytes(b"current")
    (source_root / "images" / "unreferenced.jpg").write_bytes(b"unused")
    export_root = tmp_path / "export"
    stale_asset = export_root / "assets" / "images" / "stale.jpg"
    stale_asset.parent.mkdir(parents=True)
    stale_asset.write_bytes(b"stale")

    extraction = ExtractionResult(
        notebooks=[],
        notes=[
            NoteRecord(
                source_id="note-1",
                notebook_id=None,
                title="With image",
                raw_content='<img src="http://localhost:9425/images/current.jpg">',
                created_at="2024-01-01T00:00:00Z",
                updated_at="2024-01-02T00:00:00Z",
            )
        ],
    )
    write_export_tree(extraction, export_root, source_root)

    assert stale_asset.read_bytes() == b"stale"
    assert (export_root / "assets" / "images" / "current.jpg").read_bytes() == b"current"
    assert not (export_root / "assets" / "images" / "unreferenced.jpg").exists()


def test_write_export_tree_can_prefix_notebooks_with_workspace(tmp_path: Path) -> None:
    extraction = ExtractionResult(
        workspaces=[WorkspaceRecord(source_id="space-1", name="Team Space")],
        notebooks=[
            NotebookRecord(
                source_id="notebook-1",
                name="Projects",
                workspace_id="space-1",
            )
        ],
        notes=[
            NoteRecord(
                source_id="note-1",
                notebook_id="notebook-1",
                workspace_id="space-1",
                title="Plan",
                raw_content="<p>Plan</p>",
                created_at="1",
                updated_at="2",
                note_links=["note-2"],
                file_ids=["file-1"],
            )
        ],
    )

    manifest = write_export_tree(
        extraction, tmp_path / "export", spaces_as_folders=True
    )

    assert manifest.notes[0].notebook_path == ["Team Space", "Projects"]
    raw = json.loads((tmp_path / "export" / "raw" / "note-note-1.json").read_text())
    assert raw["note_links"] == ["note-2"]
    assert raw["file_ids"] == ["file-1"]


def test_write_export_tree_recovers_orphans_cycles_and_records_multi_notebook_warnings(
    tmp_path: Path,
) -> None:
    extraction = ExtractionResult(
        notebooks=[
            NotebookRecord(source_id="orphan-child", name="OrphanSub", parent_id="deleted-parent"),
            NotebookRecord(source_id="cyc-a", name="CycleA", parent_id="cyc-b"),
            NotebookRecord(source_id="cyc-b", name="CycleB", parent_id="cyc-a"),
            NotebookRecord(source_id="primary", name="Primary"),
            NotebookRecord(source_id="secondary", name="Secondary"),
        ],
        notes=[
            NoteRecord(
                source_id="n-orphan",
                notebook_id="deleted-nb",
                title="Orphan Note",
                raw_content="<p>orphan</p>",
                created_at="1",
                updated_at="2",
            ),
            NoteRecord(
                source_id="n-multi",
                notebook_id="primary",
                notebook_ids=["primary", "secondary"],
                title="Multi Note",
                raw_content="<p>multi</p>",
                created_at="1",
                updated_at="2",
            ),
        ],
    )

    manifest = write_export_tree(extraction, tmp_path / "export")

    assert manifest.notes[0].notebook_path == ["_Orphaned"]
    assert manifest.notes[1].notebook_path == ["Primary"]
    assert manifest.notes[1].additional_notebook_paths == [["Secondary"]]
    assert "orphaned_notebooks" in manifest.warnings
    assert "orphaned_notes" in manifest.warnings
    assert "multi_notebook_notes" in manifest.warnings


def test_write_export_tree_decodes_urls_resolves_files_and_disambiguates_collisions(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "upnote"
    (source_root / "images").mkdir(parents=True)
    (source_root / "files").mkdir(parents=True)
    (source_root / "blob_storage").mkdir(parents=True)

    (source_root / "images" / "my photo.png").write_bytes(b"img-bytes")
    (source_root / "files" / "report.pdf").write_bytes(b"pdf-from-files")
    (source_root / "blob_storage" / "report.pdf").write_bytes(b"pdf-from-blob")

    extraction = ExtractionResult(
        notebooks=[],
        file_map={"f-1": "files/report.pdf"},
        notes=[
            NoteRecord(
                source_id="n1",
                notebook_id=None,
                title="Assets",
                raw_content=(
                    '<img src="http://localhost:9425/images/my%20photo.png?v=2">'
                    '<a href="http://localhost:9425/blob_storage/report.pdf">doc</a>'
                ),
                created_at="1",
                updated_at="2",
                file_ids=["f-1"],
            )
        ],
    )

    manifest = write_export_tree(extraction, tmp_path / "export", source_root)
    note = manifest.notes[0]

    assert [p.name for p in note.inline_image_paths] == ["my photo.png"]
    assert len(note.attachment_paths) == 2
    assert len({p.name for p in note.attachment_paths}) == 2
    assert not manifest.assets.missing_references


def test_note_fingerprint_changes_when_attachment_content_changes(tmp_path: Path) -> None:
    source_root = tmp_path / "upnote"
    (source_root / "files").mkdir(parents=True)
    attachment = source_root / "files" / "doc.pdf"
    note = NoteRecord(
        source_id="n1",
        notebook_id=None,
        title="Doc",
        raw_content='<a href="http://localhost:9425/files/doc.pdf">doc</a>',
        created_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-02T00:00:00Z",
    )

    attachment.write_bytes(b"v1")
    m1 = write_export_tree(ExtractionResult(notebooks=[], notes=[note]), tmp_path / "e1", source_root)
    attachment.write_bytes(b"v2")
    m2 = write_export_tree(ExtractionResult(notebooks=[], notes=[note]), tmp_path / "e2", source_root)

    assert m1.notes[0].fingerprint != m2.notes[0].fingerprint


def test_write_export_tree_resolves_files_urls_stored_in_images_dir(tmp_path: Path) -> None:
    source_root = tmp_path / "upnote"
    (source_root / "images").mkdir(parents=True)
    (source_root / "images" / "doc.pdf").write_bytes(b"%PDF-1.4")

    note = NoteRecord(
        source_id="n-pdf",
        notebook_id=None,
        title="PDF Note",
        raw_content='<a href="http://localhost:9425/files/doc.pdf">doc.pdf</a>',
        created_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-02T00:00:00Z",
    )

    manifest = write_export_tree(ExtractionResult(notebooks=[], notes=[note]), tmp_path / "export", source_root)
    exported = manifest.notes[0]

    assert [p.name for p in exported.attachment_paths] == ["doc.pdf"]
    assert not manifest.assets.missing_references
