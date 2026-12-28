"""严格串行任务队列调度器（支持桌面 GUI 实时事件流与安全中止）。

特性：
1. Concurrency = 1，同一时刻仅允许执行 1 条生成任务；
2. 每条任务完成后强制执行区间内随机休眠（默认 15-40 秒）以降低风控风险；
3. 基于 outputs/<batch_id>/batch_state.json 实现原子落盘与断点续传；
4. 普通失败有限次自动重试；遇到验证码、额度耗尽或需登录时立即熔断挂起队列；
5. 支持 stop_event 安全停止及实时事件回调（供桌面界面更新进度、倒计时与状态表）。
"""

from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol

from src.browser_manager import LoginRequiredError
from src.config_loader import AppSettings
from src.flow_driver import CircuitBreakerError
from src.models import BatchConfig, BatchState, TaskItem, TaskResult, TaskStatus, utc_now_iso


class TaskExecutorProtocol(Protocol):
    """驱动执行协议，便于队列调度器与单元测试解耦。"""

    def execute_task(
        self,
        task: TaskItem,
        output_dir: Path,
        save_screenshot: Optional[bool] = None,
    ) -> TaskResult:
        ...


EventCallback = Callable[[str, Dict[str, Any]], None]


class QueueRunner:
    """单并发串行批量队列调度器。"""

    def __init__(
        self,
        driver: TaskExecutorProtocol,
        settings: AppSettings,
        logger: Optional[logging.Logger] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[float, float], float] = random.uniform,
        on_event: Optional[EventCallback] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self.driver = driver
        self.settings = settings
        self.logger = logger or logging.getLogger("flow_local_bridge.queue")
        self._sleep = sleep_fn
        self._rand = rand_fn
        self._on_event = on_event
        self._stop_event = stop_event

    def _emit(self, event_type: str, payload: Dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event_type, payload)
        except Exception as exc:
            self.logger.debug("队列事件回调执行异常（已忽略）: %s", exc)

    def _is_stopped(self) -> bool:
        return self._stop_event is not None and self._stop_event.is_set()

    def _interruptible_sleep(self, seconds: float, reason: str, task_id: Optional[str] = None) -> bool:
        """支持响应 stop_event 并推送倒计时事件的休眠；被用户中止返回 False。"""
        if seconds <= 0:
            return True
        if self._stop_event is None and self._on_event is None:
            self._sleep(seconds)
            return True

        remaining = float(seconds)
        while remaining > 0:
            if self._is_stopped():
                return False
            self._emit(
                "cooldown_tick",
                {"reason": reason, "task_id": task_id, "remaining_seconds": round(remaining, 1)},
            )
            step = min(1.0, remaining)
            self._sleep(step)
            remaining -= step
        return not self._is_stopped()

    @staticmethod
    def state_file_path(output_dir: Path) -> Path:
        return output_dir / "batch_state.json"

    def _save_state(self, state: BatchState, output_dir: Path) -> None:
        """原子写入 batch_state.json，避免中途断电/中断破坏状态文件。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        state.updated_at = utc_now_iso()
        target = self.state_file_path(output_dir)
        tmp_path = target.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(state.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, target)

    def _load_or_init_state(
        self,
        batch: BatchConfig,
        output_dir: Path,
        resume: bool = True,
    ) -> BatchState:
        """加载已有断点状态或初始化全新批次状态。"""
        state_path = self.state_file_path(output_dir)
        if resume and state_path.exists():
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            state = BatchState.model_validate(raw)
            state.halted = False
            state.halt_reason = None
            for task in batch.tasks:
                if task.id not in state.tasks:
                    state.tasks[task.id] = TaskResult(task_id=task.id, status=TaskStatus.PENDING)
            self.logger.info("已从断点状态恢复批次 [%s]: %s", batch.batch_id, state_path)
        else:
            state = BatchState(
                batch_id=batch.batch_id,
                tasks={
                    task.id: TaskResult(task_id=task.id, status=TaskStatus.PENDING)
                    for task in batch.tasks
                },
            )
            self.logger.info("初始化全新批次 [%s]，共 %d 条任务。", batch.batch_id, len(batch.tasks))

        self._save_state(state, output_dir)
        self._emit("batch_initialized", {"state": state.model_dump(mode="json")})
        return state

    def run_batch(
        self,
        batch: BatchConfig,
        output_dir: Path,
        resume: bool = True,
    ) -> BatchState:
        """按顺序串行执行批次中的所有待处理任务。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        state = self._load_or_init_state(batch, output_dir, resume=resume)

        max_retries = (
            batch.max_retries
            if batch.max_retries is not None
            else self.settings.queue.max_retries
        )
        delay_min, delay_max = batch.delay_range_seconds
        backoff_min, backoff_max = self.settings.queue.retry_backoff_seconds

        pending_indices = [
            idx
            for idx, task in enumerate(batch.tasks)
            if state.tasks[task.id].status != TaskStatus.COMPLETED
        ]

        if not pending_indices:
            self.logger.info("批次 [%s] 所有任务均已完成，无需重复执行。", batch.batch_id)
            self._emit("batch_finished", {"state": state.model_dump(mode="json")})
            return state

        for position, task_idx in enumerate(pending_indices):
            if self._is_stopped():
                self.logger.info("收到用户停止指令，已安全暂停队列 [%s]。", batch.batch_id)
                self._emit("batch_stopped", {"state": state.model_dump(mode="json")})
                return state

            task = batch.tasks[task_idx]
            existing = state.tasks[task.id]

            if resume and existing.status == TaskStatus.COMPLETED:
                self.logger.info("跳过已完成任务 [%s]", task.id)
                continue

            self.logger.info(
                "开始执行任务 [%s] (%d/%d) mode=%s aspect_ratio=%s",
                task.id,
                position + 1,
                len(pending_indices),
                task.mode,
                task.aspect_ratio,
            )

            total_attempts = max_retries + 1
            for attempt in range(1, total_attempts + 1):
                if self._is_stopped():
                    self._emit("batch_stopped", {"state": state.model_dump(mode="json")})
                    return state

                running_result = TaskResult(
                    task_id=task.id,
                    status=TaskStatus.RUNNING,
                    attempts=attempt,
                    started_at=utc_now_iso(),
                )
                state.tasks[task.id] = running_result
                self._save_state(state, output_dir)
                self._emit(
                    "task_updated",
                    {
                        "task_id": task.id,
                        "result": running_result.model_dump(mode="json"),
                        "index": position + 1,
                        "total": len(pending_indices),
                    },
                )

                generated = False
                try:
                    result = self.driver.execute_task(
                        task=task,
                        output_dir=output_dir,
                        save_screenshot=batch.save_screenshot,
                    )
                    generated = True
                    result.attempts = attempt
                    result.status = TaskStatus.COMPLETED
                    state.tasks[task.id] = result
                    self._save_state(state, output_dir)
                    self._emit(
                        "task_updated",
                        {
                            "task_id": task.id,
                            "result": result.model_dump(mode="json"),
                            "index": position + 1,
                            "total": len(pending_indices),
                        },
                    )
                    self.logger.info(
                        "任务 [%s] 执行成功（第 %d 次尝试），产物: %s",
                        task.id,
                        attempt,
                        result.output_video_path,
                    )
                    break

                except (CircuitBreakerError, LoginRequiredError) as exc:
                    self.logger.error("触发安全熔断，立即挂起队列 [%s]: %s", batch.batch_id, exc)
                    paused_result = TaskResult(
                        task_id=task.id,
                        status=TaskStatus.PAUSED,
                        attempts=attempt,
                        started_at=state.tasks[task.id].started_at,
                        finished_at=utc_now_iso(),
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                    state.tasks[task.id] = paused_result
                    state.halted = True
                    state.halt_reason = f"[{type(exc).__name__}] {exc}"
                    self._save_state(state, output_dir)
                    self._emit(
                        "task_updated",
                        {
                            "task_id": task.id,
                            "result": paused_result.model_dump(mode="json"),
                            "index": position + 1,
                            "total": len(pending_indices),
                        },
                    )
                    self._emit(
                        "batch_halted",
                        {
                            "reason": state.halt_reason,
                            "error_type": type(exc).__name__,
                            "state": state.model_dump(mode="json"),
                        },
                    )
                    return state

                except Exception as exc:
                    self.logger.warning(
                        "任务 [%s] 第 %d/%d 次尝试失败 (%s): %s",
                        task.id,
                        attempt,
                        total_attempts,
                        type(exc).__name__,
                        exc,
                    )
                    if (not generated and getattr(exc, "allow_auto_retry", True)
                            and attempt < total_attempts and not self._is_stopped()):
                        backoff = self._rand(backoff_min, backoff_max)
                        self.logger.info("任务 [%s] 将在 %.1f 秒后重试...", task.id, backoff)
                        if not self._interruptible_sleep(backoff, reason="retry_backoff", task_id=task.id):
                            self._emit("batch_stopped", {"state": state.model_dump(mode="json")})
                            return state
                    else:
                        failed_result = TaskResult(
                            task_id=task.id,
                            status=TaskStatus.FAILED,
                            attempts=attempt,
                            started_at=state.tasks[task.id].started_at,
                            finished_at=utc_now_iso(),
                            error_type=type(exc).__name__,
                            error_message=str(exc),
                        )
                        state.tasks[task.id] = failed_result
                        self._save_state(state, output_dir)
                        self._emit(
                            "task_updated",
                            {
                                "task_id": task.id,
                                "result": failed_result.model_dump(mode="json"),
                                "index": position + 1,
                                "total": len(pending_indices),
                            },
                        )
                        self.logger.error("任务 [%s] 已停止自动重试，标记为失败。", task.id)
                        break

            has_more = position < len(pending_indices) - 1
            if has_more and not state.halted:
                wait_seconds = self._rand(delay_min, delay_max)
                if wait_seconds > 0:
                    self.logger.info("防风控随机休眠 %.1f 秒后执行下一条任务...", wait_seconds)
                    if not self._interruptible_sleep(wait_seconds, reason="inter_task_delay"):
                        self._emit("batch_stopped", {"state": state.model_dump(mode="json")})
                        return state

        self._emit("batch_finished", {"state": state.model_dump(mode="json")})
        return state
