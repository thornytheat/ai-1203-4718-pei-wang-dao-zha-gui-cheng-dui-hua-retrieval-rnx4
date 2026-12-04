"""策略试发（strategy trial release）数据契约。

本模块把“同批标注对照在用/候选策略 → 样本撤回即时失效 → 在用策略换版旧对照隔离 →
召回/置信度门限成对切换回滚 → 按站点证据齐全度裁决启用”的全流程建模为不可变契约。

设计约定：
- 所有时间字符串采用 ISO-8601 UTC（``...Z``），区间语义与规程版本窗一致（左闭右开）。
- 所有落盘/回执对象提供 ``to_dict`` / ``from_dict`` 与确定性哈希，便于审计复核。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

SCHEMA_VERSION = "strategy-trial-receipt/v1"

# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

SAMPLE_ACTIVE = "ACTIVE"
SAMPLE_WITHDRAWN = "WITHDRAWN"

GATE_PASS = "PASS"
GATE_FAIL = "FAIL"
GATE_INCONCLUSIVE = "INCONCLUSIVE"

FRESHNESS_FRESH = "FRESH"
FRESHNESS_STALE_CURRENT_CHANGED = "STALE_CURRENT_VERSION_CHANGED"
FRESHNESS_NOT_PINNED = "NOT_PINNED"

WINDOW_NOT_OPEN = "NOT_OPEN"
WINDOW_OPEN = "OPEN"
WINDOW_CLOSED = "CLOSED"

# 站点裁决结论（回执中 site_verdicts[].decision 的取值）
DECISION_ENABLED = "ENABLED"
DECISION_DEFER_EVIDENCE_GAP = "DEFER_EVIDENCE_GAP"
DECISION_DEFER_STALE_COMPARISON = "DEFER_STALE_COMPARISON"
DECISION_REJECT_GATE_FAILED = "REJECT_GATE_FAILED"
DECISION_ROLLED_BACK = "ROLLED_BACK_SWITCH_FAILED"

ROLE_CURRENT = "CURRENT"
ROLE_CANDIDATE = "CANDIDATE"


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def short_hash(payload: Any, length: int = 16) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:length]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 门限对 / 达标门限 / 试发窗口
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ThresholdPair:
    """在线服务的一对硬门限：召回门限 + 置信度门限。

    - ``recall_threshold``：召回门限（检索召回得分下限），对应
      ``RecallPolicy.min_recall_score``；
    - ``confidence_threshold``：置信度门限，对应
      ``SynthesisPolicy.min_calibrated_confidence``。

    切换与回滚都以 :class:`ThresholdPair` 为**单一原子状态**整体替换，
    任何时刻都不存在“只改了召回门限、置信度门限还是旧值”的中间态。
    """

    recall_threshold: float
    confidence_threshold: float

    def __post_init__(self) -> None:
        self.validate(self)

    @staticmethod
    def validate(pair: "ThresholdPair") -> None:
        for name, value in (
            ("recall_threshold", pair.recall_threshold),
            ("confidence_threshold", pair.confidence_threshold),
        ):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"{name} 必须是数值，实际为 {type(value)!r}")
            if not math_isfinite(float(value)):
                raise ValueError(f"{name} 必须是有限数值")
        if pair.recall_threshold < 0.0:
            raise ValueError("recall_threshold 不能为负")
        if not 0.0 <= float(pair.confidence_threshold) <= 1.0:
            raise ValueError("confidence_threshold 必须落在 [0, 1]")

    @property
    def fingerprint(self) -> str:
        return short_hash(self.to_dict())

    def as_tuple(self) -> tuple[float, float]:
        return (float(self.recall_threshold), float(self.confidence_threshold))

    def to_dict(self) -> dict[str, Any]:
        return {
            "recall_threshold": float(self.recall_threshold),
            "confidence_threshold": float(self.confidence_threshold),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | "ThresholdPair") -> "ThresholdPair":
        if isinstance(data, ThresholdPair):
            return data
        recall = data.get("recall_threshold", data.get("recall_score_floor", data.get("min_recall_score")))
        confidence = data.get(
            "confidence_threshold",
            data.get("confidence_floor", data.get("min_calibrated_confidence")),
        )
        if recall is None or confidence is None:
            raise ValueError("ThresholdPair 缺少 recall_threshold / confidence_threshold")
        return cls(recall_threshold=float(recall), confidence_threshold=float(confidence))


def math_isfinite(value: float) -> bool:
    import math

    return math.isfinite(value)


@dataclass(frozen=True)
class AcceptanceCriteria:
    """候选策略分站点达标的评测门限（与在线门限对是两层不同的门）。"""

    min_mean_recall_at_k: float = 0.9
    min_confidence_pass_rate: float = 0.8
    min_samples_per_site: int = 2
    min_recall_hit_rate: float = 0.0
    require_non_inferiority: bool = False
    recall_tolerance: float = 0.0
    confidence_tolerance: float = 0.0
    k: int = 5

    def __post_init__(self) -> None:
        if not 0.0 <= self.min_mean_recall_at_k <= 1.0:
            raise ValueError("min_mean_recall_at_k 必须在 [0,1]")
        if not 0.0 <= self.min_confidence_pass_rate <= 1.0:
            raise ValueError("min_confidence_pass_rate 必须在 [0,1]")
        if self.min_samples_per_site < 1:
            raise ValueError("min_samples_per_site 至少为 1")
        if self.k < 1:
            raise ValueError("k 至少为 1")

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "AcceptanceCriteria":
        if not data:
            return cls()
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in dict(data).items() if k in known})


@dataclass(frozen=True)
class TrialWindow:
    """试发窗口与值班周期安排。错过关闭时刻且证据不全的站点顺延到下一值班周期。"""

    window_id: str
    duty_cycle: str
    opens_at: str
    closes_at: str
    next_duty_cycle: str | None = None

    def __post_init__(self) -> None:
        if parse_iso(self.closes_at) <= parse_iso(self.opens_at):
            raise ValueError("试发窗口 closes_at 必须晚于 opens_at")

    def status_at(self, now: str) -> str:
        moment = parse_iso(now)
        if moment < parse_iso(self.opens_at):
            return WINDOW_NOT_OPEN
        if moment >= parse_iso(self.closes_at):
            return WINDOW_CLOSED
        return WINDOW_OPEN

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "duty_cycle": self.duty_cycle,
            "opens_at": self.opens_at,
            "closes_at": self.closes_at,
            "next_duty_cycle": self.next_duty_cycle,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TrialWindow":
        return cls(
            window_id=str(data["window_id"]),
            duty_cycle=str(data["duty_cycle"]),
            opens_at=str(data["opens_at"]),
            closes_at=str(data["closes_at"]),
            next_duty_cycle=data.get("next_duty_cycle"),
        )


# ---------------------------------------------------------------------------
# 标注样本 / 站点证据清单 / 策略版本 / 试发批次
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AnnotationSample:
    """同批标注中的一条评测样本，归属于唯一站点。"""

    sample_id: str
    site_id: str
    operator_id: str
    query: str
    relevant_clause_ids: tuple[str, ...]
    as_of: str | None = None
    required: bool = True
    status: str = SAMPLE_ACTIVE
    withdrawn_at: str | None = None
    withdraw_reason: str | None = None
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.sample_id or not self.site_id:
            raise ValueError("AnnotationSample 缺少 sample_id/site_id")
        if not self.relevant_clause_ids:
            raise ValueError(f"样本 {self.sample_id} 缺少相关条款标注")
        if self.status not in (SAMPLE_ACTIVE, SAMPLE_WITHDRAWN):
            raise ValueError(f"未知样本状态: {self.status}")

    def withdraw(self, *, at: str, reason: str) -> "AnnotationSample":
        return replace(
            self,
            status=SAMPLE_WITHDRAWN,
            withdrawn_at=at,
            withdraw_reason=reason,
        )

    @property
    def is_withdrawn(self) -> bool:
        return self.status == SAMPLE_WITHDRAWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "site_id": self.site_id,
            "operator_id": self.operator_id,
            "query": self.query,
            "relevant_clause_ids": list(self.relevant_clause_ids),
            "as_of": self.as_of,
            "required": self.required,
            "status": self.status,
            "withdrawn_at": self.withdrawn_at,
            "withdraw_reason": self.withdraw_reason,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AnnotationSample":
        return cls(
            sample_id=str(data["sample_id"]),
            site_id=str(data["site_id"]),
            operator_id=str(data["operator_id"]),
            query=str(data["query"]),
            relevant_clause_ids=tuple(data.get("relevant_clause_ids", ())),
            as_of=data.get("as_of"),
            required=bool(data.get("required", True)),
            status=str(data.get("status", SAMPLE_ACTIVE)),
            withdrawn_at=data.get("withdrawn_at"),
            withdraw_reason=data.get("withdraw_reason"),
            tags=tuple(data.get("tags", ())),
        )


@dataclass(frozen=True)
class SiteEvidenceRequirement:
    """站点“证据齐全”的清单：该站启用所必需的标注样本集合。"""

    site_id: str
    required_sample_ids: tuple[str, ...]
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "required_sample_ids": list(self.required_sample_ids),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SiteEvidenceRequirement":
        return cls(
            site_id=str(data["site_id"]),
            required_sample_ids=tuple(data.get("required_sample_ids", ())),
            note=data.get("note"),
        )


@dataclass(frozen=True)
class StrategyVersion:
    """一个可对照、可切换的检索策略版本（召回策略 + 合成/置信度策略 + 门限对）。"""

    strategy_id: str
    version: str
    kind: str  # CURRENT（在用）/ CANDIDATE（候选）
    thresholds: ThresholdPair
    recall_policy: dict[str, Any] = field(default_factory=dict)
    synthesis_policy: dict[str, Any] = field(default_factory=dict)
    config_hash: str | None = None
    published_at: str | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in (ROLE_CURRENT, ROLE_CANDIDATE):
            raise ValueError(f"StrategyVersion.kind 必须是 {ROLE_CURRENT}/{ROLE_CANDIDATE}")

    @property
    def fingerprint(self) -> str:
        """版本内容指纹：换版（版本号/配置哈希/任一门限或策略参数变化）都会改变指纹。"""
        return short_hash(
            {
                "strategy_id": self.strategy_id,
                "version": self.version,
                "kind": self.kind,
                "config_hash": self.config_hash,
                "thresholds": self.thresholds.to_dict(),
                "recall_policy": self.recall_policy,
                "synthesis_policy": self.synthesis_policy,
            }
        )

    @property
    def version_label(self) -> str:
        return f"{self.strategy_id}@{self.version}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "version": self.version,
            "kind": self.kind,
            "thresholds": self.thresholds.to_dict(),
            "recall_policy": dict(self.recall_policy),
            "synthesis_policy": dict(self.synthesis_policy),
            "config_hash": self.config_hash,
            "published_at": self.published_at,
            "note": self.note,
            "fingerprint": self.fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StrategyVersion":
        thresholds_raw = data.get("thresholds")
        if thresholds_raw is None:
            recall_policy = dict(data.get("recall_policy") or {})
            synthesis_policy = dict(data.get("synthesis_policy") or {})
            pair = ThresholdPair(
                recall_threshold=float(
                    data.get("recall_threshold", recall_policy.get("min_recall_score", 0.04))
                ),
                confidence_threshold=float(
                    data.get(
                        "confidence_threshold",
                        synthesis_policy.get("min_calibrated_confidence", 0.42),
                    )
                ),
            )
        else:
            pair = ThresholdPair.from_dict(thresholds_raw)
        return cls(
            strategy_id=str(data.get("strategy_id", "grid_retrieval_policy")),
            version=str(data["version"]),
            kind=str(data.get("kind", ROLE_CURRENT)),
            thresholds=pair,
            recall_policy=dict(data.get("recall_policy") or {}),
            synthesis_policy=dict(data.get("synthesis_policy") or {}),
            config_hash=data.get("config_hash"),
            published_at=data.get("published_at"),
            note=data.get("note"),
        )


@dataclass(frozen=True)
class TrialBatch:
    """一次策略试发的同批标注与对照配置（不可变；撤回以 ``with_withdrawal`` 派生新批次）。"""

    batch_id: str
    samples: tuple[AnnotationSample, ...]
    current_strategy: StrategyVersion
    candidate_strategy: StrategyVersion
    window: TrialWindow
    acceptance: AcceptanceCriteria = field(default_factory=AcceptanceCriteria)
    site_requirements: tuple[SiteEvidenceRequirement, ...] = ()
    created_at: str | None = None
    revision: int = 1
    k: int = 5
    description: str | None = None

    def __post_init__(self) -> None:
        ids = [sample.sample_id for sample in self.samples]
        if len(ids) != len(set(ids)):
            raise ValueError("批次内 sample_id 必须唯一")
        if self.candidate_strategy.kind != ROLE_CANDIDATE:
            raise ValueError("candidate_strategy.kind 必须为 CANDIDATE")
        if self.current_strategy.kind != ROLE_CURRENT:
            raise ValueError("current_strategy.kind 必须为 CURRENT")

    def samples_by_id(self) -> dict[str, AnnotationSample]:
        return {sample.sample_id: sample for sample in self.samples}

    def get_sample(self, sample_id: str) -> AnnotationSample:
        try:
            return self.samples_by_id()[sample_id]
        except KeyError as exc:
            raise KeyError(f"批次 {self.batch_id} 中不存在样本 {sample_id}") from exc

    def site_ids(self) -> tuple[str, ...]:
        """站点裁决顺序：优先证据清单顺序，再按样本首次出现顺序，保证回执确定性。"""
        ordered: list[str] = [req.site_id for req in self.site_requirements]
        for sample in self.samples:
            if sample.site_id not in ordered:
                ordered.append(sample.site_id)
        return tuple(ordered)

    def samples_for_site(self, site_id: str, *, active_only: bool = False) -> tuple[AnnotationSample, ...]:
        return tuple(
            sample
            for sample in self.samples
            if sample.site_id == site_id and (not active_only or sample.status == SAMPLE_ACTIVE)
        )

    def requirement_for(self, site_id: str) -> SiteEvidenceRequirement:
        for req in self.site_requirements:
            if req.site_id == site_id:
                return req
        return SiteEvidenceRequirement(
            site_id=site_id,
            required_sample_ids=tuple(s.sample_id for s in self.samples_for_site(site_id)),
        )

    def active_samples(self) -> tuple[AnnotationSample, ...]:
        return tuple(sample for sample in self.samples if sample.status == SAMPLE_ACTIVE)

    def with_withdrawal(self, sample_id: str, *, at: str, reason: str) -> "TrialBatch":
        target = self.get_sample(sample_id)
        new_samples = tuple(
            sample.withdraw(at=at, reason=reason) if sample.sample_id == sample_id else sample
            for sample in self.samples
        )
        return replace(self, samples=new_samples, revision=self.revision + 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "batch_id": self.batch_id,
            "description": self.description,
            "created_at": self.created_at,
            "revision": self.revision,
            "k": self.k,
            "acceptance": self.acceptance.to_dict(),
            "window": self.window.to_dict(),
            "current_strategy": self.current_strategy.to_dict(),
            "candidate_strategy": self.candidate_strategy.to_dict(),
            "site_requirements": [req.to_dict() for req in self.site_requirements],
            "samples": [sample.to_dict() for sample in self.samples],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TrialBatch":
        return cls(
            batch_id=str(data["batch_id"]),
            description=data.get("description"),
            created_at=data.get("created_at"),
            revision=int(data.get("revision", 1)),
            k=int(data.get("k", 5)),
            acceptance=AcceptanceCriteria.from_dict(data.get("acceptance")),
            window=TrialWindow.from_dict(data["window"]),
            current_strategy=StrategyVersion.from_dict(data["current_strategy"]),
            candidate_strategy=StrategyVersion.from_dict(data["candidate_strategy"]),
            site_requirements=tuple(
                SiteEvidenceRequirement.from_dict(item)
                for item in data.get("site_requirements", ())
            ),
            samples=tuple(AnnotationSample.from_dict(item) for item in data.get("samples", ())),
        )


def load_trial_batch(path: str | Path) -> TrialBatch:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return TrialBatch.from_dict(raw)


# ---------------------------------------------------------------------------
# 评测结果契约
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SampleEvaluation:
    """单条标注样本在某个策略下的检索与置信度评测结果。"""

    sample_id: str
    site_id: str
    strategy_fingerprint: str
    retrieved_clause_ids: tuple[str, ...]
    retrieved_scores: tuple[float, ...]
    relevant_clause_ids: tuple[str, ...]
    recall_at_k: float
    relevant_recall_hit: bool
    confidence: float
    confidence_pass: bool
    answer_status: str
    used_k: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "site_id": self.site_id,
            "strategy_fingerprint": self.strategy_fingerprint,
            "retrieved_clause_ids": list(self.retrieved_clause_ids),
            "retrieved_scores": [round(score, 6) for score in self.retrieved_scores],
            "relevant_clause_ids": list(self.relevant_clause_ids),
            "recall_at_k": round(self.recall_at_k, 6),
            "relevant_recall_hit": self.relevant_recall_hit,
            "confidence": round(self.confidence, 6),
            "confidence_pass": self.confidence_pass,
            "answer_status": self.answer_status,
            "used_k": self.used_k,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SampleEvaluation":
        return cls(
            sample_id=str(data["sample_id"]),
            site_id=str(data["site_id"]),
            strategy_fingerprint=str(data["strategy_fingerprint"]),
            retrieved_clause_ids=tuple(data.get("retrieved_clause_ids", ())),
            retrieved_scores=tuple(float(v) for v in data.get("retrieved_scores", ())),
            relevant_clause_ids=tuple(data.get("relevant_clause_ids", ())),
            recall_at_k=float(data.get("recall_at_k", 0.0)),
            relevant_recall_hit=bool(data.get("relevant_recall_hit", False)),
            confidence=float(data.get("confidence", 0.0)),
            confidence_pass=bool(data.get("confidence_pass", False)),
            answer_status=str(data.get("answer_status", "")),
            used_k=int(data.get("used_k", 5)),
        )


@dataclass(frozen=True)
class SiteComparison:
    """一个站点在一个策略下、基于某一批次修订版的达标结论（不可变）。

    ``supporting_sample_ids`` 记录该结论依赖的全部标注样本；其中任一样本被撤回，
    编排器都会立即把该结论登记为失效，不得再作为启用依据。
    """

    conclusion_id: str
    batch_id: str
    batch_revision: int
    site_id: str
    role: str
    strategy: StrategyVersion
    sample_ids: tuple[str, ...]
    supporting_sample_ids: tuple[str, ...]
    sample_count: int
    mean_recall_at_k: float
    recall_hit_rate: float
    mean_confidence: float
    confidence_pass_rate: float
    mean_ndcg_at_k: float
    macro_f1: float
    gate_status: str
    gate_reasons: tuple[str, ...]
    acceptance: AcceptanceCriteria
    evaluated_at: str
    sample_evaluations: tuple[SampleEvaluation, ...] = ()

    def metrics_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "mean_recall_at_k": round(self.mean_recall_at_k, 6),
            "recall_hit_rate": round(self.recall_hit_rate, 6),
            "mean_confidence": round(self.mean_confidence, 6),
            "confidence_pass_rate": round(self.confidence_pass_rate, 6),
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "macro_f1": round(self.macro_f1, 6),
            "gate_status": self.gate_status,
            "gate_reasons": list(self.gate_reasons),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "conclusion_id": self.conclusion_id,
            "batch_id": self.batch_id,
            "batch_revision": self.batch_revision,
            "site_id": self.site_id,
            "substation_id": self.site_id,
            "role": self.role,
            "strategy": self.strategy.to_dict(),
            "sample_ids": list(self.sample_ids),
            "supporting_sample_ids": list(self.supporting_sample_ids),
            "metrics": self.metrics_dict(),
            "acceptance": self.acceptance.to_dict(),
            "evaluated_at": self.evaluated_at,
            "sample_evaluations": [item.to_dict() for item in self.sample_evaluations],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SiteComparison":
        metrics = data.get("metrics", {})
        return cls(
            conclusion_id=str(data["conclusion_id"]),
            batch_id=str(data["batch_id"]),
            batch_revision=int(data.get("batch_revision", 1)),
            site_id=str(data["site_id"]),
            role=str(data["role"]),
            strategy=StrategyVersion.from_dict(data["strategy"]),
            sample_ids=tuple(data.get("sample_ids", ())),
            supporting_sample_ids=tuple(data.get("supporting_sample_ids", data.get("sample_ids", ()))),
            sample_count=int(metrics.get("sample_count", len(data.get("sample_ids", ())))),
            mean_recall_at_k=float(metrics.get("mean_recall_at_k", 0.0)),
            recall_hit_rate=float(metrics.get("recall_hit_rate", 0.0)),
            mean_confidence=float(metrics.get("mean_confidence", 0.0)),
            confidence_pass_rate=float(metrics.get("confidence_pass_rate", 0.0)),
            mean_ndcg_at_k=float(metrics.get("mean_ndcg_at_k", 0.0)),
            macro_f1=float(metrics.get("macro_f1", 0.0)),
            gate_status=str(metrics.get("gate_status", GATE_INCONCLUSIVE)),
            gate_reasons=tuple(metrics.get("gate_reasons", ())),
            acceptance=AcceptanceCriteria.from_dict(data.get("acceptance")),
            evaluated_at=str(data.get("evaluated_at", "")),
            sample_evaluations=tuple(
                SampleEvaluation.from_dict(item) for item in data.get("sample_evaluations", ())
            ),
        )


@dataclass(frozen=True)
class SiteComparisonPair:
    """同批标注在同一站点上的在用 vs 候选对照。"""

    site_id: str
    current: SiteComparison
    candidate: SiteComparison

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "substation_id": self.site_id,
            "current": self.current.to_dict(),
            "candidate": self.candidate.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SiteComparisonPair":
        return cls(
            site_id=str(data["site_id"]),
            current=SiteComparison.from_dict(data["current"]),
            candidate=SiteComparison.from_dict(data["candidate"]),
        )


@dataclass(frozen=True)
class ComparisonBundle:
    """一次同批对照的完整结果，绑定当时钉住的在用策略版本指纹。"""

    batch_id: str
    batch_revision: int
    created_at: str
    pinned_current: StrategyVersion
    candidate: StrategyVersion
    pairs: tuple[SiteComparisonPair, ...]
    comparator: str = "SameBatchComparisonRunner"

    def pair_for(self, site_id: str) -> SiteComparisonPair | None:
        for pair in self.pairs:
            if pair.site_id == site_id:
                return pair
        return None

    def all_comparisons(self) -> Iterator[SiteComparison]:
        for pair in self.pairs:
            yield pair.current
            yield pair.candidate

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "batch_revision": self.batch_revision,
            "created_at": self.created_at,
            "comparator": self.comparator,
            "pinned_current": self.pinned_current.to_dict(),
            "candidate": self.candidate.to_dict(),
            "pairs": [pair.to_dict() for pair in self.pairs],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ComparisonBundle":
        return cls(
            batch_id=str(data["batch_id"]),
            batch_revision=int(data.get("batch_revision", 1)),
            created_at=str(data.get("created_at", "")),
            pinned_current=StrategyVersion.from_dict(data["pinned_current"]),
            candidate=StrategyVersion.from_dict(data["candidate"]),
            pairs=tuple(SiteComparisonPair.from_dict(item) for item in data.get("pairs", ())),
            comparator=str(data.get("comparator", "SameBatchComparisonRunner")),
        )


# ---------------------------------------------------------------------------
# 事件与裁决记录
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WithdrawalRecord:
    sample_id: str
    site_id: str
    at: str
    reason: str
    invalidated_conclusion_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "sample_withdrawn",
            "sample_id": self.sample_id,
            "site_id": self.site_id,
            "at": self.at,
            "reason": self.reason,
            "invalidated_conclusion_ids": list(self.invalidated_conclusion_ids),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WithdrawalRecord":
        return cls(
            sample_id=str(data["sample_id"]),
            site_id=str(data["site_id"]),
            at=str(data["at"]),
            reason=str(data.get("reason", "")),
            invalidated_conclusion_ids=tuple(data.get("invalidated_conclusion_ids", ())),
        )


@dataclass(frozen=True)
class CurrentVersionChangeRecord:
    """在用策略换版事件的审计记录（回执中以标签+内容指纹摘要落盘，可无损往返）。"""

    at: str
    previous_label: str
    next_label: str
    previous_fingerprint: str
    next_fingerprint: str
    note: str = ""
    quarantined_bundle_fingerprint: str | None = None
    action: str = "OLD_COMPARISON_QUARANTINED"
    previous: StrategyVersion | None = field(default=None, compare=False)
    next: StrategyVersion | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "current_strategy_version_change",
            "at": self.at,
            "note": self.note,
            "previous_version": self.previous_label,
            "previous_fingerprint": self.previous_fingerprint,
            "next_version": self.next_label,
            "next_fingerprint": self.next_fingerprint,
            "quarantined_bundle_fingerprint": self.quarantined_bundle_fingerprint,
            "action": self.action,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CurrentVersionChangeRecord":
        return cls(
            at=str(data.get("at", "")),
            previous_label=str(data.get("previous_version", "unknown")),
            next_label=str(data.get("next_version", "unknown")),
            previous_fingerprint=str(data.get("previous_fingerprint", "")),
            next_fingerprint=str(data.get("next_fingerprint", "")),
            note=str(data.get("note", "")),
            quarantined_bundle_fingerprint=data.get("quarantined_bundle_fingerprint"),
            action=str(data.get("action", "OLD_COMPARISON_QUARANTINED")),
        )


@dataclass(frozen=True)
class SwitchFault:
    """脚本化/注入的切换故障（用于演练与测试切换失败回滚路径）。"""

    code: str = "POST_SWITCH_VERIFY_FAILED"
    message: str = "切换后核验失败"
    fail_times: int = 1

    def should_fail(self, attempt_no: int) -> bool:
        return int(attempt_no) <= max(1, self.fail_times)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "fail_times": self.fail_times}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | "SwitchFault") -> "SwitchFault":
        if isinstance(data, SwitchFault):
            return data
        return cls(
            code=str(data.get("code", "POST_SWITCH_VERIFY_FAILED")),
            message=str(data.get("message", "切换后核验失败")),
            fail_times=int(data.get("fail_times", 1)),
        )


@dataclass(frozen=True)
class SwitchRecord:
    """一次站点门限对切换及其回滚结果（审计凭据）。"""

    switch_id: str
    site_id: str
    attempt_no: int
    at: str
    target_version: str
    original_pair: ThresholdPair
    target_pair: ThresholdPair
    applied: bool
    verification_passed: bool
    failure_code: str | None
    failure_message: str | None
    rolled_back: bool
    restored_pair: ThresholdPair | None
    restore_verified: bool

    @property
    def pair_restored_exactly(self) -> bool:
        return (
            self.restored_pair is not None
            and self.restored_pair.as_tuple() == self.original_pair.as_tuple()
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "switch_id": self.switch_id,
            "site_id": self.site_id,
            "substation_id": self.site_id,
            "attempt_no": self.attempt_no,
            "at": self.at,
            "target_version": self.target_version,
            "original_pair": self.original_pair.to_dict(),
            "target_pair": self.target_pair.to_dict(),
            "applied": self.applied,
            "verification_passed": self.verification_passed,
            "failure_code": self.failure_code,
            "failure_message": self.failure_message,
            "rolled_back": self.rolled_back,
            "restored_pair": self.restored_pair.to_dict() if self.restored_pair else None,
            "restore_verified": self.restore_verified,
            "pair_restored_exactly": self.pair_restored_exactly,
        }


@dataclass(frozen=True)
class SiteVerdict:
    """单个站点在本次试发裁决中的最终结论。"""

    site_id: str
    decision: str
    reasons: tuple[str, ...]
    evidence_complete: bool
    missing_sample_ids: tuple[str, ...]
    withdrawn_sample_ids: tuple[str, ...]
    comparison_fresh: bool
    candidate_gate_status: str | None
    current_gate_status: str | None
    candidate_metrics: dict[str, Any] | None
    current_metrics: dict[str, Any] | None
    switch: SwitchRecord | None
    defer_duty_cycle: str | None
    decided_at: str

    def __post_init__(self) -> None:
        # 防御性归一化：调用方误传单个字符串时按单元素原因元组处理，
        # 保证 to_dict() 的 reasons 始终是字符串列表（不会被拆成字符）。
        if isinstance(self.reasons, str):
            object.__setattr__(self, "reasons", (self.reasons,))
        if isinstance(self.missing_sample_ids, str):
            object.__setattr__(self, "missing_sample_ids", (self.missing_sample_ids,))
        if isinstance(self.withdrawn_sample_ids, str):
            object.__setattr__(self, "withdrawn_sample_ids", (self.withdrawn_sample_ids,))

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "substation_id": self.site_id,
            "decision": self.decision,
            "enabled": self.decision == DECISION_ENABLED,
            "reasons": list(self.reasons),
            "evidence_complete": self.evidence_complete,
            "missing_sample_ids": list(self.missing_sample_ids),
            "withdrawn_sample_ids": list(self.withdrawn_sample_ids),
            "comparison_fresh": self.comparison_fresh,
            "candidate_gate_status": self.candidate_gate_status,
            "current_gate_status": self.current_gate_status,
            "candidate_metrics": self.candidate_metrics,
            "current_metrics": self.current_metrics,
            "switch": self.switch.to_dict() if self.switch else None,
            "defer_duty_cycle": self.defer_duty_cycle,
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SiteVerdict":
        switch_raw = data.get("switch")
        return cls(
            site_id=str(data["site_id"]),
            decision=str(data["decision"]),
            reasons=tuple(data.get("reasons", ())),
            evidence_complete=bool(data.get("evidence_complete", False)),
            missing_sample_ids=tuple(data.get("missing_sample_ids", ())),
            withdrawn_sample_ids=tuple(data.get("withdrawn_sample_ids", ())),
            comparison_fresh=bool(data.get("comparison_fresh", False)),
            candidate_gate_status=data.get("candidate_gate_status"),
            current_gate_status=data.get("current_gate_status"),
            candidate_metrics=data.get("candidate_metrics"),
            current_metrics=data.get("current_metrics"),
            switch=_switch_record_from_dict(switch_raw) if switch_raw else None,
            defer_duty_cycle=data.get("defer_duty_cycle"),
            decided_at=str(data.get("decided_at", "")),
        )


@dataclass(frozen=True)
class TrialReceipt:
    """策略试发回执：明确给出实际启用的站点及全部否决/顺延/回滚凭据。"""

    receipt_id: str
    schema_version: str
    trial_id: str
    batch_id: str
    issued_at: str
    adjudication_at: str
    window: TrialWindow
    window_status: str
    duty_cycle: str
    next_duty_cycle: str | None
    current_strategy: StrategyVersion
    pinned_current_strategy: StrategyVersion | None
    candidate_strategy: StrategyVersion
    comparison_status: str
    comparison_fresh: bool
    batch_revision: int
    enabled_sites: tuple[str, ...]
    site_verdicts: tuple[SiteVerdict, ...]
    withdrawals: tuple[WithdrawalRecord, ...]
    version_changes: tuple[CurrentVersionChangeRecord, ...]
    switch_records: tuple[SwitchRecord, ...]
    invalidated_conclusions: tuple[dict[str, Any], ...]
    event_count: int
    receipt_sha256: str = ""

    def hash_payload(self) -> dict[str, Any]:
        return self.to_dict(include_hash=False)

    def compute_hash(self) -> str:
        # 对回执的规范化 JSON（键排序、无哈希字段）求 SHA-256，
        # 与落盘文本的缩进/键序无关，便于第三方直接校验回执文件。
        return sha256_text(canonical_json(self.hash_payload()))

    def with_hash(self) -> "TrialReceipt":
        return replace(self, receipt_sha256=self.compute_hash())

    def verify_hash(self) -> bool:
        if not self.receipt_sha256:
            return False
        return self.compute_hash() == self.receipt_sha256

    @staticmethod
    def verify_dict(data: Mapping[str, Any]) -> bool:
        """校验从回执 JSON 文件读出的原始字典（不经过对象往返）。"""
        stored = str(data.get("receipt_sha256", ""))
        if not stored:
            return False
        payload = {key: value for key, value in dict(data).items() if key != "receipt_sha256"}
        return sha256_text(canonical_json(payload)) == stored

    def to_dict(self, include_hash: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "trial_id": self.trial_id,
            "batch_id": self.batch_id,
            "issued_at": self.issued_at,
            "adjudication_at": self.adjudication_at,
            "window_status": self.window_status,
            "duty_cycle": self.duty_cycle,
            "next_duty_cycle": self.next_duty_cycle,
            # 实际启用的站点（回执核心字段，多别名兼容审计/核验脚本）
            "enabled_sites": list(self.enabled_sites),
            "enabled_site_ids": list(self.enabled_sites),
            "enabled_substations": list(self.enabled_sites),
            "enabled_count": len(self.enabled_sites),
            "comparison_status": self.comparison_status,
            "comparison_fresh": self.comparison_fresh,
            "batch_revision": self.batch_revision,
            "current_strategy": self.current_strategy.to_dict(),
            "pinned_current_strategy": (
                self.pinned_current_strategy.to_dict() if self.pinned_current_strategy else None
            ),
            "candidate_strategy": self.candidate_strategy.to_dict(),
            "window": self.window.to_dict(),
            "site_verdicts": [item.to_dict() for item in self.site_verdicts],
            "withdrawals": [item.to_dict() for item in self.withdrawals],
            "version_changes": [item.to_dict() for item in self.version_changes],
            "switch_records": [item.to_dict() for item in self.switch_records],
            "invalidated_conclusions": [dict(item) for item in self.invalidated_conclusions],
            "event_count": self.event_count,
        }
        if include_hash:
            data["receipt_sha256"] = self.receipt_sha256
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TrialReceipt":
        return cls(
            receipt_id=str(data["receipt_id"]),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            trial_id=str(data.get("trial_id", data["window"]["window_id"])),
            batch_id=str(data["batch_id"]),
            issued_at=str(data.get("issued_at", "")),
            adjudication_at=str(data.get("adjudication_at", "")),
            window=TrialWindow.from_dict(data["window"]),
            window_status=str(data.get("window_status", WINDOW_CLOSED)),
            duty_cycle=str(data.get("duty_cycle", data["window"]["duty_cycle"])),
            next_duty_cycle=data.get("next_duty_cycle"),
            current_strategy=StrategyVersion.from_dict(data["current_strategy"]),
            pinned_current_strategy=(
                StrategyVersion.from_dict(data["pinned_current_strategy"])
                if data.get("pinned_current_strategy")
                else None
            ),
            candidate_strategy=StrategyVersion.from_dict(data["candidate_strategy"]),
            comparison_status=str(data.get("comparison_status", FRESHNESS_NOT_PINNED)),
            comparison_fresh=bool(data.get("comparison_fresh", False)),
            batch_revision=int(data.get("batch_revision", 1)),
            enabled_sites=tuple(data.get("enabled_sites", data.get("enabled_site_ids", ()))),
            site_verdicts=tuple(SiteVerdict.from_dict(item) for item in data.get("site_verdicts", ())),
            withdrawals=tuple(WithdrawalRecord.from_dict(item) for item in data.get("withdrawals", ())),
            version_changes=tuple(
                CurrentVersionChangeRecord.from_dict(item)
                for item in data.get("version_changes", ())
            ),
            switch_records=tuple(_switch_record_from_dict(item) for item in data.get("switch_records", ())),
            invalidated_conclusions=tuple(dict(item) for item in data.get("invalidated_conclusions", ())),
            event_count=int(data.get("event_count", 0)),
            receipt_sha256=str(data.get("receipt_sha256", "")),
        )

    def write_atomic(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2, sort_keys=False)
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        return target


def _switch_record_from_dict(data: Mapping[str, Any]) -> SwitchRecord:
    return SwitchRecord(
        switch_id=str(data["switch_id"]),
        site_id=str(data["site_id"]),
        attempt_no=int(data.get("attempt_no", 1)),
        at=str(data.get("at", "")),
        target_version=str(data.get("target_version", "")),
        original_pair=ThresholdPair.from_dict(data["original_pair"]),
        target_pair=ThresholdPair.from_dict(data["target_pair"]),
        applied=bool(data.get("applied", False)),
        verification_passed=bool(data.get("verification_passed", False)),
        failure_code=data.get("failure_code"),
        failure_message=data.get("failure_message"),
        rolled_back=bool(data.get("rolled_back", False)),
        restored_pair=(
            ThresholdPair.from_dict(data["restored_pair"]) if data.get("restored_pair") else None
        ),
        restore_verified=bool(data.get("restore_verified", False)),
    )


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class TrialReleaseError(RuntimeError):
    """策略试发编排基础异常。"""


class TrialNotReadyError(TrialReleaseError):
    """裁决前缺少同批对照结果等必要前置。"""


class SwitchVerificationError(TrialReleaseError):
    """候选门限对切换后核验失败，触发整对回滚。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class RollbackFailureError(TrialReleaseError):
    """切换失败后未能把召回/置信度门限成对恢复到原版（安全红线，必须响亮失败）。"""


# 便于类型标注的调用方协议
Comparator = Callable[[TrialBatch, StrategyVersion, StrategyVersion], ComparisonBundle]
