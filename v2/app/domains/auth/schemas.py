from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class PasswordLoginIn(BaseModel):
    identifier: str = Field(..., min_length=1, description="账号 / 手机 / 邮箱")
    password: str = Field(..., min_length=1)
    device_info: str = ""


class RefreshIn(BaseModel):
    refresh_token: str = Field(..., min_length=1)
    device_info: str = ""


class LogoutIn(BaseModel):
    refresh_token: str = Field(..., min_length=1)


class UserProfileOut(BaseModel):
    id: int
    username: str
    nickname: str
    mobile: str | None = None
    email: str | None = None
    role: str = "readonly"


class TokenPairOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_in: int
    has_passkey: bool = False
    user: UserProfileOut


class PasskeyLoginOptionsIn(BaseModel):
    identifier: str | None = None


class PasskeyVerifyIn(BaseModel):
    challenge_id: str = Field(..., min_length=1)
    credential: dict[str, Any]
    device_name: str = "Workstation"
    device_info: str = ""


class PasskeyRegisterOptionsOut(BaseModel):
    challenge_id: str
    options: dict[str, Any]


class PasskeyLoginOptionsOut(BaseModel):
    challenge_id: str
    options: dict[str, Any]


class PasskeyItemOut(BaseModel):
    id: int
    device_name: str
    created_at: datetime
    last_used_at: datetime | None = None
