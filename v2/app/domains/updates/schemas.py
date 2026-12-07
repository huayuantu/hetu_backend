import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

PlatformType = Literal["windows", "macos", "linux"]
ArchType = Literal["x64", "arm64", "universal"]
ChannelType = Literal["stable", "beta"]
UpdateLogStatus = Literal[
    "checking", "downloading", "verifying", "installing", "failed", "cancelled"
]

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?$"
)


def _validate_semver_str(value: str) -> str:
    cleaned = value.strip()
    if cleaned.startswith("v"):
        cleaned = cleaned[1:]
    if not _SEMVER_RE.match(cleaned):
        raise ValueError(f"无效的语义化版本号: {value}")
    return cleaned


class ReleaseCreateIn(BaseModel):
    version: str = Field(..., min_length=1, max_length=50)
    channel: ChannelType = "stable"
    platform: PlatformType
    arch: ArchType = "x64"
    download_url: str = Field(..., min_length=8, max_length=512)
    sha256: str = Field(..., min_length=64, max_length=64)
    file_size: int = Field(default=0, ge=0)
    release_notes: str = ""
    min_version: str | None = None
    force_update: bool = False
    is_active: bool = True

    @field_validator("version")
    @classmethod
    def check_version(cls, v: str) -> str:
        return _validate_semver_str(v)

    @field_validator("min_version")
    @classmethod
    def check_min_version(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return _validate_semver_str(v)

    @field_validator("sha256")
    @classmethod
    def check_sha256(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _SHA256_RE.match(cleaned):
            raise ValueError("sha256 必须是 64 位十六进制摘要")
        return cleaned


class ReleasePatchIn(BaseModel):
    is_active: bool | None = None
    force_update: bool | None = None
    min_version: str | None = None
    release_notes: str | None = None
    download_url: str | None = None
    sha256: str | None = None
    file_size: int | None = Field(default=None, ge=0)

    @field_validator("min_version")
    @classmethod
    def check_min_version(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not v.strip():
            return ""
        return _validate_semver_str(v)

    @field_validator("sha256")
    @classmethod
    def check_sha256(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().lower()
        if not _SHA256_RE.match(cleaned):
            raise ValueError("sha256 必须是 64 位十六进制摘要")
        return cleaned


class ReleaseOut(BaseModel):
    id: int
    version: str
    channel: str
    platform: str
    arch: str
    download_url: str
    sha256: str
    file_size: int
    release_notes: str
    min_version: str | None
    force_update: bool
    is_active: bool
    published_at: datetime
    created_at: datetime


class UpdateCheckOut(BaseModel):
    has_update: bool
    force_update: bool
    server_time: int
    latest: ReleaseOut | None = None


class UpdateLogCreateIn(BaseModel):
    client_version: str = Field(..., min_length=1, max_length=50)
    target_version: str = Field(..., min_length=1, max_length=50)
    platform: PlatformType
    arch: ArchType = "x64"
    status: UpdateLogStatus
    error_message: str | None = Field(default=None, max_length=2000)
    device_id: str | None = Field(default=None, max_length=64)


class UpdateLogOut(BaseModel):
    id: int
    client_version: str
    target_version: str
    platform: str
    arch: str
    status: str
    error_message: str | None
    client_ip: str | None
    device_id: str | None
    created_at: datetime
