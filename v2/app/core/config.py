from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file="../.env", extra="ignore")

    app_version: str = "2.0.0"
    secret_key: str = ""
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5433/hetu"
    redis_url: str = "redis://localhost:6380/0"
    prometheus_url: str = "http://localhost:9090"
    internal_api_url: str = "http://127.0.0.1:18001"
    alert_webhook_secret: str = ""
    oss_endpoint: str = "oss-cn-shanghai.aliyuncs.com"
    oss_bucket_name: str = "hetu-scada"
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    release_api_token: str = ""
    update_allowed_hosts: str = ""

    ys_appkey: str = ""
    ys_appsecret: str = ""
    ivm_base_url: str = ""
    ivm_user_id: str = ""
    ivm_access_key: str = ""
    ivm_secret_key: str = ""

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

    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return url


settings = Settings()
