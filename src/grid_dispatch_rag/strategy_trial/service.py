"""``grid_dispatch_rag.strategy_trial.service`` 兼容再导出。"""

from grid_dispatch_rag.strategy_trial_release.orchestrator import (  # noqa: F401
    ThresholdCutover,
    TrialReleaseOrchestrator,
)
from grid_dispatch_rag.strategy_trial_release.evaluator import (  # noqa: F401
    SameBatchComparisonRunner,
    aggregate_site_comparison,
    non_inferiority_check,
)
from grid_dispatch_rag.strategy_trial_release.drill import (  # noqa: F401
    build_trial_runner,
    run_scripted_trial,
    run_inline_trial,
)

StrategyTrialService = TrialReleaseOrchestrator
