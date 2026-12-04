"""同批标注对照执行器：把同一批标注样本分别喂给在用/候选策略，复用现有

- :class:`~grid_dispatch_rag.scoped_clause_recall.ScopedClauseRecallService`（前置 ACL 过滤 + 三路召回融合）
- :class:`~grid_dispatch_rag.scoped_clause_recall.RetrievalQualityEvaluator`（NDCG/PR-AUC/F1，TRAP-43 安全语义）
- :class:`~grid_dispatch_rag.grounded_answer_synth.GroundedAnswerSynthesizer`（温度缩放置信度与门控）

确保“同批标注对照”不是另起一套打分：两条策略链路除策略参数外完全一致，
样本集合、查询文本、时间窗、操作员与站点均相同。
"""

from __future__ import annotations

import dataclasses
from typing import Any, Mapping, Sequence

from grid_dispatch_rag.grounded_answer_synth import GroundedAnswerSynthesizer, SynthesisPolicy
from grid_dispatch_rag.procedure_ver_index import ProcedureVersionIndex
from grid_dispatch_rag.scoped_clause_recall import (
    RecallPolicy,
    RetrievalQualityEvaluator,
    ScopedClauseRecallService,
)
from grid_dispatch_rag.substation_acl_store import SubstationAclStore
from grid_dispatch_rag.turn_context_resolver import TurnContextResolver

from grid_dispatch_rag.strategy_trial_release.contracts import (
    GATE_FAIL,
    GATE_INCONCLUSIVE,
    GATE_PASS,
    ROLE_CANDIDATE,
    ROLE_CURRENT,
    AcceptanceCriteria,
    AnnotationSample,
    ComparisonBundle,
    SampleEvaluation,
    SiteComparison,
    SiteComparisonPair,
    StrategyVersion,
    TrialBatch,
    utc_now_iso,
)

_RECALL_FIELDS = {field.name for field in dataclasses.fields(RecallPolicy)}
_SYNTH_FIELDS = {field.name for field in dataclasses.fields(SynthesisPolicy)}


def _filter_known(payload: Mapping[str, Any], known: set[str]) -> dict[str, Any]:
    return {key: value for key, value in dict(payload or {}).items() if key in known}


def build_recall_policy(strategy: StrategyVersion) -> RecallPolicy:
    """从策略版本的 recall_policy 字典构造现有 RecallPolicy（未知键忽略，缺省走默认）。"""
    return RecallPolicy(**_filter_known(strategy.recall_policy, _RECALL_FIELDS))


def build_synthesis_policy(strategy: StrategyVersion) -> SynthesisPolicy:
    return SynthesisPolicy(**_filter_known(strategy.synthesis_policy, _SYNTH_FIELDS))


def aggregate_site_comparison(
    *,
    batch: TrialBatch,
    site_id: str,
    role: str,
    strategy: StrategyVersion,
    evaluations: Sequence[SampleEvaluation],
    quality_summary: Any | None,
    acceptance: AcceptanceCriteria,
    evaluated_at: str | None = None,
) -> SiteComparison:
    """把站点内单样本评测聚合成达标结论，并登记其依赖的全部样本 ID。"""
    evaluated_at = evaluated_at or utc_now_iso()
    sample_ids = tuple(item.sample_id for item in evaluations)
    supporting = sample_ids  # 结论由该站本修订版全部在评样本共同支撑

    if not evaluations:
        gate_status = GATE_INCONCLUSIVE
        reasons = ("EMPTY_SITE_EVAL_BATCH: 站点没有可评估的有效标注样本",)
        mean_recall = hit_rate = mean_conf = conf_pass_rate = ndcg = macro_f1 = 0.0
    else:
        mean_recall = sum(item.recall_at_k for item in evaluations) / len(evaluations)
        hit_rate = sum(1.0 if item.relevant_recall_hit else 0.0 for item in evaluations) / len(
            evaluations
        )
        mean_conf = sum(item.confidence for item in evaluations) / len(evaluations)
        conf_pass_rate = sum(1.0 if item.confidence_pass else 0.0 for item in evaluations) / len(
            evaluations
        )
        ndcg = float(getattr(quality_summary, "mean_ndcg_at_k", 0.0) or 0.0)
        macro_f1 = float(getattr(quality_summary, "macro_f1", 0.0) or 0.0)
        reasons = []
        if len(evaluations) < acceptance.min_samples_per_site:
            reasons.append(
                f"INSUFFICIENT_SAMPLE_COUNT: 有效样本 {len(evaluations)} < "
                f"门限要求 {acceptance.min_samples_per_site}"
            )
        if mean_recall + 1e-12 < acceptance.min_mean_recall_at_k:
            reasons.append(
                f"RECALL_BELOW_GATE: mean_recall@k={mean_recall:.4f} < "
                f"{acceptance.min_mean_recall_at_k:.2f}"
            )
        if conf_pass_rate + 1e-12 < acceptance.min_confidence_pass_rate:
            reasons.append(
                f"CONFIDENCE_PASS_RATE_BELOW_GATE: {conf_pass_rate:.4f} < "
                f"{acceptance.min_confidence_pass_rate:.2f}"
            )
        if hit_rate + 1e-12 < acceptance.min_recall_hit_rate:
            reasons.append(
                f"RECALL_HIT_RATE_BELOW_GATE: {hit_rate:.4f} < "
                f"{acceptance.min_recall_hit_rate:.2f}"
            )
        gate_status = GATE_PASS if not reasons else GATE_FAIL

    conclusion_id = (
        f"CONC-{batch.batch_id}-r{batch.revision}-{site_id}-{role}-{strategy.fingerprint[:10]}"
    )
    return SiteComparison(
        conclusion_id=conclusion_id,
        batch_id=batch.batch_id,
        batch_revision=batch.revision,
        site_id=site_id,
        role=role,
        strategy=strategy,
        sample_ids=sample_ids,
        supporting_sample_ids=supporting,
        sample_count=len(evaluations),
        mean_recall_at_k=mean_recall,
        recall_hit_rate=hit_rate,
        mean_confidence=mean_conf,
        confidence_pass_rate=conf_pass_rate,
        mean_ndcg_at_k=ndcg,
        macro_f1=macro_f1,
        gate_status=gate_status,
        gate_reasons=tuple(reasons),
        acceptance=acceptance,
        evaluated_at=evaluated_at,
        sample_evaluations=tuple(evaluations),
    )


class SameBatchComparisonRunner:
    """用同一批标注、同一评测链路对照两个策略版本。"""

    def __init__(
        self,
        acl_store: SubstationAclStore,
        proc_index: ProcedureVersionIndex,
        *,
        k: int | None = None,
        resolver: TurnContextResolver | None = None,
        evaluator: RetrievalQualityEvaluator | None = None,
        clock: Any | None = None,
    ) -> None:
        self._acl_store = acl_store
        self._proc_index = proc_index
        self._k_override = k
        self._resolver = resolver or TurnContextResolver()
        self._evaluator = evaluator or RetrievalQualityEvaluator()
        self._clock = clock or utc_now_iso

    def compare(
        self,
        batch: TrialBatch,
        current: StrategyVersion,
        candidate: StrategyVersion,
    ) -> ComparisonBundle:
        pairs: list[SiteComparisonPair] = []
        for site_id in batch.site_ids():
            site_samples = [
                sample
                for sample in batch.samples_for_site(site_id, active_only=True)
            ]
            current_comp = self._evaluate_strategy(
                batch=batch,
                site_id=site_id,
                samples=site_samples,
                strategy=current,
                role=ROLE_CURRENT,
            )
            candidate_comp = self._evaluate_strategy(
                batch=batch,
                site_id=site_id,
                samples=site_samples,
                strategy=candidate,
                role=ROLE_CANDIDATE,
            )
            pairs.append(SiteComparisonPair(site_id=site_id, current=current_comp, candidate=candidate_comp))
        return ComparisonBundle(
            batch_id=batch.batch_id,
            batch_revision=batch.revision,
            created_at=self._clock(),
            pinned_current=current,
            candidate=candidate,
            pairs=tuple(pairs),
            comparator=self.__class__.__name__,
        )

    def _evaluate_strategy(
        self,
        *,
        batch: TrialBatch,
        site_id: str,
        samples: Sequence[AnnotationSample],
        strategy: StrategyVersion,
        role: str,
    ) -> SiteComparison:
        k = int(self._k_override or batch.k or strategy.recall_policy.get("top_k", 5) or 5)
        recall_policy = build_recall_policy(strategy)
        synthesis_policy = build_synthesis_policy(strategy)
        recall_service = ScopedClauseRecallService(
            acl_store=self._acl_store,
            proc_index=self._proc_index,
            policy=recall_policy,
        )
        synthesizer = GroundedAnswerSynthesizer(policy=synthesis_policy)

        evaluations: list[SampleEvaluation] = []
        predictions: list[list[tuple[str, float]]] = []
        ground_truths: list[set[str]] = []

        for sample in samples:
            resolved = self._resolver.resolve_turn(sample.query)
            outcome = recall_service.recall(
                resolved,
                operator_id=sample.operator_id,
                substation_id=sample.site_id,
                as_of=sample.as_of,
                policy_override=recall_policy,
            )
            ranked = [(hit.clause_id, float(hit.final_score)) for hit in outcome.hits]
            retrieved_ids = tuple(cid for cid, _ in ranked[:k])
            relevant = set(sample.relevant_clause_ids)
            recall_at_k = (
                len(set(retrieved_ids) & relevant) / len(relevant) if relevant else 1.0
            )
            answer = synthesizer.synthesize(resolved, outcome)
            confidence_pass = (
                answer.calibrated_confidence
                >= float(strategy.thresholds.confidence_threshold) - 1e-12
            )
            evaluations.append(
                SampleEvaluation(
                    sample_id=sample.sample_id,
                    site_id=site_id,
                    strategy_fingerprint=strategy.fingerprint,
                    retrieved_clause_ids=retrieved_ids,
                    retrieved_scores=tuple(score for _, score in ranked[:k]),
                    relevant_clause_ids=tuple(sample.relevant_clause_ids),
                    recall_at_k=recall_at_k,
                    relevant_recall_hit=recall_at_k >= 1.0 - 1e-9,
                    confidence=float(answer.calibrated_confidence),
                    confidence_pass=confidence_pass,
                    answer_status=answer.answer_status,
                    used_k=k,
                )
            )
            predictions.append(ranked)
            ground_truths.append(relevant)

        if predictions:
            quality = self._evaluator.evaluate_batch(
                predictions,  # type: ignore[arg-type]
                ground_truths,
                k=k,
                score_threshold=0.0,
            )
        else:
            quality = None

        return aggregate_site_comparison(
            batch=batch,
            site_id=site_id,
            role=role,
            strategy=strategy,
            evaluations=evaluations,
            quality_summary=quality,
            acceptance=batch.acceptance,
            evaluated_at=self._clock(),
        )


def non_inferiority_check(
    candidate: SiteComparison,
    current: SiteComparison,
    acceptance: AcceptanceCriteria,
) -> tuple[bool, tuple[str, ...]]:
    """候选相对在用策略的非劣性对照（同批样本、同口径指标）。"""
    reasons: list[str] = []
    if candidate.mean_recall_at_k + acceptance.recall_tolerance + 1e-12 < current.mean_recall_at_k:
        reasons.append(
            f"RECALL_REGRESSION: candidate={candidate.mean_recall_at_k:.4f} "
            f"current={current.mean_recall_at_k:.4f} tolerance={acceptance.recall_tolerance:.2f}"
        )
    if (
        candidate.confidence_pass_rate
        + acceptance.confidence_tolerance
        + 1e-12
        < current.confidence_pass_rate
    ):
        reasons.append(
            f"CONFIDENCE_REGRESSION: candidate={candidate.confidence_pass_rate:.4f} "
            f"current={current.confidence_pass_rate:.4f}"
        )
    return (not reasons), tuple(reasons)
