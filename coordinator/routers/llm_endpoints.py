"""Coordinator-owned LLM endpoint registry routes (#327)."""

from fastapi import APIRouter, Depends, Request

from coordinator.auth import Principal, require_operator
from coordinator.routers.schemas import (
    LLMEndpointIn,
    LLMEndpointListOut,
    LLMEndpointOut,
    LLMEndpointPatchIn,
    LLMEndpointRemovedOut,
)

router = APIRouter()


@router.post("", response_model=LLMEndpointOut, status_code=201)
def announce_endpoint(
    body: LLMEndpointIn,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.announce(body.model_dump())


@router.get("", response_model=LLMEndpointListOut)
def list_endpoints(
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.list_public()


@router.get("/{endpoint_id}", response_model=LLMEndpointOut)
def get_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.get_public(endpoint_id)


@router.patch("/{endpoint_id}", response_model=LLMEndpointOut)
@router.put("/{endpoint_id}", response_model=LLMEndpointOut)
def update_endpoint(
    endpoint_id: str,
    body: LLMEndpointPatchIn,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.update(
        endpoint_id, body.model_dump(exclude_unset=True)
    )


@router.post("/{endpoint_id}/activate", response_model=LLMEndpointOut)
def activate_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.update(endpoint_id, {"is_default": True})


@router.post("/{endpoint_id}/refresh", response_model=LLMEndpointOut)
@router.post("/{endpoint_id}/probe", response_model=LLMEndpointOut)
def refresh_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.refresh(endpoint_id)


@router.delete("/{endpoint_id}", response_model=LLMEndpointRemovedOut)
def remove_endpoint(
    endpoint_id: str,
    request: Request,
    _: Principal = Depends(require_operator),
):
    return request.app.state.llm_endpoints.remove(endpoint_id)
