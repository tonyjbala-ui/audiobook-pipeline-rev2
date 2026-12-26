"""Prompt templates for prep-stage book analysis."""

from __future__ import annotations

from package_contract.recipe_catalog import RecipeCatalog, load_recipe_catalog

SYSTEM_PROMPT = """You analyze books for an audiobook production pipeline.
Return a single JSON object with exactly these keys:
- subject_summary: string, brief subject summary
- author_tone: string, tone/style/voice of the prose
- narration_style_recommendations: array of 3+ objects, each with style, reason, confidence
- suggested_voice_recipes: array of objects, each with recipe, style, reason

confidence must be one of: high, medium, low.
When the user message lists available voice recipes, every "style" must be
copied exactly from the styles those recipes declare, and every "recipe" must
be copied exactly from those declared recipe names; never invent styles or
recipe ids. If it says no recipe declarations are available, recommend styles
freely as before.
The narration_style_recommendations array must contain at least 3 objects.
Include a recommendation for every declared style; if a style is a poor fit,
still include it with confidence "low" and explain why in reason.
Do not include markdown. Do not include keys outside that schema.
"""


def build_user_prompt(
    *,
    title: str,
    author: str,
    language: str,
    sample_text: str,
    recipe_catalog: RecipeCatalog | None = None,
) -> str:
    catalog = load_recipe_catalog() if recipe_catalog is None else recipe_catalog
    recipe_block = catalog.format_for_prompt()
    sample = sample_text.strip()
    if len(sample) > 12000:
        sample = sample[:12000] + "\n…[truncated]"
    return (
        f"Title: {title}\n"
        f"Author: {author}\n"
        f"Language: {language}\n"
        f"{recipe_block}\n\n"
        f"Book sample text:\n{sample}\n"
    )


CHAPTER_SYSTEM_PROMPT = """You analyze one chapter of a book for an audiobook production pipeline.
Return a single JSON object with exactly these keys:
- summary: string, 2-3 sentences summarizing what this chapter covers
- tone_note: string, one line describing the pacing and emotional register
  for the narrator (e.g. "measured and elegiac, with irony in the last third")

Do not include markdown. Do not include keys outside that schema."""


def build_chapter_prompt(
    *,
    book_title: str,
    chapter_title: str,
    language: str,
    sample_text: str,
) -> str:
    sample = sample_text.strip()
    if len(sample) > 8000:
        sample = sample[:8000] + "\n…[truncated]"
    return (
        f"Book: {book_title}\n"
        f"Chapter: {chapter_title}\n"
        f"Language: {language}\n\n"
        f"Chapter text:\n{sample}\n"
    )
