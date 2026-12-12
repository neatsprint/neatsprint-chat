"""Entry point for the NeatSprint Chat Service.

The service owns its logical database and exposes only its public API. Cross-service
access happens over HTTP or events, never through a shared database (ADR-002).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from neatsprint_lib.api import create_health_router, install_platform_middleware
from neatsprint_lib.auth import TokenVerifier, install_auth
from neatsprint_lib.db import check_database, create_engine, create_session_factory
from neatsprint_lib.errors import install_error_handlers
from neatsprint_lib.logging import configure_logging
from redis.asyncio import Redis

from neatsprint_chat.api.router import router as api_router
from neatsprint_chat.api.tenancy_api import router as tenancy_router
from neatsprint_chat.api.ws import router as ws_router
from neatsprint_chat.services.standup import run_standup_scheduler
from neatsprint_chat.settings import settings

configure_logging(settings.service_name, settings.log_level, settings.version)


def _database_check() -> Any:
    """Readiness check bound to the engine created in the lifespan."""
    engine = getattr(app.state, "engine", None)
    if engine is None:
        return True
    return check_database(engine)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    engine = None
    if settings.database_url:
        engine = create_engine(settings.database_url)
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
    app.state.redis = (
        Redis.from_url(settings.redis_url, decode_responses=True)
        if settings.redis_url
        else None
    )
    if settings.jwks_url:
        verifier = TokenVerifier(
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            jwks_url=settings.jwks_url,
        )
        install_auth(app, verifier)
        app.state.token_verifier = verifier
    standup_stop: asyncio.Event | None = None
    standup_task: asyncio.Task[None] | None = None
    if engine is not None and settings.standup_scheduler_enabled:
        standup_stop = asyncio.Event()
        standup_task = asyncio.create_task(
            run_standup_scheduler(
                app.state.session_factory,
                app.state.redis,
                standup_stop,
                settings.standup_check_seconds,
            )
        )
    try:
        yield
    finally:
        if standup_stop is not None:
            standup_stop.set()
        if standup_task is not None:
            try:
                await asyncio.wait_for(standup_task, timeout=5)
            except TimeoutError:
                standup_task.cancel()
        redis = getattr(app.state, "redis", None)
        if redis is not None:
            await redis.aclose()
        if engine is not None:
            await engine.dispose()


app = FastAPI(
    title="NeatSprint Chat Service",
    version=settings.version,
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None,
    openapi_url=None if settings.is_production else "/openapi.json",
)
app.state.settings = settings

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

install_error_handlers(app)
install_platform_middleware(
    app, settings.service_name, metrics_enabled=settings.metrics_enabled
)
app.include_router(
    create_health_router(
        settings.service_name,
        {"database": _database_check},
        version=settings.version,
    )
)
app.include_router(api_router, prefix=f"/api/v1/{settings.api_prefix}")
app.include_router(ws_router, prefix=f"/api/v1/{settings.api_prefix}")
app.include_router(tenancy_router)


@app.get("/", include_in_schema=False)
async def root() -> dict[str, str]:
    return {
        "service": settings.service_name,
        "version": settings.version,
        "docs": "/docs",
    }
