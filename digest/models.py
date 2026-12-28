from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "sources.json"
STATE_PATH = BASE_DIR / "state" / "seen.json"
FEED_HEALTH_PATH = BASE_DIR / "state" / "feed_health.json"
RUN_HISTORY_PATH = BASE_DIR / "state" / "run_history.json"
SOURCE_METRICS_PATH = BASE_DIR / "state" / "source_metrics.json"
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
    watch_files: tuple[str, ...] = ()
    quality_score: float = 0.0


class DigestItem(BaseModel):
    id: int = Field(description="Numeric ID of the selected article from the input list.")
    category: Literal["regional", "global"] = Field(
        description="'regional' for Middle East & Arab world news; 'global' for major world news."
    )
    importance_score: int = Field(
        default=5,
        ge=1,
        le=10,
        description=(
            "Editorial importance score from 1 to 10 based on real-world political, diplomatic, "
            "security, or economic consequence — NOT buzz or frequency across outlets."
        ),
    )
    story_type: Literal["new_development", "follow_up", "analysis", "background"] = Field(
        default="new_development",
        description=(
            "Editorial classification: 'new_development' (new event/decision/statement), "
            "'follow_up' (important new details or reactions to an ongoing story), "
            "'analysis' (substantive interpretation), or 'background' (contextual explainer — exclude from daily briefing)."
        ),
    )
    watch_file: str = Field(
        default="",
        description=(
            "Exact Arabic name from the configured watch_files list if this regional story belongs to one; "
            "empty string for global stories or regional stories outside those files."
        ),
    )
    tag_ar: str = Field(
        default="",
        description=(
            "Short 1-2 word Arabic topic tag for quick scanning "
            "(e.g. 'أمن', 'دبلوماسية', 'اقتصاد', 'طاقة', 'تكنولوجيا', 'مصر', 'غزة', 'دولي')."
        ),
    )
    summary_ar: str = Field(
        description=(
            "Concise, objective summary in clear Modern Standard Arabic (2-3 sentences max) "
            "based strictly on the provided title and snippet. Do not invent facts."
        )
    )
    why_it_matters_ar: str = Field(
        default="",
        description=(
            "ONLY for the single top story (matching top_story_id): 1 brief Arabic sentence "
            "explaining why it matters or its key impact, strictly grounded in the provided facts. "
            "Leave empty string for all other items."
        ),
    )
    related_ids: list[int] = Field(
        default_factory=list,
        description=(
            "Numeric IDs of OTHER candidate articles from DIFFERENT outlets covering the EXACT SAME "
            "specific event (not merely the same topic or country). Empty list if none."
        ),
    )
    source_additions_ar: list[str] = Field(
        default_factory=list,
        description=(
            "ONLY when related_ids is non-empty: up to 3 brief 1-line Arabic bullets explaining what "
            "each distinct outlet uniquely added (e.g. 'Reuters: أضافت تفاصيل عن...'), strictly grounded "
            "in the provided snippets. Leave empty if no merged sources."
        ),
    )


class NewsDigest(BaseModel):
    headline_ar: str = Field(
        description="A single concise Arabic sentence capturing the main theme of this briefing."
    )
    quick_take_ar: list[str] = Field(
        default_factory=list,
        description="Up to 3 ultra-brief Arabic bullet lines (max 12 words each) for a 15-second scan of the top developments.",
    )
    top_story_id: int | None = Field(
        default=None,
        description="Numeric ID of the single most important story among the selected items.",
    )
    items: list[DigestItem] = Field(
        description="Selected top stories, regional first, then global."
    )


class DigestReview(BaseModel):
    overall_score: int = Field(ge=1, le=10, description="Overall editorial quality score (1-10).")
    top_stories_coverage: int = Field(ge=1, le=10, description="1-10: Are the day's most important stories covered?")
    no_fluff: int = Field(ge=1, le=10, description="1-10: Is the briefing free of trivial or low-value stories?")
    ordering_logic: int = Field(ge=1, le=10, description="1-10: Is the ordering and Top Story choice logical?")
    summary_clarity: int = Field(ge=1, le=10, description="1-10: Is every Arabic summary self-contained and clear without clicking the article?")
    regional_balance: int = Field(ge=1, le=10, description="1-10: Is there good balance across Egypt, the Levant, the Gulf/Yemen, Iran, and global news?")
    global_relevance_ar: int = Field(ge=1, le=10, description="1-10: Are the selected global stories genuinely relevant to an Arab reader?")
    strengths_ar: list[str] = Field(default_factory=list, description="Up to 2 brief Arabic bullets on what worked well.")
    missed_stories_ar: list[str] = Field(
        default_factory=list,
        description="Up to 2 high-impact SKIPPED candidate stories that should have been included (empty list if none were missed).",
    )
    improvements_ar: list[str] = Field(default_factory=list, description="Up to 3 concise, actionable Arabic bullets on specific weaknesses or stories to improve.")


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
    feed_outcomes: dict[str, tuple[str, str, str]] = None  # type: ignore[assignment]
    source_fetch_stats: dict[str, dict[str, int]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.feed_outcomes is None:
            self.feed_outcomes = {}
        if self.source_fetch_stats is None:
            self.source_fetch_stats = {}
