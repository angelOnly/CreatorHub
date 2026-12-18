"""选题与复盘共用一套独立的模型指定，由当前本机工作台的管理者维护。"""
import hashlib
import json
import os

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..db import get_session
from ..models import AppSetting
from .config import SettingsUpdate, get_settings, list_channels, save_channel

_KEY = "research.model.v1"
_DEFAULT_CHANNEL = "research-deepseek"
_DEEPSEEK_URL = "https://api.deepseek.com"
_DEEPSEEK_MODEL = "deepseek-v4-flash"


class ResearchModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    model: str = Field(min_length=1, max_length=160)
    context_tokens: int = Field(ge=8192, le=2_000_000)

    @field_validator("model", mode="before")
    @classmethod
    def strip_model(cls, value):
        return value.strip() if isinstance(value, str) else value


def read_model_config() -> ResearchModel | None:
    with get_session() as session:
        row = session.get(AppSetting, _KEY)
        return ResearchModel.model_validate_json(row.value) if row else None


def is_official_deepseek(cfg) -> bool:
    return cfg.provider == "openai_compatible" and cfg.base_url in {_DEEPSEEK_URL, _DEEPSEEK_URL + "/v1"}


def resolve_model(route: ResearchModel, *, require_credentials: bool = True):
    cfg = get_settings(route.channel_id).model_copy(update={"model": route.model})
    if not cfg.base_url or not cfg.tool_calling:
        raise ValueError("选题通道需要配置模型地址并启用工具调用")
    if route.context_tokens <= cfg.max_output_tokens + 2048:
        raise ValueError("模型上下文需为技能和资料预留空间，请核对已填写的容量与输出上限")
    if is_official_deepseek(cfg) and not cfg.api_key:
        key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if key:
            cfg = cfg.model_copy(update={"api_key": key})
        elif require_credentials:
            raise ValueError("DeepSeek 缺少 API Key，请在设置中保存密钥")
    return cfg


def save_model_config(route: ResearchModel) -> ResearchModel:
    resolve_model(route, require_credentials=False)
    with get_session() as session:
        row = session.get(AppSetting, _KEY) or AppSetting(key=_KEY)
        row.value = route.model_dump_json()
        session.add(row)
        session.commit()
    return route


def seed_research_model() -> None:
    """只为尚未设置选题模型的工作台创建默认通道。"""
    if read_model_config():
        return
    channels = list_channels()["channels"]
    chosen = next((channel for channel in channels if channel["id"] == _DEFAULT_CHANNEL), None)
    if chosen is None:
        chosen = save_channel(SettingsUpdate(
            display_name="DeepSeek Flash（选题）", base_url=_DEEPSEEK_URL,
            model=_DEEPSEEK_MODEL, timeout_seconds=90, max_output_tokens=8192,
            models=[{"id": _DEEPSEEK_MODEL, "name": "DeepSeek Flash"}],
        ), _DEFAULT_CHANNEL, create=True)["channel"]
    save_model_config(ResearchModel(channel_id=chosen["id"], model=_DEEPSEEK_MODEL, context_tokens=1_000_000))


def model_signature(route, cfg) -> str:
    # 能力、模型和协议改变时需要新任务。更换同一渠道的密钥后可以继续。
    values = cfg.model_dump(exclude={"id", "api_key", "models", "display_name", "enabled", "mcp_enabled"})
    payload = json.dumps([route.model_dump(), values], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()
