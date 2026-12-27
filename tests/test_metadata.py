import json

from app import metadata
from app.metadata import load_metadata, record_download, remove_metadata_entry
from app.models import Work


def work(i):
    return Work(work_id=str(i), title=f"T{i}")


def test_entries_from_before_several_formats(tmp_path):
    old = {"7": {"title": "Old", "filename": "Old.epub", "format": "epub", "downloaded_at": "2026-01-01", "kudos": 3}}
    (tmp_path / "metadata.json").write_text(json.dumps(old))
    record_download(tmp_path, Work(work_id="7", title="Old"), "Old.pdf", "pdf")
    entry = load_metadata(tmp_path)["7"]
    assert entry["formats"]["epub"] == {"filename": "Old.epub", "downloaded_at": "2026-01-01"}
    assert entry["formats"]["pdf"]["filename"] == "Old.pdf"
    assert (entry["filename"], entry["format"]) == ("Old.pdf", "pdf")


def test_forgetting_one_format_keeps_the_other(tmp_path):
    record_download(tmp_path, work(1), "a.epub", "epub")
    record_download(tmp_path, work(1), "a.pdf", "pdf")
    assert remove_metadata_entry(tmp_path, "a.pdf")
    entry = load_metadata(tmp_path)["1"]
    assert list(entry["formats"]) == ["epub"] and entry["filename"] == "a.epub"
    assert remove_metadata_entry(tmp_path, "a.epub")
    assert load_metadata(tmp_path) == {}
    assert not remove_metadata_entry(tmp_path, "a.epub")


def test_damaged_file_is_restored_from_backup(tmp_path):
    for i in range(3):
        record_download(tmp_path, work(i), f"{i}.epub", "epub")
    path = tmp_path / "metadata.json"
    damaged = path.read_text()[:-5]
    path.write_text(damaged)
    record_download(tmp_path, work(3), "3.epub", "epub")
    assert set(load_metadata(tmp_path)) == {"0", "1", "2", "3"}
    aside = list(tmp_path.glob("metadata.json.corrupt-*"))
    assert len(aside) == 1 and aside[0].read_text() == damaged


def test_damaged_file_without_backup_is_kept_aside(tmp_path):
    (tmp_path / "metadata.json").write_bytes(b"")
    assert load_metadata(tmp_path) == {}
    assert len(list(tmp_path.glob("metadata.json.corrupt-*"))) == 1
    assert load_metadata(tmp_path) == {}  # and only once
    assert len(list(tmp_path.glob("metadata.json.corrupt-*"))) == 1


def test_failed_backup_does_not_fail_the_download(tmp_path):
    (tmp_path / metadata.BACKUP_FILE).mkdir()
    record_download(tmp_path, work(1), "a.epub", "epub")
    assert "1" in load_metadata(tmp_path)
