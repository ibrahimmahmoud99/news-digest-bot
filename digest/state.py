from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from digest.models import CONFIG_PATH, ENV_PATH, STATE_PATH

log = logging.getLogger("news-digest-bot")


def load_dotenv_if_present() -> None:
    if not ENV_PATH.exists():
        return
    for raw_line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_seen(retention_days: int) -> dict[str, dict[str, str]]:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        log.warning("state/seen.json was invalid JSON; starting fresh.")
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    pruned: dict[str, dict[str, str]] = {}
    for key, raw in data.items():
        if isinstance(raw, str):
            ts_str, title, source = raw, "", ""
        elif isinstance(raw, dict):
            ts_str = str(raw.get("ts", ""))
            title = str(raw.get("title", ""))
            source = str(raw.get("source", ""))
        else:
            continue
        try:
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                entry: dict[str, str] = {"ts": dt.isoformat()}
                if title:
                    entry["title"] = title
                if source:
                    entry["source"] = source
                pruned[key] = entry
        except ValueError:
            continue
    return pruned


def get_recent_sent_titles(
    seen: dict[str, dict[str, str]],
    hours: int = 36,
    limit: int = 20,
) -> list[str]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    recent: list[tuple[datetime, str]] = []
    for entry in seen.values():
        if not isinstance(entry, dict):
            continue
        title = (entry.get("title") or "").strip()
        ts_str = entry.get("ts") or ""
        if not title or not ts_str:
            continue
        try:
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if dt >= cutoff:
            source = (entry.get("source") or "").strip()
            label = f"({source}) {title}" if source else title
            recent.append((dt, label))
    recent.sort(key=lambda item: item[0], reverse=True)
    return [label for _, label in recent[:limit]]


def save_seen(seen: dict[str, dict[str, str]]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(seen, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(STATE_PATH)


def clean_html(text: str) -> str:
    if not text:
        return ""
    stripped = re.sub(r"<[^>]+>", " ", text)
    unescaped = html.unescape(stripped)
    return re.sub(r"\s+", " ", unescaped).strip()


def normalize_title(title: str) -> str:
    lowered = title.lower().strip()
    lowered = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", lowered)
    return re.sub(r"\s+", " ", lowered).strip()


def title_key(title: str) -> str:
    return hashlib.sha256(normalize_title(title).encode("utf-8")).hexdigest()[:16]
