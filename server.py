"""
Personal Layered Memory MCP Server for Gemini Web/App (Cloud Run + Supabase).

Features:
- Streamable HTTP MCP transport (stateless, scale-to-zero friendly on Cloud Run)
- Dual Embedding provider: Alibaba Qwen3.7 Flash (default) or Google Gemini Embedding (1536 dims)
- Layered memory model: soul / fact / user / topic + keywords + summary + raw_quote provenance
- Two-stage progressive recall (high-threshold summary first, on-demand raw quote expansion)
- Built-in stateless OAuth 2.1 + PKCE + Dynamic Client Registration (never loses login across restarts)
- Supabase free-tier keep-alive health endpoint
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import math
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Literal, Optional
from urllib.parse import urlencode, urlparse

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route

try:
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError:
    TransportSecuritySettings = None  # type: ignore[misc,assignment]


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("gemini-memory-mcp")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LayerType = Literal["soul", "fact", "user", "topic"]


class Settings:
    def __init__(self) -> None:
        self.supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        if self.supabase_url.endswith("/rest/v1"):
            self.supabase_url = self.supabase_url[: -len("/rest/v1")]
        self.supabase_key = os.getenv("SUPABASE_KEY", "").strip()

        self.embedding_provider = os.getenv("EMBEDDING_PROVIDER", "qwen").strip().lower()
        self.embedding_dims = int(os.getenv("EMBEDDING_DIMS", "1024"))

        # Qwen (Alibaba Cloud DashScope OpenAI-compatible endpoint)
        self.qwen_api_key = os.getenv("QWEN_API_KEY", "").strip()
        self.qwen_base_url = os.getenv(
            "QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ).strip().rstrip("/")
        self.qwen_model = os.getenv("QWEN_EMBEDDING_MODEL", "qwen3.7-text-embedding-flash").strip()

        # Gemini Embedding (Google AI Studio)
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.gemini_model = os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001").strip()

        # Retrieval defaults
        self.default_threshold = float(os.getenv("DEFAULT_MATCH_THRESHOLD", "0.68"))
        self.default_limit = int(os.getenv("DEFAULT_MATCH_LIMIT", "5"))

        # Built-in stateless OAuth 2.1 settings
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        self.oauth_client_id = os.getenv("OAUTH_CLIENT_ID", "gemini-memory-client").strip()
        self.oauth_client_secret = os.getenv("OAUTH_CLIENT_SECRET", "").strip()
        self.admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
        self.allow_no_auth = os.getenv("ALLOW_NO_AUTH", "false").strip().lower() == "true"

        raw_signing_secret = os.getenv("OAUTH_SIGNING_SECRET", "").strip()
        if raw_signing_secret:
            self.signing_key = hashlib.sha256(raw_signing_secret.encode("utf-8")).digest()
        else:
            seed = f"{self.admin_password}:{self.oauth_client_secret}:{self.supabase_key}:mcp-v1"
            self.signing_key = hashlib.sha256(seed.encode("utf-8")).digest()

        self.access_token_ttl = int(os.getenv("ACCESS_TOKEN_TTL_SEC", str(30 * 86400)))
        self.refresh_token_ttl = int(os.getenv("REFRESH_TOKEN_TTL_SEC", str(180 * 86400)))
        self.auth_code_ttl = 300

        extra_hosts = os.getenv("EXTRA_ALLOWED_REDIRECT_HOSTS", "").strip()
        self.extra_redirect_hosts = [
            h.strip().lower() for h in extra_hosts.split(",") if h.strip()
        ]

        # Optional token to protect /health?ping_db=1
        self.health_ping_token = os.getenv("HEALTH_PING_TOKEN", "").strip()


settings = Settings()
http_client: Optional[httpx.AsyncClient] = None


def get_http_client() -> httpx.AsyncClient:
    if http_client is None:
        raise RuntimeError("HTTP client not initialized")
    return http_client


# ---------------------------------------------------------------------------
# Stateless HMAC-SHA256 Token Helpers (survives Cloud Run scale-to-zero)
# ---------------------------------------------------------------------------


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sign_payload(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body_b64 = _b64url_encode(body)
    sig = hmac.new(settings.signing_key, body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64url_encode(sig)}"


def verify_payload(token: str, expected_typ: str) -> Optional[dict[str, Any]]:
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        body_b64, sig_b64 = parts
        expected_sig = hmac.new(
            settings.signing_key, body_b64.encode("ascii"), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(_b64url_encode(expected_sig), sig_b64):
            return None
        payload = json.loads(_b64url_decode(body_b64).decode("utf-8"))
        if payload.get("typ") != expected_typ:
            return None
        exp = payload.get("exp")
        if exp is not None and time.time() > float(exp):
            return None
        return payload
    except Exception:
        return None


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = _b64url_encode(digest)
    return hmac.compare_digest(computed, code_challenge)


def is_valid_client_id(client_id: str) -> bool:
    if not client_id:
        return False
    if hmac.compare_digest(client_id, settings.oauth_client_id):
        return True
    if client_id.startswith("dcr_"):
        return verify_payload(client_id[4:], "dcr_client") is not None
    return False


def is_allowed_redirect_uri(redirect_uri: str) -> bool:
    try:
        parsed = urlparse(redirect_uri)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    scheme = (parsed.scheme or "").lower()

    if host in ("localhost", "127.0.0.1") and scheme in ("http", "https"):
        return True
    if scheme != "https" or not host:
        return False

    allowed_suffixes = (
        "google.com",
        "googleusercontent.com",
        "googleapis.com",
        "claude.ai",
        "chatgpt.com",
        "openai.com",
        *settings.extra_redirect_hosts,
    )
    for suffix in allowed_suffixes:
        if host == suffix or host.endswith(f".{suffix}"):
            return True
    return False


def get_base_url(request: Request) -> str:
    if settings.public_base_url:
        return settings.public_base_url
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


# ---------------------------------------------------------------------------
# Embedding & Supabase Clients (lightweight httpx, zero heavy SDK bloat)
# ---------------------------------------------------------------------------


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0:
        return vec
    return [v / norm for v in vec]


async def compute_embeddings(
    texts: list[str], *, is_query: bool = False
) -> list[list[float]]:
    if not texts:
        return []
    client = get_http_client()
    provider = settings.embedding_provider

    if provider == "qwen":
        if not settings.qwen_api_key:
            raise RuntimeError("QWEN_API_KEY is not configured")
        resp = await client.post(
            f"{settings.qwen_base_url}/embeddings",
            headers={
                "Authorization": f"Bearer {settings.qwen_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.qwen_model,
                "input": texts,
                "dimensions": settings.embedding_dims,
                "encoding_format": "float",
            },
            timeout=30.0,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Qwen embedding error ({resp.status_code}): {resp.text[:300]}")
        data = resp.json().get("data", [])
        data.sort(key=lambda item: item.get("index", 0))
        return [item["embedding"] for item in data]

    if provider == "gemini":
        if not settings.gemini_api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        task_type = "RETRIEVAL_QUERY" if is_query else "RETRIEVAL_DOCUMENT"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{settings.gemini_model}:embedContent"
        )
        results: list[list[float]] = []
        for text in texts:
            resp = await client.post(
                url,
                params={"key": settings.gemini_api_key},
                json={
                    "content": {"parts": [{"text": text}]},
                    "taskType": task_type,
                    "outputDimensionality": settings.embedding_dims,
                },
                timeout=30.0,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Gemini embedding error ({resp.status_code}): {resp.text[:300]}")
            vec = resp.json()["embedding"]["values"]
            if settings.embedding_dims < 3072:
                vec = _l2_normalize(vec)
            results.append(vec)
        return results

    raise RuntimeError(f"Unsupported EMBEDDING_PROVIDER: {provider}")


def _supabase_headers(*, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    if not settings.supabase_url or not settings.supabase_key:
        raise RuntimeError("SUPABASE_URL or SUPABASE_KEY is not configured")
    headers = {
        "apikey": settings.supabase_key,
        "Content-Type": "application/json",
    }
    # Legacy JWT service_role keys require Authorization: Bearer;
    # new sb_secret_ keys MUST ONLY be sent via apikey header.
    if settings.supabase_key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {settings.supabase_key}"
    if extra:
        headers.update(extra)
    return headers


def _format_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.7f}" for v in vec) + "]"


async def supabase_request(
    method: str,
    path: str,
    *,
    params: Optional[dict[str, str]] = None,
    json_body: Any = None,
    extra_headers: Optional[dict[str, str]] = None,
) -> Any:
    client = get_http_client()
    url = f"{settings.supabase_url}/rest/v1/{path.lstrip('/')}"
    resp = await client.request(
        method,
        url,
        headers=_supabase_headers(extra=extra_headers),
        params=params,
        json=json_body,
        timeout=20.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Supabase error ({resp.status_code}): {resp.text[:300]}")
    if not resp.content:
        return None
    return resp.json()


# ---------------------------------------------------------------------------
# FastMCP Server & Memory Tools
# ---------------------------------------------------------------------------


def _build_fastmcp() -> FastMCP:
    kwargs: dict[str, Any] = {
        "stateless_http": True,
        "json_response": True,
        "streamable_http_path": "/mcp",
    }
    if TransportSecuritySettings is not None:
        # Cloud Run routes requests via *.run.app Host headers; auth is enforced by our OAuth layer.
        kwargs["transport_security"] = TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        )
    return FastMCP(
        "PersonalMemory",
        instructions=(
            "Personal long-term layered memory server. "
            "Use recall_memory sparingly when past context, user preferences, or prior conversations matter. "
            "Expand raw quotes with get_memory_detail only when exact wording is needed. "
            "Use save_memories when archiving a conversation or recording important lasting facts."
        ),
        **kwargs,
    )


mcp = _build_fastmcp()


class MemoryEntry(BaseModel):
    layer: LayerType = Field(
        description=(
            "Memory layer: "
            "'soul' (persona, values, relationship tone), "
            "'user' (user profile, stable preferences, habits), "
            "'fact' (objective facts, projects, decisions, schedules), "
            "'topic' (memorable events, discussions, evolving threads)."
        )
    )
    keywords: list[str] = Field(
        min_length=1,
        max_length=8,
        description="3-6 concise Chinese/English search keywords for this memory.",
    )
    summary: str = Field(
        min_length=2,
        max_length=1000,
        description="1-3 concise sentences capturing the distilled memory.",
    )
    raw_quote: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Optional 1-3 verbatim user/assistant quotes that back up this summary.",
    )


@mcp.tool()
async def recall_memory(
    query: str,
    layer: Optional[LayerType] = None,
    threshold: Optional[float] = None,
    limit: int = 5,
) -> str:
    """
    Stage-1 progressive memory recall.
    Performs high-threshold semantic search and returns only compact metadata
    (id, layer, created_at, keywords, similarity, summary) WITHOUT raw quotes.
    Call get_memory_detail(memory_ids) afterwards ONLY if exact wording/context is needed.
    """
    eff_threshold = settings.default_threshold if threshold is None else max(0.3, min(0.95, threshold))
    eff_limit = max(1, min(15, limit))

    embeddings = await compute_embeddings([query], is_query=True)
    rows = await supabase_request(
        "POST",
        "rpc/match_memories",
        json_body={
            "query_embedding": _format_pgvector(embeddings[0]),
            "match_threshold": eff_threshold,
            "match_count": eff_limit,
            "filter_layer": layer,
        },
    )

    if not rows:
        return json.dumps(
            {
                "matched": 0,
                "hint": "No high-confidence memory matched. Proceed naturally without mentioning memory lookup.",
                "items": [],
            },
            ensure_ascii=False,
        )

    compact = [
        {
            "id": r["id"],
            "layer": r["layer"],
            "created_at": str(r["created_at"])[:19].replace("T", " "),
            "similarity": round(float(r["similarity"]), 3),
            "keywords": r.get("keywords") or [],
            "summary": r["summary"],
        }
        for r in rows
    ]
    return json.dumps({"matched": len(compact), "items": compact}, ensure_ascii=False)


@mcp.tool()
async def get_memory_detail(memory_ids: list[str]) -> str:
    """
    Stage-2 memory expansion.
    Fetches full records including verbatim raw_quote for specific memory IDs returned by recall_memory.
    """
    valid_ids: list[str] = []
    for mid in memory_ids[:10]:
        try:
            valid_ids.append(str(uuid.UUID(mid.strip())))
        except ValueError:
            continue

    if not valid_ids:
        return json.dumps({"items": [], "error": "No valid memory UUIDs provided."}, ensure_ascii=False)

    in_clause = "(" + ",".join(valid_ids) + ")"
    rows = await supabase_request(
        "GET",
        "memories",
        params={
            "select": "id,layer,keywords,summary,raw_quote,status,superseded_reason,created_at,updated_at",
            "id": f"in.{in_clause}",
        },
    )
    return json.dumps({"items": rows or []}, ensure_ascii=False)


@mcp.tool()
async def save_memories(items: list[MemoryEntry]) -> str:
    """
    Archive one or more structured layered memories into long-term storage.
    Each item is embedded semantically and stored with timestamp, keywords, summary, and optional raw_quote.
    """
    if not items:
        return json.dumps({"saved": 0, "message": "Empty items list."}, ensure_ascii=False)
    if len(items) > 20:
        return json.dumps(
            {"saved": 0, "error": "Too many items at once (max 20 per call)."}, ensure_ascii=False
        )

    embed_inputs = [
        f"[{entry.layer}] 关键词: {', '.join(entry.keywords)}\n摘要: {entry.summary}"
        for entry in items
    ]
    vectors = await compute_embeddings(embed_inputs, is_query=False)

    records = []
    for entry, vec in zip(items, vectors):
        records.append(
            {
                "layer": entry.layer,
                "keywords": entry.keywords,
                "summary": entry.summary,
                "raw_quote": entry.raw_quote,
                "status": "active",
                "embedding": _format_pgvector(vec),
            }
        )

    inserted = await supabase_request(
        "POST",
        "memories",
        json_body=records,
        extra_headers={"Prefer": "return=representation"},
    )
    saved_ids = [r["id"] for r in (inserted or [])]
    return json.dumps(
        {
            "saved": len(saved_ids),
            "ids": saved_ids,
            "provider": settings.embedding_provider,
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def invalidate_memory(memory_id: str, reason: str) -> str:
    """
    Mark an outdated or superseded memory as 'archived' so it no longer appears in active recall.
    Use this when user preferences, plans, or facts have changed.
    """
    try:
        clean_id = str(uuid.UUID(memory_id.strip()))
    except ValueError:
        return json.dumps({"updated": False, "error": "Invalid memory UUID."}, ensure_ascii=False)

    now_iso = datetime.now(timezone.utc).isoformat()
    updated = await supabase_request(
        "PATCH",
        "memories",
        params={"id": f"eq.{clean_id}"},
        json_body={
            "status": "archived",
            "superseded_reason": reason[:500],
            "updated_at": now_iso,
        },
        extra_headers={"Prefer": "return=representation"},
    )
    return json.dumps(
        {"updated": bool(updated), "memory_id": clean_id, "status": "archived"},
        ensure_ascii=False,
    )


@mcp.tool()
async def list_recent_memories(
    layer: Optional[LayerType] = None,
    limit: int = 10,
) -> str:
    """
    List the most recent active memories (optionally filtered by layer: soul/fact/user/topic).
    Helpful for bootstrapping persona ('soul') or reviewing recent topics.
    """
    eff_limit = max(1, min(30, limit))
    params = {
        "select": "id,layer,keywords,summary,created_at",
        "status": "eq.active",
        "order": "created_at.desc",
        "limit": str(eff_limit),
    }
    if layer:
        params["layer"] = f"eq.{layer}"

    rows = await supabase_request("GET", "memories", params=params)
    return json.dumps({"count": len(rows or []), "items": rows or []}, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Built-in Stateless OAuth 2.1 + PKCE + DCR Endpoints
# ---------------------------------------------------------------------------


async def oauth_protected_resource(request: Request) -> Response:
    base = get_base_url(request)
    return JSONResponse(
        {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp:tools"],
        }
    )


async def oauth_authorization_server(request: Request) -> Response:
    base = get_base_url(request)
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_post",
                "client_secret_basic",
                "none",
            ],
            "scopes_supported": ["mcp:tools"],
        }
    )


async def oauth_register(request: Request) -> Response:
    """RFC 7591 Stateless Dynamic Client Registration."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)

    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return JSONResponse(
            {"error": "invalid_redirect_uri", "error_description": "redirect_uris is required"},
            status_code=400,
        )
    for uri in redirect_uris:
        if not isinstance(uri, str) or not is_allowed_redirect_uri(uri):
            return JSONResponse(
                {"error": "invalid_redirect_uri", "error_description": f"Disallowed redirect_uri: {uri}"},
                status_code=400,
            )

    now = int(time.time())
    client_payload = {
        "typ": "dcr_client",
        "iat": now,
        "jti": secrets.token_hex(8),
        "uris": redirect_uris,
    }
    client_id = "dcr_" + sign_payload(client_payload)
    auth_method = body.get("token_endpoint_auth_method", "none")

    resp_body: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": now,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "client_name": body.get("client_name", "MCP Client"),
    }
    if auth_method != "none":
        secret_sig = hmac.new(
            settings.signing_key, f"dcr_secret:{client_id}".encode("utf-8"), hashlib.sha256
        ).digest()
        resp_body["client_secret"] = "dcs_" + _b64url_encode(secret_sig)
        resp_body["client_secret_expires_at"] = 0

    return JSONResponse(resp_body, status_code=201)


def _render_login_html(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    code_challenge_method: str,
    scope: str,
    resource: str,
    error_msg: str = "",
) -> str:
    parsed = urlparse(redirect_uri)
    host_display = html.escape(parsed.netloc or redirect_uri)
    err_html = (
        f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
    )

    def hidden(name: str, value: str) -> str:
        return f'<input type="hidden" name="{html.escape(name)}" value="{html.escape(value)}">'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>授权访问 Personal Memory MCP</title>
<style>
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #0f1115; color: #e6e8ec; display: flex; align-items: center;
    justify-content: center; min-height: 100vh;
  }}
  .card {{
    width: 100%; max-width: 390px; background: #181c24; border: 1px solid #2a3140;
    border-radius: 14px; padding: 28px; box-shadow: 0 18px 40px rgba(0,0,0,0.45);
  }}
  h1 {{ margin: 0 0 8px; font-size: 20px; }}
  p {{ margin: 0 0 18px; color: #9aa4b2; font-size: 13px; line-height: 1.5; }}
  .badge {{
    display: inline-block; background: #222938; color: #8ab4f8; padding: 3px 8px;
    border-radius: 6px; font-family: monospace; font-size: 12px;
  }}
  label {{ display: block; font-size: 13px; margin-bottom: 6px; color: #cfd6e0; }}
  input[type="password"] {{
    width: 100%; box-sizing: border-box; padding: 11px 12px; border-radius: 8px;
    border: 1px solid #353f52; background: #101319; color: #fff; font-size: 14px;
    outline: none; margin-bottom: 16px;
  }}
  input[type="password"]:focus {{ border-color: #669df6; }}
  button {{
    width: 100%; padding: 11px; border: none; border-radius: 8px;
    background: #4285f4; color: #fff; font-size: 14px; font-weight: 600; cursor: pointer;
  }}
  button:hover {{ background: #5a95f5; }}
  .err {{
    background: rgba(234,67,53,0.14); border: 1px solid rgba(234,67,53,0.4);
    color: #f28b82; border-radius: 8px; padding: 10px 12px; font-size: 13px; margin-bottom: 14px;
  }}
</style>
</head>
<body>
  <div class="card">
    <h1>连接个人记忆库 (MCP)</h1>
    <p>客户端正在请求授权访问你的长期记忆库，回调目标：<br><span class="badge">{host_display}</span></p>
    {err_html}
    <form method="POST" action="/oauth/authorize">
      {hidden("client_id", client_id)}
      {hidden("redirect_uri", redirect_uri)}
      {hidden("state", state)}
      {hidden("code_challenge", code_challenge)}
      {hidden("code_challenge_method", code_challenge_method)}
      {hidden("scope", scope)}
      {hidden("resource", resource)}
      <label for="password">管理员确认密码 (ADMIN_PASSWORD)</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required autofocus placeholder="输入你部署时设置的密码">
      <button type="submit">授权并连接</button>
    </form>
  </div>
</body>
</html>"""


async def oauth_authorize_get(request: Request) -> Response:
    q = request.query_params
    response_type = q.get("response_type", "")
    client_id = q.get("client_id", "")
    redirect_uri = q.get("redirect_uri", "")
    state = q.get("state", "")
    code_challenge = q.get("code_challenge", "")
    code_challenge_method = q.get("code_challenge_method", "S256")
    scope = q.get("scope", "mcp:tools")
    resource = q.get("resource", "")

    if response_type != "code":
        return JSONResponse({"error": "unsupported_response_type"}, status_code=400)
    if not is_valid_client_id(client_id):
        return JSONResponse({"error": "invalid_client"}, status_code=400)
    if not is_allowed_redirect_uri(redirect_uri):
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    if code_challenge and code_challenge_method != "S256":
        return JSONResponse({"error": "invalid_request", "error_description": "Only S256 PKCE supported"}, status_code=400)
    if not settings.admin_password:
        return JSONResponse({"error": "server_error", "error_description": "ADMIN_PASSWORD is not configured"}, status_code=500)

    return HTMLResponse(
        _render_login_html(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            resource=resource,
        )
    )


async def oauth_authorize_post(request: Request) -> Response:
    form = await request.form()
    client_id = str(form.get("client_id", ""))
    redirect_uri = str(form.get("redirect_uri", ""))
    state = str(form.get("state", ""))
    code_challenge = str(form.get("code_challenge", ""))
    code_challenge_method = str(form.get("code_challenge_method", "S256"))
    scope = str(form.get("scope", "mcp:tools"))
    resource = str(form.get("resource", ""))
    password = str(form.get("password", ""))

    if not is_valid_client_id(client_id) or not is_allowed_redirect_uri(redirect_uri):
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    if not settings.admin_password or not hmac.compare_digest(password, settings.admin_password):
        return HTMLResponse(
            _render_login_html(
                client_id=client_id,
                redirect_uri=redirect_uri,
                state=state,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope,
                resource=resource,
                error_msg="密码错误，请重试。",
            ),
            status_code=401,
        )

    code_payload = {
        "typ": "auth_code",
        "cid": client_id,
        "uri": redirect_uri,
        "cc": code_challenge,
        "scp": scope,
        "res": resource,
        "exp": int(time.time()) + settings.auth_code_ttl,
        "nonce": secrets.token_hex(6),
    }
    code = sign_payload(code_payload)

    params = {"code": code}
    if state:
        params["state"] = state
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(url=f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)


def _extract_client_credentials(request: Request, params: dict[str, Any]) -> tuple[str, str]:
    client_id = str(params.get("client_id", "") or "")
    client_secret = str(params.get("client_secret", "") or "")

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            cid, csec = decoded.split(":", 1)
            client_id = client_id or cid
            client_secret = client_secret or csec
        except Exception:
            pass
    return client_id, client_secret


def _verify_client_secret_if_required(client_id: str, client_secret: str) -> bool:
    if hmac.compare_digest(client_id, settings.oauth_client_id):
        if settings.oauth_client_secret:
            return bool(client_secret) and hmac.compare_digest(
                client_secret, settings.oauth_client_secret
            )
        return True
    if client_id.startswith("dcr_"):
        if not client_secret:
            return True  # public PKCE DCR client
        expected_sig = hmac.new(
            settings.signing_key, f"dcr_secret:{client_id}".encode("utf-8"), hashlib.sha256
        ).digest()
        return hmac.compare_digest(client_secret, "dcs_" + _b64url_encode(expected_sig))
    return False


async def oauth_token(request: Request) -> Response:
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            params = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
    else:
        form = await request.form()
        params = dict(form)

    grant_type = str(params.get("grant_type", ""))
    client_id, client_secret = _extract_client_credentials(request, params)

    now = int(time.time())

    if grant_type == "authorization_code":
        code = str(params.get("code", ""))
        redirect_uri = str(params.get("redirect_uri", ""))
        code_verifier = str(params.get("code_verifier", ""))

        payload = verify_payload(code, "auth_code")
        if payload is None:
            return JSONResponse({"error": "invalid_grant", "error_description": "Invalid or expired code"}, status_code=400)

        cid = client_id or str(payload.get("cid", ""))
        if not hmac.compare_digest(cid, str(payload.get("cid", ""))):
            return JSONResponse({"error": "invalid_grant", "error_description": "client_id mismatch"}, status_code=400)
        if redirect_uri and redirect_uri != payload.get("uri"):
            return JSONResponse({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status_code=400)
        if not _verify_client_secret_if_required(cid, client_secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401)

        cc = str(payload.get("cc", ""))
        if cc:
            if not code_verifier or not verify_pkce_s256(code_verifier, cc):
                return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)

        scope = str(payload.get("scp", "mcp:tools"))
        aud = str(payload.get("res") or f"{get_base_url(request)}/mcp")

    elif grant_type == "refresh_token":
        refresh_token = str(params.get("refresh_token", ""))
        payload = verify_payload(refresh_token, "refresh_token")
        if payload is None:
            return JSONResponse({"error": "invalid_grant", "error_description": "Invalid or expired refresh token"}, status_code=400)

        cid = client_id or str(payload.get("cid", ""))
        if not hmac.compare_digest(cid, str(payload.get("cid", ""))):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        if not _verify_client_secret_if_required(cid, client_secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401)

        scope = str(payload.get("scp", "mcp:tools"))
        aud = str(payload.get("aud") or f"{get_base_url(request)}/mcp")

    else:
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    access_token = sign_payload(
        {
            "typ": "access_token",
            "sub": "owner",
            "cid": cid,
            "scp": scope,
            "aud": aud,
            "iat": now,
            "exp": now + settings.access_token_ttl,
        }
    )
    new_refresh_token = sign_payload(
        {
            "typ": "refresh_token",
            "sub": "owner",
            "cid": cid,
            "scp": scope,
            "aud": aud,
            "iat": now,
            "exp": now + settings.refresh_token_ttl,
        }
    )
    return JSONResponse(
        {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": settings.access_token_ttl,
            "refresh_token": new_refresh_token,
            "scope": scope,
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ---------------------------------------------------------------------------
# Health & Supabase Keep-Alive Endpoint
# ---------------------------------------------------------------------------


async def health(request: Request) -> Response:
    result: dict[str, Any] = {
        "status": "ok",
        "embedding_provider": settings.embedding_provider,
        "db_configured": bool(settings.supabase_url and settings.supabase_key),
        "auth_enabled": not settings.allow_no_auth,
    }
    if request.query_params.get("ping_db") == "1":
        if settings.health_ping_token:
            provided = (
                request.query_params.get("token")
                or request.headers.get("x-health-token", "")
            )
            if not hmac.compare_digest(provided, settings.health_ping_token):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            await supabase_request("GET", "memories", params={"select": "id", "limit": "1"})
            result["db_ping"] = "ok"
        except Exception as exc:
            logger.exception("Supabase ping failed")
            result["db_ping"] = f"error: {exc}"
            return JSONResponse(result, status_code=503)
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# ASGI Auth & Path Normalization Middleware
# ---------------------------------------------------------------------------


class MCPAuthMiddleware:
    """Enforces Bearer OAuth token on /mcp and normalizes /mcp/ -> /mcp to avoid 307 redirects."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == "/mcp/":
            scope = dict(scope, path="/mcp")
            path = "/mcp"

        if path == "/mcp" and not settings.allow_no_auth:
            request = Request(scope, receive=receive)
            if request.method != "OPTIONS":
                auth_header = request.headers.get("authorization", "")
                token = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
                if not token or verify_payload(token, "access_token") is None:
                    base = get_base_url(request)
                    prm_url = f"{base}/.well-known/oauth-protected-resource/mcp"
                    resp = JSONResponse(
                        {"error": "unauthorized", "error_description": "Valid Bearer token required"},
                        status_code=401,
                        headers={
                            "WWW-Authenticate": f'Bearer resource_metadata="{prm_url}", scope="mcp:tools"'
                        },
                    )
                    await resp(scope, receive, send)
                    return

        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Root Starlette Application Assembly
# ---------------------------------------------------------------------------


mcp_http_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app: Starlette):
    global http_client
    http_client = httpx.AsyncClient()
    async with mcp.session_manager.run():
        logger.info(
            "PersonalMemory MCP started (provider=%s, dims=%d, auth=%s)",
            settings.embedding_provider,
            settings.embedding_dims,
            not settings.allow_no_auth,
        )
        try:
            yield
        finally:
            await http_client.aclose()
            http_client = None


starlette_app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", oauth_protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", oauth_protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", oauth_authorization_server, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server/mcp", oauth_authorization_server, methods=["GET"]),
        Route("/.well-known/openid-configuration", oauth_authorization_server, methods=["GET"]),
        Route("/oauth/register", oauth_register, methods=["POST"]),
        Route("/oauth/authorize", oauth_authorize_get, methods=["GET"]),
        Route("/oauth/authorize", oauth_authorize_post, methods=["POST"]),
        Route("/oauth/token", oauth_token, methods=["POST"]),
        Mount("/", app=mcp_http_app),
    ],
    lifespan=lifespan,
)

starlette_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
)

app = MCPAuthMiddleware(starlette_app)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port, proxy_headers=True, forwarded_allow_ips="*")
