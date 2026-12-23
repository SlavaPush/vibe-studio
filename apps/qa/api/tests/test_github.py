import base64
import json
import os
import re
import subprocess
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from apps.qa.changes.reader import CHAT, TESTS
from app import github, planner, publisher
from conftest import ORIGIN
from fake_github import git
from test_publication_flow import confirmed, context, current, hub, operations, retry, state, work
from test_publications import TESTS_URL, repos

REPO = "/repos/example/vibe-chat-e2e"
TOKEN_PATH = "/app/installations/77/access_tokens"
SHA = "a" * 40
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


class Service:
    def __init__(self, hub=None):
        self.hub = hub
        self.now = time.time()
        self.tokens = []
        self.valid = set()
        self.calls = []
        self.bodies = []
        self.faults = {}
        self.pushes = []
        self.push_status = None
        self.answers = {}
        self.app = github.App("11", "77", KEY, "example", "vibe-chat-e2e", httpx.MockTransport(self.handle),
                              lambda: self.now)

    def fault(self, method, path, *answers):
        self.faults[method, path] = list(answers)

    def count(self, method, path):
        return self.calls.count((method, path))

    def handle(self, request):
        assert request.url.host == "api.github.com" and request.url.scheme == "https"
        method, path = request.method, request.url.path
        scheme, _, bearer = request.headers["authorization"].partition(" ")
        assert scheme == "Bearer" and bearer not in str(request.url)
        self.calls.append((method, path))
        queue = self.faults.get((method, path), [])
        answer = queue.pop(0) if queue else None
        if isinstance(answer, httpx.Response):
            return answer
        if path == TOKEN_PATH:
            claims = jwt.decode(bearer, KEY.public_key(), algorithms=["RS256"], issuer="11",
                                options={"verify_exp": False, "verify_iat": False})
            assert claims["iat"] == int(self.now) - 60 and self.now < claims["exp"] <= self.now + 600
            self.bodies.append(json.loads(request.content))
            token = f"ghs_secret_{len(self.tokens)}"
            self.tokens.append(token)
            self.valid = {token}
            expires = datetime.fromtimestamp(self.now + 3600, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return httpx.Response(201, json={"token": token, "expires_at": expires})
        if bearer not in self.valid:
            return httpx.Response(401, json={"message": "Bad credentials"})
        response = self.route(method, path.removeprefix(REPO), request)
        if answer == "lost":
            raise httpx.ReadTimeout("lost", request=request)
        return response

    def route(self, method, path, request):
        if path in self.answers:
            return httpx.Response(200, json=self.answers[path])
        if found := re.fullmatch(r"/compare/([0-9a-f]{40})\.\.\.main", path):
            return httpx.Response(200, json={"status": "ahead" if self.hub.on_main(found[1]) else "diverged"})
        if found := re.fullmatch(r"/git/ref/heads/(.+)", path):
            tip = self.hub.branch(found[1])
            return httpx.Response(200, json={"object": {"sha": tip}}) if tip else httpx.Response(404, json={})
        if (method, path) == ("GET", "/pulls"):
            owner, _, branch = request.url.params["head"].partition(":")
            assert owner == "example" and request.url.params["state"] == "all"
            return httpx.Response(200, json=[self.pull(item) for item in self.hub.stored() if item["branch"] == branch])
        if (method, path) == ("POST", "/pulls"):
            body = json.loads(request.content)
            assert set(body) == {"head", "base", "title", "body", "draft"} and body["draft"] is True
            try:
                self.hub.create_pull(body["head"], body["base"], body["title"], body["body"])
            except github.Rejected as error:
                return httpx.Response(error.status, json={"message": "Validation Failed"})
            return httpx.Response(201, json=self.pull(self.hub.stored()[-1]))
        if found := re.fullmatch(r"/pulls/([0-9]+)", path):
            return httpx.Response(200, json=self.pull(self.hub.stored()[int(found[1]) - 1]))
        if re.fullmatch(r"/commits/[0-9a-f]{40}/check-runs", path):
            return httpx.Response(200, json=checks(("completed", "success")))
        raise AssertionError(path)

    @staticmethod
    def pull(item):
        return {"number": item["number"], "head": {"ref": item["branch"], "sha": item["head"]},
                "base": {"ref": item["base"]}, "state": item["state"], "draft": item["draft"],
                "merged_at": "2026-12-23T10:00:00Z" if item["merged"] else None}


def checks(*runs):
    return {"total_count": len(runs), "check_runs": [{"status": status, "conclusion": conclusion}
                                                     for status, conclusion in runs]}


@pytest.fixture
def service(hub, monkeypatch):
    service = Service(hub)
    git(hub.origin, "config", "http.receivepack", "true")
    backend = os.path.join(subprocess.check_output(["git", "--exec-path"], text=True).strip(), "git-http-backend")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            prefix = "/example/vibe-chat-e2e.git"
            assert path.startswith(prefix)
            scheme, _, value = self.headers.get("Authorization", "").partition(" ")
            token = base64.b64decode(value).decode().removeprefix("x-access-token:") if scheme == "Basic" else None
            status = service.push_status or (None if token in service.valid else 401)
            service.pushes.append((self.command, status))
            if status:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            done = subprocess.run([backend], input=data, capture_output=True, check=True, env={
                "PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(hub.origin), "GIT_HTTP_EXPORT_ALL": "1",
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "PATH_INFO": path.removeprefix(prefix), "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(data)),
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""), "REMOTE_USER": "app",
            })
            head, _, body = done.stdout.partition(b"\r\n\r\n")
            self.send_response(200)
            for line in head.decode().splitlines():
                self.send_header(*line.split(": ", 1))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(github, "WEB_URL", f"http://127.0.0.1:{server.server_port}")
    yield service
    server.shutdown()
    server.server_close()


def secrets_of(service):
    encoded = [base64.b64encode(f"x-access-token:{token}".encode()).decode() for token in service.tokens]
    return [*service.tokens, *encoded, "PRIVATE KEY", "eyJ", *pem(KEY).decode().splitlines()[1:-1]]


def without_secrets(service, text):
    assert not [value for value in secrets_of(service) if value in text]


def chain(error):
    while error:
        yield repr(error) + str(error)
        error = error.__cause__ or error.__context__


def test_publication_opens_draft_and_reads_ci(user, db, repos, hub, service, monkeypatch, capfd):
    monkeypatch.setattr(publisher, "REFRESH_SECONDS", 0)
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    ctx = context(repos, service.app)
    work(ctx)
    opened = current(user, publication)
    assert (opened["status"], opened["pr_url"], opened["pr_status"]) == ("opened", f"{TESTS_URL}/pull/1", "draft")
    assert hub.tip(publication["branch"]) == preview["commit_sha"]
    assert [(item["title"], item["body"]) for item in hub.stored()] == [(preview["pr_title"], preview["pr_body"])]
    work(ctx)
    assert current(user, publication)["ci_status"] == "passed"
    assert service.bodies == [{"repositories": ["vibe-chat-e2e"], "permissions": {
        "contents": "write", "pull_requests": "write", "checks": "read"}}]
    assert service.count("POST", f"{REPO}/pulls") == 1 and len(service.tokens) == 1
    tables = [db.execute(f"SELECT t::text FROM qa.{name} t").fetchall()
              for name in ("publications", "publication_operations", "previews", "events")]
    without_secrets(service, repr(tables) + "".join(capfd.readouterr()) + (hub.origin / "config").read_text()
                    + repr(vars(service.app)["_key"]) + repr(service.app))


def test_lost_pr_response_gives_no_second_pr(user, db, repos, hub, service, capfd):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    service.fault("POST", f"{REPO}/pulls", "lost")
    ctx = context(repos, service.app)
    work(ctx)
    assert state(user, publication) == ("unknown", None, 2)
    work(ctx)
    assert state(user, publication) == ("opened", None, 3)
    assert len(hub.stored()) == 1 and service.count("POST", f"{REPO}/pulls") == 1
    without_secrets(service, "".join(capfd.readouterr()))


@pytest.mark.parametrize("method,path,status", [
    ("POST", TOKEN_PATH, 401), ("POST", TOKEN_PATH, 403), ("POST", TOKEN_PATH, 404), ("POST", TOKEN_PATH, 422),
    ("GET", f"{REPO}/pulls", 403), ("POST", f"{REPO}/pulls", 403), ("push", None, 403), ("push", None, 404),
])
def test_denied_access_ends_attempt_and_allows_retry(user, db, repos, hub, service, capfd, method, path, status):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    if method == "push":
        service.push_status = status
    else:
        service.fault(method, path, httpx.Response(status, json={"message": "Resource not accessible"}))
    ctx = context(repos, service.app)
    work(ctx)
    assert state(user, publication) == ("failed", "github_rejected", 2)
    assert not hub.stored()
    sent = len(service.calls)
    work(ctx, 2)
    assert len(service.calls) == sent
    output = "".join(capfd.readouterr())
    refusal = {"push": f"отправку ветки, код {status}", f"POST {REPO}/pulls": f"создание PR, код {status}"}.get(
        method if method == "push" else f"{method} {path}", f"запрос, HTTP {status}")
    assert output == f"Публикация {publication['id']}: GitHub отклонил {refusal}.\n"
    without_secrets(service, output)
    service.push_status = None
    retry(user, publication, version=2)
    work(ctx)
    assert state(user, publication) == ("opened", None, 4) and len(hub.stored()) == 1


def test_denied_reconciliation_keeps_unknown_and_waits(user, db, repos, hub, service, monkeypatch):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    service.fault("POST", f"{REPO}/pulls", "lost")
    ctx = context(repos, service.app)
    work(ctx)
    service.fault("GET", f"{REPO}/pulls", httpx.Response(403, json={"message": "Resource not accessible"}))
    work(ctx)
    sent = len(service.calls)
    work(ctx, 2)
    assert len(service.calls) == sent and state(user, publication) == ("unknown", None, 2)
    ctx.refreshed.clear()
    work(ctx)
    assert state(user, publication) == ("opened", None, 3) and len(hub.stored()) == 1


def test_refused_pr_with_denied_search_is_reconciled(user, db, repos, hub, service):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    service.fault("POST", f"{REPO}/pulls", httpx.Response(403, json={"message": "Resource not accessible"}))
    service.fault("GET", f"{REPO}/pulls", None, httpx.Response(403, json={"message": "Resource not accessible"}))
    ctx = context(repos, service.app)
    work(ctx)
    assert state(user, publication) == ("unknown", None, 2)
    assert operations(db, publication) == [(1, "pull", None, None, None)]
    work(ctx)
    assert state(user, publication) == ("failed", "not_created", 3)
    assert not hub.stored() and service.count("POST", f"{REPO}/pulls") == 1


def test_expired_token_is_replaced(user, db, repos, hub, service):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    service.app.branch("main")
    service.valid = set()
    work(context(repos, service.app))
    assert state(user, publication)[0] == "opened" and len(service.tokens) == 2
    service.now += 3600 - 300 - 5
    service.app.branch("main")
    assert len(service.tokens) == 2
    service.now += 10
    service.app.branch("main")
    assert len(service.tokens) == 3 and service.count("POST", TOKEN_PATH) == 3


def test_token_rejected_twice_is_denied():
    service = Service()
    denied = [httpx.Response(401, json={}) for _ in range(3)]
    service.fault("GET", f"{REPO}/pulls/1", *denied)
    with pytest.raises(github.Denied) as error:
        service.app.pull(1)
    assert error.value.status == 401 and service.count("GET", f"{REPO}/pulls/1") == 2 and len(service.tokens) == 2


def limited(kind, now):
    if kind == "retry-after":
        return httpx.Response(429, headers={"retry-after": "90"}, json={})
    if kind == "primary":
        return httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(now) + 90)},
                              json={})
    return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."})


@pytest.mark.parametrize("kind,pause", [("retry-after", 90), ("primary", 90), ("secondary", 60), ("push", 60)])
def test_rate_limit_pauses_all_requests(user, db, repos, hub, service, monkeypatch, capfd, kind, pause):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    if kind == "push":
        service.push_status = 429
    else:
        service.fault("GET", f"{REPO}/pulls", limited(kind, service.now))
    builds, build = [], publisher.build
    monkeypatch.setattr(publisher, "build", lambda *args: builds.append(1) or build(*args))
    ctx = context(repos, service.app)
    work(ctx, 3)
    assert len(builds) == 1
    limit = f"Публикация {publication['id']} отложена: лимит запросов GitHub.\n"
    assert capfd.readouterr().err == limit
    sent = len(service.calls), len(service.pushes)
    service.now += pause - 5
    ctx.refreshed.clear()
    work(ctx)
    assert (len(service.calls), len(service.pushes)) == sent
    assert state(user, publication) == ("requested", None, 1)
    assert capfd.readouterr().err == limit
    service.push_status = None
    service.now += 6
    ctx.refreshed.clear()
    work(ctx)
    assert state(user, publication) == ("opened", None, 2) and len(hub.stored()) == 1


def test_rate_limit_on_pr_request_is_reconciled(user, db, repos, hub, service):
    task, run_id, preview, publication, _ = confirmed(db, user, repos)
    service.fault("POST", f"{REPO}/pulls", limited("retry-after", service.now))
    ctx = context(repos, service.app)
    work(ctx, 2)
    assert state(user, publication) == ("unknown", None, 2)
    service.now += 91
    ctx.refreshed.clear()
    work(ctx)
    assert state(user, publication) == ("failed", "not_created", 3)
    assert not hub.stored() and service.count("POST", f"{REPO}/pulls") == 1
    assert operations(db, publication) == [(1, "done", "failed", "not_created", None)]


def test_secondary_limit_pause_grows():
    service = Service()
    service.answers["/git/ref/heads/main"] = {"object": {"sha": SHA}}
    service.fault("GET", f"{REPO}/git/ref/heads/main", *[limited("secondary", 0) for _ in range(2)])
    for pause in (60, 120):
        with pytest.raises(github.Limited):
            service.app.branch("main")
        service.now += pause - 1
        with pytest.raises(github.Limited):
            service.app.branch("main")
        service.now += 2
    assert service.app.branch("main") == SHA and service.count("GET", f"{REPO}/git/ref/heads/main") == 3


def test_push_limit_pause_grows_despite_api_answers(hub, service, repos):
    commit = hub.commit("refs/heads/main", "Первый")
    service.push_status = 429
    for pause in (60, 120):
        with pytest.raises(github.Limited):
            service.app.push(hub.origin, commit, "qa/pub_1")
        service.now += pause - 1
        with pytest.raises(github.Limited):
            service.app.branch("main")
        service.now += 2
        assert service.app.branch("main")
    service.push_status = None
    service.app.push(hub.origin, commit, "qa/pub_1")
    assert hub.tip("qa/pub_1") == commit


def test_push_passes_token_only_in_environment(hub, service, repos, monkeypatch):
    calls, run = [], subprocess.run

    def record(args, **options):
        calls.append((args, options.get("env")))
        return run(args, **options)

    commit = hub.commit("refs/heads/main", "Первый")
    monkeypatch.setattr(github.subprocess, "run", record)
    service.app.push(hub.origin, commit, "qa/pub_1")
    [(args, env)] = [(args, env) for args, env in calls if "push" in args]
    without_secrets(service, " ".join(args))
    assert base64.b64encode(f"x-access-token:{service.tokens[0]}".encode()).decode() in env["GIT_CONFIG_VALUE_0"]


def test_push_does_not_overwrite_branch(hub, service, repos):
    first, second = (hub.commit("refs/heads/main", text) for text in ("Первый", "Второй"))
    service.app.push(hub.origin, first, "qa/pub_1")
    with pytest.raises(github.Rejected):
        service.app.push(hub.origin, second, "qa/pub_1")
    assert hub.tip("qa/pub_1") == first


@pytest.mark.parametrize("runs,expected", [
    ([], "pending"), ([("queued", None)], "pending"), ([("completed", "success"), ("in_progress", None)], "pending"),
    ([("completed", "success"), ("completed", "skipped")], "passed"),
    ([("completed", "failure"), ("in_progress", None)], "failed"), ([("completed", "cancelled")], "failed"),
    ([("completed", "timed_out")], "failed"),
])
def test_ci_uses_all_checks(runs, expected):
    service = Service()
    service.answers[f"/commits/{SHA}/check-runs"] = checks(*runs)
    assert service.app.ci(SHA) == expected


def test_ci_with_incomplete_page_is_unavailable():
    service = Service()
    service.answers[f"/commits/{SHA}/check-runs"] = checks(("completed", "success")) | {"total_count": 101}
    with pytest.raises(github.Unavailable):
        service.app.ci(SHA)


def test_missing_commit_and_foreign_branches():
    service = Service()
    service.fault("GET", f"{REPO}/compare/{SHA}...main", *[httpx.Response(404, json={}) for _ in range(2)])
    service.fault("GET", f"{REPO}/git/ref/heads/main", httpx.Response(404, json={}))
    service.answers["/git/ref/heads/main"] = {"object": {"sha": SHA}}
    with pytest.raises(github.Denied):
        service.app.on_main(SHA)
    assert service.app.on_main(SHA) is False
    item = {"number": 1, "branch": "qa/pub_1", "base": "main", "head": SHA, "state": "closed", "draft": False,
            "merged": True}
    service.answers["/pulls"] = [service.pull(item), service.pull(item | {"number": 2, "branch": "other"})]
    assert [(pull.number, pull.status) for pull in service.app.pulls("qa/pub_1")] == [(1, "merged")]


@pytest.mark.parametrize("answer", ["lost", httpx.Response(502), httpx.Response(200, text="<html>")])
def test_errors_do_not_contain_secrets(answer):
    service = Service()
    service.answers["/pulls/1"] = {}
    service.fault("GET", f"{REPO}/pulls/1", answer)
    with pytest.raises(github.Unavailable) as error:
        service.app.pull(1)
    assert error.value.__cause__ is None and error.value.__context__ is None
    without_secrets(service, "".join(chain(error.value)))


@pytest.mark.parametrize("configured", [True, False])
def test_planner_passes_client_to_context(tmp_path, repos, monkeypatch, configured):
    key = tmp_path / "app.pem"
    key.write_bytes(pem(KEY))
    paths = repos["repositories"]._paths
    settings = {"DATABASE_URL": "postgresql://test", "QA_ORIGIN": ORIGIN, "VIBE_CHAT_E2E_URL": TESTS_URL,
                "VIBE_CHAT_APP_DIR": str(paths[CHAT]), "VIBE_CHAT_E2E_DIR": str(paths[TESTS])}
    for name in github.SETTINGS:
        monkeypatch.delenv(name, raising=False)
    if configured:
        settings |= dict(zip(github.SETTINGS, ("11", "77", str(key))))
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    contexts = []

    async def serve(ctx, stop):
        contexts.append(ctx)

    monkeypatch.setattr(planner, "serve", serve)
    monkeypatch.setattr("sys.argv", ["planner"])
    assert planner.main() == 0
    assert isinstance(contexts[0].github, github.App) if configured else contexts[0].github is None


def test_settings(tmp_path):
    key = tmp_path / "app.pem"
    key.write_bytes(pem(KEY))
    names = dict(zip(github.SETTINGS, ("11", "77", str(key))))
    valid = names | {"VIBE_CHAT_E2E_URL": TESTS_URL}
    assert github.from_environment({"VIBE_CHAT_E2E_URL": TESTS_URL}) is None
    app = github.from_environment(valid)
    assert (app._owner, app._repo) == ("example", "vibe-chat-e2e")
    app._http.close()
    broken, other = tmp_path / "broken.pem", tmp_path / "other.pem"
    broken.write_bytes(pem(KEY)[:300])
    other.write_bytes(pem(ec.generate_private_key(ec.SECP256R1())))
    changes = [{name: ""} for name in valid] + [
        {"QA_GITHUB_APP_ID": "../1"}, {"QA_GITHUB_APP_INSTALLATION_ID": "7/7"},
        {"VIBE_CHAT_E2E_URL": "https://git.example/example/vibe-chat-e2e"},
        {"VIBE_CHAT_E2E_URL": TESTS_URL + ".git"},
        *({"QA_GITHUB_APP_PRIVATE_KEY_PATH": str(path)} for path in (tmp_path / "missing.pem", broken, other)),
    ]
    for change in changes:
        with pytest.raises(ValueError) as error:
            github.from_environment(valid | change)
        text = "".join(chain(error.value))
        assert not [line for line in pem(KEY).decode().splitlines()[1:-1] if line in text]
