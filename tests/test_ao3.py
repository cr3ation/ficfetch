"""AO3Client and scraper against a scripted AO3."""
import asyncio
import dataclasses

import httpx
import pytest

from app import scraper
from app.ao3_client import AO3Client, AO3Error, AO3UnavailableError
from app.models import SearchRequest, Work
from app.utils import ebook_problem, sanitize_filename

from .conftest import RecordingBus, make_epub


def client_for(settings, handler):
    client = AO3Client(settings, RecordingBus())
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return client


def test_timeout_is_named(settings, clock):
    def handler(request):
        raise httpx.ReadTimeout("")

    with pytest.raises(AO3UnavailableError, match="ReadTimeout"):
        asyncio.run(client_for(settings, handler).get("https://x/", retries=1))


def test_long_retry_after_fails_fast_then_blocks_everyone(settings, clock):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "1500"}) if len(calls) == 1 else httpx.Response(200)

    client = client_for(settings, handler)

    async def go():
        with pytest.raises(AO3UnavailableError) as first:
            await client.get("https://x/")
        assert first.value.retry_after == 1500
        with pytest.raises(AO3UnavailableError, match="slow down"):
            await client.get("https://x/")
        assert len(calls) == 1  # the second never reached AO3
        clock.now += 1501
        assert (await client.get("https://x/")).status_code == 200

    asyncio.run(go())
    assert sum(clock.sleeps) == 0


@pytest.mark.parametrize("status", [429, 503])
def test_no_single_wait_is_longer_than_two_minutes(settings, clock, status):
    settings = dataclasses.replace(settings, backoff_cap=600)
    with pytest.raises(AO3UnavailableError):
        asyncio.run(client_for(settings, lambda r: httpx.Response(status)).get("https://x/"))
    assert max(clock.sleeps) <= 125


def listing(page):
    blurbs = "".join(
        f'<li id="work_{page * 100 + i}" class="work blurb group"><h4 class="heading"><a href="/works/1">T</a></h4></li>'
        for i in range(20)
    )
    return blurbs + '<ol class="pagination"><li class="next"><a href="#">n</a></li></ol>'


@pytest.mark.parametrize("fails_at", [1, 5])
def test_search_keeps_what_it_found(settings, clock, fails_at):
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(503) if page == fails_at else httpx.Response(200, text=listing(page))

    client = client_for(settings, handler)
    req = SearchRequest(query="someone", search_type="author", search_id="abcdef1")
    search = scraper.search(client, settings, client._bus, req, 200)
    if fails_at == 1:
        with pytest.raises(AO3Error):
            asyncio.run(search)
    else:
        result = asyncio.run(search)
        assert len(result.works) == 80 and "page 5" in result.message


PAGE = '<li class="download"><ul><li><a href="/downloads/5/real.epub?v=1">EPUB</a></li></ul></li>'


@pytest.mark.parametrize("second_is_good", [True, False])
def test_damaged_download_gets_a_second_chance(settings, clock, second_is_good):
    good = make_epub()

    def handler(request):
        if request.url.path == "/works/5":
            return httpx.Response(200, text=PAGE)
        body = good if second_is_good and "real" in request.url.path else good[:200]
        return httpx.Response(200, content=body, headers={"content-type": "application/epub+zip"})

    download = scraper.download_work(client_for(settings, handler), settings, Work(work_id="5", title="t"), "epub")
    if second_is_good:
        assert asyncio.run(download) == good
    else:
        with pytest.raises(AO3Error, match="damaged EPUB"):
            asyncio.run(download)


def test_ebook_problem():
    palm = b"\0" * 60 + b"BOOKMOBI" + b"\0" * 100
    for data, fmt in [(make_epub(), "epub"), (b"%PDF-1.7", "pdf"), (palm, "mobi"), (palm, "azw3"),
                      (b"<!DOCTYPE html>\n<HTML>", "html")]:
        assert ebook_problem(data, fmt) is None, fmt
        assert ebook_problem(b"", fmt) and ebook_problem(b"junk", fmt), fmt
    flipped = bytearray(make_epub(b"x" * 500))
    flipped[flipped.index(b"x" * 500) + 10] ^= 1  # right length, wrong content
    assert "damaged" in ebook_problem(bytes(flipped), "epub")


def test_ordinary_filenames_are_unchanged():
    assert sanitize_filename("A/B: C? - Someone") == "A_B_ C_ - Someone"
    assert sanitize_filename("x" * 200) == "x" * 150
    assert len(sanitize_filename("魔" * 150).encode()) <= 225
