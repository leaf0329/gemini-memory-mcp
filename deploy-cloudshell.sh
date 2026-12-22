#!/usr/bin/env bash
set -euo pipefail

# ==============================================================
# 在 GCP 网页版 Cloud Shell 中执行本脚本，一键部署到 Cloud Run
# 使用前请先复制 .env.example 为 .env 并填入你自己的 Key 和密码
# ==============================================================

if [ ! -f ".env" ]; then
  echo "❌ 未找到 .env 文件！请先执行: cp .env.example .env && nano .env"
  exit 1
fi

set -a
source .env
set +a

SERVICE_NAME="${SERVICE_NAME:-gemini-memory-mcp}"
REGION="${REGION:-us-west1}"

echo "==> 当前 GCP 项目: $(gcloud config get-value project)"
echo "==> 启用所需 API (Cloud Run & Cloud Build)..."
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com

echo "==> 开始构建并部署 ${SERVICE_NAME} 到 ${REGION} (与 Oregon Supabase 同区低延迟)..."

# 用临时 YAML 文件安全传递环境变量（避免密码中的特殊字符破坏命令行）
ENV_FILE="$(mktemp /tmp/cloudrun-env-XXXXXX.yaml)"
trap 'rm -f "$ENV_FILE"' EXIT

python3 - <<'PY' > "$ENV_FILE"
import os, json

keys = [
    "SUPABASE_URL",
    "SUPABASE_KEY",
    "EMBEDDING_PROVIDER",
    "EMBEDDING_DIMS",
    "QWEN_API_KEY",
    "QWEN_BASE_URL",
    "QWEN_EMBEDDING_MODEL",
    "GEMINI_API_KEY",
    "GEMINI_EMBEDDING_MODEL",
    "DEFAULT_MATCH_THRESHOLD",
    "DEFAULT_MATCH_LIMIT",
    "OAUTH_CLIENT_ID",
    "OAUTH_CLIENT_SECRET",
    "ADMIN_PASSWORD",
    "OAUTH_SIGNING_SECRET",
    "HEALTH_PING_TOKEN",
]
for k in keys:
    v = os.environ.get(k, "")
    if v != "":
        print(f"{k}: {json.dumps(v, ensure_ascii=False)}")
PY

gcloud run deploy "${SERVICE_NAME}" \
  --source . \
  --region "${REGION}" \
  --allow-unauthenticated \
  --min-instances 0 \
  --max-instances 2 \
  --memory 512Mi \
  --cpu 1 \
  --timeout 60 \
  --env-vars-file "${ENV_FILE}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region "${REGION}" --format 'value(status.url)')"

echo ""
echo "✅ 部署成功！"
echo "=============================================================="
echo "1. Gemini Custom MCP Server URL:"
echo "   ${SERVICE_URL}/mcp"
echo ""
echo "2. Gemini Show more 弹窗填写:"
echo "   Client ID:     ${OAUTH_CLIENT_ID}"
echo "   Client secret: (你在 .env 里设置的 OAUTH_CLIENT_SECRET)"
echo ""
echo "3. 点击 Next 弹出密码页时输入你在 .env 里设置的 ADMIN_PASSWORD"
echo ""
echo "4. 健康检查测试:"
echo "   curl \"${SERVICE_URL}/health?ping_db=1&token=${HEALTH_PING_TOKEN}\""
echo "=============================================================="
