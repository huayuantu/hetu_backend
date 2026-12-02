import time
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings

app = FastAPI(title="Hetu SCADA API v2", version=settings.app_version)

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
