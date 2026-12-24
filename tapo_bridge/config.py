from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

TELEGRAM_MAX_BYTES = 50_000_000
MIB = 1024 * 1024
ChatID = Annotated[str, Field(pattern=r"^(?:-?[1-9][0-9]{0,18}|@[A-Za-z0-9_]{5,32})$")]
TopicID = Annotated[int, Field(gt=0, le=2_147_483_647)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Settings(Input):
    poll_seconds: int = Field(30, ge=15, le=3600)
    settle_seconds: int = Field(90, ge=30, le=3600)
    stable_seconds: int = Field(30, ge=15, le=3600)
    retry_base: int = Field(15, ge=5, le=600)
    retry_max: int = Field(1800, ge=600, le=86400)
    max_attempts: int = Field(0, ge=0, le=100)
    spool_mib: int = Field(1024, ge=128, le=32768)
    reserve_mib: int = Field(256, ge=64, le=65536)
    retention_days: int = Field(90, ge=1, le=3650)
    telegram_bytes: int = Field(TELEGRAM_MAX_BYTES, ge=MIB, le=TELEGRAM_MAX_BYTES)


class Route(Input):
    chat_id: ChatID | None = None
    topic_id: TopicID | None = None

    @field_validator("topic_id")
    @classmethod
    def topic_needs_chat(cls, value, info):
        if value is not None and not info.data.get("chat_id"):
            raise ValueError("topic_requires_chat")
        return value


class CameraConfig(Route):
    enabled: bool = False
    label: str = Field("", max_length=100)
    timezone: str = Field("", max_length=80)

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value):
        if value:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("invalid_timezone") from None
        return value


class TelegramAPI(Input):
    mode: Literal["public", "local"] = "public"
    address: str = Field("", max_length=240)
    max_bytes: int = Field(TELEGRAM_MAX_BYTES, ge=MIB, le=2_000_000_000)
    confirmed: bool = False


class TelegramConfig(Route):
    token: SecretStr | None = None
    clear_token: bool = False
    caption_language: Literal["ru", "en"] | None = None

    @field_validator("token")
    @classmethod
    def check_token(cls, value):
        import re

        if value is not None and not re.fullmatch(
            r"[0-9]{5,20}:[A-Za-z0-9_-]{20,128}", value.get_secret_value()
        ):
            raise ValueError("invalid_bot_token")
        return value


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path
