import pytest

from app.turnstile import TurnstileSolver, TurnstileSolverError, TurnstileSolverUnavailableError


@pytest.mark.asyncio
async def test_solver_polls_until_token(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SOLVER_URL", "https://solver.example/")
    solver = TurnstileSolver()
    solver.local_enabled = False
    replies = iter([{"taskId": "abc", "status": "processing"}, {"status": "processing"}, {"status": "ready", "solution": {"token": "ok-token"}}])

    async def fake_get(path, params=None, base_url=None):
        return next(replies)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(solver, "_get", fake_get)
    monkeypatch.setattr("app.turnstile.asyncio.sleep", no_sleep)
    assert await solver.solve("https://example.com", "site-key", action="signup") == "ok-token"


@pytest.mark.asyncio
async def test_solver_rejects_api_error(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SOLVER_URL", "https://solver.example/")
    solver = TurnstileSolver()
    solver.local_enabled = False

    async def fake_get(path, params=None, base_url=None):
        return {"errorId": 1, "errorDescription": "bad request"}

    monkeypatch.setattr(solver, "_get", fake_get)
    with pytest.raises(TurnstileSolverError, match="bad request"):
        await solver.solve("https://example.com", "site-key")


@pytest.mark.asyncio
async def test_solver_defaults_to_empty_remote_url_and_no_autolaunch(monkeypatch):
    monkeypatch.delenv("TURNSTILE_SOLVER_URL", raising=False)
    monkeypatch.setenv("TURNSTILE_LOCAL_ENABLED", "false")
    monkeypatch.setenv("PYPASSER_ENABLED", "false")
    solver = TurnstileSolver()
    assert solver.base_url == ""
    assert not hasattr(solver, "start_local")
    with pytest.raises(TurnstileSolverUnavailableError):
        await solver.solve("https://example.com", "site-key")
