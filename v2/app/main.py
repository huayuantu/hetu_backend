import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.core.redis import get_redis_client
from app.domains.admin.router import router as admin_router
from app.domains.ai.kb import ensure_kb_seeded
from app.domains.ai.router import router as ai_router
from app.domains.alerts.router import router as alerts_router
from app.domains.analytics.router import router as analytics_router
from app.domains.auth.router import router as auth_router
from app.domains.ledger.router import router as ledger_router
from app.domains.portal.router import router as portal_router
from app.domains.realtime.bridge import RedisDeltaBridge
from app.domains.realtime.router import router as realtime_router
from app.domains.scada.router import router as scada_router
from app.domains.scada.uploads_router import router as platform_router
from app.domains.updates.router import router as updates_router


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    redis = get_redis_client()
    await ensure_kb_seeded(redis)
    bridge = RedisDeltaBridge(redis=redis)
    bridge.start()
    try:
        yield
    finally:
        await bridge.stop()


app = FastAPI(title="Hetu SCADA API v2", version=settings.app_version, lifespan=lifespan)
app.include_router(auth_router)
app.include_router(scada_router)
app.include_router(alerts_router)
app.include_router(analytics_router)
app.include_router(ledger_router)
app.include_router(realtime_router)
app.include_router(platform_router)
app.include_router(admin_router)
app.include_router(updates_router)
app.include_router(ai_router)
app.include_router(portal_router)

_PORTAL_STATIC_DIR = Path(__file__).resolve().parent / "domains" / "portal" / "static"
if _PORTAL_STATIC_DIR.is_dir():
    app.mount(
        "/portal",
        StaticFiles(directory=str(_PORTAL_STATIC_DIR), html=True),
        name="portal",
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/v2/capabilities")
async def get_capabilities() -> dict[str, Any]:
    return {
        "version": settings.app_version,
        "auth": {
            "passkey": True,
            "password": True,
            "captcha": False,
        },
        "realtime": {
            "protocol": "ws",
            "path": "/api/v2/ws/realtime",
        },
        "serverTime": int(time.time()),
    }
