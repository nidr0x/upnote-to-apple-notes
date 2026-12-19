from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote

from .models import (
    ExportAssets,
    ExportManifest,
    ExportNoteRecord,
    ExtractionResult,
    NotebookRecord,
)

LOCAL_ASSET_URL = re.compile(
    r"https?://localhost:\d+/(images|blob_storage|files)/([^\"'< >?#]+)(?:[?#][^\"'< >]*)?"
)

INLINE_IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".tiff", ".tif", ".heic"}
)
MAX_INLINE_IMAGE_BYTES = 20 * 1024 * 1024
ORPHANED_FOLDER_NAME = "_Orphaned"


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_fingerprint(
    title: str,
    body: str,
    tags: list[str],
    metadata: dict[str, object] | None = None,
) -> str:
    payload = json.dumps(
        {"title": title, "body": body, "tags": tags, "metadata": metadata or {}},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_manifest(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_notebook_paths(
    notebooks: list[NotebookRecord], *, strict: bool = False
) -> tuple[dict[str, list[str]], list[dict[str, str]]]:
    notebook_by_id = {notebook.source_id: notebook for notebook in notebooks}
    resolved: dict[str, list[str]] = {}
    orphaned_warnings: list[dict[str, str]] = []
    warned_ids: set[str] = set()

    def resolve(notebook_id: str, lineage: tuple[str, ...]) -> list[str]:
        if notebook_id in resolved:
            return resolved[notebook_id]
        if notebook_id in lineage:
            if strict:
                raise ValueError(
                    f"Cannot resolve notebook path for {notebook_id}: cycle detected"
                )
            notebook = notebook_by_id[notebook_id]
            if notebook_id not in warned_ids:
                warned_ids.add(notebook_id)
                orphaned_warnings.append(
                    {
                        "notebook_id": str(notebook_id),
                        "name": notebook.name,
                        "reason": "cycle",
                    }
                )
            resolved[notebook_id] = [ORPHANED_FOLDER_NAME, notebook.name]
            return resolved[notebook_id]

        notebook = notebook_by_id.get(notebook_id)
        if notebook is None:
            missing_parent_id = lineage[-1] if lineage else notebook_id
            raise ValueError(
                f"Cannot resolve notebook path for {missing_parent_id}: "
                f"missing parent_id {notebook_id}"
            )

        if notebook.parent_id:
            if notebook.parent_id not in notebook_by_id:
                if strict:
                    raise ValueError(
                        f"Cannot resolve notebook path for {notebook.source_id}: "
                        f"missing parent_id {notebook.parent_id}"
                    )
                if notebook.source_id not in warned_ids:
                    warned_ids.add(notebook.source_id)
                    orphaned_warnings.append(
                        {
                            "notebook_id": str(notebook.source_id),
                            "name": notebook.name,
                            "reason": f"missing parent_id {notebook.parent_id}",
                        }
                    )
                parent_path = [ORPHANED_FOLDER_NAME]
            else:
                parent_path = resolve(notebook.parent_id, (*lineage, notebook.source_id))
        else:
            parent_path = []

        resolved[notebook_id] = [*parent_path, notebook.name]
        return resolved[notebook_id]

    for notebook in notebooks:
        resolve(notebook.source_id, ())

    return resolved, orphaned_warnings


def _safe_relative_asset(raw_relpath: str) -> Path | None:
    decoded = unquote(raw_relpath).lstrip("/")
    if not decoded:
        return None
    candidate = Path(decoded)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    return candidate


def _copy_referenced_asset(
    source_file: Path,
    export_root: Path,
    relative_dest: Path,
    copied_destinations: set[Path],
) -> Path:
    destination = export_root / "assets" / relative_dest
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination not in copied_destinations:
        shutil.copy2(source_file, destination)
        copied_destinations.add(destination)
    return destination


def _is_inline_image(path: Path) -> bool:
    if path.suffix.lower() not in INLINE_IMAGE_EXTENSIONS:
        return False
    try:
        return path.stat().st_size <= MAX_INLINE_IMAGE_BYTES
    except OSError:
        return False


def _disambiguate_attachments(
    attachment_paths: list[Path],
    export_root: Path,
    copied_destinations: set[Path],
) -> list[Path]:
    counts: dict[str, int] = {}
    for path in attachment_paths:
        counts[path.name] = counts.get(path.name, 0) + 1

    if all(count <= 1 for count in counts.values()):
        return attachment_paths

    used_names: set[str] = set()
    updated: list[Path] = []
    for path in attachment_paths:
        if counts[path.name] == 1 and path.name not in used_names:
            used_names.add(path.name)
            updated.append(path)
            continue

        file_hash = _sha256_file(path)[:8]
        disambiguated_name = f"{file_hash}-{path.name}"
        disambiguated_rel = Path("disambiguated") / disambiguated_name
        disambiguated_dest = export_root / "assets" / disambiguated_rel
        suffix_counter = 1
        while disambiguated_dest.name in used_names and (
            not disambiguated_dest.exists()
            or _sha256_file(disambiguated_dest) != _sha256_file(path)
        ):
            disambiguated_name = f"{file_hash}-{suffix_counter}-{path.name}"
            disambiguated_rel = Path("disambiguated") / disambiguated_name
            disambiguated_dest = export_root / "assets" / disambiguated_rel
            suffix_counter += 1

        used_names.add(disambiguated_dest.name)
        copied = _copy_referenced_asset(
            path, export_root, disambiguated_rel, copied_destinations
        )
        updated.append(copied)
    return updated


def _resolve_file_id_source(
    file_id: str,
    file_map: dict[str, str],
    source_root: Path | None,
) -> tuple[Path, Path] | None:
    if source_root is None:
        return None
    mapped = file_map.get(file_id, file_id)
    url_match = LOCAL_ASSET_URL.fullmatch(mapped)
    if url_match:
        rel = _safe_relative_asset(url_match.group(2))
        if rel is None:
            return None
        subdir = url_match.group(1)
        for candidate_dir in (subdir, "files", "blob_storage", "images"):
            candidate = source_root / candidate_dir / rel
            if candidate.is_file():
                return candidate, Path(subdir) / rel
        return None

    rel = _safe_relative_asset(mapped)
    if rel is None:
        return None
    if rel.parts and rel.parts[0] in ("images", "blob_storage", "files"):
        candidate = source_root / rel
        if candidate.is_file():
            return candidate, rel

    for subdir in ("files", "blob_storage", "images"):
        candidate = source_root / subdir / rel
        if candidate.is_file():
            return candidate, Path(subdir) / rel
    return None


def _rewrite_asset_urls(
    html: str,
    source_root: Path | None,
    export_root: Path,
    copied_destinations: set[Path],
) -> tuple[str, list[str], list[Path], list[Path]]:
    missing_references: list[str] = []
    inline_image_paths: list[Path] = []
    attachment_paths: list[Path] = []

    def replace(match: re.Match[str]) -> str:
        subdir = match.group(1)
        rel = _safe_relative_asset(match.group(2))
        if rel is None:
            missing_references.append(match.group(0))
            return match.group(0)

        relative_path = Path(subdir) / rel
        exported_path = export_root / "assets" / relative_path

        source_candidate: Path | None = None
        if source_root is not None:
            for candidate_dir in (subdir, "images", "files", "blob_storage"):
                candidate = source_root / candidate_dir / rel
                if candidate.is_file():
                    source_candidate = candidate
                    break
        if source_candidate is not None:
            exported_path = _copy_referenced_asset(
                source_candidate, export_root, relative_path, copied_destinations
            )
        elif not exported_path.is_file():
            missing_references.append(match.group(0))
            return match.group(0)

        if _is_inline_image(exported_path):
            if exported_path not in inline_image_paths:
                inline_image_paths.append(exported_path)
        else:
            if exported_path not in attachment_paths:
                attachment_paths.append(exported_path)
        return exported_path.resolve().as_uri()

    return (
        LOCAL_ASSET_URL.sub(replace, html),
        missing_references,
        inline_image_paths,
        attachment_paths,
    )


def write_export_tree(
    extraction: ExtractionResult,
    export_root: Path,
    source_root: Path | None = None,
    spaces_as_folders: bool = False,
    *,
    strict_notebooks: bool = False,
) -> ExportManifest:
    notebook_paths, orphaned_notebook_warnings = _build_notebook_paths(
        extraction.notebooks, strict=strict_notebooks
    )
    notebook_by_id = {notebook.source_id: notebook for notebook in extraction.notebooks}
    workspace_names = {
        workspace.source_id: workspace.name for workspace in extraction.workspaces
    }
    orphaned_note_warnings: list[dict[str, str]] = []
    multi_notebook_warnings: list[dict[str, object]] = []

    if strict_notebooks:
        for note in extraction.notes:
            if note.notebook_id is None:
                continue
            if note.notebook_id not in notebook_paths:
                raise ValueError(
                    f"Cannot write export for note {note.source_id}: "
                    f"missing notebook_id {note.notebook_id}"
                )

    export_root.mkdir(parents=True, exist_ok=True)
    notes_dir = export_root / "notes"
    raw_dir = export_root / "raw"
    notes_dir.mkdir(exist_ok=True)
    raw_dir.mkdir(exist_ok=True)
    copied_destinations: set[Path] = set()
    missing_asset_references: list[str] = []

    notes: list[ExportNoteRecord] = []

    def resolve_notebook_path(
        notebook_id: str | None, note_source_id: str, note_title: str
    ) -> list[str]:
        if notebook_id is None:
            return []
        if notebook_id in notebook_paths:
            return list(notebook_paths[notebook_id])
        orphaned_note_warnings.append(
            {
                "source_id": str(note_source_id),
                "title": note_title,
                "missing_notebook_id": str(notebook_id),
            }
        )
        return [ORPHANED_FOLDER_NAME]

    for note in extraction.notes:
        html_path = Path("notes") / f"note-{note.source_id}.html"
        raw_path = Path("raw") / f"note-{note.source_id}.json"

        notebook_path = resolve_notebook_path(note.notebook_id, note.source_id, note.title)
        notebook = notebook_by_id.get(note.notebook_id) if note.notebook_id else None
        workspace_id = note.workspace_id or (
            notebook.workspace_id if notebook is not None else None
        )
        workspace_name = workspace_names.get(workspace_id) if workspace_id else None
        if spaces_as_folders and workspace_name:
            notebook_path = [workspace_name, *notebook_path]

        extra_ids = [
            nb_id for nb_id in note.notebook_ids if nb_id != note.notebook_id
        ]
        additional_notebook_paths: list[list[str]] = []
        for extra_id in extra_ids:
            extra_path = resolve_notebook_path(extra_id, note.source_id, note.title)
            if spaces_as_folders and workspace_name:
                extra_path = [workspace_name, *extra_path]
            additional_notebook_paths.append(extra_path)
        if additional_notebook_paths:
            multi_notebook_warnings.append(
                {
                    "source_id": str(note.source_id),
                    "title": note.title,
                    "primary_path": notebook_path,
                    "additional_paths": additional_notebook_paths,
                }
            )

        (
            html,
            missing_references,
            inline_image_paths,
            attachment_paths,
        ) = _rewrite_asset_urls(
            note.raw_content, source_root, export_root, copied_destinations
        )
        missing_asset_references.extend(missing_references)

        for file_id in note.file_ids:
            resolved_file = _resolve_file_id_source(
                file_id, extraction.file_map, source_root
            )
            if resolved_file is None:
                continue
            source_file, rel_dest = resolved_file
            exported_file = _copy_referenced_asset(
                source_file, export_root, rel_dest, copied_destinations
            )
            if (
                exported_file not in inline_image_paths
                and exported_file not in attachment_paths
            ):
                attachment_paths.append(exported_file)

        attachment_paths = _disambiguate_attachments(
            attachment_paths, export_root, copied_destinations
        )

        attachment_hashes: dict[str, str] = {}
        for asset_path in [*inline_image_paths, *attachment_paths]:
            rel_key = str(asset_path.relative_to(export_root))
            attachment_hashes[rel_key] = _sha256_file(asset_path)

        provenance_marker = f"upnote:{note.source_id}"
        metadata = {
            "workspace_id": workspace_id,
            "workspace_name": workspace_name,
            "notebook_path": notebook_path,
            "note_links": note.note_links,
            "file_ids": note.file_ids,
            "pinned": note.pinned,
            "bookmarked": note.bookmarked,
            "is_template": note.is_template,
            "rtl": note.rtl,
            "created_at": note.created_at,
            "updated_at": note.updated_at,
            "attachment_hashes": attachment_hashes,
        }
        fingerprint = build_fingerprint(
            note.title, note.raw_content, note.tags, metadata
        )

        (export_root / html_path).write_text(html, encoding="utf-8")
        (export_root / raw_path).write_text(
            json.dumps(
                {
                    "source_id": note.source_id,
                    "notebook_id": note.notebook_id,
                    "notebook_ids": note.notebook_ids,
                    "title": note.title,
                    "raw_content": note.raw_content,
                    "created_at": note.created_at,
                    "updated_at": note.updated_at,
                    "tags": note.tags,
                    "workspace_id": workspace_id,
                    "workspace_name": workspace_name,
                    "note_links": note.note_links,
                    "file_ids": note.file_ids,
                    "pinned": note.pinned,
                    "bookmarked": note.bookmarked,
                    "is_template": note.is_template,
                    "rtl": note.rtl,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        notes.append(
            ExportNoteRecord(
                source_id=note.source_id,
                title=note.title,
                notebook_path=notebook_path,
                tags=note.tags,
                created_at=note.created_at,
                updated_at=note.updated_at,
                html_path=html_path,
                raw_path=raw_path,
                fingerprint=fingerprint,
                provenance_marker=provenance_marker,
                workspace_name=workspace_name,
                additional_notebook_paths=additional_notebook_paths,
                note_links=note.note_links,
                file_ids=note.file_ids,
                pinned=note.pinned,
                bookmarked=note.bookmarked,
                is_template=note.is_template,
                rtl=note.rtl,
                inline_image_paths=inline_image_paths,
                attachment_paths=attachment_paths,
                attachment_hashes=attachment_hashes,
            )
        )

    warnings: dict[str, object] = {}
    if orphaned_notebook_warnings:
        warnings["orphaned_notebooks"] = orphaned_notebook_warnings
    if orphaned_note_warnings:
        warnings["orphaned_notes"] = orphaned_note_warnings
    if multi_notebook_warnings:
        warnings["multi_notebook_notes"] = multi_notebook_warnings

    manifest = ExportManifest(
        notes=notes,
        counts={
            "notes": len(extraction.notes),
            "notebooks": len(extraction.notebooks),
            "workspaces": len(extraction.workspaces),
        },
        assets=ExportAssets(
            copied_files=len(copied_destinations),
            missing_references=missing_asset_references,
        ),
        warnings=warnings,
    )
    _write_text_atomic(
        export_root / "manifest.json",
        json.dumps(
            {
                "notes": [
                    {
                        "source_id": record.source_id,
                        "title": record.title,
                        "notebook_path": record.notebook_path,
                        "additional_notebook_paths": record.additional_notebook_paths,
                        "tags": record.tags,
                        "created_at": record.created_at,
                        "updated_at": record.updated_at,
                        "html_path": str(record.html_path),
                        "raw_path": str(record.raw_path),
                        "fingerprint": record.fingerprint,
                        "provenance_marker": record.provenance_marker,
                        "workspace_name": record.workspace_name,
                        "note_links": record.note_links,
                        "file_ids": record.file_ids,
                        "pinned": record.pinned,
                        "bookmarked": record.bookmarked,
                        "is_template": record.is_template,
                        "rtl": record.rtl,
                        "inline_image_paths": [
                            str(path.relative_to(export_root))
                            for path in record.inline_image_paths
                        ],
                        "attachment_paths": [
                            str(path.relative_to(export_root))
                            for path in record.attachment_paths
                        ],
                        "attachment_hashes": record.attachment_hashes,
                    }
                    for record in manifest.notes
                ],
                "counts": manifest.counts,
                "options": {"spaces_as_folders": spaces_as_folders},
                "assets": {
                    "copied_files": manifest.assets.copied_files,
                    "missing_references": manifest.assets.missing_references,
                },
                "warnings": manifest.warnings,
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    return manifest
