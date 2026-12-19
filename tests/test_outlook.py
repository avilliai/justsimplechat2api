import json
import httpx
import pytest
from app.outlook import OutlookMailboxPool, OutlookUnusableError


def test_outlook_file_format_and_code_extraction(tmp_path, monkeypatch):
    path = tmp_path / "accounts.txt"
    path.write_text("user@example.com----password----client-id----refresh-token\n", "utf-8")
    monkeypatch.setenv("OUTLOOK_ACCOUNT_FILE", str(path))
    monkeypatch.setenv("OUTLOOK_USED_FILE", str(tmp_path / "used.json"))
    pool = OutlookMailboxPool()
    assert pool.accounts[0].address == "user@example.com"


@pytest.mark.asyncio
async def test_outlook_allocate_does_not_mark_used_until_committed(tmp_path, monkeypatch):
    path = tmp_path / "accounts.txt"
    used_path = tmp_path / "used.json"
    path.write_text(
        "a@example.com----p1----c1----r1\n"
        "b@example.com----p2----c2----r2\n",
        "utf-8",
    )
    monkeypatch.setenv("OUTLOOK_ACCOUNT_FILE", str(path))
    monkeypatch.setenv("OUTLOOK_USED_FILE", str(used_path))
    pool = OutlookMailboxPool()

    # Concurrent allocations get distinct accounts without writing used.json
    a = await pool.allocate()
    b = await pool.allocate()
    assert {a.address, b.address} == {"a@example.com", "b@example.com"}
    assert not used_path.exists()
    with pytest.raises(RuntimeError, match="exhausted"):
        await pool.allocate()

    # Releasing returns account to pool without marking used
    await pool.release(a.address)
    assert not used_path.exists()
    reused = await pool.allocate()
    assert reused.address == a.address

    # Only mark_used persists to used.json
    await pool.mark_used(b.address)
    assert json.loads(used_path.read_text("utf-8")) == ["b@example.com"]
    await pool.release(a.address)
    # Only a remains available
    assert (await pool.allocate()).address == "a@example.com"
    with pytest.raises(RuntimeError, match="exhausted"):
        await pool.allocate()


@pytest.mark.asyncio
async def test_outlook_unusable_error_only_on_auth_rejection(tmp_path, monkeypatch):
    path = tmp_path / "accounts.txt"
    path.write_text("dead@example.com----p----c----r\n", "utf-8")
    monkeypatch.setenv("OUTLOOK_ACCOUNT_FILE", str(path))
    monkeypatch.setenv("OUTLOOK_USED_FILE", str(tmp_path / "used.json"))
    pool = OutlookMailboxPool()
    acc = pool.accounts[0]

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.outlook.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": httpx.MockTransport(lambda req: httpx.Response(400, json={"error": "invalid_grant"}))}),
    )
    with pytest.raises(OutlookUnusableError):
        await pool.snapshot(acc)

    # Transient 503 is NOT OutlookUnusableError
    monkeypatch.setattr(
        "app.outlook.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, **{**kw, "transport": httpx.MockTransport(lambda req: httpx.Response(503, text="busy"))}),
    )
    with pytest.raises(RuntimeError) as exc_info:
        await pool.access_token(acc)
    assert not isinstance(exc_info.value, OutlookUnusableError)
