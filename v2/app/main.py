import time
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.domains.alerts.router import router as alerts_router
from app.domains.analytics.router import router as analytics_router
from app.domains.auth.router import router as auth_router
from app.domains.realtime.router import router as realtime_router
from app.domains.scada.router import router as scada_router

app = FastAPI(title="Hetu SCADA API v2", version=settings.app_version)
app.include_router(auth_router)
app.include_router(scada_router)
app.include_router(alerts_router)
app.include_router(analytics_router)
app.include_router(realtime_router)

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
