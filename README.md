> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# grid_dispatch_rag — 配网倒闸规程对话检索后端服务

面向供电所配网运行值班员的多轮倒闸操作规程检索与依据生成服务。基于 Python 3.11 纯标准库构建，提供变电站分级权限矩阵、规程修订版本库与生效时间窗校验、多轮指代消解、前置权限过滤多路召回、历史引用版本/权限失效主动重检、温度缩放置信度校准与 OOD 拒识，以及 SQLite WAL 审计台账持久化。

## 运行特性

- **零第三方依赖**：仅依赖 Python 3.11 标准库（`sqlite3`、`http.server`、`argparse`、`unittest` 等），无需联网安装依赖包。
- **前置权限过滤**：在多路召回评分前先依据变电站分级 ACL 矩阵裁决操作员可见范围，防止未授权受控规程进入候选池。
- **版本与权限失效自动重检**：当规程升版、作废、授权撤销或检索配置哈希变化时，自动作废会话历史旧引用并触发重检。
- **证据锚点与拒识门控**：每条操作依据附带规程编码、版本号、条款号与精确原文字符区间；分布外输入与无依据查询显式拒答。

## 目录结构

- `src/grid_dispatch_rag/`：核心源码包与 8 个独立业务子包（M1–M7 检索问答链路 + M8 策略试发裁决）
- `configs/`：`retrieval_policy.json` 与 `substation_catalog.json`
- `sample_data/`：变电站权限矩阵、规程版本、多轮对话、异常对抗样例，以及策略试发同批标注 `strategy_trial_batch.json` 与并发事件脚本 `strategy_trial_drill_events.json`
- `tests/`：8 个子模块独立单元测试与端到端工作流测试
- `docs/`：`DEPTH.md` 与 `SPEC.md`

## 快速开始

### 1. 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 正常多轮问答与升版重检演练

```bash
PYTHONPATH=src python3 -m grid_dispatch_rag demo-normal
```

### 3. 运行 CLI 脏数据与异常对抗演练

```bash
PYTHONPATH=src python3 -m grid_dispatch_rag demo-dirty
```

### 4. 启动纯标准库 HTTP API 服务

```bash
PYTHONPATH=src python3 -m grid_dispatch_rag serve --host 0.0.0.0 --port 8000
```

容器部署通过 `compose.yaml` 将容器内 `8000` 端口映射到宿主机 `18337` 端口，健康检查端点为 `GET /healthz`，路由清单为 `GET /routes`。

### 5. 策略试发：同批标注对照与站点启用回执（M8）

在现有检索评测链路上，用**同一批标注**分别驱动在用策略（`configs/retrieval_policy.json` v1.0.0）与候选策略（v1.2.0-candidate，不同通道权重与门限），逐站裁决并产出带 SHA-256 哈希的回执：

```bash
# 一键演练（注入样本撤回、在用策略换版、切换失败回滚三类并发事件）
bash scripts/run_trial_drill.sh
# 或直接调用 CLI
PYTHONPATH=src python3 -m grid_dispatch_rag trial-release \
  --batch sample_data/strategy_trial_batch.json \
  --events sample_data/strategy_trial_drill_events.json \
  --receipt runtime_data/strategy_trial_receipt.json
```

随仓演练脚本的裁决结果为：**实际启用站点 `SUB-110KV-SHUNING`（枢纽110kV中心站）**；

- `SUB-35KV-DONGCHENG`：标注样本 `T-DC-04` 被撤回，依赖它的初始达标结论立即失效，证据清单出现缺口且试发窗口已关闭 → `DEFER_EVIDENCE_GAP`，顺延下一值班周期 `DUTY-20261204-NIGHT`；
- `SUB-10KV-NANQIAO`：对照达标，但候选门限对切换后核验失败 → `ROLLED_BACK_SWITCH_FAILED`，召回门限与置信度门限**整对原子恢复**到换版后在用原版 `(0.045, 0.42)`（回执 `switch_records[].pair_restored_exactly=true`），该站保持在用策略；
- `SUB-110KV-SHUNING`：并发期间在用策略换版 v1.0.0→v1.1.0，旧对照束被隔离（`comparison_status=STALE_CURRENT_VERSION_CHANGED`），用同批标注对新版在用策略重跑后对照新鲜、达标且切换成功 → `ENABLED`。

不带 `--events` 运行时为干净基线：三站证据齐全且全部达标，回执 `enabled_sites` 为三站。回执同时可经 HTTP 获取：`POST /api/strategy/trial/compare`（仅对照指标）与 `POST /api/strategy/trial/release`（完整裁决回执）。核心实现见 `src/grid_dispatch_rag/strategy_trial_release/`（兼容导入路径 `grid_dispatch_rag.strategy_trial`），验收测试见 `tests/test_strategy_trial_release.py`（18 个用例，覆盖全部六条规则）。
