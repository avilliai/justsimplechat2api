import base64
import json
import time

import httpx
import pytest

from app.accounts import AccountManager
from app.app import create_app
from app.clerk import ClerkSessionCache, build_app_cookie, parse_cookies
from app.upstream import UpstreamForbiddenError, UpstreamRateLimitError, to_ui_message


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


@pytest.mark.asyncio
async def test_chat_completions_non_stream_and_stream_route(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    await manager.add({"cookie": "guestId=test-guest", "remaining": 5})
    app.state.accounts = manager

    async def fake_stream(account, messages, model):
        yield "Hel"
        yield "lo"

    monkeypatch.setattr("app.chat.stream", fake_stream)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/v1/chat/completions", json={
            "model": "google/gemini-3.5-flash-lite",
            "messages": [{"role": "developer", "content": "be brief"}, {"role": "user", "content": "hi"}],
            "stream": False,
        })
        assert r1.status_code == 200
        body = r1.json()
        assert body["choices"][0]["message"]["content"] == "Hello"

        r2 = await client.post("/v1/chat/completions", json={
            "model": "google/gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        assert r2.status_code == 200
        assert "text/event-stream" in r2.headers["content-type"]
        text = r2.text
        assert '"content": "Hel"' in text
        assert '"content": "lo"' in text
        assert '"finish_reason": "stop"' in text
        assert "data: [DONE]" in text


@pytest.mark.asyncio
async def test_cors_options_and_auth_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-secret-key")
    monkeypatch.setenv("ADMIN_KEY", "")
    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    app.state.accounts = manager
    monkeypatch.setattr("app.app.fetch_available_models", lambda: _async_val(["google/gemini-3.5-flash-lite"]))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        ro = await client.options(
            "/v1/chat/completions",
            headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
        )
        assert ro.status_code == 200

        r_unauth = await client.get("/v1/models")
        assert r_unauth.status_code == 401

        r_lower = await client.get("/v1/models", headers={"Authorization": "bearer test-secret-key"})
        assert r_lower.status_code == 200

        r_xkey = await client.get("/v1/models", headers={"x-api-key": "test-secret-key"})
        assert r_xkey.status_code == 200

        # Empty ADMIN_KEY falls back to API_KEY
        r_admin_no = await client.get("/admin/accounts")
        assert r_admin_no.status_code == 401
        r_admin_ok = await client.get("/admin/accounts", headers={"Authorization": "Bearer test-secret-key"})
        assert r_admin_ok.status_code == 200


async def _async_val(v):
    return v


@pytest.mark.asyncio
async def test_streaming_failover_and_error_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setattr("app.chat.backoff", lambda _: 0)
    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    app.state.accounts = manager

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. No accounts -> 503
        r_empty = await client.post("/v1/chat/completions", json={
            "model": "google/gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        assert r_empty.status_code == 503
        assert r_empty.json()["error"]["code"] == "no_available_account"

        # 2. Failover from rate-limited account 1 to healthy account 2 before first chunk
        acc1 = await manager.add({"cookie": "guestId=1", "remaining": 1})
        acc2 = await manager.add({"cookie": "guestId=2", "remaining": 5})

        async def flaky_stream(account, messages, model):
            if account["id"] == acc1["id"]:
                account["remaining"] = 0
                raise UpstreamRateLimitError("HTTP 429 limit", status_code=429)
            yield "recovered"

        monkeypatch.setattr("app.chat.stream", flaky_stream)
        r_ok = await client.post("/v1/chat/completions", json={
            "model": "google/gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        })
        assert r_ok.status_code == 200
        assert '"content": "recovered"' in r_ok.text
        assert acc1["failures"] == 1
        assert acc1["remaining"] == 0

        # 3. Non-retryable 403 returns 403 immediately without penalizing account
        calls = 0

        async def forbidden_stream(account, messages, model):
            nonlocal calls
            calls += 1
            raise UpstreamForbiddenError("locked model", status_code=403)
            yield ""  # pragma: no cover

        monkeypatch.setattr("app.chat.stream", forbidden_stream)
        r_forb = await client.post("/v1/chat/completions", json={
            "model": "anthropic/claude-sonnet-5-5",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        })
        assert r_forb.status_code == 403
        assert calls == 1
        assert acc2["failures"] == 0


@pytest.mark.asyncio
async def test_clerk_pending_org_activation_and_token_cache(monkeypatch):
    now = int(time.time())
    active_jwt = _make_jwt({"iat": now, "exp": now + 60, "sts": "active", "o": {"id": "org_123"}})
    seen_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/client":
            return httpx.Response(200, json={
                "response": {
                    "id": "client_1",
                    "last_active_session_id": "sess_1",
                    "sessions": [{
                        "id": "sess_1",
                        "status": "pending",
                        "tasks": [{"key": "choose-organization"}],
                        "last_active_organization_id": None,
                        "user": {"organization_memberships": []},
                    }],
                }
            })
        if request.method == "POST" and request.url.path == "/v1/organizations":
            assert request.url.params.get("_clerk_session_id") == "sess_1"
            return httpx.Response(200, json={"response": {"id": "org_123", "name": "My Organization"}})
        if request.method == "POST" and request.url.path == "/v1/client/sessions/sess_1/touch":
            assert "active_organization_id=org_123" in request.content.decode()
            return httpx.Response(200, json={"response": {"id": "sess_1", "status": "active", "tasks": None, "last_active_organization_id": "org_123"}})
        if request.method == "POST" and request.url.path == "/v1/client/sessions/sess_1/tokens":
            return httpx.Response(200, json={"jwt": active_jwt})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    real_async_client = httpx.AsyncClient

    def mocked_async_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.clerk.httpx.AsyncClient", mocked_async_client)

    cache = ClerkSessionCache()
    account = {
        "id": "acc-1",
        "cookie": "__client=abc; __client_uat=1700000000; __client_uat_JpVu13LA=1700000000",
    }

    cookie_hdr, mutated = await cache.get_cookie(account)
    assert mutated is True
    assert account["clerk_session_id"] == "sess_1"
    assert account["clerk_org_id"] == "org_123"
    parsed = parse_cookies(cookie_hdr)
    assert parsed["__session"] == active_jwt
    assert parsed["__session_JpVu13LA"] == active_jwt
    assert parsed["__client_uat"] == "1700000000"
    assert seen_calls == [
        ("GET", "/v1/client"),
        ("POST", "/v1/organizations"),
        ("POST", "/v1/client/sessions/sess_1/touch"),
        ("POST", "/v1/client/sessions/sess_1/tokens"),
    ]

    # Second call uses cache without hitting Clerk
    seen_calls.clear()
    cookie_hdr2, mutated2 = await cache.get_cookie(account)
    assert mutated2 is False
    assert cookie_hdr2 == cookie_hdr
    assert seen_calls == []

    # Force refresh uses fast path directly (/tokens only)
    cookie_hdr3, _ = await cache.get_cookie(account, force_refresh=True)
    assert parse_cookies(cookie_hdr3)["__session"] == active_jwt
    assert seen_calls == [("POST", "/v1/client/sessions/sess_1/tokens")]

    # Non-Clerk account passes through untouched
    guest_hdr, guest_mut = await cache.get_cookie({"id": "g1", "cookie": "guestId=xyz"})
    assert guest_hdr == "guestId=xyz" and guest_mut is False


def test_to_ui_message_preserves_tool_calls_and_tool_metadata():
    msg = to_ui_message([
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "function": {"name": "weather", "arguments": "{}"}}]},
        {"role": "tool", "name": "weather", "tool_call_id": "call_1", "content": "sunny 22C"},
    ])
    text = msg["parts"][0]["text"]
    assert "[assistant]" in text and "[tool_calls]" in text and '"weather"' in text
    assert "[tool name=weather call_id=call_1]" in text and "sunny 22C" in text


@pytest.mark.asyncio
async def test_account_reset_at_in_past_becomes_selectable(tmp_path):
    manager = AccountManager(tmp_path / "accounts.json")
    past = await manager.add({"cookie": "guestId=past", "remaining": 0, "reset_at": "2020-01-01T00:00:00.000Z"})
    await manager.add({"cookie": "guestId=future", "remaining": 0, "reset_at": "2099-01-01T00:00:00.000Z"})
    assert await manager.select() == past


@pytest.mark.asyncio
async def test_admin_bulk_check_route_not_shadowed(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    acc = await manager.add({"cookie": "guestId=g1", "password": "secret"})
    app.state.accounts = manager
    checked_ids = []

    async def fake_check(item):
        checked_ids.append(item["id"])
        item["alive"] = True
        return item

    monkeypatch.setattr(manager, "check", fake_check)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        rb = await client.post("/admin/accounts/bulk/check", json={"ids": []})
        assert rb.status_code == 200
        assert rb.json() == {"checked": 1}
        assert checked_ids == [acc["id"]]

        rc = await client.post(f"/admin/accounts/{acc['id']}/check")
        assert rc.status_code == 200
        data = rc.json()
        assert "cookie" not in data and "password" not in data

        rt = await client.post("/admin/accounts/bulk/toggle", json={"ids": [acc["id"]], "enabled": False})
        assert rt.status_code == 200 and rt.json() == {"updated": 1, "enabled": False}
        assert manager.items[0]["enabled"] is False

        rd = await client.post("/admin/accounts/bulk/delete", json={"ids": [acc["id"]]})
        assert rd.status_code == 200 and rd.json() == {"deleted": 1}
        assert manager.items == []

        r_ui = await client.get("/admin/dashboard")
        assert r_ui.status_code == 200 and "JustSimpleChat2API" in r_ui.text and "在线反代实测" in r_ui.text


@pytest.mark.asyncio
async def test_clerk_relogin_via_outlook_client_trust(monkeypatch):
    from app.clerk import relogin_clerk_account
    from app.outlook import OutlookAccount

    now = int(time.time())
    new_jwt = _make_jwt({"iat": now, "exp": now + 60, "sts": "active", "o": {"id": "org_999"}})
    expire_ms = (now + 7 * 86400) * 1000
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/client":
            return httpx.Response(200, json={"response": {"id": "client_new"}}, headers={"set-cookie": "__client=fresh-client; Domain=.clerk.justsimple.chat; Path=/"})
        if request.method == "POST" and request.url.path == "/v1/client/sign_ins":
            return httpx.Response(200, json={
                "response": {
                    "id": "sia_1",
                    "status": "needs_client_trust",
                    "supported_second_factors": [{"strategy": "email_code", "email_address_id": "idn_1"}],
                }
            })
        if request.method == "POST" and request.url.path == "/v1/client/sign_ins/sia_1/prepare_second_factor":
            return httpx.Response(200, json={"response": {"id": "sia_1", "status": "needs_client_trust"}})
        if request.method == "POST" and request.url.path == "/v1/client/sign_ins/sia_1/attempt_second_factor":
            assert "code=654321" in request.content.decode()
            return httpx.Response(200, json={"response": {"id": "sia_1", "status": "complete", "created_session_id": "sess_new"}})
        if request.method == "GET" and request.url.path == "/v1/client":
            return httpx.Response(200, json={
                "response": {
                    "id": "client_new",
                    "last_active_session_id": "sess_new",
                    "sessions": [{
                        "id": "sess_new",
                        "status": "active",
                        "expire_at": expire_ms,
                        "last_active_organization_id": "org_999",
                        "tasks": None,
                        "user": {"organization_memberships": [{"organization": {"id": "org_999"}}]},
                    }],
                }
            })
        if request.method == "POST" and request.url.path == "/v1/client/sessions/sess_new/tokens":
            return httpx.Response(200, json={"jwt": new_jwt})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr("app.clerk.httpx.AsyncClient", lambda *a, **kw: real_async_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}))

    dummy_box = OutlookAccount("u@hotmail.com", "pw", "cid", "rt")
    monkeypatch.setattr("app.clerk.outlook_pool.find_by_address", lambda addr: dummy_box if addr == "u@hotmail.com" else None)

    async def fake_snapshot(box):
        return {"old-msg"}

    async def fake_wait_code(box, existing):
        assert existing == {"old-msg"}
        return "654321"

    monkeypatch.setattr("app.clerk.outlook_pool.snapshot", fake_snapshot)
    monkeypatch.setattr("app.clerk.outlook_pool.wait_code", fake_wait_code)

    acc = {"id": "a1", "kind": "registered", "email": "u@hotmail.com", "password": "pw", "cookie": "__client=stale"}
    sid, org_id, jwt, exp = await relogin_clerk_account(acc)
    assert sid == "sess_new" and org_id == "org_999" and jwt == new_jwt
    assert abs(exp - (now + 7 * 86400)) < 2
    assert parse_cookies(acc["cookie"])["__client"] == "fresh-client"
    assert acc["clerk_session_id"] == "sess_new"
    assert acc["clerk_session_expire_at"] == exp


@pytest.mark.asyncio
async def test_admin_models_and_chat_test_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    await manager.add({"cookie": "guestId=g1", "remaining": 5, "email": "test@example.com"})
    app.state.accounts = manager
    monkeypatch.setattr("app.admin.fetch_available_models", lambda: _async_val(["google/gemini-3.5-flash-lite", "openai/gpt-5.4-nano"]))

    async def fake_stream(account, messages, model):
        yield "pong"

    monkeypatch.setattr("app.admin.stream", fake_stream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        rm = await client.get("/admin/models")
        assert rm.status_code == 200 and rm.json()["count"] == 2
        rt = await client.post("/admin/chat/test", json={"model": "google/gemini-3.5-flash-lite", "prompt": "ping"})
        assert rt.status_code == 200
        body = rt.json()
        assert body["reply"] == "pong" and body["account"] == "test@example.com"


@pytest.mark.asyncio
async def test_admin_register_custom_concurrency(tmp_path, monkeypatch):
    import asyncio
    from app.register import RegistrationManager

    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    regs = RegistrationManager(manager)
    app.state.accounts = manager
    app.state.registrations = regs

    in_flight = 0
    peak = 0

    async def fake_guest():
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return {"id": "g"}

    monkeypatch.setattr(regs, "guest", fake_guest)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_bad = await client.post("/admin/register", json={"kind": "guest", "count": 5, "concurrency": 0})
        assert r_bad.status_code == 422

        r_ok = await client.post("/admin/register", json={"kind": "guest", "count": 6, "concurrency": 3})
        assert r_ok.status_code == 200
        job = r_ok.json()
        assert job["concurrency"] == 3
        await regs.tasks[job["id"]]
        assert regs.jobs[job["id"]]["completed"] == 6
        assert peak == 3


@pytest.mark.asyncio
async def test_manual_captcha_handoff_and_mailbox_release_on_cancel(tmp_path, monkeypatch):
    import asyncio
    from app.outlook import OutlookMailboxPool, OutlookUnusableError
    from app.register import RegistrationManager
    from app.turnstile import TurnstileSolverUnavailableError

    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    outlook_file = tmp_path / "outlook.txt"
    used_file = tmp_path / "used.json"
    outlook_file.write_text(
        "good@hotmail.com----p1----c1----r1\n"
        "dead@hotmail.com----p2----c2----r2\n",
        "utf-8",
    )
    monkeypatch.setenv("OUTLOOK_ACCOUNT_FILE", str(outlook_file))
    monkeypatch.setenv("OUTLOOK_USED_FILE", str(used_file))
    test_pool = OutlookMailboxPool()
    monkeypatch.setattr("app.register.outlook_pool", test_pool)

    async def fake_snapshot(mailbox):
        if mailbox.address == "dead@hotmail.com":
            raise OutlookUnusableError("HTTP 400 invalid_grant")
        return set()

    async def fake_solve(*args, **kwargs):
        raise TurnstileSolverUnavailableError("local solver not running")

    monkeypatch.setattr(test_pool, "snapshot", fake_snapshot)
    monkeypatch.setattr("app.register.solver.solve", fake_solve)

    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    regs = RegistrationManager(manager)
    app.state.accounts = manager
    app.state.registrations = regs

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_start = await client.post("/admin/register", json={"kind": "registered", "count": 2, "concurrency": 2})
        assert r_start.status_code == 200
        job_id = r_start.json()["id"]

        # Wait until good@hotmail.com enters manual pending_captchas while dead@hotmail.com is marked used
        pending = []
        for _ in range(40):
            pending = regs.jobs[job_id].get("pending_captchas") or []
            if pending:
                break
            await asyncio.sleep(0.02)
        assert len(pending) == 1
        assert pending[0]["email"] == "good@hotmail.com"

        # Cancel manual captcha -> good@hotmail.com must NOT be marked used, while dead@hotmail.com IS marked used
        r_cancel = await client.post(
            f"/admin/register/{job_id}/captcha",
            json={"token_id": pending[0]["token_id"], "cancel": True},
        )
        assert r_cancel.status_code == 200
        await regs.tasks[job_id]

    assert test_pool.used == {"dead@hotmail.com"}
    assert test_pool.in_use == set()
    assert json.loads(used_file.read_text("utf-8")) == ["dead@hotmail.com"]


@pytest.mark.asyncio
async def test_check_retries_transient_dns_and_preserves_alive_until_threshold(tmp_path, monkeypatch):
    from app.accounts import TRANSIENT_FAILURE_THRESHOLD, is_transient_network_error, keep_alive_interval_seconds

    monkeypatch.setenv("KEEP_ALIVE_MINUTES", "30")
    monkeypatch.setenv("KEEP_ALIVE_MIN_DELAY", "2")
    monkeypatch.setenv("KEEP_ALIVE_MAX_DELAY", "60")
    assert abs(keep_alive_interval_seconds(105) - (1800.0 / 105.0)) < 0.01
    assert keep_alive_interval_seconds(1) == 60.0
    assert keep_alive_interval_seconds(5000) == 2.0

    dns_err = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
    assert is_transient_network_error(dns_err) is True

    async def no_sleep(_):
        return None

    monkeypatch.setattr("app.accounts.asyncio.sleep", no_sleep)
    manager = AccountManager(tmp_path / "accounts.json")
    acc = await manager.add({"cookie": "guestId=ok", "alive": True, "last_check": time.time() - 100})

    # 1. Transient DNS error on attempt 1 recovers on attempt 2
    attempts = {"n": 0}
    real_client = httpx.AsyncClient

    def recover_handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise dns_err
        return httpx.Response(200, json={
            "session": {"id": "s1", "type": "regular"},
            "usage": {"remaining": 20, "limit": 20, "plan": "FREEMIUM", "resetAt": "2026-12-15T00:00:00.000Z"},
        })

    monkeypatch.setattr(
        "app.accounts.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": httpx.MockTransport(recover_handler)}),
    )
    await manager.check(acc, retries=3)
    assert attempts["n"] == 2
    assert acc["alive"] is True and acc["remaining"] == 20 and acc["transient_failures"] == 0

    # 2. Repeated transient DNS error keeps previously healthy account alive until threshold
    def always_dns_error(request: httpx.Request) -> httpx.Response:
        raise dns_err

    monkeypatch.setattr(
        "app.accounts.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": httpx.MockTransport(always_dns_error)}),
    )
    for expected_tf in range(1, TRANSIENT_FAILURE_THRESHOLD):
        await manager.check(acc, retries=2)
        assert acc["transient_failures"] == expected_tf
        assert acc["alive"] is True
    await manager.check(acc, retries=2)
    assert acc["transient_failures"] == TRANSIENT_FAILURE_THRESHOLD
    assert acc["alive"] is False

    # 3. Real auth failure (session: null) immediately marks alive=False
    acc["alive"] = True
    acc["transient_failures"] = 0
    monkeypatch.setattr(
        "app.accounts.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": httpx.MockTransport(lambda req: httpx.Response(200, json={"session": None, "usage": None}))}),
    )
    await manager.check(acc, retries=2)
    assert acc["alive"] is False and acc["transient_failures"] == 0





