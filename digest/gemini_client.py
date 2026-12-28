from __future__ import annotations

import logging
import os
import time

import requests

from digest.models import Article, DigestReview, NewsDigest, TransientGeminiError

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

    watch_files_cfg = [
        wf for wf in config.get("watch_files", [])
        if isinstance(wf, dict) and str(wf.get("name", "")).strip()
    ]
    watch_rules = ""
    if watch_files_cfg:
        wf_lines = "\n".join(
            f"   - \"{wf['name']}\" (up to {int(wf.get('max', 3))} stories)"
            for wf in watch_files_cfg
        )
        watch_rules = (
            "Regional Watch Files (ملفات المتابعة — prioritize these dossiers and respect each file's max):\n"
            f"{wf_lines}\n"
            "   For each selected regional story that fits a watch file, set `watch_file` to its EXACT Arabic name above. "
            "Respect each file's topical scope strictly (e.g. for 'مصر: سياسة واقتصاد', include ONLY Egyptian political, diplomatic, security, or economic news — skip social, entertainment, or condolence items). "
            "Do NOT force-fill a watch file if there are no important stories for it. "
            "Leave `watch_file` empty for global stories or regional stories outside these files.\n"
        )

    system_instruction = (
        "You are a senior news editor creating a concise bilingual briefing.\n"
        f"Regional focus: {regional_focus}.\n"
        f"{watch_rules}"
        "Rules:\n"
        f"1. Select up to {max_regional} most important REGIONAL stories (or up to the watch_files limits when active) and up to {max_global} most important GLOBAL stories (prioritize global stories with clear economic, energy, tech, or geopolitical relevance for an Arab reader).\n"
        "2. NEWS SCORING (IMPORTANCE OVER BUZZ): Assign each selected item an `importance_score` (1-10) based strictly on real-world political, diplomatic, security, or economic consequence — NOT buzz, recency, or how many outlets repeated it. "
        "A high-impact exclusive or substantive policy report from ONE strong outlet MUST outrank a low-impact viral story covered by 5 outlets.\n"
        "3. STRICT SAME-EVENT MERGING: If multiple candidate articles from DIFFERENT outlets report the EXACT SAME specific event (same actors + same specific meeting/incident/decision + same timeframe), merge them into ONE item:\n"
        "   - Use the richest article as `id` and list the other candidate IDs from DIFFERENT outlets covering that exact event in `related_ids`.\n"
        "   - Write a unified `summary_ar`. Fill `source_additions_ar` with at most 2 short 1-line Arabic bullets ONLY when another outlet adds a genuinely NEW fact, figure, or angle NOT already in `summary_ar` (leave `source_additions_ar` empty if outlets repeat the same facts). ONLY mention outlet names that match the EXACT outlet names of the IDs in `related_ids`.\n"
        "   - CRITICAL: NEVER merge two articles merely because they share keywords, countries, or a general topic. Only merge when they clearly report the exact same specific event.\n"
        "4. NEWS TYPE CLASSIFICATION (`story_type`): Classify every selected item accurately:\n"
        "   - `new_development`: A genuinely new event, decision, official statement, or breaking incident.\n"
        "   - `follow_up`: Important new details, official reactions, or a meaningful new phase of an ongoing story (keep if it adds real new facts beyond recent briefings).\n"
        "   - `analysis`: Substantive interpretation or deep reading — include ONLY if it adds distinct value and does NOT merely repeat an already-covered announcement.\n"
        "   - `background`: Contextual explainers ('What we know', recaps, history) — DO NOT select background articles for the daily briefing.\n"
        "5. STRICT SOURCE DIVERSITY: NEVER pick more than 2 primary stories (`id`) from the same outlet across the entire briefing. "
        "Inside the regional watch files, actively mix international outlets/wires (Reuters, AP News, AFP, BBC, The Guardian, WSJ, Washington Post, Financial Times, France 24, DW) "
        "with regional outlets rather than relying only on Middle East Eye or Al Jazeera.\n"
        "6. Skip minor opinion pieces, lifestyle, sports, or trivial fluff unless it is a major headline.\n"
        "7. Write each `summary_ar` in crisp, objective Modern Standard Arabic (2-3 sentences max) and assign a short 1-2 word Arabic `tag_ar` (e.g. 'أمن', 'دبلوماسية', 'اقتصاد', 'طاقة', 'تكنولوجيا', 'مصر', 'غزة', 'دولي').\n"
        "8. Identify the single highest-impact story via `top_story_id` and provide a 1-sentence `why_it_matters_ar` ONLY for that item (leave `why_it_matters_ar` empty for all other items). Also write 3 ultra-brief bullets in `quick_take_ar` for a 15-second scan.\n"
        "9. STRICT GROUNDING: Base every summary, bullet, `source_additions_ar`, and `why_it_matters_ar` ONLY on the provided titles and snippets. "
        "Never invent facts, quotes, numbers, or context not present in the input. "
        "If no snippet is provided (e.g. paywalled or headline-only), write a brief 1-sentence Arabic summary of the headline and add '(تفاصيل محدودة في الملخص المتاح)'.\n"
        "10. Order the returned items with all 'regional' items first (grouped by watch_file order, highest `importance_score` first), followed by 'global' items.\n"
        "11. Only reference numeric IDs that exist in the input list."
    )

    lines: list[str] = []
    for idx, art in enumerate(articles, start=1):
        ts = art.published.strftime("%Y-%m-%d %H:%M UTC")
        score_meta = f" | Score: {int(round(art.quality_score))}" if art.quality_score > 0 else ""
        wf_meta = f" | Watch: {', '.join(art.watch_files)}" if art.watch_files else ""
        block = f"[{idx}] ({art.source} | {ts}{score_meta}{wf_meta}) {art.title}"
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


def review_digest_with_ai(
    digest_text: str,
    config: dict,
    *,
    articles: list[Article] | None = None,
    selected_ids: set[int] | None = None,
) -> tuple[DigestReview, str, float] | None:
    """Independent, non-blocking AI editorial critic evaluating the final briefing against available candidates and stats."""
    if not config.get("ai_editorial_review", True):
        return None
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not api_key or not digest_text.strip():
        return None

    raw_models = [
        config.get("model", "gemini-3.5-flash-lite"),
        *config.get("fallback_models", ["gemini-3.6-flash"]),
    ]
    models_to_try = list(dict.fromkeys(m for m in raw_models if m))[:2]
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    response_format = {
        "type": "text",
        "mime_type": "application/json",
        "schema": DigestReview.model_json_schema(),
    }
    system_instruction = (
        "You are an independent senior Arabic newsroom editor auditing a daily Telegram news briefing.\n"
        "You are given THREE inputs: (1) the final sent briefing, (2) the candidate pool showing [SELECTED] vs [SKIPPED] stories, "
        "and (3) regional/watch-file and source distribution statistics.\n"
        "Be honest, evidence-based, and strict — do NOT flatter the briefing. Compare what was sent against what was SKIPPED.\n"
        "Evaluate it on 6 criteria (1-10 each):\n"
        "1. top_stories_coverage: Did we cover the day's most consequential events from the candidate pool, or did we miss major SKIPPED stories?\n"
        "2. no_fluff: Are trivial, social, or low-value stories avoided?\n"
        "3. ordering_logic: Is the Top Story choice and ordering logical?\n"
        "4. summary_clarity: Is every Arabic summary clear and self-contained without opening the article?\n"
        "5. regional_balance: Given what was available in the candidate pool, is there healthy balance across Egypt, the Levant, the Gulf/Yemen, Iran, and global news?\n"
        "6. global_relevance_ar: Are the global stories genuinely relevant or impactful for an Arab reader?\n"
        "List up to 2 high-impact SKIPPED stories in `missed_stories_ar` if any major story was missed, plus up to 2 strengths and up to 3 concrete improvements."
    )

    sel_set = selected_ids or set()
    stats_block = ""
    candidates_block = ""
    if articles:
        reg_avail = sum(1 for a in articles if a.regional_hint)
        glob_avail = len(articles) - reg_avail
        wf_avail: dict[str, int] = {}
        wf_sel: dict[str, int] = {}
        src_avail: dict[str, int] = {}
        src_sel: dict[str, int] = {}
        for idx, art in enumerate(articles, start=1):
            is_sel = idx in sel_set
            src_avail[art.source] = src_avail.get(art.source, 0) + 1
            if is_sel:
                src_sel[art.source] = src_sel.get(art.source, 0) + 1
            for wf in art.watch_files:
                wf_avail[wf] = wf_avail.get(wf, 0) + 1
                if is_sel:
                    wf_sel[wf] = wf_sel.get(wf, 0) + 1

        wf_summary = ", ".join(f"{k}: {wf_sel.get(k, 0)}/{v}" for k, v in wf_avail.items()) or "none"
        src_summary = ", ".join(
            f"{s}: {src_sel.get(s, 0)}/{c}"
            for s, c in sorted(src_avail.items(), key=lambda kv: (src_sel.get(kv[0], 0), kv[1]), reverse=True)[:14]
        )
        stats_block = (
            "=== INPUT 3: SOURCE & REGIONAL STATS (selected/available) ===\n"
            f"Pool: {len(articles)} total ({reg_avail} regional, {glob_avail} global), {len(sel_set)} selected/merged.\n"
            f"Watch files (selected/available): {wf_summary}\n"
            f"Top sources (selected/available): {src_summary}\n\n"
        )

        # Show top 80 candidates by quality_score (compact 1-line format) so the critic can spot missed high-impact stories.
        ranked_cands = sorted(
            enumerate(articles, start=1),
            key=lambda pair: (pair[0] in sel_set, pair[1].quality_score),
            reverse=True,
        )[:80]
        cand_lines = []
        for idx, art in ranked_cands:
            flag = "SELECTED" if idx in sel_set else "SKIPPED"
            wf_tag = f" | WF: {', '.join(art.watch_files)}" if art.watch_files else ""
            cand_lines.append(
                f"[{idx}] [{flag}] ({art.source} | Score:{int(round(art.quality_score))}{wf_tag}) {art.title}"
            )
        candidates_block = "=== INPUT 2: CANDIDATE POOL (top 80) ===\n" + "\n".join(cand_lines) + "\n\n"

    audit_input = (
        "=== INPUT 1: FINAL SENT BRIEFING ===\n"
        f"{digest_text[:12000]}\n\n"
        f"{candidates_block}"
        f"{stats_block}"
        "Audit the briefing honestly based on all three inputs."
    )

    for model in models_to_try:
        t0 = time.monotonic()
        body = {
            "model": model,
            "system_instruction": system_instruction,
            "input": audit_input,
            "store": False,
            "response_format": response_format,
        }
        try:
            resp = requests.post(INTERACTIONS_URL, headers=headers, json=body, timeout=30)
            elapsed = time.monotonic() - t0
            if not resp.ok:
                log.warning("AI editorial review HTTP %d on %s (non-fatal).", resp.status_code, model)
                continue
            raw_text = _extract_gemini_output_text(resp.json())
            if not raw_text:
                continue
            review = DigestReview.model_validate_json(raw_text)
            log.info("AI editorial review completed via %s in %.1fs (overall=%d/10).", model, elapsed, review.overall_score)
            return review, model, elapsed
        except Exception as exc:
            log.warning("AI editorial review failed on %s (non-fatal): %s", model, exc)
            continue
    return None
