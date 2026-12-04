"""M8 策略试发服务门面。

与 M1–M7 各子包的 ``service.py`` 约定一致，本模块把
:class:`~grid_dispatch_rag.strategy_trial_release.orchestrator.TrialReleaseOrchestrator`、
:class:`~grid_dispatch_rag.strategy_trial_release.evaluator.SameBatchComparisonRunner`
与演练驱动封装为单一入口 :class:`StrategyTrialReleaseService`，
同时再导出编排器/切换器等常用类型。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from grid_dispatch_rag.strategy_trial_release.contracts import (
    TrialBatch,
    TrialReceipt,
    load_trial_batch,
)
from grid_dispatch_rag.strategy_trial_release.drill import (
    build_trial_runner,
    load_drill_events,
    run_inline_trial,
    run_scripted_trial,
)
from grid_dispatch_rag.strategy_trial_release.evaluator import SameBatchComparisonRunner
from grid_dispatch_rag.strategy_trial_release.orchestrator import (
    ThresholdCutover,
    TrialReleaseOrchestrator,
)

__all__ = [
    "StrategyTrialReleaseService",
    "TrialReleaseService",
    "StrategyTrialService",
    "TrialReleaseOrchestrator",
    "ThresholdCutover",
    "SameBatchComparisonRunner",
    "run_scripted_trial",
    "run_inline_trial",
    "build_trial_runner",
]


class StrategyTrialReleaseService:
    """策略试发一站式服务：绑定存储/样例目录后即可从路径或 JSON 负载发放回执。"""

    def __init__(
        self,
        *,
        sample_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        runner: SameBatchComparisonRunner | None = None,
    ) -> None:
        if runner is not None:
            self._runner = runner
        else:
            if db_path is None:
                raise ValueError("构造 StrategyTrialReleaseService 需要 db_path 或注入 runner")
            self._runner = build_trial_runner(sample_dir=sample_dir, db_path=db_path)

    @property
    def runner(self) -> SameBatchComparisonRunner:
        return self._runner

    def run_paths(
        self,
        batch_path: str | Path,
        events_path: str | Path | None = None,
        *,
        now: str | None = None,
        receipt_path: str | Path | None = None,
    ) -> TrialReceipt:
        """从批次/事件 JSON 文件执行完整脚本化试发（使用本服务已装配的存储）。"""
        batch = load_trial_batch(batch_path)
        events = load_drill_events(events_path)
        receipt = run_inline_trial(
            batch.to_dict(),
            events_payload=events,
            runner=self._runner,
            now=now or events.get("clock_now") or batch.window.closes_at,
        )
        if receipt_path is not None:
            receipt.write_atomic(receipt_path)
        return receipt

    def run_scripted_paths(
        self,
        batch_path: str | Path,
        events_path: str | Path | None = None,
        *,
        receipt_path: str | Path | None = None,
        sample_dir: str | Path | None = None,
        db_path: str | Path,
        now: str | None = None,
    ) -> TrialReceipt:
        """无预装配 runner 时的模块级便捷入口（内部自建并播种存储）。"""
        return run_scripted_trial(
            batch_path=batch_path,
            events_path=events_path,
            receipt_path=receipt_path,
            sample_dir=sample_dir,
            db_path=db_path,
            now=now,
        )

    def run_payload(
        self,
        batch_payload: Mapping[str, Any],
        events_payload: Mapping[str, Any] | None = None,
        *,
        now: str | None = None,
        receipt_path: str | Path | None = None,
    ) -> TrialReceipt:
        """从内存 JSON 负载执行试发（HTTP 场景同款路径）。"""
        receipt = run_inline_trial(
            batch_payload,
            events_payload=events_payload,
            runner=self._runner,
            now=now,
        )
        if receipt_path is not None:
            receipt.write_atomic(receipt_path)
        return receipt

    def orchestrator_for(self, batch: TrialBatch) -> TrialReleaseOrchestrator:
        """返回已绑定本服务 runner 的编排器，供调用方逐步注入事件后自行裁决。"""
        return TrialReleaseOrchestrator(
            batch,
            current_strategy=batch.current_strategy,
            candidate_strategy=batch.candidate_strategy,
            comparator=self._runner.compare,
        )


# 语义化别名
TrialReleaseService = StrategyTrialReleaseService
StrategyTrialService = StrategyTrialReleaseService
