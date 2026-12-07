import re
from collections.abc import Sequence
from urllib.parse import urlparse

from app.core.config import settings
from app.models.v2_tables import AppRelease

_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?$"
)

type PrereleasePart = tuple[int, int | str]
type SemverKey = tuple[int, int, int, int, tuple[PrereleasePart, ...]]


def parse_semver(version: str) -> SemverKey:
    """将语义化版本号解析为可比较元组（正式版 > 预发布版）"""
    match = _SEMVER_RE.match(version.strip())
    if not match:
        raise ValueError(f"无效的语义化版本号: {version}")
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    prerelease = match.group(4)
    if prerelease is None:
        return (major, minor, patch, 1, ())
    parts: list[PrereleasePart] = []
    for token in prerelease.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token))
    return (major, minor, patch, 0, tuple(parts))


def compare_semver(version1: str, version2: str) -> int:
    """比较两个语义化版本号：v1 < v2 返回 -1，相等返回 0，v1 > v2 返回 1"""
    k1 = parse_semver(version1)
    k2 = parse_semver(version2)
    if k1 < k2:
        return -1
    if k1 > k2:
        return 1
    return 0


def get_allowed_download_hosts() -> set[str]:
    hosts: set[str] = set()
    if settings.oss_bucket_name and settings.oss_endpoint:
        endpoint = settings.oss_endpoint.removeprefix("https://").removeprefix("http://").strip("/")
        hosts.add(f"{settings.oss_bucket_name}.{endpoint}".lower())
    if settings.update_allowed_hosts:
        for item in settings.update_allowed_hosts.split(","):
            cleaned = item.strip().lower()
            if cleaned:
                hosts.add(cleaned)
    return hosts


def validate_download_url(url: str) -> None:
    """校验下载地址必须为受信任的 HTTPS 域名（本地联调允许 localhost/127.0.0.1）"""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("下载地址缺少有效主机名")

    is_local = host in {"localhost", "127.0.0.1"}
    if is_local and scheme in {"http", "https"}:
        return

    if scheme != "https":
        raise ValueError("生产下载地址必须使用 HTTPS 协议")

    allowed_hosts = get_allowed_download_hosts()
    if host not in allowed_hosts:
        raise ValueError(f"下载地址域名不在白名单内: {host}")


def select_latest_release(
    releases: Sequence[AppRelease], platform: str, arch: str
) -> AppRelease | None:
    """从激活版本中筛选目标平台与架构的最高语义版本（macOS 支持回退 universal）"""
    normalized_platform = platform.lower()
    normalized_arch = arch.lower()

    exact = [
        r
        for r in releases
        if r.is_active
        and r.platform.lower() == normalized_platform
        and r.arch.lower() == normalized_arch
    ]
    candidates = exact
    if not candidates and normalized_platform == "macos" and normalized_arch != "universal":
        candidates = [
            r
            for r in releases
            if r.is_active
            and r.platform.lower() == "macos"
            and r.arch.lower() == "universal"
        ]
    if not candidates:
        return None
    return max(candidates, key=lambda r: parse_semver(r.version))


def evaluate_update(current_version: str, latest: AppRelease | None) -> tuple[bool, bool]:
    """判定是否存在可用更新以及是否必须强制更新"""
    if latest is None:
        return False, False
    has_update = compare_semver(current_version, latest.version) < 0
    if not has_update:
        return False, False
    is_forced = bool(latest.force_update)
    if latest.min_version and compare_semver(current_version, latest.min_version) < 0:
        is_forced = True
    return True, is_forced
