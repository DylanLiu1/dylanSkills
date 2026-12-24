#!/usr/bin/env bash
# 独立部署与 SDK 冒烟：健康检查 → auth_check → 发一条最小 trace → flush
# 前置：已设置 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL
set -euo pipefail

BASE="${LANGFUSE_BASE_URL:-http://localhost:3000}"

echo "[1/3] health check"
curl -sf "${BASE}/api/public/health" || { echo "Langfuse web not ready" >&2; exit 1; }
echo

echo "[2/3] SDK auth_check + trace"
python3 - <<'PY'
from langfuse import get_client

lf = get_client()
assert lf.auth_check(), "invalid Langfuse credentials or LANGFUSE_BASE_URL"
with lf.start_as_current_observation(as_type="span", name="smoke-test") as span:
    span.update(input={"check": "deployment"}, output={"ok": True})
lf.flush()          # 短进程必须显式 flush
print("trace sent: smoke-test")
PY

echo "[3/3] 打开 ${BASE} → Traces，确认出现 smoke-test"
