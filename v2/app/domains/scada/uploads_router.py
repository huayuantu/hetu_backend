"""阿里云 OSS 异步直传接口与协议元信息查询"""

import base64
import hashlib
import hmac
import os
import re
import uuid
from dataclasses import asdict
from email.utils import formatdate
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.collector.drivers import driver_registry
from app.core.config import settings
from app.domains.auth.deps import get_current_user, require_admin
from app.models.existing import SysUser

router = APIRouter(tags=["platform"])

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_MIME_TO_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/svg+xml": "svg",
}


class ImageUploadIn(BaseModel):
    filename: str = "background.png"
    content_type: str = "image/png"
    data_base64: str
    prefix: str = "scada/backgrounds"


class ImageUploadOut(BaseModel):
    url: str
    key: str
    size: int


def _resolve_oss_credentials() -> tuple[str, str]:
    ak = settings.oss_access_key_id or os.getenv("OSS_ACCESS_KEY_ID", "")
    sk = settings.oss_access_key_secret or os.getenv("OSS_ACCESS_KEY_SECRET", "")
    return ak.strip(), sk.strip()


def _sign_oss_put(
    access_key_id: str,
    access_key_secret: str,
    bucket: str,
    object_key: str,
    content_type: str,
    date_header: str,
) -> str:
    canonical_resource = f"/{bucket}/{object_key}"
    string_to_sign = f"PUT\n\n{content_type}\n{date_header}\n{canonical_resource}"
    digest = hmac.new(
        access_key_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    signature = base64.b64encode(digest).decode("ascii")
    return f"OSS {access_key_id}:{signature}"


@router.get("/api/v2/protocols")
async def list_supported_protocols(
    _user: Annotated[SysUser, Depends(get_current_user)],
) -> list[dict[str, Any]]:
    """返回后端已注册与规划中的南向协议元信息（供前端数据源配置表单动态渲染）"""
    return [asdict(meta) for meta in driver_registry.list_protocols()]


@router.post("/api/v2/uploads/image", response_model=ImageUploadOut)
async def upload_image_to_oss(
    payload: ImageUploadIn,
    _user: Annotated[SysUser, Depends(require_admin)],
) -> ImageUploadOut:
    """将工艺底图等图片资源直传阿里云 OSS 并返回公网 HTTPS URL（仅管理员可调用）"""
    raw_b64 = payload.data_base64.strip()
    mime = payload.content_type.strip().lower()
    if raw_b64.startswith("data:") and "," in raw_b64:
        header, raw_b64 = raw_b64.split(",", 1)
        m = re.match(r"data:([^;]+);base64", header, re.IGNORECASE)
        if m:
            mime = m.group(1).lower()

    ext = ALLOWED_MIME_TO_EXT.get(mime)
    if not ext:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅支持 PNG / JPEG / WEBP / GIF / SVG 图片格式",
        )

    try:
        content = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="图片 Base64 数据格式无效",
        ) from exc

    if len(content) == 0 or len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="图片大小需在 1B ~ 10MB 之间",
        )

    ak, sk = _resolve_oss_credentials()
    if not ak or not sk:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="服务端未配置阿里云 OSS 凭证 (OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET)",
        )

    safe_prefix = re.sub(r"[^a-zA-Z0-9/_-]", "", payload.prefix).strip("/") or "scada/backgrounds"
    object_key = f"{safe_prefix}/{uuid.uuid4().hex}.{ext}"
    bucket = settings.oss_bucket_name.strip()
    endpoint = settings.oss_endpoint.strip().replace("https://", "").replace("http://", "")
    target_url = f"https://{bucket}.{endpoint}/{object_key}"

    date_header = formatdate(usegmt=True)
    auth_header = _sign_oss_put(ak, sk, bucket, object_key, mime, date_header)

    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            resp = await client.put(
                target_url,
                content=content,
                headers={
                    "Date": date_header,
                    "Content-Type": mime,
                    "Authorization": auth_header,
                },
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"上传阿里云 OSS 网络失败: {exc}",
        ) from exc

    if resp.status_code not in (200, 201):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"阿里云 OSS 拒绝上传 (HTTP {resp.status_code})",
        )

    return ImageUploadOut(url=target_url, key=object_key, size=len(content))
