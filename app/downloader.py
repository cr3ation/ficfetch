"""Download queue: a single asyncio worker that fetches one story at a time.

One worker is deliberate — the global rate limiter in AO3Client is the
bottleneck by design, so parallel downloads would gain nothing and would race
on files and metadata.json.

The queue is a list of stories, whatever press of the button they came from.
A story added on its own goes before the rest of a big batch. What goes wrong
with one story stays with that story, with two exceptions: a disk that can't be
written fails everything waiting, and when AO3 has stopped answering the stories
stay queued and are tried again, ever more seldom, for at most a day.
"""
import asyncio
import errno
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import scraper
from .ao3_client import MAX_LOCKED_WAIT, AO3Client, AO3Error, AO3UnavailableError, RestrictedWorkError
from .config import Settings
from .covers import generate_cover
from .events import EventBus, current_work_id
from .grimmory import booklore_metas, load_grimmory_config, split_subjects
from .logsetup import describe_error
from .metadata import find_by_filename, load_metadata, record_download
from .models import Batch, GrimmoryConfig, ItemStatus, QueueItem, Work
from .utils import (
    add_epub_cover,
    add_epub_metadata,
    atomic_write_bytes,
    epub_has_cover,
    epub_subjects,
    sanitize_filename,
)

# Pseudo-category addressing files directly in the downloads root (flat mode).
ROOT_CATEGORY = "_root"

# Retries per request on a story's first try (at most MAX_RETRIES). Few, because
# a story AO3 doesn't answer for stays in the queue anyway.
DOWNLOAD_RETRIES = 2
# This many stories in a row without an answer means AO3 is down: stop trying
# the others, and check with a single request at a time.
OUTAGE_THRESHOLD = 3
# Minutes between tries while AO3 doesn't answer; the last one repeats.
RETRY_MINUTES = (5, 10, 20, 40, 80, 160, 180)
GIVE_UP_SECONDS = 24 * 3600
# How long finished stories stay listed.
HISTORY = timedelta(hours=24)

# Errors that will hit every following story too, so there is no point in
# fetching those from AO3 only to fail to save them.
_DISK_ERRNOS = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM, errno.EIO, errno.ESTALE}
)


class DiskError(Exception):
    """Nothing can be saved, this story or any other."""


@dataclass
class Outage:
    next_try: float
    tries: int


def _name(items: list[QueueItem]) -> str:
    return f"'{items[0].work.title}'" if len(items) == 1 else f"{len(items)} stories"


def _retry_delay(tries: int, retry_after: float | None) -> float:
    minutes = RETRY_MINUTES[min(tries, len(RETRY_MINUTES)) - 1]
    return max(minutes * 60, retry_after or 0)


class DownloadManager:
    def __init__(self, client: AO3Client, settings: Settings, bus: EventBus) -> None:
        self._client = client
        self._settings = settings
        self._bus = bus
        self._items: dict[int, QueueItem] = {}  # in the order they were added
        self._last_id = 0
        self._boot = uuid.uuid4().hex[:8]  # lets a browser tell a restart from a lost connection
        self._worker_task: asyncio.Task | None = None
        self._current: QueueItem | None = None
        self._current_task: asyncio.Task | None = None
        self._stopping = False
        self._wake = asyncio.Event()
        # Tally since the queue was last empty, for the progress bar.
        self._run = {"total": 0, "done": 0, "skipped": 0, "error": 0}
        self._unanswered = 0  # stories in a row
        self._outage: Outage | None = None
        self._blocked_until = 0.0  # AO3's own Retry-After
        self._fresh = False  # something was added since AO3 was last tried
        self._pause: dict | None = None
        self._announced = 0.0  # the next try the log last told of

    # ---------------------------------------------------------------- control

    def start(self) -> None:
        self._worker_task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        self._stopping = True
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        left = [i for i in self._items.values() if i.active]
        if left:
            self._bus.log(
                "warning", f"Shutting down without having downloaded {_name(left)}. The queue is not kept — add again."
            )

    def enqueue(
        self,
        works: list[Work],
        fmt: str,
        category: str,
        cover_style: str = "hybrid",
        *,
        user_id: int | None = None,
        username: str | None = None,
    ) -> list[QueueItem]:
        """Add stories, leaving out those already waiting in the same format."""
        self._purge_history()
        same = {i.work.work_id: i for i in self._items.values() if i.batch.format == fmt}
        fresh = {w.work_id: w for w in works if not (w.work_id in same and same[w.work_id].active)}
        if len(fresh) < len(works):
            self._bus.log("info", f"Already in the queue: {len(works) - len(fresh)} of {len(works)} stories.")
        if not fresh:
            return []

        # A new attempt replaces the failed one it is most likely a reaction to.
        removed = [
            i for i in same.values()
            if i.status is ItemStatus.error and i.work.work_id in fresh and i.batch.user_id == user_id
        ]
        self._drop(removed)
        batch = Batch(uuid.uuid4().hex[:8], category, fmt, cover_style, user_id, username, total=len(fresh))
        added = []
        self._count_added(len(fresh))
        for work in fresh.values():
            self._last_id += 1
            item = QueueItem(self._last_id, batch, work, priority=len(fresh) == 1)
            self._items[item.item_id] = item
            self._queued(item)
            added.append(item)
        by = f" by {username}" if username else ""
        source = f" from '{category}'" if len(added) > 1 else ""
        self._bus.log("info", f"Queued{by}: {_name(added)}{source} as {fmt.upper()}.")
        self._publish(added, removed)
        return added

    def get(self, item_id: int) -> QueueItem | None:
        return self._items.get(item_id)

    def batch(self, batch_id: str) -> list[QueueItem]:
        return [i for i in self._items.values() if i.batch.batch_id == batch_id]

    def failed(self) -> list[QueueItem]:
        return [i for i in self._items.values() if i.status is ItemStatus.error]

    def ended(self) -> list[QueueItem]:
        return [i for i in self._items.values() if i.status in (ItemStatus.done, ItemStatus.skipped)]

    def remove(self, items: Iterable[QueueItem]) -> None:
        """Take stories off the list: stops the ones not yet downloaded, and
        clears away the others. Files and the library are left alone."""
        items = [i for i in items if i.item_id in self._items]
        stopped = [i for i in items if i.active]
        self._drop(items)
        self._run["total"] -= len(stopped)
        if stopped:
            self._bus.log("info", f"Removed from the queue: {_name(stopped)}.")
        if self._current in items and self._current_task:
            self._current_task.cancel()
        self._wake.set()
        self._publish([], items)

    def retry(self, items: Iterable[QueueItem]) -> list[QueueItem]:
        """Put failed stories back in the queue."""
        items = [i for i in items if i.status is ItemStatus.error and i.item_id in self._items]
        if not items:
            return []
        self._count_added(len(items))
        recounted = min(self._run["error"], len(items))  # failed since the queue was last empty
        self._run["error"] -= recounted
        self._run["total"] -= recounted
        for item in items:
            item.status, item.message, item.ended_at = ItemStatus.queued, "", None
            item.priority = item.priority or len(items) == 1
            self._queued(item)
        self._bus.log("info", f"Trying again: {_name(items)}.")
        self._publish(items)
        return items

    def snapshot(self) -> dict:
        self._purge_history()
        return {
            "boot": self._boot,
            "items": [self._describe(i) for i in self._items.values()],
            "run": dict(self._run),
            "pause": self._pause,
        }

    # ---------------------------------------------------------------- bookkeeping

    def _queued(self, item: QueueItem) -> None:
        """Fresh start for the scheduling, and a nudge for the worker."""
        item.tries, item.last_tried, item.not_before, item.tried_at = 0, 0.0, 0.0, None
        item.give_up_at = time.monotonic() + GIVE_UP_SECONDS if self._outage else 0.0
        self._fresh = True
        self._wake.set()

    def _count_added(self, n: int) -> None:
        if not any(i.active for i in self._items.values()):
            self._run = {"total": 0, "done": 0, "skipped": 0, "error": 0}
        self._run["total"] += n

    def _drop(self, items: list[QueueItem]) -> None:
        for item in items:
            del self._items[item.item_id]

    def _purge_history(self) -> None:
        cutoff = datetime.now(timezone.utc) - HISTORY
        self._drop([i for i in self._items.values() if i.ended_at and i.ended_at < cutoff])

    def _describe(self, item: QueueItem) -> dict:
        present = item.status is ItemStatus.done and (self._folders(item.batch)[0] / item.filename).is_file()
        return item.to_dict(present=present)

    def _publish(self, changed: Iterable[QueueItem] = (), removed: Iterable[QueueItem] = ()) -> None:
        self._bus.publish(
            "queue",
            {
                "items": [self._describe(i) for i in changed],
                "removed": [i.item_id for i in removed],
                "run": dict(self._run),
                "pause": self._pause,
            },
        )

    def _settle(self, item: QueueItem, status: ItemStatus, message: str = "") -> None:
        item.status, item.message, item.ended_at = status, message, datetime.now(timezone.utc)
        self._run[status.value] += 1
        self._publish([item])
        batch = item.batch
        if batch.total > 1 and not any(i.active for i in self.batch(batch.batch_id)):
            self._bus.log("info", f"Finished the {batch.total} stories from '{batch.label}'.")

    def _fail(self, item: QueueItem, message: str, *, exc_info: bool = False) -> None:
        self._bus.log("error", f"Failed: {item.work.title} — {message}", exc_info=exc_info)
        self._settle(item, ItemStatus.error, message)

    def _fail_all(self, items: list[QueueItem], message: str) -> None:
        """One event and one log line: a browser's event queue is bounded."""
        if not items:
            return
        for item in items:
            item.status, item.message, item.ended_at = ItemStatus.error, message, datetime.now(timezone.utc)
        self._run["error"] += len(items)
        self._bus.log("error", f"Failed: {_name(items)} — {message}")
        self._publish(items)

    def _skip(self, item: QueueItem, message: str, *, level: str = "info") -> None:
        self._bus.log(level, f"Skipped: {item.work.title} — {message}")
        self._settle(item, ItemStatus.skipped, message)

    # ---------------------------------------------------------------- scheduling

    def _waiting(self) -> list[QueueItem]:
        """In the order they are to be downloaded (the browser sorts the same way)."""
        return sorted((i for i in self._items.values() if i.waiting), key=lambda i: (not i.priority, i.item_id))

    def _next(self) -> QueueItem | None:
        """The story to fetch now, or None if there is nothing to do yet."""
        waiting, now = self._waiting(), time.monotonic()
        fresh, self._fresh = self._fresh, False
        if not self._outage:
            return next((i for i in waiting if min(i.not_before, i.give_up_at) <= now), None)
        if waiting and now >= self._next_time(waiting):
            # A different one each time, in case it is one story AO3 chokes on.
            return min(waiting, key=lambda i: i.last_tried)
        if fresh and now >= self._blocked_until:
            # Someone is here and asking: worth one request ahead of time.
            return next((i for i in waiting if not i.tries), None)
        return None

    def _next_time(self, waiting: list[QueueItem]) -> float:
        planned = self._outage.next_try if self._outage else min(i.not_before for i in waiting)
        return min(planned, self._deadline(waiting))

    @staticmethod
    def _deadline(waiting: list[QueueItem]) -> float:
        return min((i.give_up_at for i in waiting if i.give_up_at), default=float("inf"))

    async def _worker(self) -> None:
        while True:
            self._wake.clear()
            item = self._next()
            if item:
                await self._work_on(item)
            else:
                await self._rest()

    async def _rest(self) -> None:
        """Until something is added or it is time to try AO3 again."""
        waiting, now = self._waiting(), time.monotonic()
        if not waiting:
            self._outage, self._unanswered = None, 0  # nothing left to tell by
            self._set_pause(None)
            await self._sleep(None)
            return
        next_time = self._next_time(waiting)
        delay = max(0.0, next_time - now)
        clock = datetime.now(timezone.utc)
        self._set_pause(
            {
                "until": (clock + timedelta(seconds=delay)).isoformat(timespec="seconds"),
                "give_up_at": (clock + timedelta(seconds=self._deadline(waiting) - now)).isoformat(timespec="seconds"),
            }
        )
        if next_time != self._announced:
            self._announced = next_time
            self._bus.log(
                "warning", f"AO3 isn't answering. {len(waiting)} waiting; next try in {max(1, round(delay / 60))} min."
            )
        await self._sleep(delay)

    async def _sleep(self, seconds: float | None) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def _set_pause(self, pause: dict | None) -> None:
        if pause != self._pause:
            self._pause = pause
            self._publish()

    def _answered(self) -> None:
        self._unanswered = 0
        if not self._outage:
            return
        self._outage = None
        self._bus.log("info", "AO3 is answering again.")
        waiting = self._waiting()
        for item in waiting:
            item.tries, item.not_before, item.give_up_at = 0, 0.0, 0.0
            item.message, item.tried_at = "", None
        self._publish(waiting)

    def _no_answer(self, item: QueueItem, exc: AO3UnavailableError) -> None:
        """Keep the story queued, and decide when to try again."""
        now = time.monotonic()
        item.status, item.message, item.tried_at = ItemStatus.queued, str(exc), datetime.now(timezone.utc)
        item.tries += 1
        item.last_tried = now
        item.give_up_at = item.give_up_at or now + GIVE_UP_SECONDS
        if exc.retry_after:
            self._blocked_until = now + exc.retry_after
        self._bus.log("warning", f"No answer from AO3 for {item.work.title} ({exc}). It stays in the queue.")

        waiting = self._waiting()
        if self._outage:
            if now >= self._next_time(waiting):  # not after an extra try for something just added
                self._outage.tries += 1
                self._outage.next_try = now + _retry_delay(self._outage.tries, exc.retry_after)
            self._outage.next_try = max(self._outage.next_try, self._blocked_until)
        else:
            self._unanswered += 1
            delay = _retry_delay(item.tries, exc.retry_after)
            item.not_before = now + delay
            if self._unanswered >= OUTAGE_THRESHOLD or (exc.retry_after or 0) > MAX_LOCKED_WAIT:
                self._outage = Outage(next_try=now + delay, tries=item.tries)
                for other in waiting:
                    other.give_up_at = other.give_up_at or now + GIVE_UP_SECONDS

        self._publish([item])
        self._fail_all(
            [i for i in waiting if i.give_up_at and i.give_up_at - now <= 1],
            f"AO3 didn't answer for {GIVE_UP_SECONDS // 3600} hours",
        )

    # ---------------------------------------------------------------- downloading

    async def _work_on(self, item: QueueItem) -> None:
        """Fetch one story, whatever happens. Raises only on shutdown."""
        token = current_work_id.set(item.work.work_id)
        # Its own task, so removing the story doesn't take the worker with it.
        self._current = item
        self._current_task = asyncio.create_task(self._process(item))
        try:
            await self._current_task
        except asyncio.CancelledError:
            if self._stopping or item.item_id in self._items:
                raise
        except AO3UnavailableError as exc:
            if item.item_id in self._items:
                self._no_answer(item, exc)
        except DiskError as exc:
            self._fail_all(self._waiting(), f"Not tried: {exc}")
        finally:
            self._current = self._current_task = None
            current_work_id.reset(token)

    async def _process(self, item: QueueItem) -> None:
        """Download one story and settle its status. Raises only what concerns
        the others too: AO3UnavailableError and DiskError."""
        work, batch = item.work, item.batch
        try:
            folder, meta_folder = self._folders(batch)
            folder.mkdir(parents=True, exist_ok=True)
            meta_folder.mkdir(parents=True, exist_ok=True)
            metadata = load_metadata(meta_folder)
            path = self._target_path(folder, metadata, work, batch.format)
            item.filename = path.name
            item.category = ROOT_CATEGORY if self._settings.flat_downloads else folder.name
            if path.exists():
                self._skip(item, "Already in your library")
                return
            # The file may be gone because Calibre's automatic adding imported
            # and removed it — metadata.json is the durable memory of what was
            # already downloaded.
            if batch.format in metadata.get(work.work_id, {}).get("formats", {}):
                self._skip(item, "Already downloaded earlier (file since imported or removed)")
                return

            # One request at a time once AO3 has failed to answer: the wait
            # between tries is the backoff.
            retries = 0 if self._outage or item.tries else min(DOWNLOAD_RETRIES, self._settings.max_retries)
            item.status, item.message = ItemStatus.downloading, ""
            self._pause = None
            self._publish([item])
            try:
                data = await scraper.download_work(self._client, self._settings, work, batch.format, retries=retries)
            except AO3UnavailableError:
                raise
            except (AO3Error, RestrictedWorkError):
                self._answered()  # about this story, but an answer
                raise
            self._answered()
            if batch.format == "epub":
                # Read per story, so the System → Library toggle applies at once.
                grimmory = load_grimmory_config(self._settings.db_path)
                data = self._enrich_epub(data, work, batch.cover_style, grimmory)
            atomic_write_bytes(path, data)
            record_download(meta_folder, work, path.name, batch.format)
        except AO3UnavailableError:
            raise
        except RestrictedWorkError:
            self._skip(item, "Restricted — requires AO3 login", level="warning")
        except AO3Error as exc:
            self._fail(item, str(exc))
        except Exception as exc:  # whatever is wrong with this story, the next may be fine
            self._fail(item, describe_error(exc), exc_info=True)
            if isinstance(exc, OSError) and exc.errno in _DISK_ERRNOS:
                raise DiskError(f"the disk can't be used ({describe_error(exc)})") from exc
        else:
            item.size = len(data)
            self._bus.log("info", f"Downloaded: {path.name} ({len(data) // 1024} KB)")
            self._settle(item, ItemStatus.done)

    def _folders(self, batch: Batch) -> tuple[Path, Path]:
        """(where the e-book goes, where its metadata.json is)"""
        if self._settings.flat_downloads:
            return self._settings.downloads_dir, self._settings.config_dir
        sub = sanitize_filename(batch.label, fallback="uncategorized")
        return self._settings.downloads_dir / sub, self._settings.config_dir / sub

    def _enrich_epub(self, data: bytes, work: Work, cover_style: str, grimmory: GrimmoryConfig) -> bytes:
        """Tags and cover. Extras: if one fails, the book is still worth having."""
        if self._settings.epub_tag or grimmory.enabled:
            try:
                data = self._embed_metadata(data, work, grimmory)
            except Exception as exc:
                self._bus.log(
                    "warning", f"Could not embed tag in EPUB for {work.title}: {describe_error(exc)}", exc_info=True
                )
        if self._settings.cover_generation_enabled and cover_style != "none":
            # Only when the EPUB brings no cover of its own — never overwrite one.
            try:
                if not epub_has_cover(data):
                    data = add_epub_cover(data, generate_cover(work, cover_style))
            except Exception as exc:
                self._bus.log(
                    "warning", f"Could not generate cover for {work.title}: {describe_error(exc)}", exc_info=True
                )
        return data

    def _embed_metadata(self, data: bytes, work: Work, grimmory: GrimmoryConfig) -> bytes:
        """Write the configured tag, and — in Grimmory mode — the genre/tag split.

        The split is computed over the subjects AO3 shipped plus the one we are
        about to add, so the tag itself is always classified as a genre.
        """
        subjects = [self._settings.epub_tag] if self._settings.epub_tag else []
        if not grimmory.enabled:
            return add_epub_metadata(data, subjects=subjects)

        _, tags = split_subjects(
            epub_subjects(data) + subjects,
            work,
            epub_tag=self._settings.epub_tag,
            genre_mode=grimmory.genres,
        )
        return add_epub_metadata(
            data,
            subjects=subjects,
            metas=booklore_metas(work, tags, map_rating=grimmory.map_rating),
            drop_subjects=set(tags) if grimmory.trim_subjects else frozenset(),
        )

    @staticmethod
    def _target_path(folder: Path, metadata: dict, work: Work, fmt: str) -> Path:
        author = work.authors[0] if work.authors else "Anonymous"
        if len(work.authors) > 1:
            author += " et al"
        base = sanitize_filename(f"{work.title} - {author}", fallback=f"work_{work.work_id}")
        path = folder / f"{base}.{fmt}"

        # Same title+author from a different work must not overwrite: consult
        # metadata.json and disambiguate with the (globally unique) work id.
        claim = find_by_filename(metadata, path.name)
        if (claim and claim[0] != work.work_id) or (claim is None and path.exists()):
            path = folder / f"{base} [{work.work_id}].{fmt}"
        return path
