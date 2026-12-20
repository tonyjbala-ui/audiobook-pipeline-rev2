"""Aggregated voice-recipe catalog read from recipe/*/recipe.yaml (#217)."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

RECIPE_DIR_ENV = "PREP_RECIPE_DIR"
DEFAULT_RECIPE_DIR = Path(__file__).resolve().parents[3] / "recipe"


@dataclass(frozen=True)
class StyleSpec:
    name: str
    description: str


@dataclass(frozen=True)
class RecipeSpec:
    name: str
    image: str
    narrator: str
    styles: tuple[StyleSpec, ...]
    voice: str
    voices: tuple[str, ...]


@dataclass(frozen=True)
class RecipeCatalog:
    recipes: tuple[RecipeSpec, ...]

    def __bool__(self) -> bool:
        return bool(self.recipes)

    def __len__(self) -> int:
        return len(self.recipes)

    def __iter__(self) -> Iterator[RecipeSpec]:
        return iter(self.recipes)

    def by_name(self, name: str) -> RecipeSpec | None:
        for recipe in self.recipes:
            if recipe.name == name:
                return recipe
        return None

    def recipe_names(self) -> tuple[str, ...]:
        return tuple(r.name for r in self.recipes)

    def all_style_names(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for recipe in self.recipes:
            for style in recipe.styles:
                seen.setdefault(style.name, None)
        return tuple(seen)

    def format_for_prompt(self) -> str:
        if not self.recipes:
            return (
                "Available voice recipes: none (no recipe declarations are available). "
                "Do not invent recipe IDs; return an empty suggested_voice_recipes array."
            )
        lines = [
            "Available voice recipes (choose from these declared recipes and styles):"
        ]
        for recipe in self.recipes:
            lines.append(f"- {recipe.name}")
            if recipe.image:
                lines.append(f"  image: {recipe.image}")
            if recipe.narrator:
                lines.append(f"  narrator: {recipe.narrator}")
            if recipe.voices:
                if len(recipe.voices) > 1 and recipe.voice:
                    voice_desc = ", ".join(
                        f"{v} (active)" if v == recipe.voice else v
                        for v in recipe.voices
                    )
                else:
                    voice_desc = ", ".join(recipe.voices)
                lines.append(f"  voices: {voice_desc}")
            if recipe.styles:
                lines.append("  styles:")
                for style in recipe.styles:
                    if style.description:
                        lines.append(f"    - {style.name}: {style.description}")
                    else:
                        lines.append(f"    - {style.name}")
            else:
                lines.append("  styles: (none declared)")
        return "\n".join(lines)


def resolve_recipe_dir(recipe_dir: str | Path | None = None) -> Path:
    """Resolve the recipe root: explicit path > PREP_RECIPE_DIR > repo recipe/."""
    if recipe_dir is not None and str(recipe_dir).strip():
        return Path(str(recipe_dir).strip())
    env_dir = os.environ.get(RECIPE_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir)
    return DEFAULT_RECIPE_DIR


def _extract_image(manifest: dict[str, Any]) -> str:
    image = manifest.get("image")
    if isinstance(image, str):
        return image.strip()
    if not isinstance(image, dict):
        return ""
    base = str(image.get("name") or "").strip()
    if not base:
        repo = str(image.get("repo") or "").strip()
        registry = str(image.get("registry") or "").strip().rstrip("/")
        base = f"{registry}/{repo}" if registry and repo else repo
    if not base:
        return ""
    digest = str(image.get("digest") or "").strip()
    tag = str(image.get("tag") or "").strip()
    if digest:
        return f"{base}@{digest}"
    if tag:
        return f"{base}:{tag}"
    return base


def _extract_voices_and_narrator(
    manifest: dict[str, Any],
) -> tuple[str, tuple[str, ...], str]:
    tts = manifest.get("tts") if isinstance(manifest.get("tts"), dict) else {}
    active_voice = str(tts.get("voice") or "").strip()
    declared_voices = (
        tts.get("voices") if isinstance(tts.get("voices"), dict) else {}
    )

    voices: list[str] = []
    if active_voice:
        voices.append(active_voice)
    for path in declared_voices:
        p = str(path).strip()
        if p and p not in voices:
            voices.append(p)

    # Prefer the #181 tts.voices reader mapping for the active voice; fall back
    # to packaging.metadata.narrator for recipes that declare it there.
    if active_voice and active_voice in declared_voices:
        narrator = str(declared_voices[active_voice] or "").strip()
    else:
        packaging = (
            manifest.get("packaging")
            if isinstance(manifest.get("packaging"), dict)
            else {}
        )
        metadata = (
            packaging.get("metadata")
            if isinstance(packaging.get("metadata"), dict)
            else {}
        )
        narrator = str(metadata.get("narrator") or "").strip()

    return active_voice, tuple(voices), narrator


def _extract_styles(manifest: dict[str, Any]) -> tuple[StyleSpec, ...]:
    raw_styles = manifest.get("styles")
    if not isinstance(raw_styles, list):
        return ()
    styles: list[StyleSpec] = []
    for item in raw_styles:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        description = str(item.get("description") or "").strip()
        styles.append(StyleSpec(name=name, description=description))
    return tuple(styles)


def _parse_recipe_manifest(manifest_path: Path) -> RecipeSpec | None:
    try:
        data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.warning("Failed to load recipe manifest %s: %s", manifest_path, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("Recipe manifest %s is not a mapping; skipping", manifest_path)
        return None

    name = str(data.get("name") or "").strip() or manifest_path.parent.name
    image = _extract_image(data)
    voice, voices, narrator = _extract_voices_and_narrator(data)
    styles = _extract_styles(data)
    return RecipeSpec(
        name=name,
        image=image,
        narrator=narrator,
        styles=styles,
        voice=voice,
        voices=voices,
    )


def load_recipe_catalog(recipe_dir: str | Path | None = None) -> RecipeCatalog:
    """Aggregate all recipe/*/recipe.yaml declarations into one RecipeCatalog."""
    root = resolve_recipe_dir(recipe_dir)
    if not root.is_dir():
        logger.warning(
            "Recipe directory %s does not exist; no recipe declarations loaded",
            root,
        )
        return RecipeCatalog(recipes=())

    specs: list[RecipeSpec] = []
    for manifest_path in sorted(root.glob("*/recipe.yaml")):
        spec = _parse_recipe_manifest(manifest_path)
        if spec is not None:
            specs.append(spec)
    specs.sort(key=lambda r: r.name)
    return RecipeCatalog(recipes=tuple(specs))
