from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class SourceLocation:
    database_path: Path
    assets_path: Path | None
    checked_locations: list[Path]


@dataclass(frozen=True)
class WorkspaceRecord:
    source_id: str
    name: str


@dataclass(frozen=True)
class NotebookRecord:
    source_id: str
    name: str
    parent_id: str | None = None
    workspace_id: str | None = None


@dataclass(frozen=True)
class NoteRecord:
    source_id: str
    notebook_id: str | None
    title: str
    raw_content: str
    created_at: str
    updated_at: str
    tags: list[str] = field(default_factory=list)
    notebook_ids: list[str] = field(default_factory=list)
    workspace_id: str | None = None
    note_links: list[str] = field(default_factory=list)
    file_ids: list[str] = field(default_factory=list)
    pinned: bool = False
    bookmarked: bool = False
    is_template: bool = False
    rtl: bool = False


@dataclass(frozen=True)
class ExtractionResult:
    notebooks: list[NotebookRecord]
    notes: list[NoteRecord]
    workspaces: list[WorkspaceRecord] = field(default_factory=list)
    file_map: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExportNoteRecord:
    source_id: str
    title: str
    notebook_path: list[str]
    tags: list[str]
    created_at: str
    updated_at: str
    html_path: Path
    raw_path: Path
    fingerprint: str
    provenance_marker: str
    workspace_name: str | None = None
    additional_notebook_paths: list[list[str]] = field(default_factory=list)
    note_links: list[str] = field(default_factory=list)
    file_ids: list[str] = field(default_factory=list)
    pinned: bool = False
    bookmarked: bool = False
    is_template: bool = False
    rtl: bool = False
    inline_image_paths: list[Path] = field(default_factory=list)
    attachment_paths: list[Path] = field(default_factory=list)
    attachment_hashes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ExportAssets:
    copied_files: int = 0
    missing_references: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ExportManifest:
    notes: list[ExportNoteRecord]
    counts: dict[str, int]
    assets: ExportAssets = field(default_factory=ExportAssets)
    warnings: dict[str, object] = field(default_factory=dict)
