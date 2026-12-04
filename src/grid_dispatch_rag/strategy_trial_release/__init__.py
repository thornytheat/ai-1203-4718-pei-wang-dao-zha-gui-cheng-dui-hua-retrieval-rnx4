"""M8 策略试发（strategy trial release）子包。

在倒闸规程现有检索评测之上，用**同批标注**对照在用策略与候选策略，
输出载明实际启用站点的试发回执，并强制保证：

- 样本撤回 → 依赖它的达标结论立即失效；
- 并发试发遇到在用策略换版 → 旧对照结果隔离，不得用于上线；
- 切换失败 → 召回门限与置信度门限整对原子恢复原版；
- 仅证据齐全、结论有效、对照新鲜且切换成功的站点启用，
  证据缺口站点顺延下一值班周期。
"""

from grid_dispatch_rag.strategy_trial_release.contracts import (
    SCHEMA_VERSION,
    SAMPLE_ACTIVE,
    SAMPLE_WITHDRAWN,
    DECISION_DEFER_EVIDENCE_GAP,
    DECISION_DEFER_STALE_COMPARISON,
    DECISION_ENABLED,
    DECISION_REJECT_GATE_FAILED,
    DECISION_ROLLED_BACK,
    FRESHNESS_FRESH,
    FRESHNESS_NOT_PINNED,
    FRESHNESS_STALE_CURRENT_CHANGED,
    GATE_FAIL,
    GATE_INCONCLUSIVE,
    GATE_PASS,
    ROLE_CANDIDATE,
    ROLE_CURRENT,
    WINDOW_CLOSED,
    WINDOW_OPEN,
    WINDOW_NOT_OPEN,
    AcceptanceCriteria,
    AnnotationSample,
    ComparisonBundle,
    CurrentVersionChangeRecord,
    SwitchFault,
    SwitchRecord,
    SiteComparison,
    SiteComparisonPair,
    SiteEvidenceRequirement,
    SiteVerdict,
    StrategyVersion,
    ThresholdPair,
    TrialBatch,
    TrialReceipt,
    TrialWindow,
    WithdrawalRecord,
    SampleEvaluation,
    TrialReleaseError,
    TrialNotReadyError,
    SwitchVerificationError,
    RollbackFailureError,
    load_trial_batch,
    utc_now_iso,
    canonical_json,
    sha256_text,
)
from grid_dispatch_rag.strategy_trial_release.evaluator import (
    SameBatchComparisonRunner,
    aggregate_site_comparison,
    build_recall_policy,
    build_synthesis_policy,
    non_inferiority_check,
)
from grid_dispatch_rag.strategy_trial_release.orchestrator import (
    ThresholdCutover,
    TrialReleaseOrchestrator,
)
from grid_dispatch_rag.strategy_trial_release.drill import (
    build_trial_runner,
    load_drill_events,
    run_scripted_trial,
    run_inline_trial,
)

# 语义化别名，便于不同调用习惯引用同一实现
StrategyTrialService = TrialReleaseOrchestrator
StrategyTrialOrchestrator = TrialReleaseOrchestrator
TrialOrchestrator = TrialReleaseOrchestrator
TrialReleaseService = TrialReleaseOrchestrator
TrialReceiptIssuer = TrialReleaseOrchestrator

__all__ = [
    "SCHEMA_VERSION",
    "SAMPLE_ACTIVE",
    "SAMPLE_WITHDRAWN",
    "DECISION_DEFER_EVIDENCE_GAP",
    "DECISION_DEFER_STALE_COMPARISON",
    "DECISION_ENABLED",
    "DECISION_REJECT_GATE_FAILED",
    "DECISION_ROLLED_BACK",
    "FRESHNESS_FRESH",
    "FRESHNESS_NOT_PINNED",
    "FRESHNESS_STALE_CURRENT_CHANGED",
    "GATE_FAIL",
    "GATE_INCONCLUSIVE",
    "GATE_PASS",
    "ROLE_CANDIDATE",
    "ROLE_CURRENT",
    "WINDOW_CLOSED",
    "WINDOW_OPEN",
    "WINDOW_NOT_OPEN",
    "AcceptanceCriteria",
    "AnnotationSample",
    "ComparisonBundle",
    "CurrentVersionChangeRecord",
    "SwitchFault",
    "SwitchRecord",
    "SiteComparison",
    "SiteComparisonPair",
    "SiteEvidenceRequirement",
    "SiteVerdict",
    "StrategyVersion",
    "ThresholdPair",
    "TrialBatch",
    "TrialReceipt",
    "TrialWindow",
    "WithdrawalRecord",
    "SampleEvaluation",
    "TrialReleaseError",
    "TrialNotReadyError",
    "SwitchVerificationError",
    "RollbackFailureError",
    "load_trial_batch",
    "utc_now_iso",
    "canonical_json",
    "sha256_text",
    "SameBatchComparisonRunner",
    "aggregate_site_comparison",
    "build_recall_policy",
    "build_synthesis_policy",
    "non_inferiority_check",
    "ThresholdCutover",
    "TrialReleaseOrchestrator",
    "StrategyTrialService",
    "TrialOrchestrator",
    "TrialReleaseService",
    "TrialReceiptIssuer",
    "build_trial_runner",
    "load_drill_events",
    "run_scripted_trial",
    "run_inline_trial",
]
