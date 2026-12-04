"""兼容别名包：策略试发的主实现位于 :mod:`grid_dispatch_rag.strategy_trial_release`。

本包仅做再导出，保证 ``from grid_dispatch_rag.strategy_trial import ...``
以及 ``grid_dispatch_rag.strategy_trial.contracts/service`` 等引用路径可用。
"""

from grid_dispatch_rag.strategy_trial_release import *  # noqa: F401,F403
from grid_dispatch_rag.strategy_trial_release import (  # noqa: F401
    ThresholdCutover,
    TrialReleaseOrchestrator,
    SameBatchComparisonRunner,
    TrialReceipt,
    TrialBatch,
    AnnotationSample,
    StrategyVersion,
    ThresholdPair,
    AcceptanceCriteria,
    TrialWindow,
    SiteVerdict,
    SwitchRecord,
    WithdrawalRecord,
    CurrentVersionChangeRecord,
    ComparisonBundle,
    SiteComparison,
)
from grid_dispatch_rag.strategy_trial_release.orchestrator import (  # noqa: F401
    ThresholdCutover as Cutover,
    TrialReleaseOrchestrator as StrategyTrialService,
)

__all__ = [name for name in vars() if not name.startswith("_")]
