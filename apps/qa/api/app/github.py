import base64
import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from apps.qa.changes import reader

MAIN = "main"
CHECKS = ("pending", "passed", "failed")
API_URL = "https://api.github.com"
WEB_URL = "https://github.com"
API_VERSION = "2022-11-28"
TIMEOUT = 20
TOKEN_MARGIN = 300
PAUSE = 60
PAUSE_LIMIT = 3600
KEY_LIMIT = 16384
PASSED = ("success", "neutral", "skipped")
PERMISSIONS = {"contents": "write", "pull_requests": "write", "checks": "read"}
SETTINGS = ("QA_GITHUB_APP_ID", "QA_GITHUB_APP_INSTALLATION_ID", "QA_GITHUB_APP_PRIVATE_KEY_PATH")
REPOSITORY = re.compile(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)(?<!\.git)")
PUSH_STATUS = re.compile(rb"returned error: ([0-9]{3})")
PUSH_REFUSED = ((401, re.compile(rb"Authentication failed|could not read (?:Username|Password)")),
                (404, re.compile(rb"repository '[^']*' not found")))


class Rejected(Exception):
    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class Denied(Rejected):
    pass


class Unavailable(Exception):
    pass


class Limited(Unavailable):
    pass


@dataclass(frozen=True)
class Pull:
    number: int
    branch: str
    base: str
    head: str
    state: Literal["open", "closed"]
    draft: bool
    merged: bool

    @property
    def status(self) -> str:
        if self.merged:
            return "merged"
        if self.state == "closed":
            return "closed"
        return "draft" if self.draft else "open"


class Remote(Protocol):
    def on_main(self, sha: str) -> bool: ...

    def branch(self, name: str) -> str | None: ...

    def push(self, source: Path, commit: str, branch: str) -> None: ...

    def pulls(self, branch: str) -> list[Pull]: ...

    def create_pull(self, branch: str, base: str, title: str, body: str) -> Pull: ...

    def pull(self, number: int) -> Pull: ...

    def ci(self, sha: str) -> Literal["pending", "passed", "failed"]: ...


class App:
    def __init__(self, app_id: str, installation_id: str, key: RSAPrivateKey, owner: str, repo: str,
                 transport: httpx.BaseTransport | None = None, clock=time.time):
        self._app_id = app_id
        self._installation_id = installation_id
        self._key = key
        self._owner = owner
        self._repo = repo
        self._http = httpx.Client(base_url=API_URL, timeout=TIMEOUT, trust_env=False, transport=transport)
        self._clock = clock
        self._token = None
        self._expires = 0
        self._paused_until = 0
        self._pauses = {}

    def _check_pause(self):
        if self._clock() < self._paused_until:
            raise Limited()

    def _limit(self, source, pause=None):
        if pause is None:
            pause = self._pauses.get(source, PAUSE)
            self._pauses[source] = pause * 2
        self._paused_until = self._clock() + min(max(pause, 1), PAUSE_LIMIT)
        raise Limited()

    def _check_limit(self, response):
        headers = response.headers
        if response.status_code not in (403, 429):
            return
        if headers.get("retry-after", "").isdecimal():
            self._limit("api", int(headers["retry-after"]))
        if headers.get("x-ratelimit-remaining") == "0" and headers.get("x-ratelimit-reset", "").isdecimal():
            self._limit("api", int(headers["x-ratelimit-reset"]) - self._clock())
        if response.status_code == 429 or "rate limit" in response.text.lower():
            self._limit("api")

    def _request(self, method, path, bearer, params=None, body=None, missing=False):
        self._check_pause()
        response = None
        try:
            response = self._http.request(method, path, params=params, json=body, headers={
                "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION,
                "Authorization": f"Bearer {bearer}",
            })
        except httpx.HTTPError:
            pass
        if response is None or response.status_code >= 500:
            raise Unavailable()
        self._check_limit(response)
        if missing and response.status_code == 404:
            return None
        if response.status_code >= 300:
            raise Denied(response.status_code)
        self._pauses.pop("api", None)
        data = None
        try:
            data = response.json()
        except ValueError:
            pass
        if data is None:
            raise Unavailable()
        return data

    def _access(self):
        if self._token is None or self._clock() >= self._expires - TOKEN_MARGIN:
            self._token = None
            now = int(self._clock())
            signed = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self._app_id}, self._key, algorithm="RS256")
            data = self._request("POST", f"/app/installations/{self._installation_id}/access_tokens", signed,
                                 body={"repositories": [self._repo], "permissions": PERMISSIONS})
            self._expires = datetime.fromisoformat(data["expires_at"]).timestamp()
            self._token = data["token"]
        return self._token

    def _call(self, method, path, params=None, body=None, missing=False):
        path = f"/repos/{self._owner}/{self._repo}{path}"
        token = self._access()
        try:
            return self._request(method, path, token, params, body, missing)
        except Denied as error:
            if error.status != 401:
                raise
        self._token = None
        return self._request(method, path, self._access(), params, body, missing)

    @staticmethod
    def _pull(data):
        return Pull(number=data["number"], branch=data["head"]["ref"], base=data["base"]["ref"],
                    head=data["head"]["sha"], state=data["state"], draft=data["draft"],
                    merged=data["merged_at"] is not None)

    def on_main(self, sha: str) -> bool:
        data = self._call("GET", f"/compare/{sha}...{MAIN}", {"per_page": 1}, missing=True)
        if data is None:
            if self.branch(MAIN) is None:
                raise Denied(404)
            return False
        return data["status"] in ("ahead", "identical")

    def branch(self, name: str) -> str | None:
        data = self._call("GET", f"/git/ref/heads/{name}", missing=True)
        return None if data is None else data["object"]["sha"]

    def push(self, source: Path, commit: str, branch: str) -> None:
        self._check_pause()
        basic = base64.b64encode(f"x-access-token:{self._access()}".encode()).decode()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **reader.GIT_ENV, "GIT_CONFIG_COUNT": "1",
               "GIT_CONFIG_KEY_0": f"http.{WEB_URL}/.extraheader",
               "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}
        done = None
        try:
            done = subprocess.run(
                ["git", "-C", str(source), *reader.GIT_CONFIG, "-c", "credential.helper=", "-c", "core.askPass=",
                 "-c", "http.followRedirects=false", "-c", "http.lowSpeedLimit=1", "-c", f"http.lowSpeedTime={TIMEOUT}",
                 "push", "--porcelain", f"--force-with-lease=refs/heads/{branch}:",
                 f"{WEB_URL}/{self._owner}/{self._repo}.git", f"{commit}:refs/heads/{branch}"],
                stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=reader.GIT_TIMEOUT, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if done is None:
            raise Unavailable()
        if done.returncode == 0:
            self._pauses.pop("git", None)
            return
        if b"rejected]" in done.stdout:
            raise Rejected(422)
        found = PUSH_STATUS.search(done.stderr)
        status = int(found[1]) if found else next(
            (code for code, text in PUSH_REFUSED if text.search(done.stderr)), None)
        if status == 429:
            self._limit("git")
        if status in (401, 403, 404):
            raise Denied(status)
        raise Unavailable()

    def pulls(self, branch: str) -> list[Pull]:
        found = self._call("GET", "/pulls", {"head": f"{self._owner}:{branch}", "state": "all", "per_page": 100})
        return [pull for pull in map(self._pull, found) if pull.branch == branch]

    def create_pull(self, branch: str, base: str, title: str, body: str) -> Pull:
        return self._pull(self._call("POST", "/pulls", body={
            "head": branch, "base": base, "title": title, "body": body, "draft": True}))

    def pull(self, number: int) -> Pull:
        return self._pull(self._call("GET", f"/pulls/{number}"))

    def ci(self, sha: str) -> Literal["pending", "passed", "failed"]:
        data = self._call("GET", f"/commits/{sha}/check-runs", {"per_page": 100})
        runs = data["check_runs"]
        if data["total_count"] > len(runs):
            raise Unavailable()
        if any(run["status"] == "completed" and run["conclusion"] not in PASSED for run in runs):
            return "failed"
        return "passed" if runs and all(run["status"] == "completed" for run in runs) else "pending"


def load_key(path):
    key = None
    try:
        with open(path, "rb") as file:
            key = load_pem_private_key(file.read(KEY_LIMIT), None)
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        pass
    if not isinstance(key, RSAPrivateKey):
        raise ValueError("Не удалось прочитать закрытый ключ из QA_GITHUB_APP_PRIVATE_KEY_PATH.")
    return key


def from_environment(environ=os.environ):
    values = [environ.get(name, "") for name in SETTINGS]
    if not any(values):
        return None
    if not all(values):
        raise ValueError(f"Задайте все переменные GitHub App: {', '.join(SETTINGS)}.")
    for name, value in zip(SETTINGS[:2], values):
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError(f"Неверное значение {name}.")
    repository = REPOSITORY.fullmatch(environ.get("VIBE_CHAT_E2E_URL", ""))
    if not repository:
        raise ValueError("Для GitHub App нужен VIBE_CHAT_E2E_URL вида https://github.com/<владелец>/<репозиторий>.")
    return App(values[0], values[1], load_key(values[2]), *repository.groups())
