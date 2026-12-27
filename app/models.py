"""Pydantic models and in-memory queue structures."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field

Format = Literal["epub", "pdf", "mobi", "html", "azw3"]
# "keyword" is AO3's general work search (its search box): free text with operators.
SearchType = Literal["author", "tag", "keyword"]
# Doubles as a whitelist: only these values ever reach AO3 query params.
SortColumn = Literal["revised_at", "kudos_count", "hits", "bookmarks_count", "word_count"]


class Work(BaseModel):
    work_id: str = Field(pattern=r"^[0-9]{1,15}$")  # ends up in AO3 URLs and filenames
    title: str
    authors: list[str] = Field(default_factory=lambda: ["Anonymous"])
    word_count: int | None = None
    tags: list[str] = Field(default_factory=list)
    fandoms: list[str] = Field(default_factory=list)
    summary: str = ""
    series: str | None = None
    kudos: int | None = None
    hits: int | None = None
    bookmarks: int | None = None
    chapters: str | None = None  # e.g. "3/?" or "12/12"
    rating: str | None = None  # AO3 label, e.g. "Teen And Up Audiences"
    complete: bool | None = None  # derived from chapters; None = unknown


# Client-chosen job id: shared by searches and tag lookups (see searches.py).
SEARCH_ID_PATTERN = r"^[a-z0-9]{6,32}$"


class SearchRequest(BaseModel):
    query: str
    search_type: SearchType
    max_results: int = 100
    sort_by: SortColumn = "revised_at"
    complete_only: bool = False
    words_from: int | None = Field(default=None, ge=0)
    words_to: int | None = Field(default=None, ge=0)
    exclude_tags: list[str] = Field(default_factory=list)
    # Client-chosen id: the job's handle, and the tag echoed on its SSE events
    # (see events.current_search_id) — chosen up front so no early event is missed.
    search_id: str = Field(pattern=SEARCH_ID_PATTERN)


class TagHit(BaseModel):
    name: str
    type: str  # AO3 tag type: Fandom, Character, Relationship, Freeform
    uses: int  # AO3's taggings count (works and bookmarks using the tag)


class TagLookup(BaseModel):
    """Canonical tags matching a term, most used first (AO3's /tags/search)."""
    query: str
    total: int  # all matches on AO3; tags holds only the first page of them
    tags: list[TagHit]


class SearchResponse(BaseModel):
    works: list[Work]
    message: str | None = None
    truncated: bool = False
    # work_id -> formats already in the library, for the results table.
    downloaded: dict[str, list[str]] = Field(default_factory=dict)
    # A tag search stopped because AO3 has no works list for the tag (unknown,
    # or not a common tag yet). tag_lookup holds canonical tags matching it, for
    # the tag picker — None when AO3 didn't answer that lookup.
    tag_unavailable: bool = False
    tag_lookup: TagLookup | None = None


class TagSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    search_id: str = Field(pattern=SEARCH_ID_PATTERN)


class EnqueueRequest(BaseModel):
    works: list[Work]
    format: Format = "epub"
    category: str


class ItemStatus(str, Enum):
    queued = "queued"
    downloading = "downloading"
    done = "done"
    skipped = "skipped"
    error = "error"


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str | None
    role: str  # 'user' | 'admin'
    provider: str  # 'local' | 'oidc'
    subject: str | None
    created_at: str
    last_login_at: str | None
    cover_style: str = "hybrid"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True)
class Session:
    token_hash: str
    user_id: int
    csrf_token: str
    created_at: str
    expires_at: str
    last_used_at: str
    user_agent: str | None


@dataclass(frozen=True)
class OidcState:
    state: str
    nonce: str
    code_verifier: str
    redirect_uri: str
    next_path: str
    created_at: str


@dataclass(frozen=True)
class OidcConfig:
    enabled: bool
    client_id: str
    client_secret: str
    issuer: str
    scopes: str

    @property
    def usable(self) -> bool:
        return self.enabled and bool(self.client_id) and bool(self.issuer)


@dataclass(frozen=True)
class GrimmoryConfig:
    """How much Grimmory-specific metadata to embed in downloaded EPUBs."""

    enabled: bool
    genres: str  # 'tag_only' | 'fandoms' | 'extended'
    trim_subjects: bool
    map_rating: bool


@dataclass
class Batch:
    """The stories added by one press of the download button — often just one."""

    batch_id: str
    label: str  # the category: what was searched for
    format: str
    cover_style: str = "hybrid"
    user_id: int | None = None  # who added it, and may change it
    username: str | None = None
    total: int = 0


@dataclass(eq=False)  # compared by identity
class QueueItem:
    """One story in the download queue."""

    item_id: int  # also the order they were added in
    batch: Batch
    work: Work
    priority: bool = False  # goes before the rest of a big batch
    status: ItemStatus = ItemStatus.queued
    message: str = ""
    filename: str = ""
    category: str = ""  # where the library finds the file, see downloader.ROOT_CATEGORY
    size: int | None = None
    added_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    tried_at: datetime | None = None  # last time AO3 didn't answer for it
    ended_at: datetime | None = None
    # Scheduling while AO3 doesn't answer. Monotonic seconds; 0 = not set.
    tries: int = 0
    last_tried: float = 0.0
    not_before: float = 0.0
    give_up_at: float = 0.0

    @property
    def waiting(self) -> bool:
        return self.status is ItemStatus.queued

    @property
    def active(self) -> bool:
        return self.status in (ItemStatus.queued, ItemStatus.downloading)

    def to_dict(self, *, present: bool) -> dict:
        def iso(moment: datetime | None) -> str | None:
            return moment.isoformat() if moment else None

        return {
            "item_id": self.item_id,
            "batch_id": self.batch.batch_id,
            "batch_label": self.batch.label,
            "batch_total": self.batch.total,
            "user_id": self.batch.user_id,
            "username": self.batch.username,
            "priority": self.priority,
            "work_id": self.work.work_id,
            "title": self.work.title,
            "authors": self.work.authors,
            "format": self.batch.format,
            "status": self.status.value,
            "message": self.message,
            "category": self.category,
            "filename": self.filename,
            "size": self.size,
            "present": present,  # still in the downloads folder, not yet imported by Calibre
            "added_at": iso(self.added_at),
            "tried_at": iso(self.tried_at),
            "ended_at": iso(self.ended_at),
        }
