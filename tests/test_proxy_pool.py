import httpx
import pytest

from app.app import create_app
from app.accounts import AccountManager
from app.proxy_pool import ProxyConfig, ProxyPool, ProxyPoolError, mask_proxy, normalize_proxy, parse_proxy_lines


def test_normalize_and_mask_proxy_formats():
    assert normalize_proxy("1.2.3.4:8080:alice:s3cr:et", "http") == "http://alice:s3cr%3Aet@1.2.3.4:8080"
    assert normalize_proxy("1.2.3.4:8080:alice:pass", "socks5") == "socks5h://alice:pass@1.2.3.4:8080"
    assert normalize_proxy("alice:pass@1.2.3.4:8080", "http") == "http://alice:pass@1.2.3.4:8080"
    assert normalize_proxy("socks5://alice:pass@1.2.3.4:1080", "http") == "socks5h://alice:pass@1.2.3.4:1080"
    assert normalize_proxy("http://1.2.3.4:3128", "socks5") == "http://1.2.3.4:3128"
    assert normalize_proxy("1.2.3.4:3128", "http") == "http://1.2.3.4:3128"
    assert normalize_proxy("# comment line", "http") is None
    assert normalize_proxy("not-a-proxy", "http") is None

    assert mask_proxy("http://alice:secret123@1.2.3.4:8080") == "http://***@1.2.3.4:8080"
    assert mask_proxy("socks5h://alice:secret123@1.2.3.4:1080") == "socks5h://***@1.2.3.4:1080"
    assert mask_proxy("http://1.2.3.4:3128") == "http://1.2.3.4:3128"

    parsed, invalid = parse_proxy_lines(
        "# header\n1.1.1.1:8001:u1:p1\n2.2.2.2:8002:u2:p2\nbad_entry\n1.1.1.1:8001:u1:p1\n",
        "http",
    )
    assert parsed == ["http://u1:p1@1.1.1.1:8001", "http://u2:p2@2.2.2.2:8002"]
    assert invalid == ["bad_entry"]


@pytest.mark.asyncio
async def test_proxy_pool_round_robin_cooldown_and_sticky(tmp_path):
    pfile = tmp_path / "proxies.txt"
    pfile.write_text(
        "10.0.0.1:8001:u:p1\n"
        "10.0.0.2:8002:u:p2\n"
        "10.0.0.3:8003:u:p3\n",
        "utf-8",
    )
    cfg = ProxyConfig(
        enabled=True,
        strategy="round_robin",
        file_path=pfile,
        config_path=tmp_path / "proxy_config.json",
        protocol="http",
        allow_direct=False,
        cooldown_seconds=60,
    )
    pp = ProxyPool(cfg)

    seq = [await pp.get("acc-1") for _ in range(4)]
    assert seq == [
        "http://u:p1@10.0.0.1:8001",
        "http://u:p2@10.0.0.2:8002",
        "http://u:p3@10.0.0.3:8003",
        "http://u:p1@10.0.0.1:8001",
    ]

    # Cooldown node 2 -> rotation skips it
    await pp.fail("acc-1", "http://u:p2@10.0.0.2:8002", cooldown=120, reason="timeout")
    seq2 = [await pp.get("acc-1") for _ in range(3)]
    assert seq2 == [
        "http://u:p3@10.0.0.3:8003",
        "http://u:p1@10.0.0.1:8001",
        "http://u:p3@10.0.0.3:8003",
    ]

    # Cooldown all nodes with allow_direct=False -> raises ProxyPoolError
    await pp.fail("acc-1", "http://u:p1@10.0.0.1:8001", cooldown=120)
    await pp.fail("acc-1", "http://u:p3@10.0.0.3:8003", cooldown=120)
    with pytest.raises(ProxyPoolError):
        await pp.get("acc-1")

    # Recover via succeed and test sticky strategy
    await pp.succeed("http://u:p1@10.0.0.1:8001")
    await pp.succeed("http://u:p2@10.0.0.2:8002")
    await pp.update_config(strategy="sticky")
    a1 = await pp.get("owner-a")
    a2 = await pp.get("owner-a")
    b1 = await pp.get("owner-b")
    assert a1 == a2
    assert b1 != a1


@pytest.mark.asyncio
async def test_proxy_admin_endpoints_and_credential_masking(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    cfg = ProxyConfig(
        enabled=False,
        strategy="round_robin",
        file_path=tmp_path / "proxies.txt",
        config_path=tmp_path / "proxy_config.json",
        protocol="http",
        allow_direct=True,
    )
    test_pool = ProxyPool(cfg)
    monkeypatch.setattr("app.admin.pool", test_pool)
    monkeypatch.setattr("app.app.pool", test_pool)

    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    app.state.accounts = manager

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_save = await client.post(
            "/admin/proxy/list",
            json={"text": "198.51.100.1:8001:myuser:supersecret\n198.51.100.2:8002:myuser:supersecret\n", "enable": True},
        )
        assert r_save.status_code == 200
        body = r_save.json()
        assert body["saved"] == 2
        assert body["status"]["enabled"] is True
        assert body["status"]["total"] == 2
        assert "supersecret" not in r_save.text
        assert "myuser" not in r_save.text
        assert body["nodes"][0]["proxy"] == "http://***@198.51.100.1:8001"

        r_cfg = await client.put(
            "/admin/proxy/config",
            json={"strategy": "round_robin", "protocol": "socks5", "allow_direct": False, "cooldown_seconds": 90},
        )
        assert r_cfg.status_code == 200
        cbody = r_cfg.json()
        assert cbody["status"]["protocol"] == "socks5"
        assert cbody["status"]["allow_direct"] is False
        assert cbody["nodes"][0]["proxy"] == "socks5h://***@198.51.100.1:8001"
        assert "supersecret" not in r_cfg.text

        r_get = await client.get("/admin/proxy")
        assert r_get.status_code == 200 and len(r_get.json()["nodes"]) == 2
        assert "supersecret" not in r_get.text

        # Test switching mode/hybrid_policy/adaptive/refresh_seconds through admin API
        r_cfg2 = await client.put(
            "/admin/proxy/config",
            json={
                "mode": "hybrid",
                "hybrid_policy": "merge",
                "strategy": "adaptive",
                "refresh_seconds": 120,
            },
        )
        assert r_cfg2.status_code == 200
        st2 = r_cfg2.json()["status"]
        assert st2["mode"] == "hybrid"
        assert st2["hybrid_policy"] == "merge"
        assert st2["strategy"] == "adaptive"
        assert st2["refresh_seconds"] == 120.0
        assert r_cfg2.json()["nodes"][0]["origin"] == "manual"
        assert isinstance(r_cfg2.json()["nodes"][0]["score"], float)


@pytest.mark.asyncio
async def test_proxy_pool_auto_hybrid_and_adaptive_reselection(tmp_path, monkeypatch):
    pfile = tmp_path / "proxies.txt"
    pfile.write_text("10.10.0.1:8001:u:p1\n", "utf-8")

    cfg = ProxyConfig(
        enabled=True,
        mode="hybrid",
        hybrid_policy="manual_first",
        strategy="adaptive",
        file_path=pfile,
        config_path=tmp_path / "proxy_config.json",
        source_url="http://127.0.0.1:8088/proxies.txt?target=justsimple",
        protocol="http",
        allow_direct=False,
        cooldown_seconds=60,
    )
    pp = ProxyPool(cfg)

    async def fake_fetch():
        pp._last_remote_fetch = 9999999999.0
        return ["socks5h://1.1.1.1:1080", "http://8.8.8.8:8080"], ""

    monkeypatch.setattr(pp, "_fetch_remote_source", fake_fetch)

    await pp.refresh(force=True)
    st = pp.status()
    assert st["manual_total"] == 1
    assert st["auto_total"] == 2
    assert st["total"] == 3

    # manual_first always picks manual proxy while ready
    first = await pp.get("acc-1")
    assert first == "http://u:p1@10.10.0.1:8001"

    # When manual proxy is excluded or cooling down, transparently falls over to auto pool
    second = await pp.get("acc-1", exclude={first})
    assert second in {"socks5h://1.1.1.1:1080", "http://8.8.8.8:8080"}

    await pp.fail("acc-1", first, cooldown=120, reason="timeout")
    third = await pp.get("acc-1")
    assert third in {"socks5h://1.1.1.1:1080", "http://8.8.8.8:8080"}

    # Pure auto mode excludes manual file completely
    await pp.update_config(mode="auto")
    st_auto = pp.status()
    assert st_auto["manual_total"] == 0
    assert st_auto["auto_total"] == 2
    picked_auto = await pp.get("acc-1")
    assert picked_auto in {"socks5h://1.1.1.1:1080", "http://8.8.8.8:8080"}

    # Saving a manual list while in auto mode promotes to hybrid because source_url is set
    saved = await pp.save_custom_list("10.10.0.2:8002:u:p2\n")
    assert saved["status"]["mode"] == "hybrid"
    assert saved["status"]["manual_total"] == 1
    assert saved["status"]["auto_total"] == 2


@pytest.mark.asyncio
async def test_upstream_stream_reselects_proxy_before_first_chunk(tmp_path, monkeypatch):
    import app.upstream as upstream

    pfile = tmp_path / "proxies.txt"
    pfile.write_text("10.20.0.1:8001\n10.20.0.2:8002\n", "utf-8")
    cfg = ProxyConfig(
        enabled=True,
        mode="manual",
        strategy="round_robin",
        file_path=pfile,
        config_path=tmp_path / "proxy_config.json",
        allow_direct=False,
    )
    test_pool = ProxyPool(cfg)
    monkeypatch.setattr(upstream, "pool", test_pool)

    seen_proxies = []

    class FakeResp:
        def __init__(self, proxy):
            self.status_code = 200
            self.proxy = proxy

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"type":"text-delta","delta":"hello"}'
            yield "data: [DONE]"

    class FakeClient:
        def __init__(self, proxy):
            self.proxy = proxy

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, json=None, headers=None):
            seen_proxies.append(self.proxy)
            if self.proxy == "http://10.20.0.1:8001":
                raise httpx.ConnectTimeout("bad first proxy")
            return FakeResp(self.proxy)

    def fake_transport_kwargs(proxy, **kw):
        return {"_fake_proxy": proxy}

    monkeypatch.setattr(upstream, "client_transport_kwargs", fake_transport_kwargs)
    monkeypatch.setattr(upstream.httpx, "AsyncClient", lambda **kw: FakeClient(kw.get("_fake_proxy")))

    acc = {"id": "acc-test", "cookie": "guestId=123", "alive": True}
    chunks = [c async for c in upstream.stream(acc, [{"role": "user", "content": "hi"}], "google/gemini-3.5-flash-lite")]
    assert chunks == ["hello"]
    assert seen_proxies == ["http://10.20.0.1:8001", "http://10.20.0.2:8002"]
    assert acc["alive"] is True
