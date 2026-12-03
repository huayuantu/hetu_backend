import base64
import json
import secrets
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.core.config import settings
from app.models.existing import SysUser
from app.models.v2_tables import AuthPasskeyCredential

CHALLENGE_TTL_SECONDS = 120


class PasskeyService:
    def __init__(self, redis: Any) -> None:
        self._redis = redis

    @staticmethod
    def _challenge_key(purpose: str, challenge_id: str) -> str:
        return f"auth:webauthn:{purpose}:{challenge_id}"

    async def create_registration_options(
        self,
        db: AsyncSession,
        user: SysUser,
    ) -> tuple[str, dict[str, Any]]:
        result = await db.execute(
            select(AuthPasskeyCredential).where(AuthPasskeyCredential.user_id == user.id)
        )
        existing = list(result.scalars().all())
        exclude_credentials = [
            PublicKeyCredentialDescriptor(id=cred.credential_id) for cred in existing
        ]

        options = generate_registration_options(
            rp_id=settings.webauthn_rp_id,
            rp_name=settings.webauthn_rp_name,
            user_id=str(user.id).encode("utf-8"),
            user_name=user.username,
            user_display_name=user.nickname or user.username,
            exclude_credentials=exclude_credentials,
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.PLATFORM,
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
        )
        challenge_id = secrets.token_urlsafe(24)
        payload = {
            "challenge": base64.urlsafe_b64encode(options.challenge).decode("ascii"),
            "user_id": user.id,
        }
        await self._redis.set(
            self._challenge_key("register", challenge_id),
            json.dumps(payload),
            ex=CHALLENGE_TTL_SECONDS,
        )
        return challenge_id, json.loads(options_to_json(options))

    async def verify_registration(
        self,
        db: AsyncSession,
        user: SysUser,
        challenge_id: str,
        credential: dict[str, Any],
        device_name: str,
    ) -> AuthPasskeyCredential:
        key = self._challenge_key("register", challenge_id)
        raw = await self._redis.get(key)
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Passkey registration challenge expired or invalid",
            )
        await self._redis.delete(key)
        stored = json.loads(raw)
        if stored.get("user_id") != user.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Challenge does not match current user",
            )
        expected_challenge = base64.urlsafe_b64decode(stored["challenge"])

        try:
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=expected_challenge,
                expected_origin=settings.webauthn_origin,
                expected_rp_id=settings.webauthn_rp_id,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Passkey registration verification failed: {exc}",
            ) from exc

        record = AuthPasskeyCredential(
            user_id=user.id,
            credential_id=verified.credential_id,
            public_key=verified.credential_public_key,
            sign_count=verified.sign_count,
            device_name=device_name or "Workstation",
        )
        db.add(record)
        await db.commit()
        await db.refresh(record)
        return record

    async def create_login_options(
        self,
        db: AsyncSession,
        user: SysUser | None = None,
    ) -> tuple[str, dict[str, Any]]:
        allow_credentials: list[PublicKeyCredentialDescriptor] | None = None
        if user is not None:
            result = await db.execute(
                select(AuthPasskeyCredential).where(AuthPasskeyCredential.user_id == user.id)
            )
            creds = list(result.scalars().all())
            allow_credentials = [
                PublicKeyCredentialDescriptor(
                    id=cred.credential_id,
                    transports=[AuthenticatorTransport.INTERNAL],
                )
                for cred in creds
            ]

        options = generate_authentication_options(
            rp_id=settings.webauthn_rp_id,
            allow_credentials=allow_credentials,
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        challenge_id = secrets.token_urlsafe(24)
        payload = {
            "challenge": base64.urlsafe_b64encode(options.challenge).decode("ascii"),
        }
        await self._redis.set(
            self._challenge_key("login", challenge_id),
            json.dumps(payload),
            ex=CHALLENGE_TTL_SECONDS,
        )
        return challenge_id, json.loads(options_to_json(options))

    async def verify_login(
        self,
        db: AsyncSession,
        challenge_id: str,
        credential: dict[str, Any],
    ) -> SysUser:
        key = self._challenge_key("login", challenge_id)
        raw = await self._redis.get(key)
        if not raw:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Passkey login challenge expired or invalid",
            )
        await self._redis.delete(key)
        stored = json.loads(raw)
        expected_challenge = base64.urlsafe_b64decode(stored["challenge"])

        raw_id = credential.get("rawId") or credential.get("id")
        if not isinstance(raw_id, str) or not raw_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing credential id",
            )
        cred_id_bytes = base64url_to_bytes(raw_id)

        result = await db.execute(
            select(AuthPasskeyCredential).where(
                AuthPasskeyCredential.credential_id == cred_id_bytes
            )
        )
        record = result.scalar_one_or_none()
        if record is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Passkey credential not recognized",
            )

        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=expected_challenge,
                expected_rp_id=settings.webauthn_rp_id,
                expected_origin=settings.webauthn_origin,
                credential_public_key=record.public_key,
                credential_current_sign_count=record.sign_count,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Passkey authentication failed: {exc}",
            ) from exc

        record.sign_count = verified.new_sign_count
        record.last_used_at = datetime.now(UTC)

        user_res = await db.execute(
            select(SysUser).where(SysUser.id == record.user_id, SysUser.status == 1)
        )
        user = user_res.scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Associated user is inactive or missing",
            )

        await db.commit()
        return user
