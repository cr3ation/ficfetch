"""Server-side logging: everything the app has to say goes to stdout, so
`docker compose logs` tells the story even when no browser was open.

The activity log in the browser is fed separately by events.EventBus, which
writes every line here too.
"""
import asyncio
import logging
import sys

LOGGER_NAME = "ficfetch"
logger = logging.getLogger(LOGGER_NAME)


class _HealthcheckFilter(logging.Filter):
    """Drop successful /healthz hits: one every 30 s buries everything else."""

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access args: (client, method, path, http_version, status)
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        return not (str(args[2]).split("?", 1)[0] == "/healthz" and args[4] == 200)


class _ShutdownNoiseFilter(logging.Filter):
    """Drop uvicorn's traceback for each open /api/events stream it cancels when
    stopping: that is how they are meant to end, not an error."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.exc_info and isinstance(record.exc_info[1], asyncio.CancelledError))


def _add_filter_once(logger_name: str, new: logging.Filter) -> None:
    target = logging.getLogger(logger_name)
    if not any(type(f) is type(new) for f in target.filters):
        target.addFilter(new)


def configure_logging(level: str) -> None:
    """Idempotent, so a reload (or a test) never doubles every line."""
    numeric = logging.getLevelNamesMapping().get(level.strip().upper())
    logger.setLevel(numeric or logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
        logger.addHandler(handler)
    _add_filter_once("uvicorn.access", _HealthcheckFilter())
    _add_filter_once("uvicorn.error", _ShutdownNoiseFilter())
    if not numeric:
        logger.warning("Unknown LOG_LEVEL %r — using INFO.", level)


def describe_error(exc: BaseException) -> str:
    """Always names the error type: str() of an httpx timeout is often empty."""
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
