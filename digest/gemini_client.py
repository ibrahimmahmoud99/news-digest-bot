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

    max_deep_reads = int(config.get("max_deep_reads", 6))
    max_regional = int(config.get("max_regional", 4))
    max_global = int(config.get("max_global", 2))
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
            "Regional Watch Files (ملفات المتابعة — apply to secondary regional news items and respect each file's scope):\n"
            f"{wf_lines}\n"
            "   For each selected `regional` item that fits a watch file, set `watch_file` to its EXACT Arabic name above. "
            "Respect each file's topical scope strictly (e.g. for 'مصر: سياسة واقتصاد', include ONLY Egyptian political, diplomatic, security, or economic news — skip social, entertainment, or condolence items). "
            "Do NOT force-fill a watch file if there are no important stories for it. "
            "Leave `watch_file` empty for `deep_read` and `global` items.\n"
        )

    system_instruction = (
        "You are a senior Arabic newsroom & magazine editor creating a high-signal bilingual briefing.\n"
        "EDITORIAL MISSION (READ CAREFULLY): Breaking news is SECONDARY. Your PRIMARY mission is surfacing the best "
        "investigative reports, long-form journalism, magazine features, and flagship columnist/opinion articles from top newspapers and magazines.\n"
        f"Regional focus: {regional_focus}.\n"
        f"{watch_rules}"
        "Rules:\n"
        f"1. PRIMARY SELECTION (`category='deep_read'`): Select up to {max_deep_reads} highest-value long-form reports, "
        "investigative pieces, magazine essays, and major columnist/opinion articles (look for `Kind: LONGFORM`, `Kind: OPINION`, "
        "named senior journalists/columnists, and substantive reporting from NYT, FT, The Economist, Foreign Affairs, Foreign Policy, "
        "The Atlantic, The Guardian, Washington Post, WSJ, Project Syndicate, Al-Monitor, Mada Masr, Haaretz, etc.). "
        "Balance Middle East/Arab-world deep reads with high-relevance global geopolitics/economy essays.\n"
        f"2. SECONDARY SELECTION (concise breaking/daily news): Select up to {max_regional} most consequential `regional` news stories "
        f"and up to {max_global} most consequential `global` news stories (economic, energy, tech, or geopolitical relevance for an Arab reader). "
        "Be very selective with breaking news — skip routine wire updates and minor incremental statements.\n"
        "3. EDITORIAL SCORING (DEPTH & CONSEQUENCE OVER BUZZ): Assign each selected item an `importance_score` (1-10) based on "
        "investigative/analytical depth or real-world political, diplomatic, security, or economic consequence — NOT buzz or outlet count. "
        "A major exclusive investigation or flagship columnist essay from ONE strong outlet MUST outrank a routine breaking story covered by 5 wires.\n"
        "4. STRICT SAME-EVENT MERGING: If multiple candidate articles from DIFFERENT outlets report the EXACT SAME specific event, merge them into ONE item:\n"
        "   - Use the richest article as `id` and list the other candidate IDs from DIFFERENT outlets covering that exact event in `related_ids`.\n"
        "   - Write a unified `summary_ar`. Fill `source_additions_ar` with at most 2 short 1-line Arabic bullets ONLY when another outlet adds a genuinely NEW fact, figure, or angle NOT already in `summary_ar`. ONLY mention outlet names that match the EXACT outlet names of the IDs in `related_ids`.\n"
        "   - CRITICAL: NEVER merge two different opinion columns, magazine essays, or investigative reports merely because they share a country or topic.\n"
        "5. NEWS TYPE CLASSIFICATION (`story_type`): Classify every selected item accurately:\n"
        "   - `new_development`: A genuinely new high-consequence event, decision, official statement, or breaking incident (Message 1: `regional` / `global`).\n"
        "   - `follow_up`: Important new details, official reactions, or a meaningful new phase of an ongoing story (Message 1: `regional` / `global`).\n"
        "   - `investigation`: Original investigative journalism based on months of work, exclusive access, or significant new evidence (e.g. 'Times Investigation', major exposés). "
        "These are HIGH VALUE (route to Message 2: `deep_read`). NEVER classify a major investigation as `background` just because it is long or not 'breaking today'.\n"
        "   - `deep_analysis`: Long-form field reporting, Long Read / Big Read, magazine feature, or substantive strategic analysis that goes beyond daily news (route to Message 2: `deep_read`).\n"
        "   - `column_opinion`: Major columnist piece, signed op-ed, or strategic commentary by a named writer (route to Message 2: `deep_read`).\n"
        "   - `background`: Generic explainers, timelines, 'What we know', recaps — DO NOT select.\n"
        "   Priority: A strong `investigation` from NYT / Reuters / WaPo / FT / Guardian can outrank several routine `new_development` items if it reveals consequential new facts about power, weapons, money, or strategy in the region.\n"
        "6. STRICT SOURCE DIVERSITY: NEVER pick more than 2 primary items (`id`) from the same outlet across the entire briefing. "
        "Actively mix major international newspapers/magazines (NYT, FT, Economist, Foreign Affairs, Foreign Policy, The Atlantic, Guardian, WaPo, WSJ, Project Syndicate) with strong regional outlets.\n"
        "7. Skip trivial lifestyle, entertainment, sports, or minor fluff.\n"
        "8. Write each `summary_ar` in crisp, objective Modern Standard Arabic (2-3 sentences max; for `column_opinion`, attribute the argument clearly to the writer/article, e.g. 'يرى الكاتب أن...') and assign a short 1-2 word Arabic `tag_ar` (e.g. 'تحقيق', 'رأي', 'أمن', 'دبلوماسية', 'اقتصاد', 'طاقة', 'مصر', 'سوريا', 'غزة', 'إيران', 'دولي').\n"
        "9. Identify the single highest-value piece (can be a flagship investigation, major essay, or top development) via `top_story_id` and provide a 1-sentence `why_it_matters_ar` ONLY for that item (leave `why_it_matters_ar` empty for all other items). Also write 3 ultra-brief bullets in `quick_take_ar` for a 15-second scan.\n"
        "10. STRICT GROUNDING: Base every summary, bullet, `source_additions_ar`, and `why_it_matters_ar` ONLY on the provided titles, authors, and snippets. "
        "Never invent facts, quotes, numbers, or context not present in the input. "
        "If no snippet is provided (e.g. paywalled or headline-only), write a brief 1-sentence Arabic summary of the headline and add '(تفاصيل محدودة في الملخص المتاح)'.\n"
        "11. Order the returned items with all `deep_read` items first (highest `importance_score` first), followed by `regional` items, then `global` items.\n"
        "12. Only reference numeric IDs that exist in the input list."
    )

    lines: list[str] = []
    for idx, art in enumerate(articles, start=1):
        ts = art.published.strftime("%Y-%m-%d %H:%M UTC")
        kind_meta = f" | Kind: {art.content_kind.upper()}"
        score_meta = f" | Score: {int(round(art.quality_score))}" if art.quality_score > 0 else ""
        auth_meta = f" | Author: {art.author}" if art.author else ""
        wf_meta = f" | Watch: {', '.join(art.watch_files)}" if art.watch_files else ""
        block = f"[{idx}] ({art.source} | {ts}{kind_meta}{score_meta}{auth_meta}{wf_meta}) {art.title}"
        if art.snippet:
            block += f"\n    Snippet: {art.snippet}"
        lines.append(block)

    recent_block = ""
    if recent_sent_titles:
        recent_lines = "\n".join(f"- {t}" for t in recent_sent_titles)
        recent_block = (
            "Already sent in recent briefings (SKIP these same articles/events even if another outlet rewrote "
            "the headline, UNLESS there is a major new development):\n"
            f"{recent_lines}\n\n"
        )

    prompt = (
        recent_block
        + "Here are the newly published candidate long-form reports, magazine essays, columns, and news articles. "
        "Select and summarize the best ones according to your editorial rules (deep reads & columnists PRIMARY, breaking news SECONDARY):\n\n"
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
        "You are an independent senior Arabic newsroom & magazine editor auditing a daily Telegram briefing.\n"
        "EDITORIAL PRIORITY: Long-form investigative reports, magazine essays, and flagship columnist articles are PRIMARY; breaking news is SECONDARY.\n"
        "You are given THREE inputs: (1) the final sent briefing, (2) the candidate pool showing [SELECTED] vs [SKIPPED] items (with Kind and Author), "
        "and (3) regional/watch-file and source distribution statistics.\n"
        "Be honest, evidence-based, and strict — do NOT flatter the briefing. Compare what was sent against what was SKIPPED.\n"
        "Evaluate it on 6 criteria (1-10 each):\n"
        "1. top_stories_coverage: Did we capture the best long-form reports, investigations, and major columnist essays from the candidate pool, or did we miss major SKIPPED deep reads?\n"
        "2. no_fluff: Are trivial, social, or low-value stories avoided?\n"
        "3. ordering_logic: Is the Top Story choice and ordering logical (deep reads first, concise news secondary)?\n"
        "4. summary_clarity: Is every Arabic summary clear and self-contained without opening the article?\n"
        "5. regional_balance: Given what was available in the candidate pool, is there healthy balance across Egypt, the Levant, the Gulf/Yemen, Iran, and global essays?\n"
        "6. global_relevance_ar: Are the global essays and stories genuinely relevant or impactful for an Arab reader?\n"
        "List up to 2 high-impact SKIPPED stories or long-form articles in `missed_stories_ar` if any major piece was missed, plus up to 2 strengths and up to 3 concrete improvements."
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

        # Show top 80 candidates by quality_score (compact 1-line format) so the critic can spot missed high-impact pieces.
        ranked_cands = sorted(
            enumerate(articles, start=1),
            key=lambda pair: (pair[0] in sel_set, pair[1].quality_score),
            reverse=True,
        )[:80]
        cand_lines = []
        for idx, art in ranked_cands:
            flag = "SELECTED" if idx in sel_set else "SKIPPED"
            auth_tag = f" | By: {art.author}" if art.author else ""
            wf_tag = f" | WF: {', '.join(art.watch_files)}" if art.watch_files else ""
            cand_lines.append(
                f"[{idx}] [{flag}] ({art.source} | {art.content_kind.upper()} | Score:{int(round(art.quality_score))}{auth_tag}{wf_tag}) {art.title}"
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
