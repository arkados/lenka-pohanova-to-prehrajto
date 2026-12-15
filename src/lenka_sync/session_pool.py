"""Round-robin pool of Sdilej.cz accounts with persisted logins.

Every account logs in at most once per cooldown window. The cookies of a
login are stored encrypted (Fernet, key from SDILEJ_SESSION_CACHE_KEY) in a
private directory that GitHub Actions persists with actions/cache, and every
later request - of this run and of later runs - reuses them. Page requests
rotate over the accounts one request at a time. A 429 puts the account and
the whole pool on cooldown. The pool is meant for ONE process: the file locks
do not synchronise separate jobs on hosted runners.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import sys
import threading
import time
from pathlib import Path

import requests
from requests.cookies import RequestsCookieJar

from .media.sdilej import BASE_URL, USER_AGENT, SdilejError, login

LOGIN_COOLDOWN_SECONDS = 1800
REQUEST_INTERVAL_SECONDS = 2.0
MAX_ACCOUNTS = 9


class AllAccountsCoolingDown(SdilejError):
    pass


def accounts_from_env(env=None) -> list[tuple[str, str]]:
    """SDILEJ_EMAIL/PASSWORD plus optional SDILEJ_2_EMAIL ... SDILEJ_9_PASSWORD."""
    env = os.environ if env is None else env
    accounts = []
    for slot in range(1, MAX_ACCOUNTS + 1):
        prefix = "SDILEJ_" if slot == 1 else f"SDILEJ_{slot}_"
        email, password = env.get(prefix + "EMAIL", ""), env.get(prefix + "PASSWORD", "")
        if bool(email) != bool(password):
            raise SdilejError(f"{prefix}EMAIL and {prefix}PASSWORD must be set together")
        if email:
            accounts.append((email, password))
    if len({email.casefold() for email, _ in accounts}) != len(accounts):
        raise SdilejError("Sdilej accounts must be distinct")
    return accounts


def default_directory(env=None) -> Path:
    env = os.environ if env is None else env
    if env.get("SDILEJ_SESSION_DIR"):
        return Path(env["SDILEJ_SESSION_DIR"])
    base = env.get("STATE_DIRECTORY") or str(Path.home() / ".cache/lenka-pohanova-to-prehrajto")
    return Path(base.split(":")[0]) / "sessions"


def _cipher(key: str | None, email: str):
    if not key:
        return None
    from cryptography.fernet import Fernet

    master = base64.b64decode(key, altchars=b"-_", validate=True)
    if len(master) != 32:
        raise SdilejError("Invalid SDILEJ_SESSION_CACHE_KEY")
    digest = hmac.digest(master, b"sdilej-cookie-encryption/v1\0" + email.encode(), hashlib.sha256)
    return Fernet(base64.urlsafe_b64encode(digest))


def _retry_after(response) -> float:
    try:
        return max(0.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return 0.0


class SessionPool:
    def __init__(self, directory, accounts, *, key=None, login_func=login, clock=time.time,
                 sleep=time.sleep, interval=REQUEST_INTERVAL_SECONDS):
        if not accounts:
            raise SdilejError("SDILEJ_EMAIL and SDILEJ_PASSWORD are required")
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.accounts = list(accounts)
        self._ciphers = [_cipher(key, email) for email, _ in self.accounts]
        self._names = [hmac.digest((key or "plain").encode(), email.encode(), hashlib.sha256).hex()[:24]
                       for email, _ in self.accounts]
        self._login = login_func
        self._clock = clock
        self._sleep = sleep
        self.interval = interval
        self.logins = 0
        self._jars: dict[int, list[dict]] = {}
        self._lock = threading.RLock()
        self._ready_at = 0.0

    # --- files -------------------------------------------------------
    def _path(self, index: int, suffix: str) -> Path:
        return self.directory / f"{self._names[index]}.{suffix}"

    def _write(self, path: Path, data: bytes) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        tmp.replace(path)

    def _read_deadline(self, path: Path) -> float:
        try:
            return float(path.read_text())
        except (OSError, ValueError):
            return 0.0

    def _cooldown_left(self, index: int) -> float:
        return self._read_deadline(self._path(index, "cooldown")) - self._clock()

    def _shared_left(self) -> float:
        return self._read_deadline(self.directory / "shared.cooldown") - self._clock()

    def _load(self, index: int) -> list[dict] | None:
        try:
            raw = self._path(index, "session").read_bytes()
            cipher = self._ciphers[index]
            return json.loads(cipher.decrypt(raw) if cipher else raw)
        except Exception:  # missing, corrupt or encrypted under another key
            return None

    def _save(self, index: int, session: requests.Session) -> None:
        cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                   for c in session.cookies if c.domain.lstrip(".").endswith("sdilej.cz")]
        data = json.dumps(cookies, separators=(",", ":")).encode()
        cipher = self._ciphers[index]
        self._write(self._path(index, "session"), cipher.encrypt(data) if cipher else data)
        self._jars[index] = cookies

    # --- sessions ----------------------------------------------------
    def _probe(self, cookies: list[dict]) -> bool:
        session = requests.Session()
        session.headers["User-Agent"] = USER_AGENT
        try:
            for cookie in cookies:
                session.cookies.set(**cookie)
            response = session.get(f"{BASE_URL}/nastaveni", allow_redirects=False, timeout=30)
            return response.status_code == 200 and "SDILEJ" in session.cookies
        finally:
            session.close()

    def ensure(self, index: int) -> str:
        """Make the account usable; returns restored, reused or fresh_login. Raises when cooling down."""
        with self._lock:
            if index in self._jars:
                return "reused"
            cookies = self._load(index)
            if cookies and self._probe(cookies):
                self._jars[index] = cookies
                return "restored"
            self._path(index, "session").unlink(missing_ok=True)
            if self._cooldown_left(index) > 0:
                raise AllAccountsCoolingDown("Sdilej account is in login cooldown")
            # Fence the attempt first: a POST may reach the provider even
            # when the process dies before the result is stored.
            self._write(self._path(index, "cooldown"),
                        str(self._clock() + LOGIN_COOLDOWN_SECONDS).encode())
            email, password = self.accounts[index]
            fresh = self._login(email, password)
            self.logins += 1
            self._save(index, fresh)
            fresh.close()
            self._path(index, "cooldown").unlink(missing_ok=True)
            return "fresh_login"

    def _next_index(self) -> int:
        with (self.directory / "cursor.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lock.seek(0)
            raw = lock.read().strip()
            cursor = int(raw) if raw.isdigit() else 0
            lock.seek(0)
            lock.truncate()
            lock.write(str(cursor + 1))
            return cursor % len(self.accounts)

    def acquire(self) -> tuple[int, RequestsCookieJar]:
        """The next account in rotation with its cookies, one request at a time."""
        with self._lock:
            if self._shared_left() > 0:
                raise AllAccountsCoolingDown("Sdilej request cooldown is active")
            start = self._next_index()
            for offset in range(len(self.accounts)):
                index = (start + offset) % len(self.accounts)
                try:
                    state = self.ensure(index)
                except AllAccountsCoolingDown:
                    continue
                if state == "fresh_login":
                    print(f"sdilej_auth slot={index + 1} session=fresh_login", flush=True)
                wait = self._ready_at - self._clock()
                if wait > 0:
                    self._sleep(wait)
                self._ready_at = self._clock() + self.interval
                jar = RequestsCookieJar()
                for cookie in self._jars[index]:
                    jar.set(**cookie)
                return index, jar
        raise AllAccountsCoolingDown("All Sdilej accounts are in login cooldown")

    def rate_limited(self, index: int, retry_after: float = 0.0) -> None:
        delay = max(LOGIN_COOLDOWN_SECONDS, retry_after)
        deadline = str(self._clock() + delay).encode()
        self._write(self._path(index, "cooldown"), deadline)
        self._write(self.directory / "shared.cooldown", deadline)
        print(f"sdilej_shared_cooldown slot={index + 1} seconds={delay:g}", flush=True)

    def invalidate(self, index: int) -> None:
        with self._lock:
            self._jars.pop(index, None)
            self._path(index, "session").unlink(missing_ok=True)

    def session(self) -> "RotatingSession":
        return RotatingSession(self)


class RotatingSession(requests.Session):
    """A requests session whose every request goes out under the next account."""

    def __init__(self, pool: SessionPool):
        super().__init__()
        self.pool = pool
        self.headers["User-Agent"] = USER_AGENT

    def fork(self) -> "RotatingSession":
        clone = RotatingSession(self.pool)
        clone.headers.update(self.headers)
        return clone

    def request(self, method, url, **kwargs):
        index, jar = self.pool.acquire()
        extra = kwargs.pop("cookies", None)
        if extra:
            jar.update(extra)
        response = super().request(method, url, cookies=jar, **kwargs)
        if response.status_code == 429:
            self.pool.rate_limited(index, _retry_after(response))
        elif response.status_code == 401:
            self.pool.invalidate(index)
        return response


def bootstrap(pool: SessionPool | None = None) -> int:
    """Log in every account that has no valid saved session, once, and save it."""
    pool = pool or SessionPool(default_directory(), accounts_from_env(),
                               key=os.environ.get("SDILEJ_SESSION_CACHE_KEY"))
    usable = 0
    for index in range(len(pool.accounts)):
        try:
            state = pool.ensure(index)
        except AllAccountsCoolingDown:
            state = "cooldown"
        except (SdilejError, requests.RequestException) as error:
            state = f"failed:{type(error).__name__}"
        print(f"sdilej_session slot={index + 1} state={state}", flush=True)
        usable += state in {"restored", "reused", "fresh_login"}
        if state == "fresh_login":
            time.sleep(pool.interval)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            print(f"available={'true' if usable else 'false'}", file=handle)
            print(f"sessions={usable}", file=handle)
    return 0 if usable else 1


if __name__ == "__main__":
    sys.exit(bootstrap())
