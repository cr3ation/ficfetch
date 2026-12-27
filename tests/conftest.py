import asyncio
import dataclasses
import io
import zipfile

import pytest

from app import db, scraper
from app.config import Settings
from app.downloader import DownloadManager
from app.events import EventBus
from app.logsetup import configure_logging

configure_logging("INFO")


class RecordingBus(EventBus):
    def __init__(self):
        super().__init__()
        self.events = []

    def publish(self, event, data):
        self.events.append((event, data))
        super().publish(event, data)

    def of(self, event):
        return [d for e, d in self.events if e == event]

    def logged(self, text):
        return any(text in d["message"] for d in self.of("log"))


def make_epub(body=b"<html/>"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<container><rootfile full-path="content.opf"/></container>')
        z.writestr(
            "content.opf",
            '<package version="2.0"><metadata xmlns:dc="x"></metadata><manifest></manifest><spine></spine></package>',
        )
        z.writestr("text.html", body)
    return out.getvalue()


@pytest.fixture
def settings(tmp_path):
    s = dataclasses.replace(
        Settings.from_env(),
        downloads_dir=tmp_path / "downloads",
        config_dir=tmp_path / "config",
        db_path=tmp_path / "config" / "app.db",
        flat_downloads=True,
        min_delay=0,
        max_delay=0,
        cover_generation_enabled=False,
    )
    s.downloads_dir.mkdir()
    s.config_dir.mkdir()
    db.init_db(s.db_path)
    return s


class Clock:
    """Stands in for time.monotonic and the waiting: a day passes instantly."""

    def __init__(self):
        self.now = 1_000_000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        await _real_sleep(0)


_real_sleep = asyncio.sleep


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    fake_time = type("T", (), {"monotonic": staticmethod(c.monotonic)})
    fake_asyncio = type("A", (), {k: getattr(asyncio, k) for k in dir(asyncio) if not k.startswith("__")})
    fake_asyncio.sleep = staticmethod(c.sleep)
    monkeypatch.setattr("app.ao3_client.asyncio", fake_asyncio)
    for name in ("app.downloader", "app.ao3_client"):
        monkeypatch.setattr(f"{name}.time", fake_time)

    async def queue_sleep(manager, seconds):
        if seconds is None:
            await manager._wake.wait()
        else:
            await c.sleep(seconds)

    monkeypatch.setattr(DownloadManager, "_sleep", queue_sleep)
    return c


class Harness:
    """A DownloadManager whose AO3 is the `fetch(work, fmt)` coroutine."""

    def __init__(self, settings, monkeypatch):
        self.settings = settings
        self.bus = RecordingBus()
        self.manager = None
        self.fetched = []  # work ids
        self.retries = []
        self.fetch = None

        async def download_work(client, s, work, fmt, *, retries=None):
            self.fetched.append(work.work_id)
            self.retries.append(retries)
            if self.fetch:
                return await self.fetch(work, fmt)
            return make_epub() if fmt == "epub" else b"%PDF-1.4"

        monkeypatch.setattr(scraper, "download_work", download_work)

    def add(self, works, fmt="pdf", category="cat", **kw):
        return self.manager.enqueue(works, fmt, category, "none", **kw)

    @staticmethod
    async def until(condition):
        async with asyncio.timeout(10):
            while not condition():
                await _real_sleep(0.001)

    async def finished(self, items):
        await self.until(lambda: not any(i.active for i in items))

    def play(self, scenario):
        """Run the coroutine function `scenario` against a started manager."""

        async def go():
            self.manager = DownloadManager(None, self.settings, self.bus)
            self.manager.start()
            try:
                return await scenario()
            finally:
                async with asyncio.timeout(2):
                    await self.manager.stop()

        return asyncio.run(go())

    def run(self, works, fmt="pdf"):
        async def scenario():
            items = self.add(works, fmt)
            await self.finished(items)
            return items

        return self.play(scenario)


@pytest.fixture
def harness(settings, monkeypatch):
    return Harness(settings, monkeypatch)
