"""metadata.json: the durable record of what has been downloaded.

Calibre removes each file from the downloads folder once imported, so this file
is the only memory of what the library already holds. Losing it means fetching
everything again — hence a backup copy, and a strict difference between "there is
no record" (start one), "the record is damaged" (restore it) and "the record
can't be read right now" (raise, and never write over it).

Every read-modify-write here runs without an await in between, so the worker's
writes and the delete route's can't interleave on the event loop.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from .logsetup import describe_error, logger
from .models import Work
from .utils import atomic_write_bytes, atomic_write_text

METADATA_FILE = "metadata.json"
BACKUP_FILE = METADATA_FILE + ".bak"


def _parse(raw: bytes) -> dict:
    """Raises ValueError (which JSON and UTF-8 errors both are) if damaged."""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected an object, found {type(data).__name__}")
    entries = {wid: entry for wid, entry in data.items() if isinstance(entry, dict)}
    for entry in entries.values():
        # Entries written before several formats per work were tracked.
        if not isinstance(entry.get("formats"), dict):
            fmt = entry.get("format")
            entry["formats"] = (
                {fmt: {"filename": entry.get("filename"), "downloaded_at": entry.get("downloaded_at")}}
                if fmt
                else {}
            )
    return entries


def load_metadata(folder: Path) -> dict:
    """work_id -> entry. A damaged file is set aside and restored from backup.

    Raises OSError when the file exists but can't be read.
    """
    path = folder / METADATA_FILE
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    try:
        return _parse(raw)
    except ValueError as exc:
        return _recover(folder, raw, exc)


def _recover(folder: Path, raw: bytes, cause: ValueError) -> dict:
    entries = None
    try:
        backup = (folder / BACKUP_FILE).read_bytes()
        entries = _parse(backup)
    except (FileNotFoundError, ValueError) as exc:
        backup_problem = describe_error(exc)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    aside = folder / f"{METADATA_FILE}.corrupt-{stamp}"
    atomic_write_bytes(aside, raw)
    logger.error("%s is damaged (%s); kept a copy as %s.", folder / METADATA_FILE, cause, aside.name)

    if entries is None:
        logger.error("No usable backup (%s): starting an empty record.", backup_problem)
        (folder / METADATA_FILE).unlink()
        return {}
    atomic_write_bytes(folder / METADATA_FILE, backup)
    logger.warning("Restored %d works from %s.", len(entries), BACKUP_FILE)
    return entries


def load_metadata_or_empty(folder: Path) -> dict:
    """For views that would rather show less than fail. Never write this back."""
    try:
        return load_metadata(folder)
    except OSError as exc:
        logger.warning("Could not read %s: %s", folder / METADATA_FILE, describe_error(exc))
        return {}


def _save(folder: Path, metadata: dict) -> None:
    text = json.dumps(metadata, ensure_ascii=False, indent=2)
    atomic_write_text(folder / METADATA_FILE, text)
    try:
        atomic_write_text(folder / BACKUP_FILE, text)
    except OSError as exc:  # the record itself is safe; a stale backup is no reason to fail
        logger.warning("Could not update %s: %s", folder / BACKUP_FILE, describe_error(exc))


def find_by_filename(metadata: dict, filename: str) -> tuple[str, str] | None:
    """(work_id, format) of the download claiming `filename`."""
    for work_id, entry in metadata.items():
        for fmt, download in entry["formats"].items():
            if download.get("filename") == filename:
                return work_id, fmt
    return None


def downloads(metadata: dict) -> list[tuple[str, dict]]:
    """One (work_id, entry) per downloaded file: the entry's own fields, with
    filename, format and downloaded_at being that file's."""
    return [
        (work_id, {**{k: v for k, v in entry.items() if k != "formats"}, **download, "format": fmt})
        for work_id, entry in metadata.items()
        for fmt, download in entry["formats"].items()
    ]


def record_download(folder: Path, work: Work, filename: str, fmt: str) -> None:
    metadata = load_metadata(folder)
    now = datetime.now(timezone.utc).isoformat()
    formats = metadata.get(work.work_id, {}).get("formats", {})
    metadata[work.work_id] = {
        "title": work.title,
        "authors": work.authors,
        "word_count": work.word_count,
        "tags": work.tags,
        "fandoms": work.fandoms,
        "summary": work.summary,
        "series": work.series,
        "kudos": work.kudos,
        "hits": work.hits,
        "bookmarks": work.bookmarks,
        "chapters": work.chapters,
        "rating": work.rating,
        "complete": work.complete,
        # The latest download, kept at the top level for older versions of the app.
        "filename": filename,
        "format": fmt,
        "url": f"https://archiveofourown.org/works/{work.work_id}",
        "downloaded_at": now,
        "formats": {**formats, fmt: {"filename": filename, "downloaded_at": now}},
    }
    _save(folder, metadata)


def remove_metadata_entry(folder: Path, filename: str) -> bool:
    """Forget the download claiming `filename`, and the work with its last one."""
    metadata = load_metadata(folder)
    found = find_by_filename(metadata, filename)
    if found is None:
        return False
    work_id, fmt = found
    entry = metadata[work_id]
    del entry["formats"][fmt]
    if entry["formats"]:
        latest_fmt, latest = max(entry["formats"].items(), key=lambda kv: kv[1].get("downloaded_at") or "")
        entry.update(latest, format=latest_fmt)
    else:
        del metadata[work_id]
    _save(folder, metadata)
    return True


def downloaded_formats(config_dir: Path) -> dict[str, list[str]]:
    """Map work_id -> formats already downloaded, across every category.

    Deliberately global: the question the search results answer is "do I
    already have this?", regardless of which category it was filed under.
    """
    folders = [config_dir]
    if config_dir.exists():
        folders.extend(p for p in config_dir.iterdir() if p.is_dir())

    result: dict[str, list[str]] = {}
    for folder in folders:
        for work_id, entry in load_metadata_or_empty(folder).items():
            for fmt in entry["formats"]:
                if fmt not in result.setdefault(work_id, []):
                    result[work_id].append(fmt)
    return result
