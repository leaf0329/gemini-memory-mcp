# Gemini Memory MCP

面向 **Gemini 网页端 / 手机 App（Custom Connectors + Skills / Gem）** 的零域名、近零成本**分层长期记忆 MCP 服务**，基于 **Google Cloud Run + Supabase (`pgvector`) + Qwen / Gemini Embedding** 构建。

让官方 Gemini 网页端与移动端 App 摆脱单窗口失忆和黑盒压缩，拥有跨对话、跨账号、跨设备共享的可控长期记忆，同时完全复用你的 Gemini 网页端订阅额度。

---

## 核心特性

- **四层记忆模型**：按 `soul`（人格与相处共识）、`user`（用户画像与偏好）、`fact`（客观事实与项目决策）、`topic`（重要经历与事件脉络）分层归档，每条自带时间戳、关键词与可选原话摘录（`raw_quote`）。
- **两阶段高阈值渐进式召回**：
  1. `recall_memory`：高相似度阈值语义检索，第一阶段仅返回 `id + 时间 + 关键词 + 简短摘要`，省上下文、防无关联想污染；
  2. `get_memory_detail`：模型觉得有必要还原精确措辞时，再按 ID 展开完整原话；
  3. `invalidate_memory`：事实或偏好更新时将旧条目归档作废，避免新旧记忆打架。
- **内置无状态 OAuth 2.1 + PKCE + 动态客户端注册（RFC 7591 / 8414 / 9728）**：
  - 专为 Gemini 网页端 `Connect to an MCP server` 定制，同时支持预设 `Client ID / Secret` 与自动 DCR 注册；
  - Access Token 与 Refresh Token 全部采用 **HMAC-SHA256 无状态签名**，Cloud Run 休眠缩容到 0 或重启后**永不掉登录**。
- **双引擎 1024 维 Embedding**：
  - 默认阿里云百炼 **`qwen3.7-text-embedding-flash`**（中文语义强、极低成本）；
  - 一键切换 Google **`gemini-embedding-001`**（支持 `RETRIEVAL_QUERY` / `RETRIEVAL_DOCUMENT` 任务类型与 L2 归一化）。
- **零域名 & 近零月费**：
  - 直接复用 Cloud Run 官方 `*.run.app` HTTPS 证书（永久免费层 + 可叠加 Google AI Pro 赠送的 GCP Credits）；
  - 数据持久化存储在 Supabase 免费层 `PostgreSQL + pgvector`，附带防 7 天暂停的 Cloud Scheduler 保活接口；
  - 总结归档由 Gemini 网页端模型本身完成，**零额外外部 LLM API 开销**。

---

## 系统架构

```text
Gemini Web / Mobile App (Custom Connector + Skill / Gem)
        │  HTTPS Streamable HTTP (/mcp) + Stateless OAuth 2.1
        ▼
Google Cloud Run (server.py / FastMCP, scale-to-zero)
  ├── Embedding API: Alibaba Qwen3.7 Flash / Google Gemini Embedding (1024d)
  ├── /health?ping_db=1  ◄── Google Cloud Scheduler (每 3 天免费保活)
  ▼
Supabase PostgreSQL + pgvector (HNSW 余弦索引, RLS 锁定仅 service_role 可读写)
```

---

## 提供的 MCP 工具

| 工具名 | 说明 |
| :--- | :--- |
| `recall_memory` | 第一阶段高阈值语义检索，仅返回精简摘要索引（不含冗长原话） |
| `get_memory_detail` | 第二阶段按 UUID 列表展开完整记录与 `raw_quote` 原话摘录 |
| `save_memories` | 批量写入分层记忆并自动计算 1024 维语义向量入库 |
| `invalidate_memory` | 将过时或已变更的旧记忆标记为 `archived` 并记录原因 |
| `list_recent_memories` | 按时间倒序浏览近期活跃记忆（可按 `soul/user/fact/topic` 过滤） |

---

## 快速部署指南（全程零本地工具，使用 GCP 网页版 Cloud Shell）

### 1. 初始化 Supabase 数据库

1. 在 [Supabase](https://supabase.com/) 创建免费项目（推荐选美区 `West US (Oregon)`，开启 `Enable Data API`）。
2. 打开左侧 **SQL Editor**，粘贴并运行 [`supabase_schema.sql`](./supabase_schema.sql)。
3. 在 **Project Settings → API Keys / Data API** 获取：
   - **Project URL**（形如 `https://xxxx.supabase.co`，注意**不要**带末尾 `/rest/v1/`）
   - **Secret key**（`sb_secret_...` 或 Legacy `service_role` Key）

> 本服务端已自动适配 Supabase 新版 `sb_secret_...` Key（仅通过 `apikey` 请求头鉴权，不放入 `Authorization: Bearer`），同时也向后兼容旧版 JWT `service_role` Key。

### 2. 在 Cloud Shell 一键部署到 Cloud Run

打开 [Google Cloud Console](https://console.cloud.google.com/)，点击右上角 **`>_`** 启动网页版 Cloud Shell，执行：

```bash
git clone https://github.com/leaf0329/gemini-memory-mcp.git
cd gemini-memory-mcp
cp .env.example .env
nano .env
```

按 `.env` 里的中文注释填好 `SUPABASE_URL`、`SUPABASE_KEY`、`QWEN_API_KEY`（或切换 `GEMINI_API_KEY`）以及你自己设定的 `OAUTH_CLIENT_SECRET`、`ADMIN_PASSWORD`、`OAUTH_SIGNING_SECRET`、`HEALTH_PING_TOKEN`。保存退出后一键部署：

```bash
chmod +x deploy-cloudshell.sh
./deploy-cloudshell.sh
```

部署完成后，终端会输出类似地址：`https://gemini-memory-mcp-xxxx-uw.a.run.app/mcp`，先用终端给出的 `curl` 命令验证健康检查返回 `"db_ping": "ok"`。

### 3. 设置 Supabase 免费版 3 天自动保活（可选，强烈建议）

Supabase 免费项目连续 7 天无请求会自动暂停。利用 GCP 每月前 3 个永久免费的 Cloud Scheduler 任务自动保活：

```bash
gcloud services enable cloudscheduler.googleapis.com

SERVICE_URL="https://你的CloudRun地址.a.run.app"
PING_TOKEN="你在.env里设的HEALTH_PING_TOKEN"

gcloud scheduler jobs create http keep-supabase-alive \
  --location=us-west1 \
  --schedule="0 4 */3 * *" \
  --uri="${SERVICE_URL}/health?ping_db=1&token=${PING_TOKEN}" \
  --http-method=GET
```

### 4. 接入 Gemini 网页端 & 手机 App

1. 打开 `gemini.google.com`（若未看到自定义应用入口，请确保开启 Gemini 历史记录并使用英文界面 / 支持地区访问），进入 **`Connectors` → `+ Custom`**。
2. 填入：
   - **MCP Server URL**：`https://你的CloudRun地址.a.run.app/mcp`
   - 展开 **Show more**：填入你在 `.env` 中设定的 `OAUTH_CLIENT_ID`（默认 `gemini-memory-client`）与 `OAUTH_CLIENT_SECRET`。
3. 点击 **Next**，在弹出的确认页面输入 `ADMIN_PASSWORD` 完成授权。连接后网页端和手机 App 自动同步生效（多个 Google 账号也可接入同一个 MCP 共享记忆）。
4. 将 [`GEMINI_SKILL_PROMPT.md`](./GEMINI_SKILL_PROMPT.md) 中的模板粘贴至 Gemini 的 **`Skills`** 或专属 **`Gem`**，按喜好定制开头人设即可开始使用。

---

## 本地运行端到端自测

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python test_local.py
```

测试覆盖：健康检查与保活 Token 校验、401 RFC 9728 发现头、静态 Client + 动态 DCR 两种 OAuth 2.1 + PKCE 流程、Refresh Token、非法回调拦截、无 307 路径兼容以及全部 5 个 MCP 工具完整调用链。

---

## License

[MIT](./LICENSE)
