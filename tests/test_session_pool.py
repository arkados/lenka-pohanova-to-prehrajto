import base64

import pytest
import requests

from lenka_sync import session_pool
from lenka_sync.media.sdilej import SdilejError
from lenka_sync.session_pool import (AllAccountsCoolingDown, SessionPool, accounts_from_env)

KEY = base64.urlsafe_b64encode(b"k" * 32).decode()
ACCOUNTS = [("a@x.cz", "pa"), ("b@x.cz", "pb"), ("c@x.cz", "pc")]


def fake_login_factory(calls):
    def fake_login(email, password):
        calls.append(email)
        session = requests.Session()
        session.cookies.set("SDILEJ", f"cookie-{email}", domain="sdilej.cz", path="/")
        return session
    return fake_login


@pytest.fixture(autouse=True)
def probe_ok(monkeypatch):
    monkeypatch.setattr(SessionPool, "_probe", lambda self, cookies: True)


def pool_for(tmp_path, calls, **kwargs):
    return SessionPool(tmp_path, ACCOUNTS, key=KEY, login_func=fake_login_factory(calls),
                       sleep=lambda s: None, interval=0, **kwargs)


def test_every_account_logs_in_once_and_requests_rotate(tmp_path):
    calls = []
    pool = pool_for(tmp_path, calls)
    used = [pool.acquire()[0] for _ in range(7)]
    assert used == [0, 1, 2, 0, 1, 2, 0]
    assert sorted(calls) == ["a@x.cz", "b@x.cz", "c@x.cz"]


def test_saved_sessions_are_reused_by_the_next_run_and_encrypted(tmp_path):
    calls = []
    pool_for(tmp_path, calls).acquire()
    first_logins = len(calls)
    later = pool_for(tmp_path, calls)
    assert later.ensure(0) == "restored"
    assert len(calls) == first_logins
    stored = b"".join(path.read_bytes() for path in tmp_path.glob("*.session"))
    assert b"cookie-a@x.cz" not in stored


def test_failed_login_leaves_a_fence_and_the_next_account_serves(tmp_path):
    attempts = []

    def flaky(email, password):
        attempts.append(email)
        if email == "a@x.cz":
            raise requests.HTTPError("429")
        return fake_login_factory([])(email, password)

    pool = SessionPool(tmp_path, ACCOUNTS, key=KEY, login_func=flaky, sleep=lambda s: None, interval=0)
    with pytest.raises(requests.HTTPError):
        pool.ensure(0)
    again = SessionPool(tmp_path, ACCOUNTS, key=KEY, login_func=flaky, sleep=lambda s: None, interval=0)
    index, _ = again.acquire()
    assert index == 1
    assert attempts.count("a@x.cz") == 1


def test_429_puts_the_pool_on_shared_cooldown(tmp_path):
    pool = pool_for(tmp_path, [])
    index, _ = pool.acquire()
    pool.rate_limited(index)
    with pytest.raises(AllAccountsCoolingDown):
        pool.acquire()


def test_rotating_session_sends_each_request_under_the_next_account(tmp_path, monkeypatch):
    pool = pool_for(tmp_path, [])
    seen = []

    def fake_request(self, method, url, **kwargs):
        seen.append(kwargs["cookies"].get("SDILEJ"))
        response = requests.Response()
        response.status_code = 200
        return response

    monkeypatch.setattr(requests.Session, "request", fake_request)
    session = pool.session()
    for _ in range(4):
        session.get("https://sdilej.cz/x")
    assert seen == ["cookie-a@x.cz", "cookie-b@x.cz", "cookie-c@x.cz", "cookie-a@x.cz"]
    assert session.fork().pool is pool


def test_env_slots_are_validated():
    env = {"SDILEJ_EMAIL": "a", "SDILEJ_PASSWORD": "p", "SDILEJ_2_EMAIL": "b", "SDILEJ_2_PASSWORD": "q"}
    assert accounts_from_env(env) == [("a", "p"), ("b", "q")]
    with pytest.raises(SdilejError):
        accounts_from_env({"SDILEJ_EMAIL": "a", "SDILEJ_PASSWORD": "p", "SDILEJ_2_EMAIL": "A", "SDILEJ_2_PASSWORD": "q"})
    with pytest.raises(SdilejError):
        accounts_from_env({"SDILEJ_EMAIL": "a"})


def test_bootstrap_logs_each_account_in_once(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(session_pool.time, "sleep", lambda s: None)
    assert session_pool.bootstrap(pool_for(tmp_path, calls)) == 0
    assert session_pool.bootstrap(pool_for(tmp_path, calls)) == 0
    assert len(calls) == 3


def test_every_sdilej_workflow_restores_logs_in_once_and_saves_the_sessions():
    from pathlib import Path

    import yaml

    directory = Path(__file__).parents[1] / ".github/workflows"
    for name in ("upload", "prepare", "repair", "diagnose"):
        steps = yaml.safe_load((directory / f"{name}.yml").read_text())["jobs"]
        steps = next(iter(steps.values()))["steps"]
        uses = [step.get("uses", "") for step in steps]
        assert any(item.startswith("actions/cache/restore") for item in uses), name
        assert any(item.startswith("actions/cache/save") for item in uses), name
        assert any(step.get("run") == "python -m lenka_sync.session_pool" for step in steps), name
        for step in steps:
            if "uses" in step:
                assert "secrets." not in str(step.get("env", {})), name
