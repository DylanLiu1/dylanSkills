#!/usr/bin/env bash
# Langfuse 独立部署初始化：clone 官方 compose → 生成密钥 → up → 健康检查
# 参考: docs/langfuse-observability-design.md §1
set -euo pipefail

LANGFUSE_DIR="${LANGFUSE_DIR:-$PWD/.langfuse}"
LANGFUSE_PUBLIC_URL="${LANGFUSE_PUBLIC_URL:-http://localhost:3000}"
REPO="https://github.com/langfuse/langfuse.git"
ENV_FILE="$LANGFUSE_DIR/.env"

command -v git >/dev/null || { echo "git not found"; exit 1; }
command -v openssl >/dev/null || { echo "openssl not found"; exit 1; }
command -v docker >/dev/null || { echo "docker not found"; exit 1; }

if [ ! -d "$LANGFUSE_DIR/.git" ]; then
  git clone --depth 1 "$REPO" "$LANGFUSE_DIR"
else
  echo "repo exists, skip clone (升级请自行 git pull 并参考官方 upgrade guide)"
fi

if [ -f "$ENV_FILE" ]; then
  echo ".env exists, not overwriting（旧 volume 保留原密码，覆盖会导致鉴权不一致）"
else
  PG=$(openssl rand -hex 16)
  MINIO=$(openssl rand -hex 16)
  cat > "$ENV_FILE" <<ENV
NEXTAUTH_URL=${LANGFUSE_PUBLIC_URL}
DATABASE_URL=postgresql://postgres:${PG}@postgres:5432/postgres
POSTGRES_PASSWORD=${PG}
SALT=$(openssl rand -hex 16)
ENCRYPTION_KEY=$(openssl rand -hex 32)
NEXTAUTH_SECRET=$(openssl rand -hex 32)
CLICKHOUSE_PASSWORD=$(openssl rand -hex 16)
REDIS_AUTH=$(openssl rand -hex 16)
MINIO_ROOT_PASSWORD=${MINIO}
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=${MINIO}
LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=${MINIO}
LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY=${MINIO}
ENV
  chmod 600 "$ENV_FILE"
  echo "generated $ENV_FILE (chmod 600)"
fi

cd "$LANGFUSE_DIR"
docker compose up -d

ok=
for i in $(seq 1 60); do
  if curl -sf http://localhost:3000/api/public/health; then ok=1; break; fi
  sleep 5
done
if [ -z "$ok" ]; then
  echo "Not ready after 5 minutes, check: docker compose logs langfuse-web" >&2
  exit 1
fi

echo
docker compose ps
echo
echo "Langfuse ready: ${LANGFUSE_PUBLIC_URL}"
echo "下一步：UI 里 Sign up → 创建 Organization / Project → 生成 API Keys"
echo "CI 场景请用官方 headless initialization 预建 org/project/keys"
