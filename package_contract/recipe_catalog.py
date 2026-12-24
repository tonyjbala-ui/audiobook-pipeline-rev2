"""Aggregated voice-recipe catalog — the single recipe-availability rollup.

One aggregation of ``recipe/*/recipe.yaml`` declarations, consumed by both
sides of the pipeline: the coordinator loads it once and serves the enabled
manifest at ``GET /api/v1/recipes``; the prep worker fetches that manifest
and scopes its narration recommendations to it (#216/#217/#273/#303).

A recipe whose ``model.source`` is ``"endpoint"`` is enabled only while its
declared ``model.id`` is live in the coordinator's TTS endpoint collection
(#303). Local recipes carry their model weights in their recipe image and
stay enabled.

Public API (re-exported from ``package_contract/__init__.py``):

- ``load_recipe_catalog(recipe_dir)`` — aggregate ``recipe/*/recipe.yaml``.
- ``manifest_from_catalog(catalog)`` / ``catalog_from_manifest(data)`` —
  serialize/parse the served manifest; malformed payloads raise
  ``RecipeManifestError``.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

RECIPE_DIR_ENV = "RECIPE_DIR"
DEFAULT_RECIPE_DIR = Path(__file__).resolve().parents[1] / "recipe"


class RecipeManifestError(Exception):
    """The recipe manifest is missing, malformed, or empty."""


@dataclass(frozen=True)
class StyleSpec:
    name: str
    description: str


def _json_number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else float(value)


def _hardware_number(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"min_hardware.{field_name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"min_hardware.{field_name} must be a number") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"min_hardware.{field_name} must be a non-negative number")
    return number


@dataclass(frozen=True, eq=False)
class MinHardware:
    gpu: bool = False
    vram_gb: float = 0.0
    ram_gb: float = 0.0
    disk_gb: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "gpu": self.gpu,
            "vram_gb": _json_number(self.vram_gb),
            "ram_gb": _json_number(self.ram_gb),
            "disk_gb": _json_number(self.disk_gb),
        }

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, MinHardware):
            return (
                self.gpu,
                self.vram_gb,
                self.ram_gb,
                self.disk_gb,
            ) == (
                other.gpu,
                other.vram_gb,
                other.ram_gb,
                other.disk_gb,
            )
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash((self.gpu, self.vram_gb, self.ram_gb, self.disk_gb))

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    @classmethod
    def from_dict(cls, data: Any) -> "MinHardware":
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("min_hardware must be an object")
        gpu = data.get("gpu", False)
        if not isinstance(gpu, bool):
            raise ValueError("min_hardware.gpu must be a boolean")
        return cls(
            gpu=gpu,
            vram_gb=_hardware_number(data.get("vram_gb", 0), "vram_gb"),
            ram_gb=_hardware_number(data.get("ram_gb", 0), "ram_gb"),
            disk_gb=_hardware_number(data.get("disk_gb", 0), "disk_gb"),
        )


@dataclass(frozen=True)
class RecipeSpec:
    name: str
    image: str
    narrator: str
    styles: tuple[StyleSpec, ...]
    voice: str
    voices: tuple[str, ...]
    version: str = ""
    model: str = ""
    model_source: str = "local"
    engine: str = ""
    min_hardware: MinHardware = field(default_factory=MinHardware)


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
            if recipe.model:
                lines.append(f"  model: {recipe.model}")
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
    """Resolve the recipe root: explicit path > RECIPE_DIR env > repo recipe/."""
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


def _extract_model(manifest: dict[str, Any]) -> tuple[str, str]:
    raw_model = manifest.get("model")
    model_cfg = raw_model if isinstance(raw_model, dict) else {}
    model_id = str(
        manifest.get("model_id")
        or model_cfg.get("id")
        or model_cfg.get("model_id")
        or model_cfg.get("name")
        or ""
    ).strip()
    source = str(
        manifest.get("model_source")
        or model_cfg.get("source")
        or "local"
    ).strip() or "local"
    if not model_id:
        model_id = str(manifest.get("stack") or "").strip()
    return model_id, source


def _extract_min_hardware(manifest: dict[str, Any]) -> MinHardware:
    return MinHardware.from_dict(manifest.get("min_hardware"))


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
    model, model_source = _extract_model(data)
    try:
        min_hardware = _extract_min_hardware(data)
    except ValueError as exc:
        logger.warning("Recipe manifest %s has malformed min_hardware: %s", manifest_path, exc)
        return None
    return RecipeSpec(
        name=name,
        image=image,
        narrator=narrator,
        styles=styles,
        voice=voice,
        voices=voices,
        version=str(data.get("version") or "").strip(),
        model=model,
        model_source=model_source,
        engine=str(data.get("stack") or "").strip(),
        min_hardware=min_hardware,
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


def manifest_from_catalog(catalog: RecipeCatalog) -> dict[str, Any]:
    """Serialize a catalog into the ``GET /api/v1/recipes`` payload."""
    recipes = []
    for spec in catalog:
        recipes.append(
            {
                "name": spec.name,
                "version": spec.version,
                "image": spec.image,
                "narrator": spec.narrator,
                "voice": spec.voice,
                "voices": list(spec.voices),
                "styles": [
                    {"name": style.name, "description": style.description}
                    for style in spec.styles
                ],
                "model": spec.model,
                "engine": spec.engine,
                "min_hardware": spec.min_hardware.to_dict(),
            }
        )
    return {"recipes": recipes}


def catalog_from_manifest(data: Any) -> RecipeCatalog:
    """Rebuild a RecipeCatalog from the served manifest payload.

    Malformed payloads raise :class:`RecipeManifestError`; an empty recipe
    list parses to an empty catalog and the caller decides policy.
    """
    if not isinstance(data, dict):
        raise RecipeManifestError("recipe manifest is not a JSON object")
    raw_recipes = data.get("recipes")
    if not isinstance(raw_recipes, list):
        raise RecipeManifestError("recipe manifest has no 'recipes' array")
    specs: list[RecipeSpec] = []
    for item in raw_recipes:
        if not isinstance(item, dict):
            raise RecipeManifestError("recipe manifest entry is not an object")
        name = str(item.get("name") or "").strip()
        if not name:
            raise RecipeManifestError("recipe manifest entry has no name")
        image = str(item.get("image") or "").strip()
        narrator = str(item.get("narrator") or "").strip()
        voice = str(item.get("voice") or "").strip()
        raw_voices = item.get("voices")
        if not isinstance(raw_voices, list):
            raise RecipeManifestError(f"recipe '{name}' has no 'voices' array")
        voices = tuple(str(v).strip() for v in raw_voices if str(v).strip())
        raw_styles = item.get("styles")
        if not isinstance(raw_styles, list):
            raise RecipeManifestError(f"recipe '{name}' has no 'styles' array")
        styles: list[StyleSpec] = []
        for style in raw_styles:
            if not isinstance(style, dict) or not str(style.get("name") or "").strip():
                raise RecipeManifestError(f"recipe '{name}' has a malformed style")
            styles.append(
                StyleSpec(
                    name=str(style["name"]).strip(),
                    description=str(style.get("description") or "").strip(),
                )
            )
        try:
            min_hardware = MinHardware.from_dict(item.get("min_hardware"))
        except ValueError as exc:
            raise RecipeManifestError(
                f"recipe '{name}' has malformed min_hardware: {exc}"
            ) from exc
        specs.append(
            RecipeSpec(
                name=name,
                image=image,
                narrator=narrator,
                styles=tuple(styles),
                voice=voice,
                voices=voices,
                version=str(item.get("version") or "").strip(),
                model=str(item.get("model") or "").strip(),
                model_source=str(item.get("model_source") or "local").strip() or "local",
                engine=str(item.get("engine") or "").strip(),
                min_hardware=min_hardware,
            )
        )
    specs.sort(key=lambda r: r.name)
    return RecipeCatalog(recipes=tuple(specs))
