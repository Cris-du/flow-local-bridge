"""核心 Pydantic 数据模型定义。

覆盖任务项、批量配置、执行结果、断点续传状态、选择器诊断结果以及本地 API 契约。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator


def project_id(url: str) -> str:
    """仅接受 Flow 项目的完整规范地址，不解析重定向、查询串或相似域名。"""
    match = re.fullmatch(
        r"https://flow\.google\.com/project/([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})",
        url if isinstance(url, str) else "",
    )
    if not match:
        raise ValueError("Flow 项目地址无效")
    return match[1].lower()


class StudioProject(BaseModel):
    """旧版项目没有绑定字段，按本地项目处理。云端绑定不可拆分。"""

    source: Literal["local", "flow"] = "local"
    title: str = ""
    remote_id: Optional[str] = None
    remote_url: Optional[str] = None
    remote_profile: Optional[str] = None

    @model_validator(mode="after")
    def validate_binding(self) -> "StudioProject":
        if self.source == "flow":
            if not self.remote_profile or project_id(self.remote_url) != self.remote_id:
                raise ValueError("Flow 项目绑定无效")
        elif any(v is not None for v in (self.remote_id, self.remote_url, self.remote_profile)):
            raise ValueError("本地项目不能指定云端地址")
        return self


def utc_now_iso() -> str:
    """返回当前 UTC 时间的 ISO-8601 字符串。"""
    return datetime.now(timezone.utc).isoformat()


class TaskMode(str, Enum):
    """Google Flow 生成模式枚举。"""

    TEXT_TO_VIDEO = "text_to_video"
    FRAMES_TO_VIDEO = "frames_to_video"
    INGREDIENTS_TO_VIDEO = "ingredients_to_video"
    IMAGE = "image"
    CHARACTER = "character"
    CUSTOM = "custom"


class TaskStatus(str, Enum):
    """单条任务执行状态枚举。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"


class TaskItem(BaseModel):
    """单条视频生成任务定义。"""

    id: str = Field(..., min_length=1, max_length=128, description="任务唯一标识，将用于输出文件命名")
    prompt: str = Field(..., min_length=1, description="视频生成提示词")
    mode: str = Field(default=TaskMode.TEXT_TO_VIDEO.value, description="生成模式")
    aspect_ratio: Optional[str] = Field(default="16:9", description="画幅比例，如 16:9、9:16、1:1")
    reference_images: List[str] = Field(default_factory=list, description="参考图或首尾帧本地路径列表")
    extra_options: Dict[str, Any] = Field(default_factory=dict, description="预留扩展参数")
    remote_url: Optional[str] = None

    @field_validator("remote_url")
    @classmethod
    def validate_remote_url(cls, value: Optional[str]) -> Optional[str]:
        if value is not None:
            project_id(value)
        return value

    @field_validator("id")
    @classmethod
    def validate_task_id(cls, value: str) -> str:
        """禁止路径穿越字符，避免输出文件名污染目录。"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("任务 id 不能为空白字符")
        forbidden = set('/\\:*?"<>|')
        if any(ch in forbidden for ch in cleaned) or ".." in cleaned:
            raise ValueError(f"任务 id 包含非法文件名字符: {cleaned!r}")
        return cleaned

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, value: str) -> str:
        """确保提示词非空白。"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("提示词 prompt 不能为空")
        return cleaned


class BatchConfig(BaseModel):
    """批量任务输入文件模型。"""

    batch_id: str = Field(..., min_length=1, max_length=128, description="批次唯一标识")
    save_screenshot: bool = Field(default=True, description="下载完成后是否保存页面截图")
    delay_range_seconds: Tuple[float, float] = Field(
        default=(15.0, 40.0),
        description="任务间防风控随机延时区间（秒）",
    )
    max_retries: Optional[int] = Field(
        default=None,
        ge=0,
        le=10,
        description="可选覆盖全局配置的最大重试次数",
    )
    tasks: List[TaskItem] = Field(..., min_length=1, description="串行执行的任务列表")

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str) -> str:
        """禁止批次 ID 包含路径非法字符。"""
        cleaned = value.strip()
        forbidden = set('/\\:*?"<>|')
        if not cleaned or any(ch in forbidden for ch in cleaned) or ".." in cleaned:
            raise ValueError(f"batch_id 包含非法字符: {value!r}")
        return cleaned

    @field_validator("delay_range_seconds")
    @classmethod
    def validate_delay_range(cls, value: Tuple[float, float]) -> Tuple[float, float]:
        """校验延时上下界合法性。"""
        low, high = value
        if low < 0 or high < 0:
            raise ValueError("delay_range_seconds 不能为负数")
        if low > high:
            raise ValueError("delay_range_seconds 下界不能大于上界")
        return (float(low), float(high))

    @model_validator(mode="after")
    def validate_unique_task_ids(self) -> "BatchConfig":
        """确保同一批次中不存在重复任务 ID。"""
        seen: set[str] = set()
        for task in self.tasks:
            if task.id in seen:
                raise ValueError(f"批次中存在重复任务 id: {task.id}")
            seen.add(task.id)
        return self


class TaskResult(BaseModel):
    """单条任务执行结果与产物记录。"""

    task_id: str
    status: TaskStatus = TaskStatus.PENDING
    output_video_path: Optional[str] = None
    screenshot_path: Optional[str] = None
    output_paths: List[str] = Field(default_factory=list)
    screenshot_paths: List[Optional[str]] = Field(default_factory=list)
    failed_downloads: int = 0
    attempts: int = 0
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None


class BatchState(BaseModel):
    """断点续传状态文件模型（batch_state.json）。"""

    batch_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    halted: bool = False
    halt_reason: Optional[str] = None
    tasks: Dict[str, TaskResult] = Field(default_factory=dict)


class SelectorCheckItem(BaseModel):
    """单个逻辑选择器字段的诊断结果。"""

    name: str
    found: bool
    matched_selector: Optional[str] = None
    match_count: int = 0
    visible_count: int = 0
    candidates_checked: List[str] = Field(default_factory=list)
    note: Optional[str] = None


class SelectorCheckReport(BaseModel):
    """整页选择器检测报告。"""

    page_url: str
    page_title: str
    is_login_page: bool = False
    checked_at: str = Field(default_factory=utc_now_iso)
    items: List[SelectorCheckItem] = Field(default_factory=list)
    dom_hints: Optional[List[Dict[str, Any]]] = None

    @property
    def critical_ok(self) -> bool:
        """核心必选字段（提示词输入框与生成按钮）是否均已命中。"""
        by_name = {item.name: item for item in self.items}
        required = ("prompt_input", "generate_button")
        return all(by_name.get(name) is not None and by_name[name].found for name in required)


class GenerateRequest(BaseModel):
    """本地 REST API 单条任务提交请求。"""

    id: Optional[str] = Field(default=None, description="可选任务 ID，不传则自动生成")
    prompt: str = Field(..., min_length=1, description="视频生成提示词")
    mode: str = Field(default=TaskMode.TEXT_TO_VIDEO.value, description="生成模式")
    aspect_ratio: Optional[str] = Field(default="16:9", description="画幅比例")
    reference_images: List[str] = Field(default_factory=list, description="参考图本地路径列表")
    save_screenshot: Optional[bool] = Field(default=None, description="是否保存截图")
    output_subdir: Optional[str] = Field(default=None, description="可选输出子目录名称")
    wait: bool = Field(default=False, description="是否同步阻塞等待任务完成后返回结果")


class GenerateResponse(BaseModel):
    """本地 REST API 提交响应。"""

    task_id: str
    status: TaskStatus
    result: Optional[TaskResult] = None
    message: str = ""
