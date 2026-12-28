from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "sources.json"
STATE_PATH = BASE_DIR / "state" / "seen.json"
ENV_PATH = BASE_DIR / ".env"


class TransientGeminiError(RuntimeError):
    """Raised when all Gemini/Gemma models fail with transient errors (503, 429, timeout, etc.)."""


@dataclass
class Article:
    key: str
    title: str
    source: str
    link: str
    snippet: str
    published: datetime
    is_direct_link: bool
    regional_hint: bool = False


@dataclass
class FetchResult:
    source_name: str
    infer_source: bool
    feed_url: str
    is_gnews: bool
    entries: list
    error: str | None = None


@dataclass
class FetchStats:
    total_feeds: int
    ok_feeds: int
    failed_feeds: list[str]
    empty_feeds: list[str]
    elapsed_s: float


class DigestItem(BaseModel):
    id: int = Field(description="Numeric ID of the selected article from the input list.")
    category: Literal["regional", "global"] = Field(
        description="'regional' for Middle East & Arab world news; 'global' for major world news."
    )
    summary_ar: str = Field(
        description=(
            "Concise, objective summary in clear Modern Standard Arabic (2-3 sentences max) "
            "based strictly on the provided title and snippet. Do not invent facts."
        )
    )


class NewsDigest(BaseModel):
    headline_ar: str = Field(
        description="A single concise Arabic sentence capturing the main theme of this briefing."
    )
    items: list[DigestItem] = Field(
        description="Selected top stories, regional first, then global."
    )
