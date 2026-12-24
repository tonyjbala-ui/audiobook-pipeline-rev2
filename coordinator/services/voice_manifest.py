"""Coordinator-owned voice/recipe manifest and convert-time resolution (#303).

The base recipe catalog is human-authored under ``recipe/``. This module
filters it to the recipes whose model is available (endpoint-backed recipes
require a live endpoint; local recipes carry their model in the image) and
resolves a user's recipe/style/voice choice into the concrete recipe image
and endpoint details handed to the worker at claim time.
"""

from __future__ import annotations

from dataclasses import replace

from coordinator.errors import ApiError
from package_contract.recipe_catalog import RecipeCatalog, RecipeSpec

from coordinator.services.tts_endpoints import TTSEndpointRegistry


def available_catalog(
    base_catalog: RecipeCatalog,
    endpoints: TTSEndpointRegistry | None,
) -> RecipeCatalog:
    """Recipes whose model is available, enriched with live endpoint voices."""
    recipes: list[RecipeSpec] = []
    for spec in base_catalog:
        if spec.model_source == "endpoint":
            endpoint = endpoints.endpoint_for_model(spec.model) if endpoints else None
            if endpoint is None or not endpoint.available:
                continue
            voices = list(spec.voices)
            for voice in endpoint.voices:
                if voice not in voices:
                    voices.append(voice)
            recipes.append(replace(spec, voices=tuple(voices), engine="api"))
        else:
            recipes.append(spec)
    recipes.sort(key=lambda spec: spec.name)
    return RecipeCatalog(recipes=tuple(recipes))


def _selection_name(selection) -> str:
    if isinstance(selection, str):
        return selection.strip()
    if isinstance(selection, dict):
        return str(
            selection.get("name")
            or selection.get("recipe")
            or selection.get("recipe_name")
            or ""
        ).strip()
    return ""


def resolve_convert(
    *,
    selection,
    performance_style: str | None,
    base_catalog: RecipeCatalog,
    endpoints: TTSEndpointRegistry | None,
) -> tuple[dict, dict]:
    """Resolve one convert choice into (stored resolved recipe, public recipe).

    The stored resolved recipe carries endpoint credentials for the
    authenticated claim response only; the public recipe is what job rows,
    queue messages and operator reads expose.
    """
    name = _selection_name(selection)
    if not name:
        raise ApiError(
            400,
            "invalid_request",
            "convert jobs require metadata.voice_recipe.name",
        )
    spec = base_catalog.by_name(name)
    if spec is None:
        raise ApiError(
            400,
            "recipe_unavailable",
            f"recipe '{name}' is not known",
            {"recipe": name},
        )

    endpoint = None
    if spec.model_source == "endpoint":
        endpoint = endpoints.endpoint_for_model(spec.model) if endpoints else None
        if endpoint is None or not endpoint.available:
            raise ApiError(
                400,
                "recipe_unavailable",
                f"recipe '{name}' is disabled: model '{spec.model}' is not available",
                {"recipe": name, "model": spec.model},
            )

    style = str(performance_style or "neutral").strip() or "neutral"
    declared_styles = tuple(style_spec.name for style_spec in spec.styles)
    if declared_styles and style not in declared_styles:
        raise ApiError(
            400,
            "invalid_request",
            f"performance style '{style}' is not declared by recipe '{name}'",
            {"recipe": name, "style": style, "styles": list(declared_styles)},
        )

    voice = ""
    if isinstance(selection, dict):
        voice = str(selection.get("voice") or "").strip()
    if not voice:
        voice = spec.voice
    known_voices = set(endpoint.voices) if endpoint is not None else set(spec.voices)
    if endpoint is not None:
        known_voices.update(spec.voices)
    if voice and voice not in known_voices:
        raise ApiError(
            400,
            "voice_unavailable",
            f"voice '{voice}' is not available for recipe '{name}'",
            {"recipe": name, "voice": voice, "voices": sorted(known_voices)},
        )

    engine = "api" if endpoint is not None else (spec.engine or "local")
    endpoint_detail = None
    if endpoint is not None:
        endpoint_detail = {
            **endpoint.snapshot(),
            "voice": voice,
        }

    resolved = {
        "name": spec.name,
        "version": spec.version,
        "image": spec.image,
        "engine": engine,
        "model": spec.model,
        "performance_style": style,
        "voice": voice,
        "endpoint": endpoint_detail,
        # #305: snapshot the recipe hardware floor so claim-time dispatch can
        # gate the node without re-reading the catalog.
        "min_hardware": spec.min_hardware.to_dict(),
    }
    public = {
        "name": spec.name,
        "version": spec.version,
        "image": spec.image,
        "engine": engine,
        "model": spec.model,
        "performance_style": style,
        "voice": voice,
    }
    return resolved, public


def public_resolved(resolved: dict | None) -> dict | None:
    """Resolved recipe safe for operator-readable job rows (no endpoint key)."""
    if not resolved:
        return None
    out = dict(resolved)
    endpoint = out.get("endpoint")
    if isinstance(endpoint, dict):
        out["endpoint"] = {
            key: value for key, value in endpoint.items() if key != "api_key"
        }
    return out
