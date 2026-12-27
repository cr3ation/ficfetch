import asyncio
import logging

import pytest

from app import downloader
from app.ao3_client import AO3Error, AO3UnavailableError
from app.downloader import DOWNLOAD_RETRIES, GIVE_UP_SECONDS, RETRY_MINUTES
from app.metadata import downloaded_formats
from app.models import Work


def works(n, start=1):
    return [Work(work_id=str(i), title=f"Work {i}") for i in range(start, start + n)]


def statuses(items):
    return [i.status.value for i in items]


async def down(work, fmt):
    raise AO3UnavailableError("AO3 server error 503")


# ---------------------------------------------------------------- one bad story


@pytest.mark.parametrize("title", ["魔" * 140, "Б" * 140, "😀" * 140])
def test_long_non_latin_title_downloads(harness, title):
    items = harness.run([Work(work_id="1", title=title), Work(work_id="2", title=title), *works(1, 3)], "epub")
    assert statuses(items) == ["done"] * 3
    assert len(list(harness.settings.downloads_dir.iterdir())) == 3  # same title, own files


def test_one_failing_story_leaves_the_rest_alone(harness, caplog, monkeypatch):
    async def fetch(work, fmt):
        if work.work_id == "2":
            raise RuntimeError("boom")
        return b"%PDF-"

    harness.fetch = fetch
    monkeypatch.setattr(logging.getLogger("ficfetch"), "propagate", True)
    items = harness.run(works(3))
    assert statuses(items) == ["done", "error", "done"]
    assert "RuntimeError: boom" in items[1].message
    assert harness.bus.of("queue")[-1]["run"] == {"total": 3, "done": 2, "skipped": 0, "error": 1}
    record = next(r for r in caplog.records if "boom" in r.getMessage())
    assert record.exc_info and "[work 2]" in record.getMessage()  # traceback, server log
    assert not any("Traceback" in d["message"] for d in harness.bus.of("log"))  # not the browser


def test_full_disk_fails_the_rest_without_fetching_it(harness, monkeypatch):
    real = downloader.atomic_write_bytes

    def write(path, data):
        if "Work 2" in path.name:
            raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(downloader, "atomic_write_bytes", write)

    async def scenario():
        items = harness.add(works(5))
        await harness.finished(items)
        later = harness.add(works(1, 9))  # the worker lives on
        await harness.finished(later)
        return items, later

    items, later = harness.play(scenario)
    assert statuses(items) == ["done", "error", "error", "error", "error"] and statuses(later) == ["done"]
    assert "No space left" in items[4].message
    assert harness.fetched == ["1", "2", "9"]


def test_unreadable_metadata_is_not_overwritten(harness):
    (harness.settings.config_dir / "metadata.json").mkdir()  # reading it raises OSError, even as root
    assert statuses(harness.run(works(1))) == ["error"]
    assert harness.fetched == []


def test_formats_are_remembered_side_by_side(harness):
    w = works(1)
    harness.run(w, "epub")
    harness.run(w, "pdf")
    assert downloaded_formats(harness.settings.config_dir) == {"1": ["epub", "pdf"]}
    next(harness.settings.downloads_dir.glob("*.epub")).unlink()  # Calibre imports it
    assert statuses(harness.run(w, "epub")) == ["skipped"]


# ---------------------------------------------------------------- AO3 is down


def test_a_single_story_waits_out_an_outage(harness, clock):
    async def fetch(work, fmt):
        if len(harness.fetched) <= 5:
            raise AO3UnavailableError("down")
        return b"%PDF-"

    harness.fetch = fetch
    assert statuses(harness.run(works(1))) == ["done"]
    assert clock.sleeps == [m * 60 for m in RETRY_MINUTES[:5]]
    assert harness.retries == [min(DOWNLOAD_RETRIES, harness.settings.max_retries)] + [0] * 5
    assert any(q["pause"] for q in harness.bus.of("queue")) and harness.bus.of("queue")[-1]["pause"] is None


@pytest.mark.parametrize("n", [1, 5])
def test_gives_up_after_a_day_of_ever_longer_waits(harness, clock, n):
    harness.fetch = down
    start = clock.now
    items = harness.run(works(n))
    assert statuses(items) == ["error"] * n
    assert "24 hours" in items[0].message
    assert clock.now - start == GIVE_UP_SECONDS
    assert clock.sleeps[:7] == [m * 60 for m in RETRY_MINUTES]
    assert set(clock.sleeps[7:-1]) <= {RETRY_MINUTES[-1] * 60}
    # Once down, a single request per wait, however long the queue.
    assert len(harness.fetched) == len(clock.sleeps) + (1 if n == 1 else 3)


def test_stories_added_one_by_one_all_survive(harness, clock):
    async def fetch(work, fmt):
        if len(harness.fetched) <= 6:
            raise AO3UnavailableError("down")
        return b"%PDF-"

    harness.fetch = fetch

    async def scenario():
        items = [i for n in range(1, 6) for i in harness.add(works(1, n))]
        await harness.finished(items)
        return items

    assert statuses(harness.play(scenario)) == ["done"] * 5
    assert harness.bus.logged("AO3 is answering again")


def test_the_day_starts_over_after_an_answer(harness, clock):
    async def fetch(work, fmt):
        n = len(harness.fetched)
        if n <= 5 or 9 <= n <= 11:  # two outages
            raise AO3UnavailableError("down")
        return b"%PDF-"

    harness.fetch = fetch
    assert statuses(harness.run(works(8))) == ["done"] * 8
    assert [s / 60 for s in clock.sleeps] == [5, 10, 20, 5]


def test_long_retry_after_stops_everything_at_once(harness, clock):
    async def fetch(work, fmt):
        if len(harness.fetched) == 1:
            raise AO3UnavailableError("429", retry_after=1500)
        return b"%PDF-"

    harness.fetch = fetch
    assert statuses(harness.run(works(4))) == ["done"] * 4
    assert clock.sleeps == [1500]


def test_one_story_ao3_chokes_on_does_not_hold_up_the_rest(harness, clock):
    async def fetch(work, fmt):
        if work.work_id == "1":
            raise AO3UnavailableError("500")
        return b"%PDF-"

    harness.fetch = fetch
    items = harness.run(works(5))
    assert statuses(items) == ["error"] + ["done"] * 4
    assert harness.fetched[:5] == ["1", "2", "3", "4", "5"]


def test_missing_stories_are_not_an_outage(harness, clock):
    async def fetch(work, fmt):
        raise AO3Error("not found")

    harness.fetch = fetch
    assert statuses(harness.run(works(6))) == ["error"] * 6
    assert clock.sleeps == []


@pytest.mark.parametrize("retry_after", [None, 1500])
def test_a_story_added_during_an_outage_is_tried_once(harness, retry_after):
    async def fetch(work, fmt):
        raise AO3UnavailableError("down", retry_after=retry_after)

    harness.fetch = fetch

    async def scenario():
        harness.add(works(4))
        await harness.until(lambda: harness.manager.snapshot()["pause"])
        before, until = len(harness.fetched), harness.manager._outage.next_try
        harness.add(works(1, 9))
        await asyncio.sleep(0.05)
        assert harness.fetched[before:] == ([] if retry_after else ["9"])
        assert harness.manager._outage.next_try == until  # the plan stands
        assert harness.manager.snapshot()["pause"]

    harness.play(scenario)


# ---------------------------------------------------------------- the queue


def hold(harness):
    """Make every fetch wait for the returned function to be called."""
    gate = asyncio.Event()

    async def fetch(work, fmt):
        await gate.wait()
        return b"%PDF-"

    harness.fetch = fetch
    return gate.set


def test_a_single_story_goes_before_the_rest_of_a_batch(harness):
    async def scenario():
        release = hold(harness)
        items = harness.add(works(3))
        await harness.until(lambda: harness.fetched)
        items += harness.add(works(1, 8)) + harness.add(works(1, 9))
        release()
        await harness.finished(items)

    harness.play(scenario)
    assert harness.fetched == ["1", "8", "9", "2", "3"]


def test_the_same_story_is_not_queued_twice(harness):
    async def scenario():
        release = hold(harness)
        items = harness.add(works(2))
        assert harness.add(works(2)) == []
        items += harness.add(works(3)) + harness.add(works(1), "html")
        assert [(i.work.work_id, i.batch.format) for i in items] == [
            ("1", "pdf"), ("2", "pdf"), ("3", "pdf"), ("1", "html"),
        ]
        release()
        await harness.finished(items)

    harness.play(scenario)


def test_removing_the_current_and_a_waiting_story(harness):
    async def scenario():
        release = hold(harness)
        items = harness.add(works(4))
        await harness.until(lambda: harness.fetched)
        harness.manager.remove([items[0], items[2]])
        harness.manager.remove([items[0], items[2]])  # a double click
        release()
        await harness.finished([items[1], items[3]])
        assert statuses([items[1], items[3]]) == ["done", "done"]
        assert [i["work_id"] for i in harness.manager.snapshot()["items"]] == ["2", "4"]
        assert harness.manager.snapshot()["run"] == {"total": 2, "done": 2, "skipped": 0, "error": 0}

    harness.play(scenario)
    assert harness.fetched == ["1", "2", "4"]
    assert [q["removed"] for q in harness.bus.of("queue") if q["removed"]] == [[1, 3]]


def test_removing_what_waits_during_an_outage_ends_the_pause(harness):
    harness.fetch = down

    async def scenario():
        items = harness.add(works(4))
        await harness.until(lambda: harness.manager.snapshot()["pause"])
        harness.manager.remove(items)
        await harness.until(lambda: not harness.manager.snapshot()["pause"])
        harness.fetch = None
        again = harness.add(works(1))
        await harness.finished(again)
        assert statuses(again) == ["done"]

    harness.play(scenario)


def test_failed_stories_can_be_retried(harness):
    async def broken(work, fmt):
        raise AO3Error("broken")

    async def scenario():
        harness.fetch = broken
        items = harness.add(works(3))
        await harness.finished(items)
        harness.fetch = None
        assert harness.manager.retry(items[:1]) == items[:1]
        assert harness.manager.retry(items[:1]) == []  # already on its way
        await harness.finished(items)
        assert statuses(items) == ["done", "error", "error"]
        # Adding it anew replaces the failed one.
        new = harness.add(works(1, 2))
        assert harness.manager.failed() == [items[2]]
        harness.manager.retry(harness.manager.failed())
        await harness.finished([*new, items[2]])
        assert harness.manager.failed() == [] and len(harness.manager.ended()) == 3
        harness.manager.remove(harness.manager.ended())
        assert harness.manager.snapshot()["items"] == []

    harness.play(scenario)
    assert len(list(harness.settings.downloads_dir.iterdir())) == 3  # clearing the list keeps the files


def test_the_browser_can_follow_along_from_events_alone(harness, clock):
    async def fetch(work, fmt):
        if len(harness.fetched) <= 4:
            raise AO3UnavailableError("down")
        if work.work_id == "3":
            raise AO3Error("broken")
        return b"%PDF-"

    harness.fetch = fetch

    async def scenario():
        items = harness.add(works(5))
        await harness.finished(items)
        harness.manager.remove(items[:1])
        await harness.until(lambda: harness.manager._current is None)
        await asyncio.sleep(0.01)
        return harness.manager.snapshot()

    snapshot = harness.play(scenario)
    seen = {}
    for event in harness.bus.of("queue"):
        for item_id in event["removed"]:
            seen.pop(item_id, None)
        seen.update((i["item_id"], i) for i in event["items"])
    assert list(seen.values()) == snapshot["items"]
    assert (event["run"], event["pause"]) == (snapshot["run"], snapshot["pause"])


def test_shutdown_says_what_was_lost(harness):
    async def scenario():
        hold(harness)
        harness.add(works(3))
        await harness.until(lambda: harness.fetched)

    harness.play(scenario)
    assert harness.bus.logged("Shutting down without having downloaded 3 stories")
