#!/usr/bin/env bash
# 策略试发端到端演练：同批标注对照在用 v1.0.0 与候选 v1.2.0-candidate，
# 脚本化注入样本撤回、在用策略换版、切换失败回滚，产出载明实际启用站点的回执。
#
# 用法：
#   bash scripts/run_trial_drill.sh            # 完整治理演练（六类规则全触发）
#   bash scripts/run_trial_drill.sh --help     # 透传额外参数给 trial-release
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON:-python3}"
if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  if [ -x /opt/py311/bin/python ]; then
    PYTHON_BIN=/opt/py311/bin/python
  else
    echo "需要 Python 3.11+，当前: $("$PYTHON_BIN" --version 2>&1)" >&2
    exit 1
  fi
fi

export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
mkdir -p "$ROOT/runtime_data"

exec "$PYTHON_BIN" -m grid_dispatch_rag trial-release \
  --batch "$ROOT/sample_data/strategy_trial_batch.json" \
  --events "$ROOT/sample_data/strategy_trial_drill_events.json" \
  --receipt "$ROOT/runtime_data/strategy_trial_receipt.json" \
  --sample-dir "$ROOT/sample_data" \
  "$@"
