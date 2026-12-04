"""策略试发编排器与门限对切换器。

落实四条安全裁决规则：

1. **样本撤回即时失效**：``withdraw_sample`` 立即把依赖该样本的达标结论登记到失效台账，
   裁决时不得再作为启用依据。
2. **在用策略换版隔离旧对照**：``report_current_strategy_change`` 更新在线在用版本，
   已钉住旧版本指纹的对照束立即标记为 ``STALE_CURRENT_VERSION_CHANGED``，
   未经同批重跑不得用于上线；``run_comparison`` 用新版在用策略重算后才恢复 FRESH。
3. **切换失败门限成对恢复**：:class:`ThresholdCutover` 把
   ``(召回门限, 置信度门限)`` 作为一个不可分割的状态整体替换；核验失败时在同一把锁内
   把整对门限原子恢复为切换前原版，并逐字段校验恢复结果。
4. **按站点证据裁决**：窗口关闭时，证据清单齐全且结论有效、对照新鲜、切换成功的站点才
   进入 ``enabled_sites``；证据缺口站点顺延到下一值班周期，绝不让证据缺口上线。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Mapping, Sequence

from grid_dispatch_rag.strategy_trial_release.contracts import (
    DECISION_DEFER_EVIDENCE_GAP,
    DECISION_DEFER_STALE_COMPARISON,
    DECISION_ENABLED,
    DECISION_REJECT_GATE_FAILED,
    DECISION_ROLLED_BACK,
    FRESHNESS_FRESH,
    FRESHNESS_NOT_PINNED,
    FRESHNESS_STALE_CURRENT_CHANGED,
    GATE_PASS,
    SCHEMA_VERSION,
    SAMPLE_WITHDRAWN,
    SwitchFault,
    SwitchRecord,
    SiteVerdict,
    ThresholdPair,
    TrialBatch,
    TrialReceipt,
    TrialNotReadyError,
    SwitchVerificationError,
    RollbackFailureError,
    ComparisonBundle,
    CurrentVersionChangeRecord,
    WithdrawalRecord,
    utc_now_iso,
)
from grid_dispatch_rag.strategy_trial_release.evaluator import non_inferiority_check


class ThresholdCutover:
    """站点级在线门限对切换器（线程安全）。

    状态单元是完整的 :class:`ThresholdPair`：``apply_pair`` 一次整体赋值，
    因此召回门限与置信度门限永远同时处于同一版本。
    """

    def __init__(
        self,
        initial: ThresholdPair,
        *,
        sink: Callable[[ThresholdPair], None] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        ThresholdPair.validate(initial)
        self._pair = initial
        self._sink = sink
        self._clock = clock or utc_now_iso
        self.revision = 0
        self.history: list[tuple[str, ThresholdPair, str]] = []
        self._lock = threading.RLock()

    @property
    def active_pair(self) -> ThresholdPair:
        return self._pair

    def snapshot(self) -> ThresholdPair:
        return self._pair

    def apply_pair(self, pair: ThresholdPair, *, action: str = "apply") -> int:
        """原子替换整对门限；可选 sink 做持久化/下发（sink 失败则状态不前进）。"""
        ThresholdPair.validate(pair)
        with self._lock:
            if self._sink is not None:
                self._sink(pair)
            self._pair = pair
            self.revision += 1
            self.history.append((self._clock(), pair, action))
            return self.revision

    @staticmethod
    def verify_pair(pair: ThresholdPair) -> None:
        """切换后内置核验：门限对合法且两个门限都在有效域内。"""
        ThresholdPair.validate(pair)
        if pair.recall_threshold <= 0.0:
            raise SwitchVerificationError(
                "RECALL_THRESHOLD_INVALID",
                f"召回门限必须为正，实际 {pair.recall_threshold}",
            )

    def switch(
        self,
        target: ThresholdPair,
        *,
        site_id: str,
        switch_id: str | None = None,
        attempt_no: int = 1,
        verify: Callable[[ThresholdPair, str], None] | None = None,
    ) -> SwitchRecord:
        """切换到候选门限对；任何核验失败都整对回滚到切换前原版。"""
        with self._lock:
            original = self._pair
            at = self._clock()
            record_id = switch_id or f"SW-{site_id}-r{self.revision + 1}"
            applied = False
            verification_passed = False
            failure_code: str | None = None
            failure_message: str | None = None
            rolled_back = False
            restored: ThresholdPair | None = None
            restore_verified = False

            try:
                self.apply_pair(target, action=f"switch:{site_id}")
                applied = True
                self.verify_pair(target)
                if verify is not None:
                    verify(target, site_id)
                verification_passed = True
            except SwitchVerificationError as exc:
                failure_code = exc.code
                failure_message = getattr(exc, "message", None) or str(exc)
            except Exception as exc:  # 下发/核验的任何意外都按切换失败处理并回滚
                failure_code = "SWITCH_EXCEPTION"
                failure_message = f"{type(exc).__name__}: {exc}"

            if not verification_passed:
                try:
                    self.apply_pair(original, action=f"rollback:{site_id}")
                    restored = self._pair
                    restore_verified = restored.as_tuple() == original.as_tuple()
                    rolled_back = restore_verified
                except Exception as exc:  # 回滚失败是安全红线
                    raise RollbackFailureError(
                        f"站点 {site_id} 切换失败后召回/置信度门限对回滚失败: {exc}"
                    ) from exc
                if not restore_verified:
                    raise RollbackFailureError(
                        f"站点 {site_id} 门限对回滚后与原版不一致: "
                        f"restored={restored!r} original={original!r}"
                    )

            return SwitchRecord(
                switch_id=record_id,
                site_id=site_id,
                attempt_no=attempt_no,
                at=at,
                target_version=getattr(target, "version_label", str(target)),
                original_pair=original,
                target_pair=target,
                applied=applied,
                verification_passed=verification_passed,
                failure_code=failure_code,
                failure_message=failure_message,
                rolled_back=rolled_back,
                restored_pair=restored,
                restore_verified=restore_verified,
            )


class TrialReleaseOrchestrator:
    """策略试发全流程编排：同批对照 → 事件注入 → 新鲜度/失效裁决 → 站点切换 → 回执。"""

    def __init__(
        self,
        batch: TrialBatch,
        *,
        current_strategy: Any | None = None,
        candidate_strategy: Any | None = None,
        comparator: Callable[[TrialBatch, Any, Any], ComparisonBundle] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.batch = batch
        self.window = batch.window
        self.acceptance = batch.acceptance
        self.live_current = current_strategy or batch.current_strategy
        self.candidate = candidate_strategy or batch.candidate_strategy
        self._comparator = comparator
        self._clock = clock or utc_now_iso
        self._lock = threading.RLock()

        self.bundle: ComparisonBundle | None = None
        self.bundle_history: list[ComparisonBundle] = []
        self.withdrawal_records: list[WithdrawalRecord] = []
        self.version_changes: list[CurrentVersionChangeRecord] = []
        self.switch_records: list[SwitchRecord] = []
        # conclusion_id -> 导致其失效的撤回样本 ID 集合
        self.invalidation_ledger: dict[str, tuple[str, ...]] = {}
        self.cutover_states: dict[str, ThresholdCutover] = {}
        self.event_log: list[dict[str, Any]] = []
        self.receipts: list[TrialReceipt] = []

    # -- 对照 --------------------------------------------------------------

    def run_comparison(self) -> ComparisonBundle:
        """用当前批次（含已撤回状态）与当前钉住的在用策略跑同批对照。"""
        with self._lock:
            if self._comparator is None:
                raise TrialNotReadyError(
                    "未提供 comparator：请注入 SameBatchComparisonRunner.compare 或 attach_bundle"
                )
            bundle = self._comparator(self.batch, self.live_current, self.candidate)
            self._adopt_bundle(bundle)
            self._log_event("comparison_run", {
                "batch_revision": self.batch.revision,
                "pinned_current": self.live_current.version_label,
                "fingerprint": self.live_current.fingerprint,
                "conclusions": [c.conclusion_id for c in bundle.all_comparisons()],
            })
            return bundle

    def attach_bundle(self, bundle: ComparisonBundle) -> None:
        """挂载外部（例如单测预置）对照束；其 pinned_current 应与本次对照的在用版本一致。"""
        with self._lock:
            self._adopt_bundle(bundle)

    def _adopt_bundle(self, bundle: ComparisonBundle) -> None:
        if self.bundle is not None:
            self.bundle_history.append(self.bundle)
        self.bundle = bundle

    def comparison_freshness(self) -> str:
        if self.bundle is None:
            return FRESHNESS_NOT_PINNED
        if self.bundle.pinned_current.fingerprint == self.live_current.fingerprint:
            return FRESHNESS_FRESH
        return FRESHNESS_STALE_CURRENT_CHANGED

    # -- 并发事件 ----------------------------------------------------------

    def withdraw_sample(
        self,
        sample_id: str,
        *,
        reason: str = "",
        at: str | None = None,
    ) -> WithdrawalRecord:
        """撤回标注样本，并立即失效所有依赖它的达标结论。"""
        with self._lock:
            sample = self.batch.get_sample(sample_id)
            at = at or self._clock()
            if sample.status == SAMPLE_WITHDRAWN:
                for record in self.withdrawal_records:
                    if record.sample_id == sample_id:
                        return record

            self.batch = self.batch.with_withdrawal(sample_id, at=at, reason=reason)

            invalidated_ids: list[str] = []
            if self.bundle is not None:
                for comparison in self.bundle.all_comparisons():
                    if sample_id in comparison.supporting_sample_ids:
                        prior = self.invalidation_ledger.get(comparison.conclusion_id, ())
                        merged = tuple(sorted(set(prior) | {sample_id}))
                        self.invalidation_ledger[comparison.conclusion_id] = merged
                        invalidated_ids.append(comparison.conclusion_id)

            record = WithdrawalRecord(
                sample_id=sample_id,
                site_id=sample.site_id,
                at=at,
                reason=reason or "标注样本撤回",
                invalidated_conclusion_ids=tuple(invalidated_ids),
            )
            self.withdrawal_records.append(record)
            self._log_event("sample_withdrawn", record.to_dict())
            return record

    def report_current_strategy_change(
        self,
        new_version: Any,
        *,
        at: str | None = None,
        note: str = "",
    ) -> CurrentVersionChangeRecord:
        """并发试发期间在用策略换版：更新在线版本并隔离旧对照结果。"""
        with self._lock:
            at = at or self._clock()
            previous = self.live_current
            quarantined_fp = self.bundle.pinned_current.fingerprint if self.bundle else None
            self.live_current = new_version
            record = CurrentVersionChangeRecord(
                at=at,
                previous_label=previous.version_label,
                next_label=new_version.version_label,
                previous_fingerprint=previous.fingerprint,
                next_fingerprint=new_version.fingerprint,
                note=note or "在用策略换版",
                quarantined_bundle_fingerprint=quarantined_fp,
                previous=previous,
                next=new_version,
            )
            self.version_changes.append(record)
            self._log_event("current_version_change", record.to_dict())
            return record

    def _log_event(self, kind: str, payload: Mapping[str, Any]) -> None:
        self.event_log.append({"seq": len(self.event_log) + 1, "type": kind, "payload": dict(payload)})

    # -- 裁决 --------------------------------------------------------------

    def adjudicate(
        self,
        *,
        now: str | None = None,
        switch_faults: Mapping[str, SwitchFault | Mapping[str, Any]] | None = None,
        perform_switch: bool = True,
        receipt_id: str | None = None,
    ) -> TrialReceipt:
        """在指定时刻（默认当前 UTC）对全部站点裁决并生成带哈希的回执。"""
        with self._lock:
            if self.bundle is None:
                raise TrialNotReadyError("裁决前必须先运行或挂载同批对照（run_comparison/attach_bundle）")
            now = now or self._clock()
            faults: dict[str, SwitchFault] = {
                site: (fault if isinstance(fault, SwitchFault) else SwitchFault.from_dict(fault))
                for site, fault in (switch_faults or {}).items()
            }
            freshness = self.comparison_freshness()
            fresh = freshness == FRESHNESS_FRESH
            window_status = self.window.status_at(now)
            decided_at = self._clock()

            verdicts: list[SiteVerdict] = []
            for site_id in self.batch.site_ids():
                verdicts.append(
                    self._adjudicate_site(
                        site_id=site_id,
                        now=now,
                        decided_at=decided_at,
                        fresh=fresh,
                        freshness=freshness,
                        faults=faults,
                        perform_switch=perform_switch,
                    )
                )

            enabled = tuple(v.site_id for v in verdicts if v.decision == DECISION_ENABLED)
            invalidated_summary = tuple(
                {
                    "conclusion_id": conclusion_id,
                    "withdrawn_sample_ids": list(sample_ids),
                }
                for conclusion_id, sample_ids in sorted(self.invalidation_ledger.items())
            )
            event_count = len(self.event_log)
            receipt = TrialReceipt(
                receipt_id=receipt_id or f"RCPT-{self.batch.batch_id}-{now.replace(':', '').replace('-', '')}",
                schema_version=SCHEMA_VERSION,
                trial_id=self.window.window_id,
                batch_id=self.batch.batch_id,
                issued_at=decided_at,
                adjudication_at=now,
                window=self.window,
                window_status=window_status,
                duty_cycle=self.window.duty_cycle,
                next_duty_cycle=self.window.next_duty_cycle,
                current_strategy=self.live_current,
                pinned_current_strategy=self.bundle.pinned_current,
                candidate_strategy=self.candidate,
                comparison_status=freshness,
                comparison_fresh=fresh,
                batch_revision=self.batch.revision,
                enabled_sites=enabled,
                site_verdicts=tuple(verdicts),
                withdrawals=tuple(self.withdrawal_records),
                version_changes=tuple(self.version_changes),
                switch_records=tuple(self.switch_records),
                invalidated_conclusions=invalidated_summary,
                event_count=event_count,
            ).with_hash()
            self.receipts.append(receipt)
            self._log_event("receipt_issued", {
                "receipt_id": receipt.receipt_id,
                "enabled_sites": list(enabled),
                "receipt_sha256": receipt.receipt_sha256,
            })
            return receipt

    def _adjudicate_site(
        self,
        *,
        site_id: str,
        now: str,
        decided_at: str,
        fresh: bool,
        freshness: str,
        faults: Mapping[str, SwitchFault],
        perform_switch: bool,
    ) -> SiteVerdict:
        requirement = self.batch.requirement_for(site_id)
        samples_by_id = self.batch.samples_by_id()
        required_ids = requirement.required_sample_ids or tuple(
            sample.sample_id for sample in self.batch.samples_for_site(site_id)
        )
        missing = tuple(sid for sid in required_ids if sid not in samples_by_id)
        withdrawn_required = tuple(
            sid
            for sid in required_ids
            if sid in samples_by_id and samples_by_id[sid].status == SAMPLE_WITHDRAWN
        )
        evidence_complete = not missing and not withdrawn_required

        pair = self.bundle.pair_for(site_id) if self.bundle else None
        candidate_comp = pair.candidate if pair else None
        current_comp = pair.current if pair else None
        cand_gate = candidate_comp.gate_status if candidate_comp else None
        cur_gate = current_comp.gate_status if current_comp else None
        cand_metrics = candidate_comp.metrics_dict() if candidate_comp else None
        cur_metrics = current_comp.metrics_dict() if current_comp else None

        defer_cycle = self.window.next_duty_cycle
        base_kwargs: dict[str, Any] = dict(
            site_id=site_id,
            evidence_complete=evidence_complete,
            missing_sample_ids=missing,
            withdrawn_sample_ids=withdrawn_required,
            comparison_fresh=fresh,
            candidate_gate_status=cand_gate,
            current_gate_status=cur_gate,
            candidate_metrics=cand_metrics,
            current_metrics=cur_metrics,
            defer_duty_cycle=defer_cycle,
            decided_at=decided_at,
        )

        # 规则 2：旧对照在在用策略换版后一律不得用于上线。
        if not fresh:
            change = self.version_changes[-1] if self.version_changes else None
            detail = ""
            if change is not None:
                detail = f"在用策略已换版 {change.previous_label} -> {change.next_label}"
            return SiteVerdict(
                decision=DECISION_DEFER_STALE_COMPARISON,
                reasons=(
                    f"对照束钉住的在用版本指纹 {self.bundle.pinned_current.fingerprint if self.bundle else 'N/A'} "
                    f"与当前在线版本指纹 {self.live_current.fingerprint} 不一致；{detail}；"
                    "旧对照结果已隔离，必须用同批标注对新版在用策略重跑对照后方可裁决。",
                ),
                switch=None,
                **base_kwargs,
            )

        # 规则 1 + 规则 6：证据清单缺口（含撤回导致的缺口）不得带到线上。
        if not evidence_complete:
            reasons: list[str] = []
            if missing:
                reasons.append(f"证据样本缺失: {','.join(missing)}")
            if withdrawn_required:
                reasons.append(
                    f"必需标注样本已撤回: {','.join(withdrawn_required)}；"
                    "依赖这些样本的达标结论立即失效，证据缺口顺延下一值班周期"
                    f"（{defer_cycle or '未配置'}）"
                )
            return SiteVerdict(
                decision=DECISION_DEFER_EVIDENCE_GAP,
                reasons=tuple(reasons or ["站点证据清单不完整"]),
                switch=None,
                **base_kwargs,
            )

        # 结论自身是否已被撤回事件失效（撤回的可能是非清单内的支撑样本）。
        invalidated_by = (
            self.invalidation_ledger.get(candidate_comp.conclusion_id, ())
            if candidate_comp is not None
            else ()
        )
        if invalidated_by:
            return SiteVerdict(
                decision=DECISION_DEFER_EVIDENCE_GAP,
                reasons=(
                    f"候选达标结论 {candidate_comp.conclusion_id} 依赖的样本 {','.join(invalidated_by)} "
                    "已撤回，结论立即失效；需补标/重评后进入下一值班周期。",
                ),
                switch=None,
                **base_kwargs,
            )

        if candidate_comp is None:
            return SiteVerdict(
                decision=DECISION_REJECT_GATE_FAILED,
                reasons=("同批对照中缺少该站点的候选策略评测结果，不予启用。",),
                switch=None,
                **base_kwargs,
            )

        if candidate_comp.gate_status != GATE_PASS:
            return SiteVerdict(
                decision=DECISION_REJECT_GATE_FAILED,
                reasons=tuple(
                    [f"候选策略未达达标门限（{candidate_comp.conclusion_id}）"]
                    + list(candidate_comp.gate_reasons)
                ),
                switch=None,
                **base_kwargs,
            )

        if self.acceptance.require_non_inferiority and current_comp is not None:
            ok, ni_reasons = non_inferiority_check(candidate_comp, current_comp, self.acceptance)
            if not ok:
                return SiteVerdict(
                    decision=DECISION_REJECT_GATE_FAILED,
                    reasons=tuple(["候选相对在用策略非劣性不成立"] + list(ni_reasons)),
                    **base_kwargs,
                )

        # 全部前置条件满足：执行站点级门限对切换。
        if not perform_switch:
            return SiteVerdict(
                decision=DECISION_ENABLED,
                reasons=("dry-run：证据齐全、结论有效、对照新鲜且达标，跳过实际切换。",),
                switch=None,
                **base_kwargs,
            )

        cutover = ThresholdCutover(initial=self.live_current.thresholds, clock=self._clock)
        self.cutover_states[site_id] = cutover
        fault = faults.get(site_id)
        attempt = 1

        def _verify(_pair: ThresholdPair, _site: str) -> None:
            if fault is not None and fault.should_fail(attempt):
                raise SwitchVerificationError(fault.code, fault.message)

        record = cutover.switch(
            self.candidate.thresholds,
            site_id=site_id,
            switch_id=f"SW-{self.batch.batch_id}-{site_id}",
            attempt_no=attempt,
            verify=_verify,
        )
        self.switch_records.append(record)

        if not record.verification_passed or record.rolled_back:
            return SiteVerdict(
                decision=DECISION_ROLLED_BACK,
                reasons=(
                    f"候选门限对切换核验失败: [{record.failure_code}] {record.failure_message}；"
                    f"召回门限与置信度门限已作为整对恢复到原版 "
                    f"({record.original_pair.recall_threshold}, {record.original_pair.confidence_threshold})，"
                    f"恢复校验={'通过' if record.restore_verified else '失败'}；该站保持在用策略，不予启用。",
                ),
                switch=record,
                **base_kwargs,
            )

        return SiteVerdict(
            decision=DECISION_ENABLED,
            reasons=(
                "同批标注对照达标、样本结论有效、在用版本对照新鲜；"
                f"召回门限 {record.target_pair.recall_threshold} 与置信度门限 "
                f"{record.target_pair.confidence_threshold} 已成对切换并核验通过。",
            ),
            switch=record,
            **base_kwargs,
        )

    # -- 查询辅助 ----------------------------------------------------------

    def enabled_sites(self) -> tuple[str, ...]:
        if not self.receipts:
            return ()
        return self.receipts[-1].enabled_sites

    def latest_receipt(self) -> TrialReceipt | None:
        return self.receipts[-1] if self.receipts else None
