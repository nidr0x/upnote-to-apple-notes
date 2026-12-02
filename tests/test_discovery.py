from pathlib import Path

import pytest

from upnote_to_apple_notes import discovery
from upnote_to_apple_notes.discovery import (
    DiscoveryError,
    discover_default_source,
    discover_explicit_source,
    discover_upnote_source,
)


def test_discover_upnote_source_returns_database_and_assets(tmp_path: Path):
    db_path = tmp_path / "UpNote.sqlite"
    db_path.write_text("")
    assets_path = tmp_path / "files"
    assets_path.mkdir()

    result = discover_upnote_source([tmp_path])

    assert result.database_path == db_path
    assert result.assets_path == assets_path
    assert result.checked_locations == [tmp_path]


def test_discover_upnote_source_supports_container_sqlite3_and_images(tmp_path: Path):
    db_path = tmp_path / "upnote.sqlite3"
    db_path.write_text("")
    assets_path = tmp_path / "images"
    assets_path.mkdir()

    result = discover_upnote_source([tmp_path])

    assert result.database_path == db_path
    assert result.assets_path == assets_path


def test_discover_upnote_source_reports_checked_locations(tmp_path: Path):
    with pytest.raises(DiscoveryError) as exc:
        discover_upnote_source([tmp_path])

    assert exc.value.checked_locations == [tmp_path]
    assert "UpNote.sqlite" in str(exc.value)


def test_discover_explicit_source_accepts_file_and_directory(tmp_path: Path):
    db_path = tmp_path / "custom.sqlite3"
    db_path.write_text("")
    (tmp_path / "blob_storage").mkdir()

    file_result = discover_explicit_source(db_path)
    assert file_result.database_path == db_path
    assert file_result.assets_path == tmp_path / "blob_storage"

    dir_db = tmp_path / "sub" / "UpNote.sqlite"
    dir_db.parent.mkdir()
    dir_db.write_text("")
    dir_result = discover_explicit_source(dir_db.parent)
    assert dir_result.database_path == dir_db

    with pytest.raises(DiscoveryError):
        discover_explicit_source(tmp_path / "missing.sqlite")


def test_discover_default_source_does_not_probe_containers_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    captured: list[Path] = []

    def fake_discover(roots: list[Path]):
        captured.extend(roots)
        raise DiscoveryError(roots)

    monkeypatch.setattr(discovery, "discover_upnote_source", fake_discover)

    with pytest.raises(DiscoveryError):
        discover_default_source()

    assert tmp_path / "Library" / "Containers" not in captured
