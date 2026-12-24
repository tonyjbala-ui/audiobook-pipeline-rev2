"""Coordinator-owned TTS endpoint collection (#303)."""

from fastapi import APIRouter, Depends, Request

from coordinator.auth import Principal, require_operator
from coordinator.routers.schemas import (
    TTSEndpointIn,
    TTSEndpointListOut,
    TTSEndpointOut,
    TTSEndpointRemovedOut,
)

router = APIRouter()


@router.post("", response_model=TTSEndpointOut, status_code=201)
def announce_endpoint(
    body: TTSEndpointIn,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.tts_endpoints.announce(body.model_dump())


@router.get("", response_model=TTSEndpointListOut)
def list_endpoints(
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.tts_endpoints.list_public()


@router.get("/{endpoint_id}", response_model=TTSEndpointOut)
def get_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.tts_endpoints.get_public(endpoint_id)


@router.post("/{endpoint_id}/refresh", response_model=TTSEndpointOut)
def refresh_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.tts_endpoints.refresh(endpoint_id)


@router.delete("/{endpoint_id}", response_model=TTSEndpointRemovedOut)
def remove_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.tts_endpoints.remove(endpoint_id)
