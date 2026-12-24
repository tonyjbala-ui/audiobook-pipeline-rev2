"""Coordinator-served recipe/voice manifest (#273, #303).

Readable by every authenticated principal class (operator, agent, node):
the front end lists supported voices from it and workers scope narration
recommendations to it. Endpoint credentials never appear here.
"""

from fastapi import APIRouter, Depends, Request

from coordinator.auth import Principal, get_principal
from coordinator.routers.schemas import RecipeManifestOut
from coordinator.services.voice_manifest import available_catalog
from package_contract.recipe_catalog import manifest_from_catalog

router = APIRouter()


@router.get("", response_model=RecipeManifestOut)
def list_recipes(
    request: Request,
    _principal: Principal = Depends(get_principal),
):
    catalog = available_catalog(
        request.app.state.recipe_catalog,
        request.app.state.tts_endpoints,
    )
    return manifest_from_catalog(catalog)
