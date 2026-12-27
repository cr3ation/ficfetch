"""In-process pub/sub bus feeding Server-Sent Events to connected browsers."""
import asyncio
import json
import logging
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone

from .logsetup import logger

# Set for the duration of one search request. Every event published from inside
# it (scraper and AO3Client logs included) carries the id, so a browser can tell
# its own current search apart from one it has already abandoned.
current_search_id: ContextVar[str | None] = ContextVar("current_search_id", default=None)
# Likewise for the work being downloaded, but only used to label the server log.
current_work_id: ContextVar[str | None] = ContextVar("current_work_id", default=None)

# Replayed to a browser when it (re)connects, so a reload keeps the activity log.
RECENT_LOG_LINES = 200

_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._recent: deque[dict] = deque(maxlen=RECENT_LOG_LINES)

    def subscribe(self) -> asyncio.Queue[str]:
        # Bounded so a hung browser tab can never make publish() grow memory forever.
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=500)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def publish(self, event: str, data: dict) -> None:
        """Non-blocking: safe to call from the download worker without await."""
        data = self._tagged(data)
        frame = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        for q in self._subscribers:
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                pass  # slow/dead client: drop rather than stall the worker

    def log(self, level: str, message: str, *, exc_info: bool = False) -> None:
        """One line to the browsers' activity log and to the server log.

        `exc_info` adds the current traceback to the server log only.
        """
        # Fixed precision: the browser compares these as strings.
        ts = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        entry = {"level": level, "message": message, "ts": ts}
        self._recent.append(self._tagged(entry))
        self.publish("log", entry)

        work_id, search_id = current_work_id.get(), current_search_id.get()
        prefix = f"[work {work_id}] " if work_id else f"[search {search_id}] " if search_id else ""
        # Titles come from AO3; one event must stay one line.
        line = " ".join(message.splitlines())
        logger.log(_LEVELS.get(level, logging.INFO), "%s%s", prefix, line, exc_info=exc_info)

    def recent_log(self) -> list[dict]:
        return list(self._recent)

    @staticmethod
    def _tagged(data: dict) -> dict:
        search_id = current_search_id.get()
        return {**data, "search_id": search_id} if search_id else data
