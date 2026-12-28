"""Flow-Local-Bridge 命令行入口。

支持子命令：
- check-selectors : 检测 config/selectors.json 在当前 Flow 页面上的匹配情况（支持 --dump-dom 辅助校准）
- run             : 批量串行执行 JSON 任务队列（支持断点续传、随机延时、验证码/额度熔断）
- single          : 执行单条视频生成测试任务
- serve           : 启动仅绑定 127.0.0.1 的本地 REST API 服务
- mcp             : 启动标准 MCP Server（stdio 模式）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

from src.browser_manager import BrowserManager
from src.config_loader import (
    load_selectors,
    load_settings,
    resolve_project_path,
    setup_logging,
)
from src.flow_driver import FlowDriver
from src.models import BatchConfig, TaskItem, TaskStatus
from src.queue_runner import QueueRunner
from src.server import run_http_server, run_mcp_server


def _cmd_check_selectors(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    selectors = load_selectors(settings.paths.selectors_file)
    logger = setup_logging(settings)

    with BrowserManager(settings, selectors, logger=logger) as browser:
        driver = FlowDriver(browser, settings, selectors, logger=logger, interactive=True)
        report = driver.check_selectors(dump_dom=args.dump_dom)

    if args.json:
        print(json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0 if (not report.is_login_page and report.critical_ok) else 1

    print("=" * 76)
    print("Flow-Local-Bridge 选择器检测报告")
    print("=" * 76)
    print(f"页面 URL   : {report.page_url}")
    print(f"页面标题   : {report.page_title}")
    print(f"是否登录页 : {'是（请先在独立 Chrome 手动完成登录）' if report.is_login_page else '否'}")
    print("-" * 76)
    for item in report.items:
        status_tag = "[OK]  " if item.found else "[MISS]"
        detail = (
            f"matched={item.matched_selector!r} (total={item.match_count}, visible={item.visible_count})"
            if item.found
            else (item.note or "未匹配")
        )
        print(f"{status_tag} {item.name:<36} | {detail}")

    if args.dump_dom and report.dom_hints is not None:
        print("-" * 76)
        print(f"页面可见交互元素安全摘要（共 {len(report.dom_hints)} 项，用于校准 config/selectors.json）:")
        print(json.dumps(report.dom_hints, ensure_ascii=False, indent=2))

    print("=" * 76)
    if report.is_login_page:
        print("[提示] 当前停留在登录页，请先手动登录 Google 账号进入 Flow 工作区后重新运行检测。")
        return 1
    if not report.critical_ok:
        print("[提示] 核心元素（prompt_input 或 generate_button）尚未命中，请结合 --dump-dom 校准 config/selectors.json。")
        return 1
    print("[成功] 核心选择器已命中。")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    selectors = load_selectors(settings.paths.selectors_file)
    logger = setup_logging(settings)

    input_path = resolve_project_path(args.input)
    if not input_path.exists():
        print(f"[错误] 批量任务文件不存在: {input_path}", file=sys.stderr)
        return 1

    batch = BatchConfig.model_validate(json.loads(input_path.read_text(encoding="utf-8")))
    if args.out:
        output_dir = resolve_project_path(args.out)
    else:
        output_dir = resolve_project_path(settings.paths.outputs_dir) / batch.batch_id

    with BrowserManager(settings, selectors, logger=logger) as browser:
        driver = FlowDriver(browser, settings, selectors, logger=logger, interactive=True)
        runner = QueueRunner(driver=driver, settings=settings, logger=logger)
        state = runner.run_batch(batch=batch, output_dir=output_dir, resume=not args.no_resume)

    completed = sum(1 for item in state.tasks.values() if item.status == TaskStatus.COMPLETED)
    failed = sum(1 for item in state.tasks.values() if item.status == TaskStatus.FAILED)
    paused = sum(1 for item in state.tasks.values() if item.status == TaskStatus.PAUSED)

    print("=" * 76)
    print(f"批次执行摘要 [{state.batch_id}] -> {output_dir}")
    print(f"已完成: {completed} | 失败: {failed} | 挂起: {paused} | 总数: {len(state.tasks)}")
    if state.halted:
        print(f"[已熔断] 原因: {state.halt_reason}")
        print("请处理浏览器中的登录/验证码/额度状态后，重新运行同一命令即可断点续传。")
        print("=" * 76)
        return 2
    print("=" * 76)
    return 0 if failed == 0 else 1


def _cmd_single(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    selectors = load_selectors(settings.paths.selectors_file)
    logger = setup_logging(settings)

    task = TaskItem(
        id=args.id,
        prompt=args.prompt,
        mode=args.mode,
        aspect_ratio=args.aspect_ratio,
        reference_images=args.image or [],
    )
    output_dir = (
        resolve_project_path(args.out)
        if args.out
        else resolve_project_path(settings.paths.outputs_dir) / "single"
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    with BrowserManager(settings, selectors, logger=logger) as browser:
        driver = FlowDriver(browser, settings, selectors, logger=logger, interactive=True)
        result = driver.execute_task(
            task=task,
            output_dir=output_dir,
            save_screenshot=not args.no_screenshot,
        )

    print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 0 if result.status == TaskStatus.COMPLETED else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    run_http_server(config_path=args.config, host=args.host, port=args.port)
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    run_mcp_server(config_path=args.config)
    return 0


def _cmd_gui(args: argparse.Namespace) -> int:
    from src.app import launch_desktop_app

    return launch_desktop_app(config_path=args.config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description="Flow-Local-Bridge: 纯本地运行的 Google Flow 浏览器自动化桥接工具",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="可选指定 settings.yaml 路径（默认 config/settings.yaml）",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_check = subparsers.add_parser("check-selectors", help="检测 selectors.json 在当前 Flow 页面的匹配状态")
    p_check.add_argument("--dump-dom", action="store_true", help="输出当前页面交互元素安全摘要以辅助校准选择器")
    p_check.add_argument("--json", action="store_true", help="以 JSON 格式输出检测报告")
    p_check.set_defaults(func=_cmd_check_selectors)

    p_run = subparsers.add_parser("run", help="批量串行执行 JSON 任务文件（支持断点续传）")
    p_run.add_argument("--input", required=True, help="批量任务 JSON 文件路径，如 examples/sample_tasks.json")
    p_run.add_argument("--out", default=None, help="输出目录（默认 outputs/<batch_id>）")
    p_run.add_argument("--no-resume", action="store_true", help="忽略已有 batch_state.json 从头重跑")
    p_run.set_defaults(func=_cmd_run)

    p_single = subparsers.add_parser("single", help="单条提示词快速测试")
    p_single.add_argument("--id", default="single_001", help="任务 ID（默认 single_001）")
    p_single.add_argument("--prompt", required=True, help="视频生成提示词")
    p_single.add_argument("--mode", default="text_to_video", help="生成模式（默认 text_to_video）")
    p_single.add_argument("--aspect-ratio", default="16:9", help="画幅比例（默认 16:9）")
    p_single.add_argument("--image", action="append", default=[], help="参考图本地路径（可重复传入多次）")
    p_single.add_argument("--out", default=None, help="输出目录（默认 outputs/single）")
    p_single.add_argument("--no-screenshot", action="store_true", help="禁用完成后页面截图留档")
    p_single.set_defaults(func=_cmd_single)

    p_serve = subparsers.add_parser("serve", help="启动本地 HTTP REST API 服务（仅绑定 127.0.0.1）")
    p_serve.add_argument("--host", default=None, help="监听地址（仅允许 127.0.0.1 / localhost）")
    p_serve.add_argument("--port", type=int, default=None, help="监听端口（默认 8765）")
    p_serve.set_defaults(func=_cmd_serve)

    p_mcp = subparsers.add_parser("mcp", help="以本地 stdio 模式启动标准 MCP Server")
    p_mcp.set_defaults(func=_cmd_mcp)

    p_gui = subparsers.add_parser("gui", help="启动原生 Windows 桌面图形界面客户端")
    p_gui.set_defaults(func=_cmd_gui)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
