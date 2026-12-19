from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

import requests

import bot

DEFAULT_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
]

INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"
REQUEST_TIMEOUT_S = 60


def build_prompt_and_instruction(articles: list[bot.Article], config: dict) -> tuple[str, str]:
    max_regional = int(config.get("max_regional", 6))
    max_global = int(config.get("max_global", 4))
    regional_focus = config.get("regional_focus", "Middle East and the Arab world")

    system_instruction = (
        "You are a senior news editor creating a concise bilingual briefing.\n"
        f"Regional focus: {regional_focus}.\n"
        "Rules:\n"
        f"1. Select up to {max_regional} most important REGIONAL stories and up to {max_global} most important GLOBAL stories.\n"
        "   Prioritize regional stories with high political, diplomatic, security, or economic impact.\n"
        "2. Deduplicate: if multiple outlets cover the exact same event, pick only ONE (prefer the one with the richest snippet).\n"
        "3. Source diversity: avoid picking more than 2 stories from the same outlet unless necessary, and highlight significant Egypt & Levant developments alongside wider regional news.\n"
        "4. Skip minor opinion pieces, lifestyle, sports, or trivial fluff unless it is a major headline.\n"
        "5. Write each `summary_ar` in crisp, objective Modern Standard Arabic (2-3 sentences max).\n"
        "6. STRICT GROUNDING: Base every summary ONLY on the provided title and snippet. "
        "Never invent facts, quotes, numbers, or context not present in the input. "
        "If no snippet is provided (e.g. paywalled or headline-only), write a brief 1-sentence Arabic summary of the headline and add '(تفاصيل محدودة في الملخص المتاح)'.\n"
        "7. Order the returned items with all 'regional' items first, followed by 'global' items.\n"
        "8. Only reference numeric IDs that exist in the input list."
    )

    lines: list[str] = []
    for idx, art in enumerate(articles, start=1):
        ts = art.published.strftime("%Y-%m-%d %H:%M UTC")
        block = f"[{idx}] ({art.source} | {ts}) {art.title}"
        if art.snippet:
            block += f"\n    Snippet: {art.snippet}"
        lines.append(block)

    prompt = (
        "Here are the newly published candidate articles from the last cycle. "
        "Select and summarize the most important ones according to your instructions:\n\n"
        + "\n\n".join(lines)
    )
    return system_instruction, prompt


def extract_output_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
        return payload["output_text"]

    steps = payload.get("steps") or []
    texts: list[str] = []
    for step in reversed(steps):
        if step.get("type") != "model_output":
            if texts:
                break
            continue
        for item in step.get("content") or []:
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
        if texts:
            break
    return "".join(reversed(texts)).strip()


def run_model(
    api_key: str,
    model: str,
    system_instruction: str,
    prompt: str,
    articles: list[bot.Article],
) -> dict[str, Any]:
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        "system_instruction": system_instruction,
        "input": prompt,
        "store": False,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": bot.NewsDigest.model_json_schema(),
        },
    }

    t0 = time.monotonic()
    try:
        resp = requests.post(
            INTERACTIONS_URL,
            headers=headers,
            json=body,
            timeout=REQUEST_TIMEOUT_S,
        )
        elapsed = time.monotonic() - t0
    except requests.RequestException as exc:
        return {
            "model": model,
            "status": f"ERR ({type(exc).__name__})",
            "elapsed_s": round(time.monotonic() - t0, 2),
            "error": str(exc)[:300],
        }

    if not resp.ok:
        return {
            "model": model,
            "status": f"HTTP {resp.status_code}",
            "elapsed_s": round(elapsed, 2),
            "error": resp.text[:300],
        }

    try:
        data = resp.json()
        raw_text = extract_output_text(data)
        if not raw_text:
            raise ValueError("Empty model output text")
        digest = bot.NewsDigest.model_validate_json(raw_text)
    except Exception as exc:
        return {
            "model": model,
            "status": "PARSE_ERR",
            "elapsed_s": round(elapsed, 2),
            "error": str(exc)[:300],
        }

    valid_items = [i for i in digest.items if 1 <= i.id <= len(articles)]
    invalid_ids = [i.id for i in digest.items if not (1 <= i.id <= len(articles))]
    unique_ids = {i.id for i in valid_items}
    reg_count = sum(1 for i in valid_items if i.category == "regional")
    glob_count = sum(1 for i in valid_items if i.category == "global")
    sources = [articles[i.id - 1].source for i in valid_items]
    unique_sources = len(set(sources))
    usage = data.get("usage") or {}

    return {
        "model": model,
        "status": "200 OK",
        "elapsed_s": round(elapsed, 2),
        "regional": reg_count,
        "global": glob_count,
        "total": len(valid_items),
        "unique_ids": len(unique_ids),
        "invalid_ids": invalid_ids,
        "unique_sources": unique_sources,
        "input_tokens": usage.get("total_input_tokens") or usage.get("input_tokens"),
        "output_tokens": usage.get("total_output_tokens") or usage.get("output_tokens"),
        "digest": digest,
    }


def main() -> int:
    bot.load_dotenv_if_present()
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set.")

    config = bot.load_config()
    seen = bot.load_seen(int(config.get("seen_retention_days", 7)))
    models_env = os.environ.get("BENCHMARK_MODELS", "").strip()
    models = [m.strip() for m in models_env.split(",") if m.strip()] if models_env else DEFAULT_MODELS

    articles, fetch_stats = bot.fetch_articles(config, seen)
    print(
        f"Snapshot: {len(articles)} unique unseen candidate articles "
        f"({fetch_stats.ok_feeds}/{fetch_stats.total_feeds} feeds OK, {fetch_stats.elapsed_s:.1f}s)"
    )
    if not articles:
        print("No articles available to benchmark.")
        return 0

    system_instruction, prompt = build_prompt_and_instruction(articles, config)
    print(f"Prompt size: {len(system_instruction) + len(prompt)} chars (shared identically across all models)")
    print(f"Models: {', '.join(models)}\n")

    results = []
    for model in models:
        print(f">>> Testing {model} (no retries, timeout={REQUEST_TIMEOUT_S}s)...", flush=True)
        res = run_model(api_key, model, system_instruction, prompt, articles)
        results.append(res)
        print(f"    -> {res['status']} in {res['elapsed_s']}s", flush=True)

    print("\n================ COMPARISON TABLE ================")
    print(
        f"{'Model':<24} | {'Status':<10} | {'Time':>7} | {'Reg':>3} | {'Glb':>3} | {'Src':>3} | {'Invalid':>7} | {'In/Out tok'}"
    )
    print("-" * 92)
    for res in results:
        if res["status"] == "200 OK":
            tok = f"{res['input_tokens'] or '?'}/{res['output_tokens'] or '?'}"
            print(
                f"{res['model']:<24} | {res['status']:<10} | {res['elapsed_s']:>6.2f}s | "
                f"{res['regional']:>3} | {res['global']:>3} | {res['unique_sources']:>3} | "
                f"{len(res['invalid_ids']):>7} | {tok}"
            )
        else:
            print(f"{res['model']:<24} | {res['status']:<10} | {res['elapsed_s']:>6.2f}s | error: {res.get('error', '')}")

    for res in results:
        if res["status"] != "200 OK":
            continue
        digest: bot.NewsDigest = res["digest"]
        print(f"\n================ OUTPUT: {res['model']} ({res['elapsed_s']}s) ================")
        print(f"Headline: {digest.headline_ar}")
        for idx, item in enumerate(digest.items, start=1):
            if not (1 <= item.id <= len(articles)):
                print(f"  {idx}. [INVALID ID {item.id}]")
                continue
            art = articles[item.id - 1]
            tag = "REG" if item.category == "regional" else "GLB"
            print(f"\n  {idx}. [{tag}] ({art.source}) {art.title}")
            print(f"     {item.summary_ar}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
