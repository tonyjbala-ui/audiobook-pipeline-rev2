from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import redis
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from coordinator.config import Settings, load_settings
from coordinator.db.postgres import apply_schema, make_pool
from coordinator.errors import ApiError
from coordinator.logging_setup import setup_logging
from coordinator.routers import (
    health,
    jobs,
    llm_endpoints,
    nodes,
    recipes,
    storage,
    tts_endpoints,
    uploads,
    workers,
)
from coordinator.services.reaper import run_reaper
from coordinator.services.rules import hash_key as hash_key_fn
from coordinator.services.llm_endpoints import LLMEndpointRegistry
from coordinator.services.tts_endpoints import TTSEndpointRegistry
from package_contract.recipe_catalog import load_recipe_catalog

logger = logging.getLogger(__name__)


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = make_pool(settings.postgres_dsn)
        client = redis.Redis(
            host=settings.redis_host,
            port=settings.redis_port,
            password=settings.redis_password or None,
            db=settings.redis_db,
            socket_connect_timeout=2,
        )
        with pool.connection() as conn:
            apply_schema(conn)
            conn.commit()
        client.ping()
        app.state.pool = pool
        app.state.redis = client
        app.state.settings = settings
        app.state.operator_hashes = [hash_key_fn(key) for key in settings.operator_api_keys]
        app.state.agent_hashes = [hash_key_fn(key) for key in settings.agent_api_keys]
        # #273/#303: coordinator-owned recipe catalog and live TTS endpoints.
        catalog = load_recipe_catalog()
        app.state.recipe_catalog = catalog
        app.state.tts_endpoints = TTSEndpointRegistry()
        app.state.llm_endpoints = LLMEndpointRegistry(pool=pool)
        if catalog:
            logger.info(
                "Recipe catalog: %d recipe(s): %s",
                len(catalog),
                ", ".join(catalog.recipe_names()),
            )
        else:
            logger.warning(
                "Recipe catalog is empty (RECIPE_DIR unset or no recipe/*/recipe.yaml); "
                "GET /api/v1/recipes serves an empty menu and prep analyses fail closed"
            )

        # Start job reaper as background task
        visibility_timeout = int(settings.raw.get("job", {}).get("visibility_timeout_seconds") or 2700)
        max_retries = int(settings.raw.get("job", {}).get("max_retries") or 3)
        refresh_seconds = int(
            (settings.raw.get("tts") or {}).get("endpoint_refresh_seconds") or 60
        )

        async def reaper_loop():
            while True:
                try:
                    stats = run_reaper(client, visibility_timeout, max_retries, pool=pool, settings=settings)
                    if any(stats.values()):
                        logger.info("Reaper: %s", stats)
                except Exception as e:
                    logger.error("Reaper error: %s", e)
                await asyncio.sleep(60)

        async def endpoint_refresh_loop():
            while True:
                await asyncio.sleep(max(1, refresh_seconds))
                try:
                    await asyncio.to_thread(app.state.tts_endpoints.refresh_all)
                except Exception as e:  # noqa: BLE001 - keep the loop alive
                    logger.error("TTS endpoint refresh error: %s", e)
                try:
                    await asyncio.to_thread(app.state.llm_endpoints.refresh_all)
                except Exception as e:  # noqa: BLE001 - keep the loop alive
                    logger.error("LLM endpoint refresh error: %s", e)

        reaper_task = asyncio.create_task(reaper_loop())
        refresh_task = asyncio.create_task(endpoint_refresh_loop())

        try:
            yield
        finally:
            reaper_task.cancel()
            refresh_task.cancel()
            for task in (reaper_task, refresh_task):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            app.state.tts_endpoints.close()
            app.state.llm_endpoints.close()
            client.close()
            pool.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(health.router)
    app.include_router(nodes.router, prefix="/api/v1/nodes")
    app.include_router(workers.router, prefix="/api/v1/workers")
    app.include_router(jobs.router, prefix="/api/v1/jobs")
    app.include_router(recipes.router, prefix="/api/v1/recipes")
    app.include_router(tts_endpoints.router, prefix="/api/v1/tts-endpoints")
    app.include_router(llm_endpoints.router, prefix="/api/v1/llm-endpoints")
    app.include_router(storage.router, prefix="/api/v1/jobs")
    app.include_router(uploads.router, prefix="/api/v1/uploads")

    @app.exception_handler(ApiError)
    def api_error(_request: Request, exc: ApiError):
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(RequestValidationError)
    def bad_request(_request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "Malformed request body",
                    "details": {"errors": _safe_errors(exc)},
                }
            },
        )

    return app


def _safe_errors(exc: RequestValidationError) -> list:
    cleaned = []
    for item in exc.errors():
        cleaned.append({key: str(value) for key, value in item.items() if key != "input"})
    return cleaned


def main() -> None:
    path = os.environ.get("COORDINATOR_CONFIG", "config/coordinator.yaml")
    settings = load_settings(path)
    setup_logging(settings.log_level)
    import uvicorn

    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
