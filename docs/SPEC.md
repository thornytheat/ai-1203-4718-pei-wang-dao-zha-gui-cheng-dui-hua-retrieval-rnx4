# 系统规格说明书（SPEC）

## 1. 业务目标与运行约束

本系统服务于供电所配网运行值班员在倒闸操作前的多轮规程核查场景，确保每条操作依据均满足以下四项硬性约束：

1. **先鉴权后检索**：仅在操作员于目标变电站享有对应操作类别与密级授权的条款集合中执行召回与打分。
2. **仅引用现行版本**：条款必须处于 `ACTIVE` 状态且查询时刻落在左闭右开 `[effective_from, effective_to)` 有效时间窗内。
3. **变更即刻失效重检**：规程升版/作废、权限撤销或检索配置变更时，自动识别并失效历史会话中的旧引用，并触发重新检索。
4. **可审计可复核**：每轮问答记录写入 SQLite WAL 台账，绑定 `acl_generation`、`index_generation`、`config_hash` 与逐句原文锚点，支持原子 JSON 快照导出。

## 2. 数据契约与状态机

### 2.1 权限规则（`AclRule`）
- 关键字段：`rule_id`, `operator_id`, `role`, `substation_id`, `region`, `max_clearance`, `allowed_categories`, `effect` (`ALLOW`/`DENY`), `priority` (`0..1000`), `version` (乐观锁版本号), `active`。
- 裁决排序键：`(-priority, -specificity_score, 0 if DENY else 1, rule_id)`，保证结果与规则存储顺序完全无关。

### 2.2 规程版本（`ProcedureVersion`）
- 状态集合：`ACTIVE`、`SUPERSEDED`、`REVOKED`、`OVERLAP_CONFLICT`。
- 时间窗语义：`effective_from <= as_of < effective_to`（`effective_to` 为 `null` 表示无限期有效）。
- 升版事务：在单个 SQLite 事务内校验旧版本 `lock_revision`，将旧版本置为 `SUPERSEDED` 并截断 `effective_to` 为新版本 `effective_from`，插入新版本条款并递增 `index_generation`。

### 2.3 检索与拒识状态码
- 召回状态：`OK`、`NO_AUTHORIZED_CORPUS`、`EMPTY_HIT`。
- 评估状态：`OK`、`PARTIAL_EMPTY_POSITIVE`、`ZERO_POSITIVE_EVAL`、`EMPTY_EVAL_BATCH`。
- 回答状态：`ANSWERED`、`ABSTAIN_UNAUTHORIZED`、`ABSTAIN_NO_EVIDENCE`、`ABSTAIN_LOW_CONFIDENCE`、`REJECT_OOD`。

## 3. HTTP API 接口清单

| 方法 | 路径 | 功能说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务状态、代码版本、配置哈希与最新 ACL/规程世代 |
| `GET` | `/routes` | 返回全部已注册 HTTP API 端点清单 |
| `GET` | `/api/acl/rules` | 查询变电站权限规则列表 |
| `POST` | `/api/acl/rules` | 创建权限规则或携带 `expected_version` 执行乐观锁更新（冲突返回 `409`） |
| `POST` | `/api/acl/evaluate` | 执行变电站权限裁决并输出冲突报告 |
| `GET` | `/api/procedures` | 查询配网倒闸规程版本及条款 |
| `POST` | `/api/procedures` | 登记新规程版本并执行时间窗重叠检查（重叠严格模式返回 `409`） |
| `POST` | `/api/procedures/supersede` | 原子升版规程并作废旧版本 |
| `POST` | `/api/sessions/ask` | 执行单轮或多轮续问检索、失效重检与依据单生成 |
| `GET` | `/api/sessions/{session_id}/audit` | 校验会话全部历史依据单是否仍为现行有效 |
| `POST` | `/api/journal/export` | 原子导出台账 JSON 快照并返回 SHA-256 摘要 |
| `POST` | `/api/strategy/trial/compare` | 用同批标注对照在用/候选策略，返回分站点指标与达标结论束 |
| `POST` | `/api/strategy/trial/release` | 执行撤回/换版/切换事件裁决，返回载明实际启用站点的回执 |

## 5. 策略试发与站点启用裁决（M8，`strategy_trial_release`）

在 M4 现有检索评测（`ScopedClauseRecallService` + `RetrievalQualityEvaluator`）与 M6 置信度门控之上，新增策略试发编排，保证以下硬性语义：

1. **同批对照**：`TrialBatch.samples` 是唯一标注批次；`SameBatchComparisonRunner.compare(batch, current, candidate)` 对两条策略链路使用完全相同的样本、查询、`as_of`、操作员与站点，仅策略参数（`RecallPolicy`/`SynthesisPolicy`/`ThresholdPair`）不同。每站产出 `SiteComparison`（含 `conclusion_id`、`supporting_sample_ids`、`mean_recall_at_k`、`confidence_pass_rate`、`gate_status`）。
2. **样本撤回即时失效**：`withdraw_sample(sample_id)` 派生 `revision+1` 的新批次，并把所有 `supporting_sample_ids` 含该样本的结论登记进 `invalidation_ledger`；撤回记录携带 `invalidated_conclusion_ids`。裁决时失效结论不得作为启用依据；必需样本撤回造成证据清单缺口的站点判 `DEFER_EVIDENCE_GAP`。
3. **在用换版隔离旧对照**：对照束 `ComparisonBundle.pinned_current` 钉住在用策略内容指纹（版本+配置哈希+门限对+全部策略参数的 SHA-256 前 16 位）。`report_current_strategy_change(next)` 更新在线版本后，`comparison_freshness()` 变为 `STALE_CURRENT_VERSION_CHANGED`；裁决对所有站点返回 `DEFER_STALE_COMPARISON`，`enabled_sites` 必为空，旧束保留在 `bundle_history` 供审计；必须以同批标注对新版在用策略 `run_comparison()` 重跑，恢复 `FRESH` 后方可裁决。
4. **门限对原子切换与成对回滚**：`ThresholdPair(recall_threshold, confidence_threshold)` 是切换的唯一状态单元，`apply_pair` 一次整体赋值（可选 sink 下发，sink 失败则状态不前进）。`ThresholdCutover.switch` 先快照原版整对、应用候选整对并执行内置+注入核验；任何失败都在锁内把**同一对**门限原子恢复为原版，并逐字段校验 `restored_pair == original_pair`（`SwitchRecord.pair_restored_exactly`）；回滚本身失败抛 `RollbackFailureError`（安全红线，不静默）。
5. **按站证据裁决与值班周期**：`TrialWindow` 采用左闭右开窗口语义（`NOT_OPEN/OPEN/CLOSED`）。每站按 `SiteEvidenceRequirement.required_sample_ids` 判定证据齐全；裁决优先级为：对照不新鲜 → `DEFER_STALE_COMPARISON`；证据缺口/结论失效 → `DEFER_EVIDENCE_GAP`（带 `next_duty_cycle`）；候选门限未过 → `REJECT_GATE_FAILED`；切换失败回滚 → `ROLLED_BACK_SWITCH_FAILED`；全部满足且切换成功 → `ENABLED`。回执 `TrialReceipt.enabled_sites` 即**实际启用的站点**（另附 `enabled_site_ids`/`enabled_substations` 别名），并包含全部站点裁决、撤回/换版/切换记录与 `receipt_sha256`；`TrialReceipt.verify_dict` 可对落盘 JSON 直接验签，`write_atomic` 经同目录临时文件 + `os.replace` 原子落盘。

CLI 入口：`python -m grid_dispatch_rag trial-release --batch <batch.json> [--events <events.json>] [--receipt <receipt.json>]`；演练脚本 `scripts/run_trial_drill.sh`。兼容导入包 `grid_dispatch_rag.strategy_trial`（含 `contracts`/`service` 子模块）。

## 4. 配置说明

- `configs/retrieval_policy.json`：定义 BM25 参数、RRF 常数 `rrf_k`、三路融合权重、IPS 裁剪下限、温度缩放参数与 OOD 拒识门限。
- `configs/substation_catalog.json`：定义密级等级映射、变电站基础目录与冲突决胜默认策略。
