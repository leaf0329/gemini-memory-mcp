"""End-to-end verification suite for server.py (OAuth 2.1 + PKCE + DCR + MCP Streamable HTTP)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
from urllib.parse import parse_qs, urlparse

# Set test environment BEFORE importing server
os.environ["SUPABASE_URL"] = "https://demo.supabase.co/rest/v1/"
os.environ["SUPABASE_KEY"] = "sb_secret_test_key_123456"
os.environ["EMBEDDING_PROVIDER"] = "qwen"
os.environ["QWEN_API_KEY"] = "sk-test-qwen"
os.environ["OAUTH_CLIENT_ID"] = "gemini-memory-client"
os.environ["OAUTH_CLIENT_SECRET"] = "super-secret-client-value"
os.environ["ADMIN_PASSWORD"] = "my-strong-admin-pass"
os.environ["HEALTH_PING_TOKEN"] = "ping-secret-123"

import httpx  # noqa: E402
import server  # noqa: E402


def make_pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


async def run_all_tests() -> None:
    # Verify SUPABASE_URL trailing /rest/v1 stripping & sb_secret_ header rule
    assert server.settings.supabase_url == "https://demo.supabase.co", server.settings.supabase_url
    hdrs = server._supabase_headers()
    assert hdrs["apikey"] == "sb_secret_test_key_123456"
    assert "Authorization" not in hdrs, "sb_secret_ must NOT be placed in Authorization header!"

    # Monkeypatch external calls (Qwen embedding & Supabase) for offline end-to-end MCP tool tests
    fake_db: dict[str, dict] = {}

    async def fake_embeddings(texts: list[str], *, is_query: bool = False) -> list[list[float]]:
        return [[0.01] * 1024 for _ in texts]

    async def fake_supabase(method: str, path: str, *, params=None, json_body=None, extra_headers=None):
        if method == "POST" and path == "memories":
            inserted = []
            for row in json_body:
                mid = "11111111-1111-4111-8111-111111111111"
                rec = {
                    "id": mid,
                    "layer": row["layer"],
                    "keywords": row["keywords"],
                    "summary": row["summary"],
                    "raw_quote": row.get("raw_quote"),
                    "status": "active",
                    "superseded_reason": None,
                    "created_at": "2026-12-22T16:35:00+00:00",
                    "updated_at": "2026-12-22T16:35:00+00:00",
                }
                fake_db[mid] = rec
                inserted.append(rec)
            return inserted
        if method == "POST" and path == "rpc/match_memories":
            return [
                {
                    "id": rec["id"],
                    "layer": rec["layer"],
                    "keywords": rec["keywords"],
                    "summary": rec["summary"],
                    "similarity": 0.892,
                    "created_at": rec["created_at"],
                }
                for rec in fake_db.values()
                if rec["status"] == "active"
            ]
        if method == "GET" and path == "memories":
            if params and "id" in params:
                return list(fake_db.values())
            return [r for r in fake_db.values() if r["status"] == "active"]
        if method == "PATCH" and path == "memories":
            for rec in fake_db.values():
                rec["status"] = json_body["status"]
                rec["superseded_reason"] = json_body["superseded_reason"]
            return list(fake_db.values())
        return []

    server.compute_embeddings = fake_embeddings  # type: ignore[assignment]
    server.supabase_request = fake_supabase  # type: ignore[assignment]

    async with server.lifespan(server.starlette_app):
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://gemini-memory-mcp-demo.a.run.app",
            headers={"X-Forwarded-Proto": "https"},
        ) as client:
            # 1. Health & Keep-Alive token check
            r = await client.get("/health")
            assert r.status_code == 200 and r.json()["status"] == "ok"
            r_bad_ping = await client.get("/health?ping_db=1&token=wrong")
            assert r_bad_ping.status_code == 403
            r_good_ping = await client.get("/health?ping_db=1&token=ping-secret-123")
            assert r_good_ping.status_code == 200 and r_good_ping.json()["db_ping"] == "ok"

            # 2. Unauthenticated /mcp must return 401 with RFC 9728 WWW-Authenticate
            r_unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert r_unauth.status_code == 401
            www_auth = r_unauth.headers.get("www-authenticate", "")
            assert 'resource_metadata="https://gemini-memory-mcp-demo.a.run.app/.well-known/oauth-protected-resource/mcp"' in www_auth

            # 3. Discovery metadata checks
            r_prm = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert r_prm.status_code == 200
            prm = r_prm.json()
            assert prm["resource"] == "https://gemini-memory-mcp-demo.a.run.app/mcp"
            assert prm["authorization_servers"] == ["https://gemini-memory-mcp-demo.a.run.app"]

            r_as = await client.get("/.well-known/oauth-authorization-server")
            assert r_as.status_code == 200
            as_meta = r_as.json()
            assert as_meta["authorization_endpoint"].endswith("/oauth/authorize")
            assert as_meta["token_endpoint"].endswith("/oauth/token")
            assert as_meta["registration_endpoint"].endswith("/oauth/register")

            # 4. Security: evil redirect_uri rejected
            r_evil = await client.post("/oauth/register", json={"redirect_uris": ["https://evil.example.com/cb"]})
            assert r_evil.status_code == 400

            # 5. Flow A: Pre-configured Static Client (Gemini Show more Client ID + Secret)
            verifier, challenge = make_pkce()
            redirect_uri = "https://vertexaisearch.cloud.google.com/oauth-redirect"
            r_auth_page = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": "gemini-memory-client",
                    "redirect_uri": redirect_uri,
                    "state": "xyz123",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "mcp:tools",
                },
            )
            assert r_auth_page.status_code == 200 and "ADMIN_PASSWORD" in r_auth_page.text

            # Wrong password rejected
            r_wrong_pw = await client.post(
                "/oauth/authorize",
                data={
                    "client_id": "gemini-memory-client",
                    "redirect_uri": redirect_uri,
                    "state": "xyz123",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "password": "wrong-password",
                },
            )
            assert r_wrong_pw.status_code == 401

            # Right password redirects with auth code
            r_ok_auth = await client.post(
                "/oauth/authorize",
                data={
                    "client_id": "gemini-memory-client",
                    "redirect_uri": redirect_uri,
                    "state": "xyz123",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "password": "my-strong-admin-pass",
                },
                follow_redirects=False,
            )
            assert r_ok_auth.status_code == 302
            loc = urlparse(r_ok_auth.headers["location"])
            qs = parse_qs(loc.query)
            assert qs["state"] == ["xyz123"]
            auth_code = qs["code"][0]

            # Bad PKCE rejected
            r_bad_pkce = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": redirect_uri,
                    "client_id": "gemini-memory-client",
                    "client_secret": "super-secret-client-value",
                    "code_verifier": "wrong-verifier",
                },
            )
            assert r_bad_pkce.status_code == 400

            # Bad client_secret rejected
            r_bad_sec = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": redirect_uri,
                    "client_id": "gemini-memory-client",
                    "client_secret": "wrong-secret",
                    "code_verifier": verifier,
                },
            )
            assert r_bad_sec.status_code == 401

            # Valid token exchange
            r_tok = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": redirect_uri,
                    "client_id": "gemini-memory-client",
                    "client_secret": "super-secret-client-value",
                    "code_verifier": verifier,
                },
            )
            assert r_tok.status_code == 200, r_tok.text
            tok_data = r_tok.json()
            access_token = tok_data["access_token"]
            refresh_token = tok_data["refresh_token"]

            # Refresh token exchange
            r_ref = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": "gemini-memory-client",
                    "client_secret": "super-secret-client-value",
                },
            )
            assert r_ref.status_code == 200 and r_ref.json()["access_token"]

            # 6. Flow B: Dynamic Client Registration (RFC 7591)
            dcr_uri = "https://abc.oauth-redirect.googleusercontent.com/callback"
            r_dcr = await client.post(
                "/oauth/register",
                json={"client_name": "Gemini Web", "redirect_uris": [dcr_uri], "token_endpoint_auth_method": "none"},
            )
            assert r_dcr.status_code == 201, r_dcr.text
            dcr_cid = r_dcr.json()["client_id"]
            assert dcr_cid.startswith("dcr_")

            v2, c2 = make_pkce()
            r_dcr_auth = await client.post(
                "/oauth/authorize",
                data={
                    "client_id": dcr_cid,
                    "redirect_uri": dcr_uri,
                    "state": "dcrstate",
                    "code_challenge": c2,
                    "code_challenge_method": "S256",
                    "password": "my-strong-admin-pass",
                },
                follow_redirects=False,
            )
            assert r_dcr_auth.status_code == 302
            dcr_code = parse_qs(urlparse(r_dcr_auth.headers["location"]).query)["code"][0]
            r_dcr_tok = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": dcr_code,
                    "redirect_uri": dcr_uri,
                    "client_id": dcr_cid,
                    "code_verifier": v2,
                },
            )
            assert r_dcr_tok.status_code == 200, r_dcr_tok.text

            # 7. Authenticated MCP Streamable HTTP protocol tests (/mcp and /mcp/)
            mcp_headers = {
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            }
            r_init = await client.post(
                "/mcp",
                headers=mcp_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "gemini-test", "version": "1.0"},
                    },
                },
            )
            assert r_init.status_code == 200, f"init failed: {r_init.status_code} {r_init.text}"
            assert r_init.json()["result"]["serverInfo"]["name"] == "PersonalMemory"

            # Verify trailing slash /mcp/ does NOT 307 redirect
            r_list = await client.post(
                "/mcp/",
                headers=mcp_headers,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                follow_redirects=False,
            )
            assert r_list.status_code == 200, f"tools/list failed: {r_list.status_code} {r_list.text}"
            tool_names = {t["name"] for t in r_list.json()["result"]["tools"]}
            expected_tools = {
                "recall_memory",
                "get_memory_detail",
                "save_memories",
                "invalidate_memory",
                "list_recent_memories",
            }
            assert tool_names == expected_tools, f"Unexpected tools: {tool_names}"

            # 8. End-to-end tool calls: save -> recall -> detail -> list -> invalidate
            async def call_tool(req_id: int, name: str, arguments: dict) -> dict:
                res = await client.post(
                    "/mcp",
                    headers=mcp_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                assert res.status_code == 200, f"{name} HTTP {res.status_code}: {res.text}"
                body = res.json()
                assert "result" in body and not body["result"].get("isError"), body
                return json.loads(body["result"]["content"][0]["text"])

            saved = await call_tool(
                3,
                "save_memories",
                {
                    "items": [
                        {
                            "layer": "user",
                            "keywords": ["咖啡", "拿铁", "不加糖"],
                            "summary": "用户平时喜欢喝冰拿铁，偏好不加糖。",
                            "raw_quote": "我每天下午都要来一杯冰拿铁，千万别放糖。",
                        }
                    ]
                },
            )
            assert saved["saved"] == 1
            mid = saved["ids"][0]

            recalled = await call_tool(4, "recall_memory", {"query": "用户喜欢喝什么咖啡"})
            assert recalled["matched"] == 1
            assert recalled["items"][0]["id"] == mid
            assert "raw_quote" not in recalled["items"][0], "Stage-1 recall must omit raw_quote!"

            detail = await call_tool(5, "get_memory_detail", {"memory_ids": [mid]})
            assert detail["items"][0]["raw_quote"] == "我每天下午都要来一杯冰拿铁，千万别放糖。"

            recent = await call_tool(6, "list_recent_memories", {"layer": "user"})
            assert recent["count"] == 1

            inv = await call_tool(7, "invalidate_memory", {"memory_id": mid, "reason": "改喝美式了"})
            assert inv["updated"] is True and inv["status"] == "archived"

            recalled_after = await call_tool(8, "recall_memory", {"query": "咖啡"})
            assert recalled_after["matched"] == 0

    print("ALL END-TO-END OAUTH 2.1 + MCP TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_all_tests())
