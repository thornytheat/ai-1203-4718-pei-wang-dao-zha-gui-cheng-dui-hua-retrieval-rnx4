"""M8 策略试发（strategy_trial_release）验收测试。

覆盖任务书的六条硬性规则：
1. 同批标注对照在用/候选策略，回执给出实际启用站点；
2. 样本撤回 → 依赖它的达标结论立即失效；
3. 并发试发遇到在用策略换版 → 旧对照结果隔离，不得用于上线，重跑后才可裁决；
4. 切换失败 → 召回门限与置信度门限整对恢复原版（逐字段校验）；
5. 部分站点证据齐全且窗口关闭 → 系统逐站裁决，证据缺口顺延下一值班周期；
6. 回执哈希可校验、可原子落盘、可 JSON 往返。

另含基于 sample_data 真实检索链路的端到端演练与 HTTP 接口测试。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from grid_dispatch_rag.cli import main as cli_main
from grid_dispatch_rag.config import load_runtime_config
from grid_dispatch_rag.server import create_server
from grid_dispatch_rag.strategy_trial_release import (
    AcceptanceCriteria,
    AnnotationSample,
    ComparisonBundle,
    CurrentVersionChangeRecord,
    DECISION_DEFER_EVIDENCE_GAP,
    DECISION_DEFER_STALE_COMPARISON,
    DECISION_ENABLED,
    DECISION_REJECT_GATE_FAILED,
    DECISION_ROLLED_BACK,
    FRESHNESS_STALE_CURRENT_CHANGED,
    GATE_PASS,
    ROLE_CANDIDATE,
    ROLE_CURRENT,
    SameBatchComparisonRunner,
    SampleEvaluation,
    SiteComparisonPair,
    SiteEvidenceRequirement,
    StrategyVersion,
    ThresholdCutover,
    ThresholdPair,
    TrialBatch,
    TrialReceipt,
    TrialWindow,
    SwitchFault,
    SwitchVerificationError,
    RollbackFailureError,
    TrialReleaseOrchestrator,
    aggregate_site_comparison,
    run_scripted_trial,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
BATCH_PATH = SAMPLE_DIR / "strategy_trial_batch.json"
EVENTS_PATH = SAMPLE_DIR / "strategy_trial_drill_events.json"


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------

def make_strategy(
    version: str = "v1.0.0",
    kind: str = ROLE_CURRENT,
    *,
    recall: float = 0.04,
    confidence: float = 0.42,
    strategy_id: str = "pol",
) -> StrategyVersion:
    return StrategyVersion(
        strategy_id=strategy_id,
        version=version,
        kind=kind,
        thresholds=ThresholdPair(recall_threshold=recall, confidence_threshold=confidence),
        recall_policy={"min_recall_score": recall},
        synthesis_policy={"min_calibrated_confidence": confidence},
    )


def make_sample(
    sample_id: str,
    site_id: str = "SITE-A",
    *,
    operator_id: str = "OP-1",
    query: str | None = None,
    relevant: tuple[str, ...] = ("CL-1",),
) -> AnnotationSample:
    return AnnotationSample(
        sample_id=sample_id,
        site_id=site_id,
        operator_id=operator_id,
        query=query or f"查询 {sample_id} 倒闸操作步骤",
        relevant_clause_ids=relevant,
        as_of="2026-12-04T08:00:00Z",
    )


def make_window(
    closes: str = "2026-12-04T10:00:00Z",
    next_cycle: str = "DUTY-20261204-NIGHT",
) -> TrialWindow:
    return TrialWindow(
        window_id="WIN-T",
        duty_cycle="DUTY-20261204-DAY",
        opens_at="2026-12-04T08:00:00Z",
        closes_at=closes,
        next_duty_cycle=next_cycle,
    )


def make_acceptance(**overrides) -> AcceptanceCriteria:
    params = dict(
        min_mean_recall_at_k=0.9,
        min_confidence_pass_rate=0.8,
        min_samples_per_site=2,
    )
    params.update(overrides)
    return AcceptanceCriteria(**params)


def make_batch(
    samples: list[AnnotationSample] | tuple[AnnotationSample, ...],
    *,
    requirements: list[SiteEvidenceRequirement] | tuple[SiteEvidenceRequirement, ...] = (),
    acceptance: AcceptanceCriteria | None = None,
    window: TrialWindow | None = None,
    current: StrategyVersion | None = None,
    candidate: StrategyVersion | None = None,
    batch_id: str = "BATCH-T",
    revision: int = 1,
) -> TrialBatch:
    return TrialBatch(
        batch_id=batch_id,
        samples=tuple(samples),
        current_strategy=current or make_strategy(),
        candidate_strategy=candidate or make_strategy("v2.0.0-cand", ROLE_CANDIDATE, recall=0.035, confidence=0.40),
        window=window or make_window(),
        acceptance=acceptance or make_acceptance(),
        site_requirements=tuple(requirements),
        revision=revision,
    )


def make_eval(
    sample_id: str,
    site_id: str = "SITE-A",
    *,
    recall: float = 1.0,
    confidence: float = 0.9,
    conf_gate: float = 0.42,
    retrieved: tuple[str, ...] = ("CL-1",),
    relevant: tuple[str, ...] = ("CL-1",),
    answer_status: str = "ANSWERED",
) -> SampleEvaluation:
    return SampleEvaluation(
        sample_id=sample_id,
        site_id=site_id,
        strategy_fingerprint="fp-test",
        retrieved_clause_ids=retrieved,
        retrieved_scores=(1.0,) * len(retrieved),
        relevant_clause_ids=relevant,
        recall_at_k=recall,
        relevant_recall_hit=recall >= 1.0 - 1e-9,
        confidence=confidence,
        confidence_pass=confidence >= conf_gate,
        answer_status=answer_status,
        used_k=5,
    )


def make_comparison(
    batch: TrialBatch,
    site_id: str,
    role: str,
    strategy: StrategyVersion,
    evaluations: list[SampleEvaluation] | tuple[SampleEvaluation, ...],
    *,
    evaluated_at: str = "2026-12-04T09:00:00Z",
) -> "object":
    return aggregate_site_comparison(
        batch=batch,
        site_id=site_id,
        role=role,
        strategy=strategy,
        evaluations=tuple(evaluations),
        quality_summary=None,
        acceptance=batch.acceptance,
        evaluated_at=evaluated_at,
    )


def make_bundle(
    batch: TrialBatch,
    current: StrategyVersion,
    candidate: StrategyVersion,
    outcomes: dict[str, tuple[list[SampleEvaluation], list[SampleEvaluation]]],
    *,
    created_at: str = "2026-12-04T09:00:00Z",
) -> ComparisonBundle:
    pairs = []
    for site_id, (current_evals, candidate_evals) in outcomes.items():
        pairs.append(
            SiteComparisonPair(
                site_id=site_id,
                current=make_comparison(batch, site_id, ROLE_CURRENT, current, current_evals),
                candidate=make_comparison(batch, site_id, ROLE_CANDIDATE, candidate, candidate_evals),
            )
        )
    return ComparisonBundle(
        batch_id=batch.batch_id,
        batch_revision=batch.revision,
        created_at=created_at,
        pinned_current=current,
        candidate=candidate,
        pairs=tuple(pairs),
    )


def two_passing_evals(site: str, prefix: str = "S") -> tuple[list[SampleEvaluation], list[SampleEvaluation]]:
    ids = [f"{prefix}-1", f"{prefix}-2"]
    current_evals = [make_eval(sid, site, confidence=0.88, conf_gate=0.42) for sid in ids]
    candidate_evals = [make_eval(sid, site, confidence=0.92, conf_gate=0.40) for sid in ids]
    return current_evals, candidate_evals


# ---------------------------------------------------------------------------
# 门限对切换 / 成对回滚
# ---------------------------------------------------------------------------

class TestThresholdCutover(unittest.TestCase):
    def test_switch_success_replaces_pair_once(self) -> None:
        cutover = ThresholdCutover(ThresholdPair(0.04, 0.42))
        target = ThresholdPair(0.035, 0.40)
        record = cutover.switch(target, site_id="SITE-A", switch_id="SW-1")
        self.assertTrue(record.verification_passed)
        self.assertFalse(record.rolled_back)
        self.assertEqual(cutover.active_pair.as_tuple(), (0.035, 0.40))
        self.assertEqual(cutover.revision, 1)

    def test_switch_failure_restores_recall_and_confidence_together(self) -> None:
        """规则 4：切换失败时召回与置信度门限必须一起恢复到原版（逐字段相等）。"""
        original = ThresholdPair(0.045, 0.42)  # 模拟在用换版后的原版门限对
        cutover = ThresholdCutover(original)
        target = ThresholdPair(0.035, 0.40)
        writes: list[ThresholdPair] = []
        cutover._sink = lambda pair: writes.append(pair)  # type: ignore[assignment]

        def failing_verify(_pair: ThresholdPair, _site: str) -> None:
            raise SwitchVerificationError("POST_SWITCH_VERIFY_FAILED", "探针不一致")

        record = cutover.switch(
            target,
            site_id="SUB-10KV-NANQIAO",
            switch_id="SW-NQ",
            verify=failing_verify,
        )

        self.assertFalse(record.verification_passed)
        self.assertEqual(record.failure_code, "POST_SWITCH_VERIFY_FAILED")
        self.assertTrue(record.rolled_back)
        self.assertTrue(record.restore_verified)
        self.assertTrue(record.pair_restored_exactly)
        # 运行态门限对两个字段都必须等于原版，不允许只恢复一个
        self.assertEqual(cutover.active_pair.recall_threshold, original.recall_threshold)
        self.assertEqual(cutover.active_pair.confidence_threshold, original.confidence_threshold)
        self.assertEqual(cutover.active_pair.as_tuple(), original.as_tuple())
        self.assertEqual(record.original_pair.as_tuple(), (0.045, 0.42))
        self.assertEqual(record.restored_pair.as_tuple(), (0.045, 0.42))  # type: ignore[union-attr]
        # 下发记录里最后一次写入必须是完整原版对（原子整对替换）
        self.assertEqual(writes[-1].as_tuple(), (0.045, 0.42))
        self.assertEqual(writes[0].as_tuple(), (0.035, 0.40))

    def test_rollback_failure_is_loud(self) -> None:
        def always_fail(_pair: ThresholdPair) -> None:
            raise OSError("config sink down")

        def failing_verify(_pair: ThresholdPair, _site: str) -> None:
            raise SwitchVerificationError("X", "verify failed")

        cutover = ThresholdCutover(ThresholdPair(0.04, 0.42), sink=always_fail)
        with self.assertRaises(RollbackFailureError):
            cutover.switch(
                ThresholdPair(0.03, 0.5),
                site_id="SITE-A",
                verify=failing_verify,
            )

    def test_threshold_pair_validation(self) -> None:
        with self.assertRaises(ValueError):
            ThresholdPair(0.04, 1.5)
        with self.assertRaises(ValueError):
            ThresholdPair(-0.1, 0.4)


# ---------------------------------------------------------------------------
# 样本撤回 → 结论立即失效
# ---------------------------------------------------------------------------

class TestWithdrawalInvalidation(unittest.TestCase):
    def _orch_with_bundle(self, batch: TrialBatch) -> TrialReleaseOrchestrator:
        current = batch.current_strategy
        candidate = batch.candidate_strategy
        sample_ids = [sample.sample_id for sample in batch.samples_for_site("SITE-A")]
        current_evals = [make_eval(sid, "SITE-A", confidence=0.88, conf_gate=0.42) for sid in sample_ids]
        candidate_evals = [make_eval(sid, "SITE-A", confidence=0.92, conf_gate=0.40) for sid in sample_ids]
        outcomes = {
            "SITE-A": (current_evals, candidate_evals),
        }
        bundle = make_bundle(batch, current, candidate, outcomes)
        orch = TrialReleaseOrchestrator(batch)
        orch.attach_bundle(bundle)
        return orch

    def test_withdrawal_immediately_invalidates_dependent_conclusions(self) -> None:
        # 证据清单只强制 a2；a1 是同批对照中的额外样本，但结论依赖 a1+a2 全部支撑样本
        samples = [make_sample("A1"), make_sample("A2")]
        batch = make_batch(
            samples,
            requirements=[SiteEvidenceRequirement("SITE-A", ("A2",))],
        )
        orch = self._orch_with_bundle(batch)
        candidate_conclusion = orch.bundle.pair_for("SITE-A").candidate.conclusion_id  # type: ignore[union-attr]
        current_conclusion = orch.bundle.pair_for("SITE-A").current.conclusion_id  # type: ignore[union-attr]

        record = orch.withdraw_sample("A1", reason="标注撤回", at="2026-12-04T09:20:00Z")

        # 立即失效：撤回记录与台账同步可见，不等待裁决
        self.assertIn(candidate_conclusion, record.invalidated_conclusion_ids)
        self.assertIn(current_conclusion, record.invalidated_conclusion_ids)
        self.assertEqual(
            orch.invalidation_ledger[candidate_conclusion],
            ("A1",),
        )
        self.assertEqual(orch.batch.revision, 2)
        self.assertTrue(orch.batch.get_sample("A1").is_withdrawn)

        receipt = orch.adjudicate(now="2026-12-04T10:05:00Z", perform_switch=False)
        verdict = receipt.site_verdicts[0]
        self.assertEqual(verdict.decision, DECISION_DEFER_EVIDENCE_GAP)
        self.assertNotEqual(verdict.decision, DECISION_ENABLED)
        self.assertNotIn("SITE-A", receipt.enabled_sites)
        self.assertTrue(any("立即失效" in reason for reason in verdict.reasons))
        self.assertEqual(receipt.window_status, "CLOSED")
        self.assertEqual(verdict.defer_duty_cycle, "DUTY-20261204-NIGHT")

    def test_withdrawal_of_required_sample_creates_evidence_gap(self) -> None:
        samples = [make_sample("A1"), make_sample("A2")]
        batch = make_batch(
            samples,
            requirements=[SiteEvidenceRequirement("SITE-A", ("A1", "A2"))],
        )
        orch = self._orch_with_bundle(batch)
        orch.withdraw_sample("A2", reason="样本撤回", at="2026-12-04T09:25:00Z")
        receipt = orch.adjudicate(now="2026-12-04T10:05:00Z", perform_switch=False)
        verdict = receipt.site_verdicts[0]
        self.assertEqual(verdict.decision, DECISION_DEFER_EVIDENCE_GAP)
        self.assertEqual(verdict.withdrawn_sample_ids, ("A2",))
        self.assertFalse(verdict.evidence_complete)
        self.assertEqual(receipt.enabled_sites, ())

    def test_withdrawal_is_idempotent(self) -> None:
        samples = [make_sample("A1"), make_sample("A2")]
        batch = make_batch(samples)
        orch = self._orch_with_bundle(batch)
        first = orch.withdraw_sample("A1", at="2026-12-04T09:20:00Z")
        second = orch.withdraw_sample("A1", at="2026-12-04T09:21:00Z")
        self.assertEqual(first.at, second.at)
        self.assertEqual(len(orch.withdrawal_records), 1)


# ---------------------------------------------------------------------------
# 在用策略换版 → 旧对照隔离 → 同批重跑恢复
# ---------------------------------------------------------------------------

class TestCurrentVersionChangeStaleness(unittest.TestCase):
    def _orch(self) -> tuple[TrialReleaseOrchestrator, TrialBatch, StrategyVersion, StrategyVersion]:
        samples = [make_sample("A1"), make_sample("A2")]
        current_v1 = make_strategy("v1.0.0", ROLE_CURRENT, recall=0.04, confidence=0.42)
        candidate = make_strategy("v2.0.0-cand", ROLE_CANDIDATE, recall=0.035, confidence=0.40)
        batch = make_batch(samples, current=current_v1, candidate=candidate)
        bundle_v1 = make_bundle(
            batch, current_v1, candidate, {"SITE-A": two_passing_evals("SITE-A")}
        )
        orch = TrialReleaseOrchestrator(batch)
        orch.attach_bundle(bundle_v1)
        return orch, batch, current_v1, candidate

    def test_old_comparison_quarantined_after_current_version_change(self) -> None:
        orch, _batch, current_v1, _candidate = self._orch()
        self.assertEqual(orch.comparison_freshness(), "FRESH")

        current_v11 = make_strategy("v1.1.0", ROLE_CURRENT, recall=0.045, confidence=0.42)
        change = orch.report_current_strategy_change(
            current_v11, at="2026-12-04T09:35:00Z", note="在用策略换版"
        )
        self.assertEqual(orch.comparison_freshness(), FRESHNESS_STALE_CURRENT_CHANGED)
        self.assertEqual(
            change.quarantined_bundle_fingerprint,
            orch.bundle.pinned_current.fingerprint,  # type: ignore[union-attr]
        )
        self.assertEqual(change.previous_label, current_v1.version_label)
        self.assertEqual(change.next_label, current_v11.version_label)

        receipt = orch.adjudicate(now="2026-12-04T10:05:00Z", perform_switch=False)
        self.assertEqual(receipt.comparison_status, FRESHNESS_STALE_CURRENT_CHANGED)
        self.assertFalse(receipt.comparison_fresh)
        self.assertEqual(receipt.enabled_sites, ())
        verdict = receipt.site_verdicts[0]
        self.assertEqual(verdict.decision, DECISION_DEFER_STALE_COMPARISON)
        self.assertFalse(verdict.comparison_fresh)
        self.assertTrue(any("旧对照结果已隔离" in r for r in verdict.reasons))

    def test_rerun_against_new_current_restores_freshness_and_enables(self) -> None:
        orch, batch, _current_v1, candidate = self._orch()
        current_v11 = make_strategy("v1.1.0", ROLE_CURRENT, recall=0.045, confidence=0.42)
        orch.report_current_strategy_change(current_v11, at="2026-12-04T09:35:00Z")

        # 模拟 comparator 用同批标注 + 新版在用策略重跑对照
        def fake_comparator(b: TrialBatch, live_current: StrategyVersion, cand: StrategyVersion) -> ComparisonBundle:
            self.assertIs(b, orch.batch)
            self.assertEqual(live_current.version, "v1.1.0")
            return make_bundle(b, live_current, cand, {"SITE-A": two_passing_evals("SITE-A")})

        orch._comparator = fake_comparator  # type: ignore[assignment]
        new_bundle = orch.run_comparison()
        self.assertEqual(new_bundle.pinned_current.version, "v1.1.0")
        self.assertEqual(orch.comparison_freshness(), "FRESH")

        receipt = orch.adjudicate(now="2026-12-04T10:05:00Z", perform_switch=False)
        self.assertTrue(receipt.comparison_fresh)
        self.assertEqual(receipt.enabled_sites, ("SITE-A",))
        self.assertEqual(receipt.site_verdicts[0].decision, DECISION_ENABLED)
        # 旧对照束进入历史，不被删除（审计可追溯）
        self.assertEqual(len(orch.bundle_history), 1)


# ---------------------------------------------------------------------------
# 多站点逐站裁决：证据齐全度 + 门限 + 窗口/值班周期
# ---------------------------------------------------------------------------

class TestPerSiteAdjudication(unittest.TestCase):
    def test_partial_evidence_only_complete_sites_enabled(self) -> None:
        samples = [
            make_sample("A1", "SITE-A"), make_sample("A2", "SITE-A"),
            make_sample("B1", "SITE-B"), make_sample("B2", "SITE-B"),
            make_sample("C1", "SITE-C"), make_sample("C2", "SITE-C"),
        ]
        requirements = [
            SiteEvidenceRequirement("SITE-A", ("A1", "A2")),
            SiteEvidenceRequirement("SITE-B", ("B1", "B2", "B3")),  # B3 标注缺失
            SiteEvidenceRequirement("SITE-C", ("C1", "C2")),
        ]
        batch = make_batch(samples, requirements=requirements)
        current = batch.current_strategy
        candidate = batch.candidate_strategy
        outcomes = {
            "SITE-A": two_passing_evals("SITE-A", "A"),
            "SITE-B": two_passing_evals("SITE-B", "B"),
            # C 站候选召回不达标
            "SITE-C": (
                [make_eval("C1", "SITE-C", recall=1.0), make_eval("C2", "SITE-C", recall=1.0)],
                [
                    make_eval("C1", "SITE-C", recall=0.5, retrieved=("CL-OTHER",), relevant=("CL-1",)),
                    make_eval("C2", "SITE-C", recall=0.5, retrieved=("CL-OTHER",), relevant=("CL-1",)),
                ],
            ),
        }
        bundle = make_bundle(batch, current, candidate, outcomes)
        orch = TrialReleaseOrchestrator(batch)
        orch.attach_bundle(bundle)

        receipt = orch.adjudicate(now="2026-12-04T10:05:00Z", perform_switch=False)
        decisions = {v.site_id: v for v in receipt.site_verdicts}

        self.assertEqual(receipt.enabled_sites, ("SITE-A",))
        self.assertEqual(decisions["SITE-A"].decision, DECISION_ENABLED)
        self.assertEqual(decisions["SITE-B"].decision, DECISION_DEFER_EVIDENCE_GAP)
        self.assertIn("B3", decisions["SITE-B"].missing_sample_ids)
        self.assertEqual(decisions["SITE-B"].defer_duty_cycle, "DUTY-20261204-NIGHT")
        self.assertEqual(decisions["SITE-C"].decision, DECISION_REJECT_GATE_FAILED)
        self.assertEqual(decisions["SITE-C"].candidate_gate_status, "FAIL")
        self.assertTrue(any("RECALL_BELOW_GATE" in r for r in decisions["SITE-C"].reasons))
        self.assertEqual(receipt.window_status, "CLOSED")

    def test_window_status_semantics(self) -> None:
        window = make_window()
        self.assertEqual(window.status_at("2026-12-04T07:59:59Z"), "NOT_OPEN")
        self.assertEqual(window.status_at("2026-12-04T08:00:00Z"), "OPEN")
        self.assertEqual(window.status_at("2026-12-04T09:59:59Z"), "OPEN")
        self.assertEqual(window.status_at("2026-12-04T10:00:00Z"), "CLOSED")

    def test_switch_failure_site_excluded_while_other_site_enabled(self) -> None:
        samples = [
            make_sample("A1", "SITE-A"), make_sample("A2", "SITE-A"),
            make_sample("B1", "SITE-B"), make_sample("B2", "SITE-B"),
        ]
        batch = make_batch(samples)
        current = batch.current_strategy
        candidate = batch.candidate_strategy
        outcomes = {
            "SITE-A": two_passing_evals("SITE-A", "A"),
            "SITE-B": two_passing_evals("SITE-B", "B"),
        }
        bundle = make_bundle(batch, current, candidate, outcomes)
        orch = TrialReleaseOrchestrator(batch)
        orch.attach_bundle(bundle)

        receipt = orch.adjudicate(
            now="2026-12-04T10:05:00Z",
            switch_faults={"SITE-B": SwitchFault("POST_SWITCH_VERIFY_FAILED", "注入故障")},
        )
        decisions = {v.site_id: v for v in receipt.site_verdicts}
        self.assertEqual(receipt.enabled_sites, ("SITE-A",))
        self.assertEqual(decisions["SITE-A"].decision, DECISION_ENABLED)
        self.assertEqual(decisions["SITE-B"].decision, DECISION_ROLLED_BACK)
        self.assertTrue(decisions["SITE-B"].switch.pair_restored_exactly)  # type: ignore[union-attr]
        # B 站运行态门限已恢复原版（编排器保留了每站 cutover）
        cutover_b = orch.cutover_states["SITE-B"]
        self.assertEqual(cutover_b.active_pair.as_tuple(), current.thresholds.as_tuple())
        cutover_a = orch.cutover_states["SITE-A"]
        self.assertEqual(cutover_a.active_pair.as_tuple(), candidate.thresholds.as_tuple())


# ---------------------------------------------------------------------------
# 回执哈希 / 原子落盘 / 往返
# ---------------------------------------------------------------------------

class TestReceiptIntegrity(unittest.TestCase):
    def test_receipt_hash_atomic_write_and_roundtrip(self) -> None:
        samples = [make_sample("A1"), make_sample("A2")]
        batch = make_batch(samples)
        bundle = make_bundle(batch, batch.current_strategy, batch.candidate_strategy,
                             {"SITE-A": two_passing_evals("SITE-A")})
        orch = TrialReleaseOrchestrator(batch)
        orch.attach_bundle(bundle)
        receipt = orch.adjudicate(now="2026-12-04T10:05:00Z", perform_switch=False)

        self.assertTrue(receipt.verify_hash())
        self.assertEqual(receipt.enabled_sites, ("SITE-A",))
        payload = receipt.to_dict()
        self.assertEqual(payload["enabled_substations"], ["SITE-A"])
        self.assertEqual(payload["enabled_site_ids"], ["SITE-A"])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "receipt.json"
            written = receipt.write_atomic(path)
            self.assertTrue(written.is_file())
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(TrialReceipt.verify_dict(raw))
            restored = TrialReceipt.from_dict(raw)
            self.assertTrue(restored.verify_hash())
            self.assertEqual(restored.enabled_sites, ("SITE-A",))
            self.assertEqual(
                restored.site_verdicts[0].decision,
                receipt.site_verdicts[0].decision,
            )


# ---------------------------------------------------------------------------
# 真实检索链路 + 随仓样例批次的端到端演练
# ---------------------------------------------------------------------------

class TestShippedBatchEndToEnd(unittest.TestCase):
    def test_runner_uses_same_batch_for_both_strategies_and_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from grid_dispatch_rag.strategy_trial_release.drill import build_trial_runner

            runner = build_trial_runner(sample_dir=SAMPLE_DIR, db_path=Path(tmp) / "trial.sqlite")
            batch = json.loads(BATCH_PATH.read_text(encoding="utf-8"))
            trial_batch = TrialBatch.from_dict(batch)
            bundle = runner.compare(
                trial_batch,
                trial_batch.current_strategy,
                trial_batch.candidate_strategy,
            )

            self.assertEqual({p.site_id for p in bundle.pairs}, {
                "SUB-35KV-DONGCHENG",
                "SUB-10KV-NANQIAO",
                "SUB-110KV-SHUNING",
            })
            for pair in bundle.pairs:
                self.assertEqual(
                    pair.current.sample_ids,
                    pair.candidate.sample_ids,
                    "同批标注必须以完全相同的样本集合对照",
                )
                self.assertEqual(pair.current.batch_revision, 1)
                # 8 条标注在初始批次全部有效，三站候选策略均达标且相关条款全部命中
                self.assertEqual(pair.candidate.gate_status, GATE_PASS, pair.candidate.gate_reasons)
                self.assertEqual(pair.candidate.mean_recall_at_k, 1.0)
                self.assertEqual(pair.current.gate_status, GATE_PASS)
                self.assertEqual(pair.current.mean_recall_at_k, 1.0)

    def test_scripted_drill_receipt_has_expected_enabled_sites_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipt_path = Path(tmp) / "receipt.json"
            receipt = run_scripted_trial(
                batch_path=BATCH_PATH,
                events_path=EVENTS_PATH,
                receipt_path=receipt_path,
                sample_dir=SAMPLE_DIR,
                db_path=Path(tmp) / "trial.sqlite",
            )
            # 回执核心结论：只有枢纽站实际启用
            self.assertEqual(receipt.enabled_sites, ("SUB-110KV-SHUNING",))
            decisions = {v.site_id: v for v in receipt.site_verdicts}

            dc = decisions["SUB-35KV-DONGCHENG"]
            self.assertEqual(dc.decision, DECISION_DEFER_EVIDENCE_GAP)
            self.assertIn("T-DC-04", dc.withdrawn_sample_ids)
            self.assertEqual(dc.defer_duty_cycle, "DUTY-20261204-NIGHT")
            # 撤回事件确实登记了初始达标结论的失效
            withdrawal = receipt.withdrawals[0]
            self.assertEqual(withdrawal.sample_id, "T-DC-04")
            self.assertTrue(withdrawal.invalidated_conclusion_ids)

            nq = decisions["SUB-10KV-NANQIAO"]
            self.assertEqual(nq.decision, DECISION_ROLLED_BACK)
            self.assertIsNotNone(nq.switch)
            self.assertTrue(nq.switch.rolled_back)
            self.assertTrue(nq.switch.pair_restored_exactly)
            # 回滚原版是换版后在用 v1.1.0 的门限对 (0.045, 0.42)
            self.assertEqual(nq.switch.restored_pair.as_tuple(), (0.045, 0.42))  # type: ignore[union-attr]

            sn = decisions["SUB-110KV-SHUNING"]
            self.assertEqual(sn.decision, DECISION_ENABLED)
            self.assertTrue(sn.comparison_fresh)
            # 换版后已用同批重跑，钉住版本与在线版本同为 v1.1.0
            self.assertEqual(receipt.pinned_current_strategy.version, "v1.1.0")  # type: ignore[union-attr]
            self.assertEqual(receipt.current_strategy.version, "v1.1.0")
            self.assertTrue(receipt.comparison_fresh)

            # 换版事件隔离了旧对照
            self.assertEqual(len(receipt.version_changes), 1)
            self.assertEqual(
                receipt.version_changes[0].action,
                "OLD_COMPARISON_QUARANTINED",
            )

            # 落盘回执可校验、可往返
            raw = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertTrue(TrialReceipt.verify_dict(raw))
            self.assertEqual(raw["enabled_sites"], ["SUB-110KV-SHUNING"])
            restored = TrialReceipt.from_dict(raw)
            self.assertTrue(restored.verify_hash())

    def test_cli_trial_release_exit_zero_and_prints_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--data-dir",
                        str(data_dir),
                        "trial-release",
                        "--batch",
                        str(BATCH_PATH),
                        "--events",
                        str(EVENTS_PATH),
                        "--receipt",
                        str(Path(tmp) / "cli_receipt.json"),
                        "--trial-db",
                        str(Path(tmp) / "cli_trial.sqlite"),
                        "--sample-dir",
                        str(SAMPLE_DIR),
                    ]
                )
            self.assertEqual(rc, 0)
            printed = json.loads(buf.getvalue())
            self.assertEqual(printed["enabled_sites"], ["SUB-110KV-SHUNING"])
            self.assertTrue(printed["receipt_sha256"])


# ---------------------------------------------------------------------------
# HTTP 接口
# ---------------------------------------------------------------------------

class TestTrialHttpApi(unittest.TestCase):
    def test_http_release_endpoint_returns_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = load_runtime_config(
                config_dir=PROJECT_ROOT / "configs",
                data_dir=Path(tmp) / "data",
                db_path=Path(tmp) / "e2e.sqlite",
            )
            httpd = create_server("127.0.0.1", 0, config=config, sample_dir=SAMPLE_DIR)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                batch_payload = json.loads(BATCH_PATH.read_text(encoding="utf-8"))
                events_payload = json.loads(EVENTS_PATH.read_text(encoding="utf-8"))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/strategy/trial/release",
                    data=json.dumps(
                        {"batch": batch_payload, "events": events_payload}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                receipt = body["receipt"]
                self.assertEqual(receipt["enabled_sites"], ["SUB-110KV-SHUNING"])
                self.assertTrue(receipt["receipt_sha256"])

                # 路由清单包含新端点
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/routes", timeout=5
                ) as resp:
                    routes = {item["path"] for item in json.loads(resp.read().decode())["routes"]}
                self.assertIn("/api/strategy/trial/release", routes)
                self.assertIn("/api/strategy/trial/compare", routes)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=3)


# ---------------------------------------------------------------------------
# 并发撤回冒烟：锁保护下事件不丢失、批次修订号一致
# ---------------------------------------------------------------------------

class TestConcurrentWithdrawalSmoke(unittest.TestCase):
    def test_concurrent_withdrawals_all_recorded(self) -> None:
        sample_ids = [f"X{i:02d}" for i in range(8)]
        samples = [make_sample(sid, "SITE-X") for sid in sample_ids]
        batch = make_batch(
            samples,
            acceptance=make_acceptance(min_samples_per_site=2),
        )
        orch = TrialReleaseOrchestrator(batch)

        errors: list[BaseException] = []

        def withdraw(sid: str) -> None:
            try:
                orch.withdraw_sample(sid, reason="并发撤回", at="2026-12-04T09:20:00Z")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=withdraw, args=(sid,)) for sid in sample_ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(orch.withdrawal_records), 8)
        self.assertEqual(orch.batch.revision, 9)
        self.assertTrue(all(s.is_withdrawn for s in orch.batch.samples))


# ---------------------------------------------------------------------------
# 服务门面（strategy_trial_release.service 与兼容包 strategy_trial.service）
# ---------------------------------------------------------------------------

class TestServiceFacade(unittest.TestCase):
    def test_service_run_paths_matches_scripted_drill(self) -> None:
        from grid_dispatch_rag.strategy_trial_release.service import (
            StrategyTrialReleaseService,
        )

        with tempfile.TemporaryDirectory() as tmp:
            service = StrategyTrialReleaseService(
                sample_dir=SAMPLE_DIR,
                db_path=Path(tmp) / "service.sqlite",
            )
            receipt = service.run_paths(
                BATCH_PATH,
                EVENTS_PATH,
                receipt_path=Path(tmp) / "facade_receipt.json",
            )
            self.assertEqual(receipt.enabled_sites, ("SUB-110KV-SHUNING",))
            self.assertTrue((Path(tmp) / "facade_receipt.json").is_file())

            # 兼容导入路径 grid_dispatch_rag.strategy_trial.service：
            # 其中 StrategyTrialService 是编排器的语义别名
            from grid_dispatch_rag.strategy_trial.service import (
                StrategyTrialService as AliasOrchestrator,
            )
            from grid_dispatch_rag.strategy_trial_release.orchestrator import (
                TrialReleaseOrchestrator,
            )

            self.assertIs(AliasOrchestrator, TrialReleaseOrchestrator)
            from grid_dispatch_rag.strategy_trial_release.service import (
                StrategyTrialService as FacadeAlias,
            )

            self.assertIs(FacadeAlias, StrategyTrialReleaseService)


if __name__ == "__main__":
    unittest.main()
