from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from grid_dispatch_rag.config import load_runtime_config
from grid_dispatch_rag.pipeline import GridDispatchRagPipeline
from grid_dispatch_rag.server import create_server
from grid_dispatch_rag.strategy_trial_release.drill import run_scripted_trial


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grid-dispatch-rag",
        description="配网倒闸规程多轮对话检索与权限-版本失效校验 CLI",
    )
    parser.add_argument("--config-dir", default=None, help="配置目录路径（默认 configs/）")
    parser.add_argument("--data-dir", default=None, help="运行时 SQLite 与导出目录")
    parser.add_argument("--db-path", default=None, help="显式指定 SQLite 数据库文件路径")
    subparsers = parser.add_subparsers(dest="command", required=True)

    demo_normal = subparsers.add_parser("demo-normal", help="运行正常多轮倒闸问答与规程升版重检演练")
    demo_normal.add_argument("--sample-dir", default=str(_default_sample_dir()))

    demo_dirty = subparsers.add_parser("demo-dirty", help="运行脏数据与异常对抗校验演练")
    demo_dirty.add_argument("--sample-dir", default=str(_default_sample_dir()))

    ask_cmd = subparsers.add_parser("ask", help="向指定会话发起单轮配网倒闸规程问答")
    ask_cmd.add_argument("--session-id", required=True)
    ask_cmd.add_argument("--operator-id", required=True)
    ask_cmd.add_argument("--substation-id", required=True)
    ask_cmd.add_argument("--query", required=True)
    ask_cmd.add_argument("--as-of", default=None)
    ask_cmd.add_argument("--bootstrap-sample-dir", default=None)

    export_cmd = subparsers.add_parser("export-journal", help="原子导出问答审计台账 JSON")
    export_cmd.add_argument("--output", required=True)
    export_cmd.add_argument("--session-id", default=None)

    serve_cmd = subparsers.add_parser("serve", help="启动纯标准库 HTTP API 服务")
    serve_cmd.add_argument("--host", default="0.0.0.0")
    serve_cmd.add_argument("--port", type=int, default=8000)
    serve_cmd.add_argument("--sample-dir", default=str(_default_sample_dir()))

    trial_cmd = subparsers.add_parser(
        "trial-release",
        help="在现有检索评测上用同批标注对照在用/候选策略并产出站点启用回执",
    )
    trial_cmd.add_argument("--batch", required=True, help="策略试发同批标注批次 JSON 路径")
    trial_cmd.add_argument("--events", default=None, help="撤回/换版/切换故障等演练事件脚本 JSON")
    trial_cmd.add_argument("--receipt", default=None, help="回执 JSON 输出路径（默认 runtime_data/strategy_trial_receipt.json）")
    trial_cmd.add_argument("--sample-dir", default=str(_default_sample_dir()), help="规程/权限样例目录")
    trial_cmd.add_argument("--trial-db", default=None, help="试发专用 SQLite（默认 data_dir/trial_strategy_release.sqlite）")
    trial_cmd.add_argument("--now", default=None, help="裁决时刻 ISO-8601（默认取事件 clock_now 或窗口关闭时刻）")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_runtime_config(
        config_dir=args.config_dir,
        data_dir=args.data_dir,
        db_path=args.db_path,
    )

    if args.command == "demo-normal":
        pipeline = GridDispatchRagPipeline(config=config)
        output = pipeline.run_normal_demo(args.sample_dir)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "demo-dirty":
        pipeline = GridDispatchRagPipeline(config=config)
        output = pipeline.run_dirty_demo(args.sample_dir)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ask":
        pipeline = GridDispatchRagPipeline(config=config)
        if args.bootstrap_sample_dir:
            pipeline.bootstrap_from_sample_dir(args.bootstrap_sample_dir)
        result = pipeline.ask_turn(
            session_id=args.session_id,
            operator_id=args.operator_id,
            substation_id=args.substation_id,
            query=args.query,
            as_of=args.as_of,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-journal":
        pipeline = GridDispatchRagPipeline(config=config)
        manifest = pipeline.journal.export_atomic_json(args.output, session_id=args.session_id)
        print(json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "trial-release":
        receipt_path = args.receipt or str(config.data_dir / "strategy_trial_receipt.json")
        trial_db = args.trial_db or str(config.data_dir / "trial_strategy_release.sqlite")
        receipt = run_scripted_trial(
            batch_path=args.batch,
            events_path=args.events,
            receipt_path=receipt_path,
            sample_dir=args.sample_dir,
            db_path=trial_db,
            now=args.now,
        )
        print(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        httpd = create_server(
            host=args.host,
            port=args.port,
            config=config,
            sample_dir=args.sample_dir,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    parser.print_help(sys.stderr)
    return 2
