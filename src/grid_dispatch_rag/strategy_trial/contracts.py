"""``grid_dispatch_rag.strategy_trial.contracts`` 兼容再导出。"""

from grid_dispatch_rag.strategy_trial_release.contracts import *  # noqa: F401,F403
from grid_dispatch_rag.strategy_trial_release.contracts import (  # noqa: F401
    ThresholdPair,
    AcceptanceCriteria,
    TrialWindow,
    AnnotationSample,
    SiteEvidenceRequirement,
    StrategyVersion,
    TrialBatch,
    SampleEvaluation,
    SiteComparison,
    SiteComparisonPair,
    ComparisonBundle,
    WithdrawalRecord,
    CurrentVersionChangeRecord,
    SwitchFault,
    SwitchRecord,
    SiteVerdict,
    TrialReceipt,
    TrialReleaseError,
    TrialNotReadyError,
    SwitchVerificationError,
    RollbackFailureError,
    load_trial_batch,
)
