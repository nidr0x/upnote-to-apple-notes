from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

from .apple_notes import (
    JxaTimeoutError,
    build_jxa_payload,
    is_transient_jxa_error,
    run_jxa_import,
    run_jxa_import_stream,
)
from .discovery import discover_default_source, discover_explicit_source
from .extractor import SchemaError, SourceAccessError, extract_notes, is_upnote_running
from .models import ExportManifest, ExportNoteRecord
from .normalize import load_manifest, write_export_tree
from .state import (
    ImportState,
    NoteState,
    build_import_report,
    load_state,
    mark_note_status,
    save_state,
    should_import_note,
    state_lock,
    state_path_for_account,
)

_DEFAULT_RUN_JXA_IMPORT = run_jxa_import


def _write_latest_report(export_root: Path, report: dict[str, object]) -> None:
    reports_dir = export_root / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "latest-report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def run_extract(
    export_root: Path,
    spaces_as_folders: bool = False,
    db_path: Path | None = None,
) -> Path:
    source = (
        discover_explicit_source(db_path)
        if db_path is not None
        else discover_default_source()
    )
    if is_upnote_running():
        print(
            "Warning: UpNote is running; extracting from a temporary database snapshot.",
            file=sys.stderr,
        )
    extraction = extract_notes(source.database_path)
    write_export_tree(
        extraction,
        export_root,
        source.database_path.parent,
        spaces_as_folders=spaces_as_folders,
    )
    return export_root


def _manifest_note_to_export_note(note: dict[str, object]) -> ExportNoteRecord:
    return ExportNoteRecord(
        source_id=str(note["source_id"]),
        title=str(note["title"]),
        notebook_path=list(note["notebook_path"]),
        tags=list(note["tags"]),
        created_at=str(note["created_at"]),
        updated_at=str(note["updated_at"]),
        html_path=Path(str(note["html_path"])),
        raw_path=Path(str(note["raw_path"])),
        fingerprint=str(note["fingerprint"]),
        provenance_marker=str(note["provenance_marker"]),
        workspace_name=(
            str(note["workspace_name"])
            if note.get("workspace_name") is not None
            else None
        ),
        additional_notebook_paths=[
            list(path) for path in note.get("additional_notebook_paths", [])
        ],
        note_links=[str(link) for link in note.get("note_links", [])],
        file_ids=[str(file_id) for file_id in note.get("file_ids", [])],
        pinned=bool(note.get("pinned", False)),
        bookmarked=bool(note.get("bookmarked", False)),
        is_template=bool(note.get("is_template", False)),
        rtl=bool(note.get("rtl", False)),
        inline_image_paths=[
            Path(str(path)) for path in note.get("inline_image_paths", [])
        ],
        attachment_paths=[Path(str(path)) for path in note.get("attachment_paths", [])],
        attachment_hashes={
            str(k): str(v)
            for k, v in (note.get("attachment_hashes") or {}).items()
            if isinstance(note.get("attachment_hashes"), dict)
        },
    )


def _attachment_name_collisions(notes: list[object]) -> list[dict[str, object]]:
    collisions: list[dict[str, object]] = []
    for note in notes:
        if not isinstance(note, dict):
            continue
        paths = note.get("attachment_paths", [])
        if not isinstance(paths, list):
            continue
        paths_by_name: dict[str, set[str]] = {}
        for path in paths:
            path_string = str(path)
            paths_by_name.setdefault(Path(path_string).name, set()).add(path_string)
        collisions.extend(
            {
                "source_id": str(note.get("source_id", "")),
                "filename": filename,
                "paths": sorted(asset_paths),
            }
            for filename, asset_paths in paths_by_name.items()
            if len(asset_paths) > 1
        )
    return collisions


def _record_note_outcome(
    state: ImportState,
    note: dict[str, object],
    outcome: dict[str, object] | None,
    session_id: str | None,
) -> bool:
    note_id = str(note["source_id"])
    if outcome is None:
        outcome = {
            "status": "failed",
            "error": "Apple Notes returned no result",
        }
    status = str(outcome.get("status", "failed"))
    succeeded = status in {"created", "updated"}
    if not succeeded:
        status = "failed"
    error = str(outcome["error"]) if outcome.get("error") else None
    destination_id = (
        str(outcome["destination_id"])
        if outcome.get("destination_id") is not None
        else None
    )
    destination_title = (
        str(outcome["destination_title"])
        if outcome.get("destination_title") is not None
        else None
    )
    destination_updated_at = (
        str(outcome["destination_updated_at"])
        if outcome.get("destination_updated_at") is not None
        else None
    )
    folder_path = outcome.get("folder_path")
    destination_folder = (
        [str(part) for part in folder_path]
        if isinstance(folder_path, list)
        else None
    )
    mark_note_status(
        state,
        note_id,
        status,
        error,
        destination_id,
        destination_folder,
        session_id,
        True
        if status == "created" or outcome.get("created_by_importer") is True
        else None,
        destination_title,
        destination_updated_at,
    )
    state.notes[note_id].fingerprint = str(note["fingerprint"])
    return succeeded


def _run_jxa_compat(
    script_path: Path,
    payload: dict[str, object],
    *,
    timeout_seconds: float,
    max_retries: int,
) -> dict[str, object]:
    if run_jxa_import is _DEFAULT_RUN_JXA_IMPORT:
        return run_jxa_import(
            script_path,
            payload,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )
    return run_jxa_import(script_path, payload)


def run_import(
    export_root: Path,
    script_path: Path,
    state_path: Path,
    mode: str,
    account_name: str | None = None,
    batch_size: int = 50,
    session_id: str | None = None,
    source_ids: set[str] | None = None,
    *,
    timeout_seconds: float = 120.0,
    max_retries: int = 2,
    include_source_footer: bool = True,
) -> int:
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    manifest = load_manifest(export_root / "manifest.json")

    if mode == "dry-run":
        state = load_state(state_path)
        selected_notes = [
            note
            for note in manifest["notes"]
            if source_ids is None or str(note["source_id"]) in source_ids
            if should_import_note(
                state,
                str(note["source_id"]),
                str(note["fingerprint"]),
                mode,
            )
        ]
        collisions = _attachment_name_collisions(selected_notes)
        if collisions:
            summary = ", ".join(
                f"{item['source_id']}: {item['filename']}" for item in collisions
            )
            print(
                f"Attachment filename collisions prevent import: {summary}",
                file=sys.stderr,
            )
            return 1
        plan = ImportState(
            notes={
                str(note["source_id"]): NoteState(
                    status="planned", fingerprint=str(note["fingerprint"])
                )
                for note in selected_notes
            },
            account_name=account_name,
        )
        _write_latest_report(export_root, build_import_report(plan))
        return 0

    with state_lock(state_path):
        state = load_state(state_path)
        if (
            state.account_name is not None
            and account_name is not None
            and state.account_name != account_name
        ):
            print(
                f"State file {state_path} belongs to account {state.account_name!r}, "
                f"not {account_name!r}. Use a separate export root or account-specific state.",
                file=sys.stderr,
            )
            return 1
        if account_name is not None:
            state.account_name = account_name

        selected_notes = [
            note
            for note in manifest["notes"]
            if source_ids is None or str(note["source_id"]) in source_ids
            if should_import_note(
                state,
                str(note["source_id"]),
                str(note["fingerprint"]),
                mode,
            )
        ]
        collisions = _attachment_name_collisions(selected_notes)
        if collisions:
            summary = ", ".join(
                f"{item['source_id']}: {item['filename']}" for item in collisions
            )
            print(
                f"Attachment filename collisions prevent import: {summary}",
                file=sys.stderr,
            )
            return 1

        if session_id is None:
            session_id = str(uuid.uuid4())
        print(f"Session ID: {session_id}")

        had_failures = False
        use_streaming = run_jxa_import is _DEFAULT_RUN_JXA_IMPORT

        for start in range(0, len(selected_notes), batch_size):
            batch = selected_notes[start : start + batch_size]
            destination_ids = {
                note_id: note_state.destination_id
                for note_id, note_state in state.notes.items()
                if note_state.destination_id
            }

            if not use_streaming:
                payload = build_jxa_payload(
                    ExportManifest(
                        notes=[_manifest_note_to_export_note(note) for note in batch],
                        counts={"notes": len(batch)},
                    ),
                    export_root,
                    account_name,
                    destination_ids=destination_ids,
                    include_source_footer=include_source_footer,
                )
                try:
                    result = run_jxa_import(script_path, payload)
                except Exception as error:
                    for note in batch:
                        note_id = str(note["source_id"])
                        mark_note_status(
                            state,
                            note_id,
                            "failed",
                            f"Apple Notes launcher failed: {error}",
                            session_id=session_id,
                        )
                        state.notes[note_id].fingerprint = str(note["fingerprint"])
                    save_state(state_path, state)
                    _write_latest_report(export_root, build_import_report(state))
                    return 1
                results_by_id = {
                    str(item.get("source_id")): item
                    for item in result.get("notes", [])
                    if isinstance(item, dict) and item.get("source_id") is not None
                }
                for note in batch:
                    note_id = str(note["source_id"])
                    if not _record_note_outcome(
                        state, note, results_by_id.get(note_id), session_id
                    ):
                        had_failures = True
                save_state(state_path, state)
                _write_latest_report(export_root, build_import_report(state))
            else:
                batch_by_id = {str(note["source_id"]): note for note in batch}
                processed_ids: set[str] = set()
                remaining = list(batch)
                attempts = 1 + max(0, max_retries)
                last_error: Exception | None = None

                for attempt in range(attempts):
                    payload = build_jxa_payload(
                        ExportManifest(
                            notes=[
                                _manifest_note_to_export_note(note) for note in remaining
                            ],
                            counts={"notes": len(remaining)},
                        ),
                        export_root,
                        account_name,
                        destination_ids=destination_ids,
                        include_source_footer=include_source_footer,
                    )

                    def on_note(outcome: dict[str, object]) -> None:
                        nonlocal had_failures
                        src_id = str(outcome.get("source_id", ""))
                        note_record = batch_by_id.get(src_id)
                        if note_record is None:
                            return
                        processed_ids.add(src_id)
                        if not _record_note_outcome(
                            state, note_record, outcome, session_id
                        ):
                            had_failures = True
                        if outcome.get("destination_id") is not None:
                            destination_ids[src_id] = str(outcome["destination_id"])
                        save_state(state_path, state)

                    try:
                        run_jxa_import_stream(
                            script_path,
                            payload,
                            on_note,
                            timeout_seconds=timeout_seconds,
                        )
                        last_error = None
                        break
                    except Exception as error:
                        last_error = error
                        remaining = [
                            note
                            for note in batch
                            if str(note["source_id"]) not in processed_ids
                        ]
                        can_retry = (
                            bool(remaining)
                            and attempt + 1 < attempts
                            and (
                                isinstance(error, JxaTimeoutError)
                                or is_transient_jxa_error(str(error))
                            )
                        )
                        if not can_retry:
                            break
                        time.sleep(float(2**attempt))

                if last_error is not None:
                    for note in batch:
                        note_id = str(note["source_id"])
                        if note_id in processed_ids:
                            continue
                        mark_note_status(
                            state,
                            note_id,
                            "failed",
                            f"Apple Notes launcher failed: {last_error}",
                            session_id=session_id,
                        )
                        state.notes[note_id].fingerprint = str(note["fingerprint"])
                    save_state(state_path, state)
                    _write_latest_report(export_root, build_import_report(state))
                    return 1

                for note in batch:
                    note_id = str(note["source_id"])
                    if note_id not in processed_ids:
                        if not _record_note_outcome(state, note, None, session_id):
                            had_failures = True
                save_state(state_path, state)
                _write_latest_report(export_root, build_import_report(state))

            completed = min(start + len(batch), len(selected_notes))
            print(f"Processed {completed} of {len(selected_notes)} notes")
        return 1 if had_failures else 0


def run_rollback(
    state_path: Path,
    script_path: Path,
    account_name: str | None,
    session_id: str,
    apply: bool,
    *,
    timeout_seconds: float = 120.0,
    max_retries: int = 2,
) -> dict[str, object]:
    state = load_state(state_path)
    targets = [
        {
            "source_id": source_id,
            "destination_id": note.destination_id,
            "marker": f"upnote:{source_id}",
            "expected_title": note.destination_title,
            "expected_updated_at": note.destination_updated_at,
        }
        for source_id, note in state.notes.items()
        if note.session_id == session_id
        and note.created_by_importer
        and note.destination_id is not None
    ]
    if not apply:
        return {"session_id": session_id, "planned": len(targets), "deleted": 0}
    result = _run_jxa_compat(
        script_path,
        {
            "operation": "rollback",
            "account_name": account_name,
            "notes": targets,
        },
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
    )
    outcomes = result.get("notes", [])
    deleted_ids = {
        str(outcome["source_id"])
        for outcome in outcomes
        if isinstance(outcome, dict) and outcome.get("status") == "deleted"
    }
    for source_id in deleted_ids:
        state = mark_note_status(state, source_id, "rolled-back")
    save_state(state_path, state)
    return {
        "session_id": session_id,
        "planned": len(targets),
        "deleted": len(deleted_ids),
        "failed": len(targets) - len(deleted_ids),
    }


def _script_path() -> Path:
    return Path(__file__).with_name("jxa").joinpath("import_notes.js")


def run_preflight(export_root: Path) -> dict[str, object]:
    manifest = load_manifest(export_root / "manifest.json")
    notes = manifest.get("notes", [])
    if not isinstance(notes, list):
        raise ValueError("Manifest notes must be a list")
    missing_html = [
        str(note.get("source_id"))
        for note in notes
        if isinstance(note, dict) and not (export_root / str(note["html_path"])).is_file()
    ]
    tags = {
        tag
        for note in notes
        if isinstance(note, dict)
        for tag in note.get("tags", [])
    }
    assets = manifest.get("assets", {})
    if not isinstance(assets, dict):
        assets = {}
    missing_assets = assets.get("missing_references", [])
    if not isinstance(missing_assets, list):
        missing_assets = []
    attachment_name_collisions = _attachment_name_collisions(notes)
    report: dict[str, object] = {
        "notes": len(notes),
        "notebooks": manifest.get("counts", {}).get("notebooks", 0),
        "unique_tags": len(tags),
        "copied_assets": assets.get("copied_files", 0),
        "missing_html": missing_html,
        "missing_assets": missing_assets,
        "attachment_name_collisions": attachment_name_collisions,
        "ready": (
            not missing_html and not missing_assets and not attachment_name_collisions
        ),
        "capabilities": {
            "workspaces": {
                "detected": int(manifest.get("counts", {}).get("workspaces", 0)),
                "mapping": (
                    "top-level-folders"
                    if manifest.get("options", {}).get("spaces_as_folders")
                    else "metadata-only"
                ),
            },
            "internal_links": {
                "detected": sum(
                    len(note.get("note_links", []))
                    for note in notes
                    if isinstance(note, dict)
                ),
                "mapping": "ledger-preserved",
            },
            "file_links": {
                "detected": sum(
                    len(note.get("file_ids", []))
                    for note in notes
                    if isinstance(note, dict)
                ),
                "mapping": "asset-copy",
            },
            "unsupported_metadata": {
                field: sum(
                    bool(note.get(field)) for note in notes if isinstance(note, dict)
                )
                for field in ("pinned", "bookmarked", "is_template", "rtl")
            },
        },
    }
    warnings = manifest.get("warnings")
    if isinstance(warnings, dict) and warnings:
        report["warnings"] = warnings
    return report


def run_verify(
    export_root: Path,
    script_path: Path,
    account_name: str | None,
    source_ids: set[str] | None = None,
    *,
    timeout_seconds: float = 120.0,
    max_retries: int = 2,
) -> dict[str, object]:
    manifest = load_manifest(export_root / "manifest.json")
    notes = manifest.get("notes", [])
    markers = [
        str(note["provenance_marker"])
        for note in notes
        if isinstance(note, dict)
        and (source_ids is None or str(note["source_id"]) in source_ids)
    ]
    verify_payload: dict[str, object] = {
        "operation": "verify",
        "account_name": account_name,
        "markers": markers,
    }
    state_file = state_path_for_account(export_root, account_name)
    if state_file.is_file():
        state = load_state(state_file)
        destination_ids_by_marker = {
            f"upnote:{note_id}": note_state.destination_id
            for note_id, note_state in state.notes.items()
            if note_state.destination_id
        }
        if destination_ids_by_marker:
            verify_payload["destination_ids_by_marker"] = destination_ids_by_marker

    result = _run_jxa_compat(
        script_path,
        verify_payload,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
    )
    found = result.get("notes", {})
    if not isinstance(found, dict):
        found = {}
    missing: list[str] = []
    duplicates: list[str] = []
    mismatched: list[dict[str, object]] = []
    matched = 0
    for note in notes:
        if not isinstance(note, dict):
            continue
        source_id = str(note["source_id"])
        if source_ids is not None and source_id not in source_ids:
            continue
        marker = str(note["provenance_marker"])
        destinations = found.get(marker, [])
        if not isinstance(destinations, list) or not destinations:
            missing.append(source_id)
            continue
        if len(destinations) > 1:
            duplicates.append(source_id)
            continue
        destination = destinations[0]
        if not isinstance(destination, dict):
            mismatched.append({"source_id": source_id, "reasons": ["invalid-result"]})
            continue
        reasons = _verification_reasons(export_root, note, destination)
        if reasons:
            mismatched.append({"source_id": source_id, "reasons": reasons})
        else:
            matched += 1
    return {
        "expected": len(markers),
        "matched": matched,
        "missing": missing,
        "duplicates": duplicates,
        "mismatched": mismatched,
        "ready": not missing and not duplicates and not mismatched,
    }


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _html_text(value: str) -> str:
    parser = _HtmlText()
    parser.feed(value)
    return " ".join(" ".join(parser.parts).split())


def _date_timestamp(value: object) -> int | None:
    try:
        if isinstance(value, (int, float)) or re.fullmatch(r"-?\d+(?:\.\d+)?", str(value)):
            number = float(value)
            return round(number / 1000 if abs(number) >= 100_000_000_000 else number)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return round(parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None


def _normalized_tags(tags: object) -> list[str]:
    if not isinstance(tags, list):
        return []
    return [
        f"#{re.sub(r'\s+', '-', str(tag).strip().lstrip('#'))}"
        for tag in tags
        if str(tag).strip().lstrip("#")
    ]


def _body_matches_source(
    source_title: str, source_text: str, destination_text: str
) -> bool:
    if not source_text:
        return True
    if destination_text.startswith(source_text):
        return True
    trimmed_title = source_title.strip()
    if trimmed_title and destination_text.startswith(trimmed_title):
        remainder = destination_text[len(trimmed_title) :].lstrip()
        if remainder.startswith(source_text):
            return True
    return False


def _verification_reasons(
    export_root: Path, source: dict[str, object], destination: dict[str, object]
) -> list[str]:
    reasons: list[str] = []
    source_title = str(source.get("title", ""))
    if str(destination.get("title", "")) != source_title:
        reasons.append("title")

    expected_folder = list(source.get("notebook_path", []))
    actual_folder = list(destination.get("folder_path", []))
    default_folder_name = destination.get("default_folder_name")
    folder_matches = actual_folder == expected_folder or (
        bool(default_folder_name)
        and actual_folder == []
        and expected_folder == [str(default_folder_name)]
    )
    if not folder_matches:
        reasons.append("folder")

    destination_body = str(destination.get("body", ""))
    source_body = (export_root / str(source["html_path"])).read_text(encoding="utf-8")
    source_text = _html_text(source_body)
    destination_text = _html_text(destination_body)
    if not _body_matches_source(source_title, source_text, destination_text):
        reasons.append("body")
    if any(tag not in destination_text for tag in _normalized_tags(source.get("tags"))):
        reasons.append("tags")
    if f"UpNote source: {source['provenance_marker']}" not in destination_text:
        reasons.append("provenance")

    expected_named = {
        Path(str(path)).name for path in source.get("attachment_paths", [])
    }
    expected_inline = list(source.get("inline_image_paths", []))
    destination_attachments = [
        str(name) for name in destination.get("attachment_names", [])
    ]
    destination_attachment_set = set(destination_attachments)
    if expected_inline:
        if (
            not expected_named.issubset(destination_attachment_set)
            or len(destination_attachments)
            < len(expected_named) + len(expected_inline)
        ):
            reasons.append("attachments")
    elif expected_named != destination_attachment_set:
        reasons.append("attachments")

    src_created = _date_timestamp(source.get("created_at"))
    dst_created = _date_timestamp(destination.get("created_at"))
    if src_created is None or dst_created is None or abs(dst_created - src_created) > 5:
        reasons.append("created-at")
    src_updated = _date_timestamp(source.get("updated_at"))
    dst_updated = _date_timestamp(destination.get("updated_at"))
    if src_updated is None or dst_updated is None or abs(dst_updated - src_updated) > 5:
        reasons.append("updated-at")
    return reasons


def cmd_discover(args: argparse.Namespace) -> int:
    source = (
        discover_explicit_source(args.db_path)
        if getattr(args, "db_path", None) is not None
        else discover_default_source()
    )
    print(source.database_path)
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    try:
        run_extract(args.export_root, args.spaces_as_folders, db_path=args.db_path)
    except (SourceAccessError, SchemaError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    return run_import(
        export_root=args.export_root,
        script_path=_script_path(),
        state_path=state_path_for_account(args.export_root, args.account),
        mode=args.mode,
        account_name=args.account,
        batch_size=args.batch_size,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
        include_source_footer=not args.no_source_footer,
    )


def cmd_resume(args: argparse.Namespace) -> int:
    return run_import(
        export_root=args.export_root,
        script_path=_script_path(),
        state_path=state_path_for_account(args.export_root, args.account),
        mode="resume",
        account_name=args.account,
        batch_size=args.batch_size,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
        include_source_footer=not args.no_source_footer,
    )


def cmd_report(args: argparse.Namespace) -> int:
    print(
        (args.export_root / "reports" / "latest-report.json").read_text(encoding="utf-8")
    )
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    report = run_preflight(args.export_root)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ready"] else 1


def cmd_accounts(_args: argparse.Namespace) -> int:
    result = run_jxa_import(_script_path(), {"operation": "accounts"})
    print(json.dumps(result["accounts"], indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    report = run_verify(
        args.export_root,
        _script_path(),
        args.account,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ready"] else 1


def cmd_migrate(args: argparse.Namespace) -> int:
    session_id = str(uuid.uuid4())
    try:
        run_extract(args.export_root, args.spaces_as_folders, db_path=args.db_path)
    except (SourceAccessError, SchemaError) as error:
        print(str(error), file=sys.stderr)
        return 1
    preflight = run_preflight(args.export_root)
    print(json.dumps(preflight, indent=2, sort_keys=True))
    if not preflight["ready"]:
        return 1
    manifest = load_manifest(args.export_root / "manifest.json")
    all_source_ids = {
        str(note["source_id"]) for note in manifest["notes"]
    }
    canary_ids = (
        {str(note["source_id"]) for note in manifest["notes"][: args.canary]}
        if args.canary
        else None
    )
    state_path = state_path_for_account(args.export_root, args.account)
    result = run_import(
        args.export_root,
        _script_path(),
        state_path,
        "skip-existing",
        args.account,
        args.batch_size,
        session_id,
        canary_ids,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
        include_source_footer=not args.no_source_footer,
    )
    if result != 0:
        return result
    if canary_ids is not None:
        canary_verification = run_verify(
            args.export_root,
            _script_path(),
            args.account,
            canary_ids,
            timeout_seconds=args.timeout,
            max_retries=args.retries,
        )
        print(json.dumps({"canary": canary_verification}, indent=2))
        if not canary_verification["ready"]:
            return 1
        result = run_import(
            args.export_root,
            _script_path(),
            state_path,
            "resume",
            args.account,
            args.batch_size,
            session_id,
            all_source_ids,
            timeout_seconds=args.timeout,
            max_retries=args.retries,
            include_source_footer=not args.no_source_footer,
        )
        if result != 0:
            return result
    verification = run_verify(
        args.export_root,
        _script_path(),
        args.account,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
    )
    print(json.dumps(verification, indent=2))
    return 0 if verification["ready"] else 1


def cmd_rollback(args: argparse.Namespace) -> int:
    report = run_rollback(
        state_path_for_account(args.export_root, args.account),
        _script_path(),
        args.account,
        args.session_id,
        args.apply,
        timeout_seconds=args.timeout,
        max_retries=args.retries,
    )
    print(json.dumps(report, indent=2))
    return 0 if not args.apply or report.get("failed") == 0 else 1


def _positive_integer(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def _non_negative_integer(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def _add_jxa_reliability_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=120.0,
        help="Per-batch or per-note JXA timeout in seconds",
    )
    parser.add_argument(
        "--retries",
        type=_non_negative_integer,
        default=2,
        help="Retries on transient Apple Notes errors",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="upnote-to-apple-notes")
    subparsers = parser.add_subparsers(dest="command", required=True)

    discover_parser = subparsers.add_parser("discover")
    discover_parser.add_argument("--db-path", type=Path, help="Explicit path to UpNote SQLite database")
    discover_parser.set_defaults(func=cmd_discover)

    extract_parser = subparsers.add_parser("extract")
    extract_parser.add_argument("--export-root", type=Path, required=True)
    extract_parser.add_argument("--db-path", type=Path, help="Explicit path to UpNote SQLite database")
    extract_parser.add_argument(
        "--spaces-as-folders",
        action="store_true",
        help="Prefix notebook paths with their UpNote Space name",
    )
    extract_parser.set_defaults(func=cmd_extract)

    import_parser = subparsers.add_parser("import")
    import_parser.add_argument("--export-root", type=Path, required=True)
    import_parser.add_argument(
        "--mode",
        choices=["dry-run", "skip-existing", "update-changed"],
        default="dry-run",
    )
    import_parser.add_argument("--account", help="Exact Apple Notes account name")
    import_parser.add_argument("--batch-size", type=_positive_integer, default=50)
    import_parser.add_argument(
        "--no-source-footer",
        action="store_true",
        help="Omit the visible 'UpNote source: upnote:<id>' footer from imported notes",
    )
    _add_jxa_reliability_args(import_parser)
    import_parser.set_defaults(func=cmd_import)

    resume_parser = subparsers.add_parser("resume")
    resume_parser.add_argument("--export-root", type=Path, required=True)
    resume_parser.add_argument("--account", help="Exact Apple Notes account name")
    resume_parser.add_argument("--batch-size", type=_positive_integer, default=50)
    resume_parser.add_argument(
        "--no-source-footer",
        action="store_true",
        help="Omit the visible 'UpNote source: upnote:<id>' footer from imported notes",
    )
    _add_jxa_reliability_args(resume_parser)
    resume_parser.set_defaults(func=cmd_resume)

    report_parser = subparsers.add_parser("report")
    report_parser.add_argument("--export-root", type=Path, required=True)
    report_parser.set_defaults(func=cmd_report)

    preflight_parser = subparsers.add_parser("preflight")
    preflight_parser.add_argument("--export-root", type=Path, required=True)
    preflight_parser.set_defaults(func=cmd_preflight)

    accounts_parser = subparsers.add_parser("accounts")
    accounts_parser.set_defaults(func=cmd_accounts)

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--export-root", type=Path, required=True)
    verify_parser.add_argument("--account", help="Exact Apple Notes account name")
    _add_jxa_reliability_args(verify_parser)
    verify_parser.set_defaults(func=cmd_verify)

    migrate_parser = subparsers.add_parser("migrate")
    migrate_parser.add_argument("--export-root", type=Path, required=True)
    migrate_parser.add_argument("--db-path", type=Path, help="Explicit path to UpNote SQLite database")
    migrate_parser.add_argument("--account", help="Exact Apple Notes account name")
    migrate_parser.add_argument("--batch-size", type=_positive_integer, default=50)
    migrate_parser.add_argument(
        "--canary",
        type=_positive_integer,
        help="Validate this many notes before importing the remainder",
    )
    migrate_parser.add_argument("--spaces-as-folders", action="store_true")
    migrate_parser.add_argument(
        "--no-source-footer",
        action="store_true",
        help="Omit the visible 'UpNote source: upnote:<id>' footer from imported notes",
    )
    _add_jxa_reliability_args(migrate_parser)
    migrate_parser.set_defaults(func=cmd_migrate)

    rollback_parser = subparsers.add_parser("rollback")
    rollback_parser.add_argument("--export-root", type=Path, required=True)
    rollback_parser.add_argument("--account", help="Exact Apple Notes account name")
    rollback_parser.add_argument("--session-id", required=True)
    rollback_parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete notes created by this migration session",
    )
    _add_jxa_reliability_args(rollback_parser)
    rollback_parser.set_defaults(func=cmd_rollback)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    handler = getattr(args, "func", None)
    if handler is not None:
        return handler(args)
    return 0
