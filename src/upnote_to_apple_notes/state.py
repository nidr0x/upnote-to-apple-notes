from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

COMPLETED_NOTE_STATUSES = frozenset({"created", "updated", "imported", "skipped"})


@dataclass
class NoteState:
    status: str = "pending"
    attempts: int = 0
    fingerprint: str | None = None
    error: str | None = None
    destination_id: str | None = None
    destination_folder: list[str] = field(default_factory=list)
    session_id: str | None = None
    created_by_importer: bool = False
    destination_title: str | None = None
    destination_updated_at: str | None = None


@dataclass
class ImportState:
    notes: dict[str, NoteState] = field(default_factory=dict)
    account_name: str | None = None

    def __post_init__(self) -> None:
        self.notes = {
            note_id: _coerce_note_state(note)
            for note_id, note in self.notes.items()
        }


def state_path_for_account(export_root: Path, account_name: str | None) -> Path:
    state_dir = export_root / "state"
    if not account_name:
        return state_dir / "import-state.json"
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", account_name.strip()).strip("-").lower()
    if not slug:
        slug = "account"
    digest = hashlib.sha256(account_name.encode("utf-8")).hexdigest()[:8]
    return state_dir / f"import-state-{slug[:40]}-{digest}.json"


@contextmanager
def state_lock(state_path: Path) -> Iterator[None]:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(f"{state_path.suffix}.lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(
                f"Another import process is already using {state_path}"
            ) from error
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _coerce_note_state(note: NoteState | dict[str, object]) -> NoteState:
    if isinstance(note, NoteState):
        return note
    return NoteState(
        status=str(note.get("status", "pending")),
        attempts=int(note.get("attempts", 0)),
        fingerprint=note.get("fingerprint") if note.get("fingerprint") is not None else None,
        error=note.get("error") if note.get("error") is not None else None,
        destination_id=(
            str(note["destination_id"])
            if note.get("destination_id") is not None
            else None
        ),
        destination_folder=[str(part) for part in note.get("destination_folder", [])],
        session_id=str(note["session_id"]) if note.get("session_id") is not None else None,
        created_by_importer=bool(note.get("created_by_importer", False)),
        destination_title=(
            str(note["destination_title"])
            if note.get("destination_title") is not None
            else None
        ),
        destination_updated_at=(
            str(note["destination_updated_at"])
            if note.get("destination_updated_at") is not None
            else None
        ),
    )


def load_state(path: Path) -> ImportState:
    if not path.exists():
        return ImportState()

    payload = json.loads(path.read_text(encoding="utf-8"))
    notes = payload.get("notes", {})
    if not isinstance(notes, dict):
        notes = {}
    account_name = payload.get("account_name")

    return ImportState(
        notes=notes,
        account_name=str(account_name) if account_name is not None else None,
    )


def save_state(path: Path, state: ImportState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body: dict[str, object] = {
        "notes": {note_id: asdict(note) for note_id, note in state.notes.items()}
    }
    if state.account_name is not None:
        body["account_name"] = state.account_name
    payload = json.dumps(body, indent=2, sort_keys=True)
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
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def mark_note_status(
    state: ImportState,
    note_id: str,
    status: str,
    error: str | None = None,
    destination_id: str | None = None,
    destination_folder: list[str] | None = None,
    session_id: str | None = None,
    created_by_importer: bool | None = None,
    destination_title: str | None = None,
    destination_updated_at: str | None = None,
) -> ImportState:
    note = state.notes.setdefault(note_id, NoteState())
    note.status = status
    note.attempts += 1
    note.error = error
    if destination_id is not None:
        note.destination_id = destination_id
    if destination_folder is not None:
        note.destination_folder = list(destination_folder)
    if session_id is not None:
        note.session_id = session_id
    if created_by_importer is not None:
        note.created_by_importer = created_by_importer
    if destination_title is not None:
        note.destination_title = destination_title
    if destination_updated_at is not None:
        note.destination_updated_at = destination_updated_at
    return state


def should_import_note(
    state: ImportState,
    note_id: str,
    fingerprint: str,
    mode: str,
) -> bool:
    note = state.notes.get(note_id)
    if note is None:
        return True

    if mode == "skip-existing" and note.status in COMPLETED_NOTE_STATUSES:
        return False
    if mode == "resume" and note.status in COMPLETED_NOTE_STATUSES:
        return False
    if mode == "update-changed":
        return (
            note.status not in COMPLETED_NOTE_STATUSES
            or note.fingerprint != fingerprint
        )
    return True


def build_import_report(state: ImportState) -> dict[str, object]:
    counts: dict[str, int] = {}
    notes: list[dict[str, object]] = []
    for note_id, note in state.notes.items():
        status = str(note.status)
        counts[status] = counts.get(status, 0) + 1
        notes.append(
            {
                "note_id": note_id,
                "status": note.status,
                "attempts": note.attempts,
                "fingerprint": note.fingerprint,
                "error": note.error,
                "destination_id": note.destination_id,
                "destination_folder": note.destination_folder,
                "session_id": note.session_id,
                "created_by_importer": note.created_by_importer,
                "destination_title": note.destination_title,
                "destination_updated_at": note.destination_updated_at,
            }
        )
    return {"counts": counts, "notes": notes}
