"""配置、选择器与日志加载及安全保存工具。

内置本地地址安全红线校验，确保程序绝不连接或监听任何非本机回环地址。
支持桌面端通过 GUI 表单与可视化校准台实时保存并热重载配置。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, field_validator


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_FLOW_URL = "https://flow.google.com/"

REQUIRED_SELECTOR_KEYS = (
    "url_patterns",
    "prompt_input",
    "upload_image_input",
    "mode_selector",
    "aspect_ratio_selector",
    "generate_button",
    "generating_indicator",
    "download_button",
    "error_or_captcha_indicators",
)


class SecurityViolationError(RuntimeError):
    """触犯纯本地安全红线（如非本机 CDP 地址或非回环监听地址）时抛出。"""


def validate_local_host(host: str) -> str:
    """严格校验主机名仅限本机回环地址，严禁绑定 0.0.0.0 或外部网卡。"""
    normalized = host.strip().lower()
    if normalized not in LOCAL_HOSTS:
        raise SecurityViolationError(
            f"安全红线拦截：仅允许绑定本机回环地址 {sorted(LOCAL_HOSTS)}，禁止使用 {host!r}"
        )
    return normalized


def validate_local_cdp_endpoint(endpoint: str) -> str:
    """严格校验 CDP 调试地址仅指向本机回环地址。"""
    parsed = urlparse(endpoint.strip())
    if parsed.scheme not in {"http", "https", "ws", "wss"}:
        raise SecurityViolationError(f"非法的 CDP 协议头: {endpoint!r}")
    if not parsed.hostname or parsed.hostname.lower() not in LOCAL_HOSTS:
        raise SecurityViolationError(
            f"安全红线拦截：CDP 地址仅允许指向本机 {sorted(LOCAL_HOSTS)}，禁止连接 {endpoint!r}"
        )
    return endpoint.strip().rstrip("/")


class CDPSettings(BaseModel):
    """本地 Chrome CDP 连接配置。"""

    endpoint: str = "http://127.0.0.1:9222"
    connect_timeout_ms: int = Field(default=15000, ge=1000)

    @field_validator("endpoint")
    @classmethod
    def check_local_endpoint(cls, value: str) -> str:
        return validate_local_cdp_endpoint(value)


class FlowSettings(BaseModel):
    """Google Flow 交互与超时配置。"""

    default_url: str = DEFAULT_FLOW_URL
    task_timeout_seconds: int = Field(default=300, ge=10)
    poll_interval_seconds: float = Field(default=3.0, ge=0.5)
    generation_start_timeout_seconds: int = Field(default=30, ge=3)
    upload_wait_timeout_seconds: int = Field(default=30, ge=3)
    download_timeout_seconds: int = Field(default=120, ge=5)
    strict_option_selection: bool = False


class HumanizeSettings(BaseModel):
    """拟人化操作与防风控延时配置。"""

    typing_mode: str = Field(default="type", pattern="^(type|fill)$")
    typing_delay_ms_range: Tuple[int, int] = (20, 65)
    action_delay_ms_range: Tuple[int, int] = (300, 800)
    inter_task_delay_seconds: Tuple[float, float] = (15.0, 40.0)


STUDIO_DELAYS = {"稳健": (25, 45), "标准": (15, 35), "快速": (8, 18)}


class QueueSettings(BaseModel):
    """串行队列策略配置。"""

    max_retries: int = Field(default=2, ge=0, le=10)
    retry_backoff_seconds: Tuple[float, float] = (10.0, 20.0)
    save_screenshot: bool = True


class PathsSettings(BaseModel):
    """本地目录与文件路径配置。"""

    outputs_dir: str = "outputs"
    logs_dir: str = "logs"
    selectors_file: str = "config/selectors.json"


class ServerSettings(BaseModel):
    """本地服务监听配置。"""

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1024, le=65535)

    @field_validator("host")
    @classmethod
    def check_local_host(cls, value: str) -> str:
        return validate_local_host(value)


class LoggingSettings(BaseModel):
    """日志配置。"""

    level: str = "INFO"


class AppSettings(BaseModel):
    """应用全量配置根对象。"""

    cdp: CDPSettings = Field(default_factory=CDPSettings)
    flow: FlowSettings = Field(default_factory=FlowSettings)
    humanize: HumanizeSettings = Field(default_factory=HumanizeSettings)
    queue: QueueSettings = Field(default_factory=QueueSettings)
    paths: PathsSettings = Field(default_factory=PathsSettings)
    server: ServerSettings = Field(default_factory=ServerSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)


def resolve_project_path(raw_path: str | Path, base_dir: Optional[Path] = None) -> Path:
    """将相对路径解析为基于项目根目录（或指定基准目录）的绝对路径。"""
    path = Path(raw_path)
    if path.is_absolute():
        return path
    root = base_dir if base_dir is not None else PROJECT_ROOT
    return (root / path).resolve()


def _atomic_write_text(target: Path, content: str) -> None:
    """原子落盘写入文本文件，避免写入中断导致配置文件损坏。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, target)


def load_settings(config_path: Optional[str | Path] = None) -> AppSettings:
    """读取并校验 settings.yaml；若未传路径则使用项目默认配置。"""
    target = (
        resolve_project_path(config_path)
        if config_path is not None
        else PROJECT_ROOT / "config" / "settings.yaml"
    )
    if not target.exists():
        raise FileNotFoundError(f"未找到全局配置文件: {target}")
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return AppSettings.model_validate(raw)


def save_settings(settings: AppSettings, config_path: Optional[str | Path] = None) -> Path:
    """校验安全红线后原子保存全局配置到 settings.yaml。"""
    validated = AppSettings.model_validate(settings.model_dump(mode="python"))
    target = (
        resolve_project_path(config_path)
        if config_path is not None
        else PROJECT_ROOT / "config" / "settings.yaml"
    )
    # 将 tuple 转为 list 以便 yaml 输出整洁的 [min, max] 格式
    raw_dict = json.loads(validated.model_dump_json())
    dumped = yaml.safe_dump(raw_dict, allow_unicode=True, sort_keys=False)
    _atomic_write_text(target, dumped)
    return target


def validate_selectors_dict(data: Any) -> Dict[str, Any]:
    """验证选择器配置字典的顶层必需字段完整。"""
    if not isinstance(data, dict):
        raise ValueError("selectors.json 必须为 JSON 对象")
    missing = [key for key in REQUIRED_SELECTOR_KEYS if key not in data]
    if missing:
        raise ValueError(f"selectors.json 缺少必要字段: {missing}")
    return data


def load_selectors(selectors_path: str | Path) -> Dict[str, Any]:
    """加载 config/selectors.json 并验证必要顶层字段存在。"""
    target = resolve_project_path(selectors_path)
    if not target.exists():
        raise FileNotFoundError(f"未找到选择器配置文件: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    return validate_selectors_dict(data)


def save_selectors(selectors: Dict[str, Any], selectors_path: str | Path) -> Path:
    """校验必要字段后原子保存 config/selectors.json。"""
    validated = validate_selectors_dict(selectors)
    target = resolve_project_path(selectors_path)
    _atomic_write_text(target, json.dumps(validated, ensure_ascii=False, indent=2) + "\n")
    return target


def normalize_selector_list(value: Any) -> List[str]:
    """将单个字符串或列表统一规整为非空选择器字符串列表。"""
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, list):
        result: List[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
        return result
    return []


def setup_logging(settings: AppSettings, log_filename: str = "flow_bridge.log") -> logging.Logger:
    """初始化控制台 + 本地文件双路日志，确保日志仅落盘到本地 logs/ 目录。"""
    logs_dir = resolve_project_path(settings.paths.logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / log_filename

    level = getattr(logging, settings.logging.level.upper(), logging.INFO)
    logger = logging.getLogger("flow_local_bridge")
    logger.setLevel(level)

    if not logger.handlers:
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
        logger.addHandler(file_handler)

    return logger
