from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from .models import ExtractionResult, NotebookRecord, NoteRecord, WorkspaceRecord

REQUIRED_TABLES = ("notes", "notebooks", "organizers")


class SourceAccessError(RuntimeError):
    """Raised when macOS exposes the database path but denies its contents."""


class SchemaError(RuntimeError):
    """Raised when the UpNote database lacks required tables."""


def is_upnote_running() -> bool:
    """Return True if the UpNote desktop process appears to be running."""
    try:
        result = subprocess.run(
            ["pgrep", "-x", "UpNote"],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    except OSError:
        return False


def _permission_error_message() -> str:
    return (
        "macOS denied access to the UpNote database. Grant Full Disk Access "
        "to Terminal or Codex in System Settings > Privacy & Security, "
        "then run discover and extract again."
    )


def _snapshot_database(database_path: Path, temp_dir: Path) -> Path:
    """Copy SQLite DB and any WAL/SHM sidecars so WAL changes are read cleanly."""
    resolved = database_path.resolve()
    snapshot_path = temp_dir / resolved.name
    try:
        shutil.copy2(resolved, snapshot_path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{resolved}{suffix}")
            if sidecar.is_file():
                shutil.copy2(sidecar, Path(f"{snapshot_path}{suffix}"))
    except PermissionError as error:
        raise SourceAccessError(_permission_error_message()) from error
    return snapshot_path


def _open_read_only_connection(database_path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(
            f"file:{database_path.resolve()}?mode=ro", uri=True
        )
    except sqlite3.OperationalError as error:
        if "authorization denied" in str(error).lower() or "unable to open" in str(error).lower():
            raise SourceAccessError(_permission_error_message()) from error
        raise
    connection.row_factory = sqlite3.Row
    return connection


def _load_tag_title_map(connection: sqlite3.Connection) -> dict[str, str]:
    if not _table_exists(connection, "tags"):
        return {}
    tag_title_map: dict[str, str] = {}
    for row in connection.execute("SELECT id, title FROM tags WHERE deleted = 0 OR deleted IS NULL"):
        title = row["title"]
        if not title:
            continue
        normalized = str(title).lstrip("#")
        tag_title_map[normalized] = str(title)
        tag_title_map[str(row["id"])] = str(title)
    return tag_title_map


def _load_file_map(connection: sqlite3.Connection) -> dict[str, str]:
    file_map: dict[str, str] = {}
    for table_name in ("files", "attachments"):
        if not _table_exists(connection, table_name):
            continue
        columns = _table_columns(connection, table_name)
        if "id" not in columns:
            continue
        candidate_cols = [
            col
            for col in ("relativePath", "path", "url", "fileName", "name")
            if col in columns
        ]
        if not candidate_cols:
            continue
        deleted_filter = (
            "WHERE (deleted = 0 OR deleted IS NULL)" if "deleted" in columns else ""
        )
        select_cols = ", ".join(["id", *candidate_cols])
        for row in connection.execute(
            f"SELECT {select_cols} FROM {table_name} {deleted_filter}"
        ):
            file_id = str(row["id"])
            for col in candidate_cols:
                value = row[col]
                if value:
                    file_map.setdefault(file_id, str(value))
                    break
    return file_map


def _decode_json_list(value: object) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return []
        if isinstance(decoded, list):
            return [str(item) for item in decoded]
    return []


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _optional_column(columns: set[str], name: str) -> str:
    return name if name in columns else f"NULL AS {name}"


def _validate_schema(connection: sqlite3.Connection, database_path: Path) -> None:
    missing = [table for table in REQUIRED_TABLES if not _table_exists(connection, table)]
    if missing:
        raise SchemaError(
            f"UpNote database at {database_path} is missing required tables: "
            f"{', '.join(missing)}"
        )


def extract_notes(database_path: Path) -> ExtractionResult:
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    target_path = database_path
    if database_path.is_file():
        temp_dir = tempfile.TemporaryDirectory(prefix="upnote-snapshot-")
        target_path = _snapshot_database(database_path, Path(temp_dir.name))

    connection: sqlite3.Connection | None = None
    try:
        if temp_dir is not None:
            # Open the snapshot writable briefly to allow SQLite WAL replay,
            # or read-only when no WAL exists.
            connection = sqlite3.connect(str(target_path))
            connection.row_factory = sqlite3.Row
        else:
            connection = _open_read_only_connection(target_path)

        _validate_schema(connection, database_path)

        workspaces = []
        if _table_exists(connection, "workspaces"):
            workspaces = [
                WorkspaceRecord(source_id=str(row["id"]), name=str(row["name"] or ""))
                for row in connection.execute(
                    """
                    SELECT id, name
                    FROM workspaces
                    WHERE deleted = 0 OR deleted IS NULL
                    ORDER BY name
                    """
                )
            ]

        notebook_columns = _table_columns(connection, "notebooks")
        notebooks = [
            NotebookRecord(
                source_id=str(row["id"]),
                name=str(row["title"]),
                parent_id=str(row["parent"]) if row["parent"] else None,
                workspace_id=str(row["space"]) if row["space"] else None,
            )
            for row in connection.execute(
                f"""
                SELECT id, title, parent, {_optional_column(notebook_columns, 'space')}
                FROM notebooks
                WHERE deleted = 0 OR deleted IS NULL
                ORDER BY title
                """
            )
        ]

        notebooks_by_note_id: dict[str, list[str]] = {}
        for row in connection.execute(
            """
            SELECT noteId, notebookId
            FROM organizers
            WHERE (deleted = 0 OR deleted IS NULL)
              AND noteId IS NOT NULL
              AND notebookId IS NOT NULL
            ORDER BY notebookId, id
            """
        ):
            note_id = str(row["noteId"])
            notebook_id = str(row["notebookId"])
            note_notebooks = notebooks_by_note_id.setdefault(note_id, [])
            if notebook_id not in note_notebooks:
                note_notebooks.append(notebook_id)

        tag_title_map = _load_tag_title_map(connection)
        file_map = _load_file_map(connection)
        note_columns = _table_columns(connection, "notes")

        notes = []
        for row in connection.execute(
            f"""
            SELECT id, title, html, createdAt, updatedAt, tagLinks,
                   {_optional_column(note_columns, 'space')},
                   {_optional_column(note_columns, 'noteLinks')},
                   {_optional_column(note_columns, 'fileIds')},
                   {_optional_column(note_columns, 'pinned')},
                   {_optional_column(note_columns, 'bookmarked')},
                   {_optional_column(note_columns, 'isTemplate')},
                   {_optional_column(note_columns, 'rtl')}
            FROM notes
            WHERE (deleted = 0 OR deleted IS NULL)
              AND (trashed = 0 OR trashed IS NULL)
            ORDER BY updatedAt
            """
        ):
            note_id = str(row["id"])
            note_notebook_ids = notebooks_by_note_id.get(note_id, [])

            tags = []
            for raw_tag in _decode_json_list(row["tagLinks"]):
                tags.append(tag_title_map.get(raw_tag, raw_tag))

            notes.append(
                NoteRecord(
                    source_id=note_id,
                    notebook_id=note_notebook_ids[0] if note_notebook_ids else None,
                    notebook_ids=list(note_notebook_ids),
                    title=str(row["title"] or ""),
                    raw_content=str(row["html"] or ""),
                    created_at=str(row["createdAt"]),
                    updated_at=str(row["updatedAt"]),
                    tags=tags,
                    workspace_id=str(row["space"]) if row["space"] else None,
                    note_links=_decode_json_list(row["noteLinks"]),
                    file_ids=_decode_json_list(row["fileIds"]),
                    pinned=bool(row["pinned"]),
                    bookmarked=bool(row["bookmarked"]),
                    is_template=bool(row["isTemplate"]),
                    rtl=bool(row["rtl"]),
                )
            )

        return ExtractionResult(
            notebooks=notebooks,
            notes=notes,
            workspaces=workspaces,
            file_map=file_map,
        )
    finally:
        if connection is not None:
            connection.close()
        if temp_dir is not None:
            temp_dir.cleanup()
