from __future__ import annotations

import logging
import os
import time

import requests

from digest.models import Article, NewsDigest, TransientGeminiError

log = logging.getLogger("news-digest-bot")

INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"
GEMINI_TIMEOUT_S = 45


def _extract_gemini_output_text(payload: dict) -> str:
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


def summarize_with_gemini(
    articles: list[Article],
    config: dict,
    recent_sent_titles: list[str] | None = None,
) -> tuple[NewsDigest, str, float]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY environment variable is not set.")

    max_regional = int(config.get("max_regional", 6))
    max_global = int(config.get("max_global", 4))
    regional_focus = config.get("regional_focus", "Middle East and the Arab world")

    raw_models = [
        config.get("model", "gemini-3.5-flash-lite"),
        *config.get("fallback_models", ["gemini-4-hydrogen", "gemini-3.1-flash-lite"]),
    ]
    models_to_try = list(dict.fromkeys(m for m in raw_models if m))
    timeout_s = int(config.get("gemini_timeout_s", GEMINI_TIMEOUT_S))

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

    recent_block = ""
    if recent_sent_titles:
        recent_lines = "\n".join(f"- {t}" for t in recent_sent_titles)
        recent_block = (
            "Already sent in recent briefings (SKIP these same events even if another outlet rewrote "
            "the headline, UNLESS there is a major new development):\n"
            f"{recent_lines}\n\n"
        )

    prompt = (
        recent_block
        + "Here are the newly published candidate articles from the last cycle. "
        "Select and summarize the most important ones according to your instructions:\n\n"
        + "\n\n".join(lines)
    )

    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    response_format = {
        "type": "text",
        "mime_type": "application/json",
        "schema": NewsDigest.model_json_schema(),
    }
    last_exc: Exception | None = None

    # Bounded retry plan: try every model once per round, with progressive pauses between rounds.
    # A hard total budget guarantees the whole step can never hang for minutes.
    rounds = max(1, int(config.get("gemini_rounds", 3)))
    raw_delays = config.get("gemini_round_delays_s")
    if isinstance(raw_delays, list) and raw_delays:
        round_delays = [float(d) for d in raw_delays]
    else:
        round_delays = [float(config.get("gemini_round_delay_s", 20))]
    total_budget_s = float(config.get("gemini_total_budget_s", 360))
    attempts = [(rnd, model) for rnd in range(1, rounds + 1) for model in models_to_try]
    t_all = time.monotonic()

    # Call the Interactions REST endpoint directly so there are NO hidden SDK retries.
    for i, (rnd, model) in enumerate(attempts):
        if rnd > 1 and model == models_to_try[0]:
            delay_s = round_delays[min(rnd - 2, len(round_delays) - 1)]
            log.warning(
                "All %d models failed in round %d. Waiting %.0fs before round %d/%d...",
                len(models_to_try), rnd - 1, delay_s, rnd, rounds,
            )
            time.sleep(delay_s)

        remaining = total_budget_s - (time.monotonic() - t_all)
        if remaining < 5:
            log.error("Gemini total budget of %.0fs exhausted; stopping retries.", total_budget_s)
            break
        attempt_timeout = min(timeout_s, remaining)
        has_next = i + 1 < len(attempts)

        log.info(
            "Calling Gemini model: %s (round %d/%d, model %d/%d, timeout=%.0fs, no hidden retries)",
            model, rnd, rounds, models_to_try.index(model) + 1, len(models_to_try), attempt_timeout,
        )
        t_model = time.monotonic()
        body = {
            "model": model,
            "system_instruction": system_instruction,
            "input": prompt,
            "store": False,
            "response_format": response_format,
        }

        try:
            resp = requests.post(
                INTERACTIONS_URL,
                headers=headers,
                json=body,
                timeout=attempt_timeout,
            )
            elapsed = time.monotonic() - t_model
        except requests.RequestException as exc:
            elapsed = time.monotonic() - t_model
            last_exc = TransientGeminiError(f"Gemini model {model} request failed after {elapsed:.1f}s: {exc}")
            if has_next:
                log.warning("Model %s failed (%s) after %.1fs. Moving on in 1.5s...", model, type(exc).__name__, elapsed)
                time.sleep(1.5)
                continue
            raise last_exc from exc

        if not resp.ok:
            retryable = resp.status_code in {408, 429, 500, 502, 503, 504}
            err_cls = TransientGeminiError if retryable else RuntimeError
            last_exc = err_cls(f"Gemini model {model} HTTP {resp.status_code} after {elapsed:.1f}s: {resp.text[:300]}")
            if has_next and retryable:
                log.warning("Model %s returned HTTP %d after %.1fs. Moving on in 1.5s...", model, resp.status_code, elapsed)
                time.sleep(1.5)
                continue
            raise last_exc

        raw_text = _extract_gemini_output_text(resp.json())
        if not raw_text:
            last_exc = TransientGeminiError(f"Gemini model {model} returned an empty response after {elapsed:.1f}s.")
            if has_next:
                log.warning("Model %s returned empty output after %.1fs. Moving on in 1.5s...", model, elapsed)
                time.sleep(1.5)
                continue
            raise last_exc

        digest = NewsDigest.model_validate_json(raw_text)
        log.info("Model %s succeeded (HTTP %d) in %.1fs (round %d).", model, resp.status_code, elapsed, rnd)
        return digest, model, elapsed

    assert last_exc is not None
    raise last_exc
