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
    # The one bearer token that guards every /v1 endpoint.
    api_token: SecretStr = Field(min_length=16)
    # Guards the endpoints that approve actions. It must be another secret: the
    # widget's backend knows api_token and must not be able to approve refunds.
    operator_token: SecretStr | None = Field(default=None, min_length=16)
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

    @model_validator(mode="after")
    def _operator_is_separate(self) -> Self:
        if self.mcp_url and self.operator_token is None:
            raise ValueError("GROUNDLINE_OPERATOR_TOKEN is required with GROUNDLINE_MCP_URL")
        if self.operator_token == self.api_token:
            raise ValueError("GROUNDLINE_OPERATOR_TOKEN must differ from GROUNDLINE_API_TOKEN")
        return self
