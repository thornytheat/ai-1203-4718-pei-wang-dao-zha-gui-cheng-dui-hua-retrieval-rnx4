"""策略试发演练驱动：从批次/事件 JSON 组装真实检索链路并产出回执。

CLI（``python -m grid_dispatch_rag trial-release``）与 HTTP 接口共用本模块，
保证命令行演练与服务化试发走同一套裁决逻辑。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from grid_dispatch_rag.procedure_ver_index import ProcedureVersion, ProcedureVersionIndex
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore

from grid_dispatch_rag.strategy_trial_release.contracts import (
    SwitchFault,
    StrategyVersion,
    TrialBatch,
    TrialReceipt,
    load_trial_batch,
)
from grid_dispatch_rag.strategy_trial_release.evaluator import SameBatchComparisonRunner
from grid_dispatch_rag.strategy_trial_release.orchestrator import TrialReleaseOrchestrator

DEFAULT_SAMPLE_DIR = Path(__file__).resolve().parents[3] / "sample_data"


def build_trial_runner(
    *,
    sample_dir: str | Path | None = None,
    db_path: str | Path,
) -> SameBatchComparisonRunner:
    """构建（必要时播种）权限/规程存储与同批对照执行器。

    播种复用 ``sample_data/acl_matrix_normal.json`` 与
    ``sample_data/procedures_normal.json``，与既有 demo/服务完全同源；
    seed 操作幂等，重复运行不会产生重复规则/版本。
    """
    base = Path(sample_dir or DEFAULT_SAMPLE_DIR)
    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)

    acl_store = SubstationAclStore(db_file)
    proc_index = ProcedureVersionIndex(db_file)

    acl_payload = json.loads((base / "acl_matrix_normal.json").read_text(encoding="utf-8"))
    proc_payload = json.loads((base / "procedures_normal.json").read_text(encoding="utf-8"))
    acl_store.seed_rules([AclRule.from_dict(item) for item in acl_payload.get("rules", [])])
    proc_index.seed_procedures(
        [ProcedureVersion.from_dict(item) for item in proc_payload.get("procedures", [])]
    )
    return SameBatchComparisonRunner(acl_store=acl_store, proc_index=proc_index)


def load_drill_events(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_scripted_trial(
    *,
    batch_path: str | Path,
    events_path: str | Path | None = None,
    receipt_path: str | Path | None = None,
    sample_dir: str | Path | None = None,
    db_path: str | Path,
    now: str | None = None,
) -> TrialReceipt:
    """执行完整脚本化试发：同批对照 → 撤回/换版/重跑事件 → 分站点裁决 → 回执落盘。"""
    batch: TrialBatch = load_trial_batch(batch_path)
    events = load_drill_events(events_path)
    runner = build_trial_runner(sample_dir=sample_dir, db_path=db_path)

    orchestrator = TrialReleaseOrchestrator(
        batch,
        current_strategy=batch.current_strategy,
        candidate_strategy=batch.candidate_strategy,
        comparator=runner.compare,
    )
    orchestrator.run_comparison()

    for event in events.get("events", ()):
        kind = str(event.get("type", ""))
        if kind == "withdraw_sample":
            orchestrator.withdraw_sample(
                str(event["sample_id"]),
                reason=str(event.get("reason", "")),
                at=event.get("at"),
            )
        elif kind == "current_version_change":
            orchestrator.report_current_strategy_change(
                StrategyVersion.from_dict(event["strategy"]),
                at=event.get("at"),
                note=str(event.get("note", "")),
            )
        elif kind == "rerun_comparison":
            orchestrator.run_comparison()
        elif kind == "wait":
            continue
        else:
            raise ValueError(f"未知试发事件类型: {kind!r}")

    switch_faults: Mapping[str, SwitchFault] = {
        site: SwitchFault.from_dict(spec)
        for site, spec in (events.get("switch_faults") or {}).items()
    }
    adjudication_now = now or events.get("clock_now") or batch.window.closes_at

    receipt = orchestrator.adjudicate(
        now=str(adjudication_now),
        switch_faults=switch_faults,
    )
    if receipt_path is not None:
        receipt.write_atomic(receipt_path)
    return receipt


def run_inline_trial(
    batch_payload: Mapping[str, Any],
    *,
    events_payload: Mapping[str, Any] | None = None,
    runner: SameBatchComparisonRunner,
    now: str | None = None,
) -> TrialReceipt:
    """供 HTTP 接口使用：直接接收批次/事件 JSON 负载，复用已启动服务的存储。"""
    batch = TrialBatch.from_dict(dict(batch_payload))
    events = dict(events_payload or {})
    orchestrator = TrialReleaseOrchestrator(
        batch,
        current_strategy=batch.current_strategy,
        candidate_strategy=batch.candidate_strategy,
        comparator=runner.compare,
    )
    orchestrator.run_comparison()
    for event in events.get("events", ()):
        kind = str(event.get("type", ""))
        if kind == "withdraw_sample":
            orchestrator.withdraw_sample(
                str(event["sample_id"]),
                reason=str(event.get("reason", "")),
                at=event.get("at"),
            )
        elif kind == "current_version_change":
            orchestrator.report_current_strategy_change(
                StrategyVersion.from_dict(event["strategy"]),
                at=event.get("at"),
                note=str(event.get("note", "")),
            )
        elif kind == "rerun_comparison":
            orchestrator.run_comparison()
    switch_faults = {
        site: SwitchFault.from_dict(spec)
        for site, spec in (events.get("switch_faults") or {}).items()
    }
    receipt = orchestrator.adjudicate(
        now=now or events.get("clock_now") or batch.window.closes_at,
        switch_faults=switch_faults,
    )
    return receipt
