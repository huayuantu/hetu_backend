from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file="../.env", extra="ignore")

    app_version: str = "2.0.0"
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/hetu"
    redis_url: str = "redis://localhost:6380/0"
    prometheus_url: str = "http://localhost:9090"

    jwt_secret: str = "hetu-scada-v2-dev-jwt-secret-change-in-production-32bytes"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 30

    login_max_attempts: int = 5
    login_lock_seconds: int = 900

    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "Hetu SCADA Control Center"
    webauthn_origin: str = "http://localhost:3000"

    grm_poll_interval_seconds: int = 5
    grm_stale_threshold_seconds: int = 15
    grm_batch_size: int = 200

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url


settings = Settings()
