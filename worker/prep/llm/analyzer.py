"""Prep-stage LLM analysis that fills llm-analysis.json."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Protocol

from worker.common.llm_client import LLMClient, LLMError, LLMSettings, llm_settings_from_mapping
from worker.prep.llm.prompts import (
    CHAPTER_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_chapter_prompt,
    build_user_prompt,
)
from package_contract.recipe_catalog import RecipeCatalog, RecipeSpec, load_recipe_catalog

logger = logging.getLogger(__name__)

EMPTY_ANALYSIS: dict[str, Any] = {
    "subject_summary": "",
    "author_tone": "",
    "narration_style_recommendations": [],
    "suggested_voice_recipes": [],
    "chapters": [],
}


class Analyzer(Protocol):
    def analyze(
        self,
        *,
        title: str,
        author: str,
        language: str,
        pages: list[dict],
    ) -> dict[str, Any]:
        ...

    def analyze_chapters(
        self,
        *,
        title: str,
        author: str,
        language: str,
        pages: list[dict],
        chapters: list[dict],
        max_chapters: int = 12,
    ) -> list[dict[str, Any]]:
        ...


def _sample_text(pages: list[dict], max_chars: int = 10000) -> str:
    parts: list[str] = []
    total = 0
    for page in pages:
        text = (page.get("text") or "").strip()
        if not text:
            continue
        if total + len(text) > max_chars:
            remain = max_chars - total
            if remain > 0:
                parts.append(text[:remain])
            break
        parts.append(text)
        total += len(text)
    return "\n\n".join(parts)


def _normalize_style(item: Any) -> dict[str, str] | None:
    if not isinstance(item, dict):
        return None
    style = str(item.get("style") or "").strip()
    reason = str(item.get("reason") or "").strip()
    confidence = str(item.get("confidence") or "medium").strip().lower()
    if confidence not in {"high", "medium", "low"}:
        confidence = "medium"
    if not style or not reason:
        return None
    return {"style": style, "reason": reason, "confidence": confidence}


def _normalize_recipe(item: Any) -> dict[str, str] | None:
    if not isinstance(item, dict):
        return None
    recipe = str(item.get("recipe") or "").strip()
    style = str(item.get("style") or "").strip()
    reason = str(item.get("reason") or "").strip()
    if not recipe or not style or not reason:
        return None
    return {"recipe": recipe, "style": style, "reason": reason}


def _normalize_chapter(chapter: dict, raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize one chapter-analysis result for llm-analysis.json."""
    if not isinstance(raw, dict):
        raw = {}
    return {
        "section": str(chapter.get("section") or ""),
        "title": str(chapter.get("title") or ""),
        "start_page": chapter.get("start_page"),
        "summary": str(raw.get("summary") or "").strip(),
        "tone_note": str(raw.get("tone_note") or "").strip(),
    }


def _style_key(name: str) -> str:
    """Loose key so 'Noir Mystery', 'noir_mystery', "children's story" match declared names."""
    text = name.strip().lower().replace("'", "").replace("’", "")
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def _declared_style(recipe: RecipeSpec, style: str) -> str | None:
    key = _style_key(style)
    for declared in recipe.styles:
        if _style_key(declared.name) == key:
            return declared.name
    return None


def scope_analysis_to_catalog(
    analysis: dict[str, Any], catalog: RecipeCatalog
) -> dict[str, Any]:
    """Keep only recommendations that name a declared recipe and style (#216).

    Style names are rewritten to the declared spelling so a carried-through
    recommendation resolves to a style the recipe actually ships (no silent
    neutral fallback). An empty catalog (no recipe declarations reachable,
    e.g. a prep image without recipe/) cannot scope anything, so the
    analysis is returned unchanged.
    """
    if not catalog:
        return analysis

    declared_styles: dict[str, str] = {}
    for recipe in catalog:
        for style in recipe.styles:
            declared_styles.setdefault(_style_key(style.name), style.name)

    styles: list[dict[str, str]] = []
    dropped: list[str] = []
    seen_styles: set[str] = set()
    scope_styles = bool(declared_styles)
    for item in analysis.get("narration_style_recommendations") or []:
        if scope_styles:
            declared = declared_styles.get(_style_key(item["style"]))
            if declared is None:
                dropped.append(f"style {item['style']!r}")
                continue
        else:
            # Recipes are catalogued but none declares styles: nothing to scope to.
            declared = item["style"]
        key = _style_key(declared)
        if key in seen_styles:
            continue
        seen_styles.add(key)
        styles.append({**item, "style": declared})

    recipes: list[dict[str, str]] = []
    for item in analysis.get("suggested_voice_recipes") or []:
        recipe = catalog.by_name(item["recipe"])
        if recipe is None:
            wanted = _style_key(item["recipe"])
            recipe = next(
                (r for r in catalog if _style_key(r.name) == wanted), None
            )
        if recipe is None:
            dropped.append(f"recipe {item['recipe']!r} / style {item['style']!r}")
            continue
        if recipe.styles:
            declared = _declared_style(recipe, item["style"])
            if declared is None:
                dropped.append(f"recipe {item['recipe']!r} / style {item['style']!r}")
                continue
        else:
            # A recipe that declares no styles (e.g. an endpoint-declared
            # recipe) cannot contradict the suggested style.
            declared = declared_styles.get(_style_key(item["style"]), item["style"])
        recipes.append({**item, "recipe": recipe.name, "style": declared})

    if dropped:
        logger.warning(
            "Dropped %d recommendation(s) not declared by any available recipe (#216): %s",
            len(dropped),
            "; ".join(dropped),
        )
    return {
        **analysis,
        "narration_style_recommendations": styles,
        "suggested_voice_recipes": recipes,
    }


def normalize_analysis(
    raw: dict[str, Any], catalog: RecipeCatalog | None = None
) -> dict[str, Any]:
    styles = []
    for item in raw.get("narration_style_recommendations") or []:
        normalized = _normalize_style(item)
        if normalized:
            styles.append(normalized)
    recipes = []
    for item in raw.get("suggested_voice_recipes") or []:
        normalized = _normalize_recipe(item)
        if normalized:
            recipes.append(normalized)
    summary = str(raw.get("subject_summary") or "").strip()
    tone = str(raw.get("author_tone") or "").strip()
    if not summary or not tone:
        raise LLMError("LLM analysis missing subject_summary or author_tone")
    declared_count = len(catalog.all_style_names()) if catalog else 0
    minimum = min(3, declared_count) if declared_count else 3
    if len(styles) < minimum:
        raise LLMError(
            f"LLM analysis needs at least {minimum} narration_style_recommendations"
        )
    analysis = {
        "subject_summary": summary,
        "author_tone": tone,
        "narration_style_recommendations": styles,
        "suggested_voice_recipes": recipes,
    }
    if catalog is None:
        return analysis
    scoped = scope_analysis_to_catalog(analysis, catalog)
    if catalog and declared_count and not scoped["narration_style_recommendations"]:
        offered = ", ".join(item["style"] for item in styles)
        raise LLMError(
            "LLM analysis recommended no style declared by an available recipe "
            f"(offered: {offered}; declared: {', '.join(catalog.all_style_names())})"
        )
    return scoped


class LLMAnalyzer:
    """Calls an OpenAI-compatible endpoint and validates the book-package schema."""

    def __init__(
        self,
        client: LLMClient,
        required: bool = True,
        recipe_catalog: RecipeCatalog | None = None,
        recipe_dir: str | Path | None = None,
    ):
        self.client = client
        self.required = required
        self.recipe_catalog = recipe_catalog
        self.recipe_dir = recipe_dir

    def analyze(
        self,
        *,
        title: str,
        author: str,
        language: str,
        pages: list[dict],
    ) -> dict[str, Any]:
        if not self.client.settings.configured:
            if self.required:
                raise LLMError(
                    "LLM base_url is not configured. Register an LLM endpoint on "
                    "the coordinator (POST /api/v1/llm-endpoints); the resolved "
                    "base_url rides the job claim response."
                )
            return dict(EMPTY_ANALYSIS)

        sample = _sample_text(pages)
        if not sample.strip():
            if self.required:
                raise LLMError("no book text available for LLM analysis")
            return dict(EMPTY_ANALYSIS)

        catalog = (
            self.recipe_catalog
            if self.recipe_catalog is not None
            else load_recipe_catalog(self.recipe_dir)
        )
        raw = self.client.chat_json(
            system=SYSTEM_PROMPT,
            user=build_user_prompt(
                title=title,
                author=author,
                language=language,
                sample_text=sample,
                recipe_catalog=catalog,
            ),
        )
        return normalize_analysis(raw, catalog)

    def analyze_chapters(
        self,
        *,
        title: str,
        author: str,
        language: str,
        pages: list[dict],
        chapters: list[dict],
        max_chapters: int = 12,
    ) -> list[dict[str, Any]]:
        """Per-chapter summaries + narrator tone notes (Phase 5 subset of #15).

        Optional enrichment: never raises — an unconfigured client returns
        [], and a failed call skips that chapter rather than failing the
        job. Sections with almost no text (title pages, dedications) are
        skipped; bounded to max_chapters LLM calls.
        """
        if not self.client.settings.configured:
            return []
        by_page = {p["page"]: p for p in pages}
        results: list[dict[str, Any]] = []
        for ch in chapters[:max_chapters]:
            chapter_pages = [by_page[n] for n in ch.get("pages", []) if n in by_page]
            sample = _sample_text(chapter_pages, max_chars=8000)
            # Frontmatter stubs (title page, dedication, epigraph) have no
            # narrative content worth a summary call.
            if len(sample.strip()) < 500:
                continue
            try:
                raw = self.client.chat_json(
                    system=CHAPTER_SYSTEM_PROMPT,
                    user=build_chapter_prompt(
                        book_title=title,
                        chapter_title=ch.get("title") or ch.get("section") or "",
                        language=language,
                        sample_text=sample,
                    ),
                )
            except Exception as e:
                logger.warning(
                    "Chapter analysis failed for %s: %s", ch.get("section"), e,
                )
                continue
            results.append(_normalize_chapter(ch, raw))
        return results


def analyzer_from_settings(settings: dict, http=None, llm=None) -> LLMAnalyzer:
    if llm is None:
        llm = llm_settings_from_mapping(settings)
    nested = settings.get("llm") if isinstance(settings.get("llm"), dict) else {}
    required_raw = settings.get("llm_required", nested.get("required", True))
    if isinstance(required_raw, str):
        required = required_raw.strip().lower() not in {"0", "false", "no", "off"}
    else:
        required = bool(required_raw)
    client = LLMClient(llm, http=http)
    return LLMAnalyzer(client, required=required)


def empty_analysis() -> dict[str, Any]:
    return dict(EMPTY_ANALYSIS)
