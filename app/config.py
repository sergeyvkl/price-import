from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки из переменных окружения. API_KEY и DATABASE_URL обязательны: без них сервис не стартует."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    api_key: str = Field(min_length=8)

    max_file_mb: int = 20
    max_rows: int = 500_000
    max_stored_errors: int = 1000

    max_attempts: int = 3
    retry_delay_s: float = 5  # первая пауза, дальше удваивается
    lease_s: float = 60  # воркер молчит дольше — задачу заберёт другой
    poll_s: float = 1


@lru_cache
def get_settings() -> Settings:
    return Settings()
