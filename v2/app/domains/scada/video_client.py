"""异步视频流客户端（萤石云 YS + 华为 IVM/VIM），使用 Redis 缓存 Token 与播放地址"""

import logging
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


async def _ys_access_token(redis: Any) -> str:
    cache_key = "v2:video:ys:token"
    cached = await redis.get(cache_key)
    if cached:
        return str(cached)
    if not settings.ys_appkey or not settings.ys_appsecret:
        raise ValueError("未配置 YS_APPKEY / YS_APPSECRET")
    url = (
        f"https://open.ys7.com/api/lapp/token/get"
        f"?appKey={settings.ys_appkey}&appSecret={settings.ys_appsecret}"
    )
    async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
        resp = await client.post(url)
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != "200":
        raise ValueError(f"萤石云获取 Token 失败: {body.get('code')} {body.get('msg')}")
    token = str(body["data"]["accessToken"])
    await redis.set(cache_key, token, ex=60 * 60 * 24)
    return token


async def fetch_ys_stream(redis: Any, device_id: str, channel: str) -> tuple[str, str]:
    token = await _ys_access_token(redis)
    cache_key = f"v2:video:ys:url:{device_id}:{channel}"
    cached_url = await redis.get(cache_key)
    if cached_url:
        return str(cached_url), token

    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        resp = await client.post(
            "https://open.ys7.com/api/lapp/v2/live/address/get",
            data={
                "accessToken": token,
                "deviceSerial": device_id,
                "channelNo": channel,
                "expireTime": "604800",
                "protocol": "1",
            },
        )
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != "200":
        raise ValueError(f"萤石云获取视频地址失败: {body.get('code')} {body.get('msg')}")
    url = str(body["data"]["url"])
    await redis.set(cache_key, url, ex=3600)
    return url, token


async def _ivm_access_token(redis: Any) -> str:
    cache_key = "v2:video:ivm:token"
    cached = await redis.get(cache_key)
    if cached:
        return str(cached)
    if not settings.ivm_base_url or not settings.ivm_user_id:
        raise ValueError("未配置 IVM_BASE_URL / IVM_USER_ID")
    url = f"{settings.ivm_base_url.rstrip('/')}/v2/{settings.ivm_user_id}/enterprises/access-token"
    payload = {
        "ak": settings.ivm_access_key,
        "sk": settings.ivm_secret_key,
        "force_update": True,
    }
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        resp = await client.post(url, json=payload)
    resp.raise_for_status()
    body = resp.json()
    if body.get("error_code"):
        raise ValueError(
            f"IVM 获取 Token 失败: {body.get('error_code')} {body.get('error_message')}"
        )
    token = str(body["access_token"])
    await redis.set(cache_key, token, ex=60 * 60 * 24 * 6)
    return token


async def fetch_ivm_stream(redis: Any, device_id: str, channel: str) -> tuple[str, str]:
    token = await _ivm_access_token(redis)
    cache_key = f"v2:video:ivm:url:{device_id}:{channel}"
    cached_url = await redis.get(cache_key)
    if cached_url:
        return str(cached_url), token

    url = (
        f"{settings.ivm_base_url.rstrip('/')}/v2/{settings.ivm_user_id}"
        "/devices/channels/media/live-connections"
    )
    payload = {
        "channels": [
            {
                "device_id": device_id,
                "channel_id": channel,
                "live_protocol": "HTTPS_HLS",
                "stream_type": "PRIMARY_STREAM",
            }
        ],
        "use_times": 1,
        "expire_time": 3600,
    }
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
        resp = await client.post(url, headers={"Access-Token": token}, json=payload)
    resp.raise_for_status()
    body = resp.json()
    if body.get("error_code"):
        raise ValueError(
            f"IVM 获取流地址失败: {body.get('error_code')} {body.get('error_message')}"
        )
    if body.get("fail_num", 0) > 0:
        conns = body.get("live_connections") or []
        res = (conns[0].get("result") or {}) if conns and isinstance(conns[0], dict) else {}
        code = str(res.get("code") or "")
        msg = str(res.get("msg") or "")
        if code == "IVM.20000037":
            raise ValueError(f"摄像头通道离线 ({code})")
        detail = f"{code}: {msg}".strip(": ")
        fallback = f"fail_num={body.get('fail_num')}"
        raise ValueError(f"IVM 通道连接失败 ({detail or fallback})")
    live_url = str(body["live_connections"][0]["cloud_trans_connections"]["live_url"])
    await redis.set(cache_key, live_url, ex=3000)
    await redis.set(f"v2:video:ivm:status:{device_id}:{channel}", "1", ex=60)
    return live_url, token


async def probe_ivm_channels(
    redis: Any,
    channels: list[tuple[str, str]],
) -> dict[tuple[str, str], bool]:
    """批量探测华为 IVM 通道真实在线状态（Redis 缓存 60s，在线通道顺带预热播放地址）"""
    if not channels or not settings.ivm_base_url or not settings.ivm_user_id:
        return {}

    statuses: dict[tuple[str, str], bool] = {}
    missing: list[tuple[str, str]] = []
    for dev_id, ch in channels:
        cached = await redis.get(f"v2:video:ivm:status:{dev_id}:{ch}")
        if cached is not None:
            statuses[(dev_id, ch)] = str(cached) == "1"
        else:
            missing.append((dev_id, ch))

    if not missing:
        return statuses

    try:
        token = await _ivm_access_token(redis)
        url = (
            f"{settings.ivm_base_url.rstrip('/')}/v2/{settings.ivm_user_id}"
            "/devices/channels/media/live-connections"
        )
        payload = {
            "channels": [
                {
                    "device_id": dev_id,
                    "channel_id": ch,
                    "live_protocol": "HTTPS_HLS",
                    "stream_type": "PRIMARY_STREAM",
                }
                for dev_id, ch in missing
            ],
            "use_times": 1,
            "expire_time": 3600,
        }
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.post(url, headers={"Access-Token": token}, json=payload)
        resp.raise_for_status()
        body = resp.json()
        for item in body.get("live_connections", []):
            dev_id = str(item.get("device_id") or "")
            ch = str(item.get("channel_id") or "")
            res = item.get("result") or {}
            live_url = (item.get("cloud_trans_connections") or {}).get("live_url")
            online = res.get("code") == "IVM.0" and bool(live_url)
            statuses[(dev_id, ch)] = online
            await redis.set(f"v2:video:ivm:status:{dev_id}:{ch}", "1" if online else "0", ex=60)
            if online and live_url:
                await redis.set(f"v2:video:ivm:url:{dev_id}:{ch}", str(live_url), ex=3000)
    except Exception as exc:
        logger.warning("IVM batch probe skipped: %s", exc)
    return statuses


async def probe_ys_devices(redis: Any, device_ids: set[str]) -> dict[str, bool]:
    """探测萤石云设备在线状态（Redis 缓存 60s）"""
    if not device_ids or not settings.ys_appkey or not settings.ys_appsecret:
        return {}

    statuses: dict[str, bool] = {}
    missing: list[str] = []
    for dev_id in device_ids:
        cached = await redis.get(f"v2:video:ys:status:{dev_id}")
        if cached is not None:
            statuses[dev_id] = str(cached) == "1"
        else:
            missing.append(dev_id)

    if not missing:
        return statuses

    try:
        token = await _ys_access_token(redis)
        async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
            for dev_id in missing:
                resp = await client.post(
                    "https://open.ys7.com/api/lapp/device/info",
                    data={"accessToken": token, "deviceSerial": dev_id},
                )
                resp.raise_for_status()
                body = resp.json()
                online = (
                    body.get("code") == "200"
                    and int((body.get("data") or {}).get("status", 0)) == 1
                )
                statuses[dev_id] = online
                await redis.set(f"v2:video:ys:status:{dev_id}", "1" if online else "0", ex=60)
    except Exception as exc:
        logger.warning("YS device probe skipped: %s", exc)
    return statuses
