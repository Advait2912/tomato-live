from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=True, extra="ignore"
    )

    APP_NAME: str = "tomato-live"
    APP_ENV: str = "development"
    DEBUG: bool = True
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    DATABASE_URL: str
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 10

    REDIS_URL: str

    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"

    WEBHOOK_SECRET: str = "whsec_aiopen_r2_test"

    DISPATCH_SEARCH_RADIUS_KM: float = 5.0
    DISPATCH_OFFER_TIMEOUT_SECONDS: int = 30
    DISPATCH_MAX_RETRIES: int = 3
    ENABLE_ROUTE_BATCHING: bool = False
    ENABLE_SURGE_DISPATCH: bool = False
    DISPATCH_WORKER_CONCURRENCY: int = 5

    RIDER_OFFLINE_THRESHOLD_SECONDS: int = 60
    RIDER_LOCATION_UPDATE_INTERVAL_SECONDS: int = 5

    AI_PROVIDER: str = "mock"
    GROQ_API_KEY: SecretStr | None = None
    GROQ_MODEL: str = "openai/gpt-oss-20b"
    AI_API_KEY: str | None = None
    AI_MODEL: str = "gpt-4o-mini"

    EVAL_ENABLED: bool = False
    CORS_ORIGINS: list[str] = ["*"]

    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 1200
    AUTH_RATE_LIMIT_PER_MINUTE: int = 120
    EVAL_RATE_LIMIT_PER_MINUTE: int = 600
    LOCATION_RATE_LIMIT_PER_MINUTE: int = 60
    OFFERS_RATE_LIMIT_PER_MINUTE: int = 180
    ACTOR_RATE_LIMIT_PER_MINUTE: int = 600
    AGGREGATE_IP_RATE_LIMIT_PER_MINUTE: int = 10000

    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"


@lru_cache
def get_settings() -> Settings:
    return Settings()
