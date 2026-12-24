import re
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

TELEGRAM_MAX_BYTES = 50_000_000
MIB = 1024 * 1024
ChatID = Annotated[str, Field(pattern=r"^(?:-?[1-9][0-9]{0,18}|@[A-Za-z0-9_]{5,32})$")]
TopicID = Annotated[int, Field(gt=0, le=2_147_483_647)]
MAX_CHAT_IDS = 10
CHAT_PATTERN = re.compile(r"(?:-?[1-9][0-9]{0,18}|@[A-Za-z0-9_]{5,32})", re.ASCII)


def split_chat_ids(value: str | None) -> tuple[str, ...]:
    """Parse the single route field, preserving the original single-ID form."""
    if value is None:
        return ()
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("telegram_invalid_chat_ids")
    if not value.strip():
        return ()
    result = []
    seen = set()
    for item in re.split(r"[;,]", value):
        chat = item.strip()
        if not CHAT_PATTERN.fullmatch(chat):
            raise ValueError("telegram_invalid_chat_ids")
        key = chat.lower() if chat.startswith("@") else chat
        if key not in seen:
            seen.add(key)
            result.append(chat)
        if len(result) > MAX_CHAT_IDS:
            raise ValueError("telegram_too_many_chats")
    return tuple(result)


def normalize_chat_ids(value: str | None) -> str | None:
    return ";".join(split_chat_ids(value)) or None


def routes(chat_id: str | None, topic_id: int | None = None) -> tuple[tuple[str, int | None], ...]:
    chats = split_chat_ids(chat_id)
    if topic_id is not None and len(chats) != 1:
        raise ValueError("topic_requires_single_chat")
    return tuple((chat, topic_id) for chat in chats)


telegram_routes = routes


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
    chat_id: str | None = None
    topic_id: TopicID | None = None

    @field_validator("chat_id", mode="before")
    @classmethod
    def normalize_route(cls, value):
        return normalize_chat_ids(value)

    @field_validator("topic_id")
    @classmethod
    def topic_needs_chat(cls, value, info):
        if value is not None and len(split_chat_ids(info.data.get("chat_id"))) != 1:
            raise ValueError("topic_requires_single_chat")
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
        if value is not None and not re.fullmatch(
            r"[0-9]{5,20}:[A-Za-z0-9_-]{20,128}", value.get_secret_value()
        ):
            raise ValueError("invalid_bot_token")
        return value


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path
