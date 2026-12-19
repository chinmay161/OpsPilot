"""OpsPilot FastAPI application entrypoint."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import public_pdf_router, router as api_router
from app.core.config import get_settings, load_business_config
from app.db.session import init_db

_STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize application database tables on startup."""
    init_db()
    yield


_settings = get_settings()
_cors_origins = _settings.cors_origins_list

app = FastAPI(
    title="OpsPilot",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(api_router)
app.include_router(public_pdf_router)
if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_dashboard() -> FileResponse:
    """Serve the OpsPilot Operations Dashboard HTML shell."""
    return FileResponse(str(_STATIC_DIR / "index.html"))


@app.get("/health")
def health_check() -> dict[str, Any]:
    """Return service health and active configuration modes."""
    settings = get_settings()
    business_config = load_business_config()
    return {
        "status": "ok",
        "business": business_config.business_name,
        "kipps_mode": settings.KIPPS_MODE,
        "llm_mode": settings.LLM_MODE,
        "voice_enabled": settings.KIPPS_VOICE_ENABLED,
    }
