"""Settings, read from GROUNDLINE_* environment variables."""

from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GROUNDLINE_", extra="ignore", env_ignore_empty=True
    )

    database_url: SecretStr
    # For your own backend: everything under /v1 but the widget and the console.
    api_token: SecretStr = Field(min_length=16)
    # Sites that may show the widget, separated by commas. Empty: visitors
    # cannot open conversations themselves.
    widget_origins: str = ""
    # The built console and widget; see web/.
    web_dir: Path | None = None
    # Only for trying it out over plain HTTP.
    insecure_cookies: bool = False
    telegram_token: SecretStr = SecretStr("")
    telegram_url: str = "https://api.telegram.org"
    # Messages of visitors and Telegram users per day, all together: a ceiling
    # for what strangers can cost you. Unset: no ceiling.
    daily_messages: int | None = Field(default=None, gt=0)
    # Delete the messages of conversations that rested this long. Unset: keep them.
    retention_days: int | None = Field(default=None, gt=0)
    # Prometheus metrics, on a port of their own. Unset: none.
    metrics_port: int | None = Field(default=None, gt=0, lt=65536)
    # Conversations answered at the same time.
    responders: int = Field(default=2, gt=0, le=50)
    max_upload_bytes: int = Field(default=10 * 1024 * 1024, gt=0)

    # "offline" needs no key and no network: hashed embeddings and extractive
    # answers. It exists for the demo and for tests, not for real customers.
    embedding_provider: Literal["offline", "openai"] = "offline"
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_api_key: SecretStr = SecretStr("")
    embedding_model: str = "text-embedding-3-small"

    chat_provider: Literal["offline", "openai"] = "offline"
    # Any OpenAI-compatible API; in production this points at Switchyard.
    chat_base_url: str = "https://api.openai.com/v1"
    chat_api_key: SecretStr = SecretStr("")
    chat_model: str = "gpt-4o-mini"
    chat_max_tokens: int = Field(default=800, gt=0)
    # Sent only when set: some models refuse one or the other.
    chat_temperature: float | None = Field(default=None, ge=0, le=2)
    chat_reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = None
    request_timeout: float = Field(default=60, gt=0)

    # Tools of other systems over MCP. Which of them may be used, and how, is
    # decided by the policy file.
    mcp_url: str | None = None
    mcp_token: SecretStr = SecretStr("")
    tools_file: Path = Path("tools.toml")

    # Retrieval: candidates taken from each index, passages given to the model.
    search_candidates: int = Field(default=20, gt=0, le=200)
    search_limit: int = Field(default=6, gt=0, le=50)
    # Cosine similarity below which a passage counts as unrelated. The right
    # value depends on the embedding model.
    min_similarity: float = Field(default=0.25, ge=-1, le=1)

    chunk_chars: int = Field(default=1200, ge=200)
    extract_timeout: float = Field(default=60, gt=0)

    @model_validator(mode="after")
    def _keys_present(self) -> Self:
        for kind in ("embedding", "chat"):
            if getattr(self, f"{kind}_provider") == "openai" and not (
                getattr(self, f"{kind}_api_key").get_secret_value()
            ):
                name = f"GROUNDLINE_{kind.upper()}_API_KEY"
                raise ValueError(f"{name} is required when {kind}_provider is openai")
        return self
