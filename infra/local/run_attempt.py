#!/usr/bin/env -S uv run --no-project --python 3.12
import argparse
import contextlib
import http.client
import json
import os
import re
import secrets
import signal
import ssl
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ATTEMPTS = HERE / "attempts"
ROOT_CA = HERE / "certs" / "rootCA.pem"
STAND_NETWORK = "qa-stand_default"
LABEL = "vibe.qa.attempt"
RUNNER_USER = "1001:1001"
PROXY_PORT = 3128
TIME_LIMIT = 300
VERSION_INTERVAL = 0.5
VERSION_TIMEOUT = 5
RECOVERY_LIMIT = 30
OUTPUT_LIMIT = 5 * 1024 * 1024
REPORT_LIMIT = 20 * 1024 * 1024
ORDER = ("stale", "blocked", "failed")


@dataclass(frozen=True)
class Environment:
    host: str
    caddy_port: int


ENVIRONMENTS = {
    "stage": Environment("stage.test", 8443),
    "demo-a": Environment("demo-a.test", 8444),
}


class Blocked(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


stop = threading.Event()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def clean(value: object, limit: int = 500) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", str(value))
    return "".join(char for char in text if char.isprintable() or char == "\n").strip()[:limit]


def docker(*args: str, timeout: float = 60) -> str:
    try:
        done = subprocess.run(
            ["docker", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            start_new_session=True,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Blocked(f"команда docker {args[0]} не выполнена: {clean(error)}") from error
    if done.returncode != 0:
        raise Blocked(f"команда docker {args[0]} завершилась с ошибкой: {clean(done.stderr)}")
    return done.stdout + done.stderr if args[0] == "logs" else done.stdout.strip()


def make_opener(root_ca: Path) -> urllib.request.OpenerDirector:
    try:
        context = ssl.create_default_context(cafile=root_ca)
    except OSError as error:
        raise Blocked(f"не загружен {root_ca}, его создаёт команда ./create-certs.sh: {clean(error)}") from error
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context), NoRedirect
    )


def read_version(opener: urllib.request.OpenerDirector, url: str, phase: str) -> dict:
    record = {"time": now(), "phase": phase}
    try:
        with opener.open(url, timeout=VERSION_TIMEOUT) as response:
            data = json.loads(response.read(64 * 1024))
        commit, instance = data["commit"], data["instance"]
        if not isinstance(commit, str | None) or not isinstance(instance, str) or not instance:
            raise ValueError("неверные значения commit или instance")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
        return record | {"error": clean(f"{type(error).__name__}: {error}")}
    return record | {"commit": commit, "instance": instance}


def version_reasons(expected: str, versions: list[dict]) -> list[tuple[str, str]]:
    read = [record for record in versions if "error" not in record]
    errors = [record["error"] for record in versions if "error" in record]
    reasons = []
    for commit in sorted({record["commit"] for record in read} - {None, expected}):
        reasons.append(("stale", f"commit среды {clean(commit)} не равен ожидаемому {expected}"))
    if len({record["instance"] for record in read}) > 1:
        reasons.append(("stale", "instance среды изменился: процесс чата перезапускался"))
    if any(record["commit"] is None for record in read):
        reasons.append(("blocked", "commit среды равен null, сборка не подтверждена"))
    if errors:
        reasons.append(("blocked", f"версию среды не удалось прочитать, ошибок: {len(errors)}, первая: {errors[0]}"))
    if not versions:
        reasons.append(("blocked", "версия среды не читалась"))
    return reasons


def walk_tests(suites: list[dict], path: tuple[str, ...] = ()):
    for suite in suites:
        titles = (*path, suite["title"])
        for spec in suite.get("specs", []):
            for test in spec["tests"]:
                yield " › ".join((*titles, spec["title"])), f"{spec['file']}:{spec['line']}", test
        yield from walk_tests(suite.get("suites", []), titles)


def parse_report(report: dict) -> dict:
    parsed = {
        "playwright": clean(report["config"]["version"], 50),
        "chromium": None,
        "passed": 0,
        "failures": [],
        "versions": [],
        "problems": [f"ошибка запуска Playwright: {clean(error.get('message'))}" for error in report["errors"]],
    }
    for title, location, test in walk_tests(report["suites"]):
        name = clean(title, 300)
        notes = {}
        for note in test["annotations"]:
            notes.setdefault(note["type"], note.get("description"))
        if "chromium" in notes:
            parsed["chromium"] = clean(notes["chromium"], 50)
        commit, instance = notes.get("commit"), notes.get("instance")
        if isinstance(commit, str | None) and isinstance(instance, str):
            parsed["versions"].append({"commit": commit, "instance": instance})
        statuses = [result["status"] for result in test["results"]]
        if statuses == ["passed"]:
            parsed["passed"] += 1
        elif len(statuses) == 1 and statuses[0] in ("failed", "timedOut"):
            error = test["results"][0].get("error") or {}
            parsed["failures"].append(
                {
                    "test": name,
                    "location": clean(location, 300),
                    "status": statuses[0],
                    "error": clean(error.get("message", "")),
                }
            )
        else:
            parsed["problems"].append(f"тест не выполнен до конца: {name}, состояния: {clean(statuses)}")
    if not parsed["passed"] and not parsed["failures"]:
        parsed["problems"].append("в отчёте нет выполненных тестов")
    if not parsed["versions"]:
        parsed["problems"].append("тест не записал commit и instance среды в отчёт")
    return parsed


def read_report(path: Path) -> dict:
    if not path.exists():
        raise Blocked("файла report.json нет")
    if path.stat().st_size > REPORT_LIMIT:
        raise Blocked("файл report.json больше допустимого размера")
    try:
        return parse_report(json.loads(path.read_bytes()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise Blocked(f"файл report.json повреждён: {clean(repr(error))}") from error


def judge(
    expected: str, versions: list[dict], problems: list[str], report: dict | None, exit_code: int | None
) -> tuple[str, list[dict]]:
    reasons = version_reasons(expected, versions + (report["versions"] if report else []))
    reasons += [("blocked", problem) for problem in problems]
    if report:
        reasons += [("blocked", problem) for problem in report["problems"]]
        reasons += [("failed", f"тест не прошёл: {failure['test']}") for failure in report["failures"]]
    if not reasons and (report is None or exit_code != 0):
        reasons.append(("blocked", f"результат тестов не подтверждён, код выхода Playwright: {exit_code}"))
    reasons.sort(key=lambda reason: ORDER.index(reason[0]))
    result = reasons[0][0] if reasons else "passed"
    return result, [{"result": kind, "reason": text} for kind, text in reasons]


def remove_special_files(root: Path) -> list[str]:
    removed = []
    for directory, directories, names in os.walk(root):
        for name in directories + names:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
                path.unlink()
                removed.append(clean(path.relative_to(root)))
    return removed


def find_image(test_sha: str) -> dict:
    name = f"vibe-chat-e2e:{test_sha}"
    try:
        found = json.loads(docker("image", "inspect", name))[0]
    except Blocked as error:
        raise Blocked(f"образа {name} нет, его собирает команда ./build-tests.sh {test_sha}. {error}") from error
    variables = dict(item.split("=", 1) for item in found["Config"]["Env"])
    if variables.get("TEST_SHA") != test_sha:
        raise Blocked(f"в образе {name} записан другой SHA тестов")
    return {"name": name, "id": found["Id"], "playwright_image": variables.get("PLAYWRIGHT_IMAGE")}


def limits(attempt_id: str, memory: str, cpus: str, pids: int) -> list[str]:
    return [
        "--pull", "never",
        "--label", f"{LABEL}={attempt_id}",
        "--init",
        "--user", RUNNER_USER,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--memory", memory,
        "--memory-swap", memory,
        "--cpus", cpus,
        "--pids-limit", str(pids),
    ]


def proxy_args(attempt_id: str, image_id: str, environment: Environment) -> list[str]:
    return [
        "create",
        "--name", f"qa-{attempt_id}-proxy",
        *limits(attempt_id, "256m", "1", 64),
        "--log-opt", "max-size=1m",
        "--network", f"qa-{attempt_id}",
        "--network-alias", "proxy",
        "--sysctl", "net.ipv4.ip_forward=0",
        "--env", f"TARGET={environment.host}:443",
        "--env", f"UPSTREAM={environment.host}:{environment.caddy_port}",
        "--env", f"PORT={PROXY_PORT}",
        "--mount", f"type=bind,source={HERE / 'proxy.mjs'},target=/proxy.mjs,readonly",
        "--entrypoint", "node",
        image_id,
        "/proxy.mjs",
    ]


def test_args(attempt_id: str, image_id: str, environment: Environment, results: Path) -> list[str]:
    return [
        "create",
        "--name", f"qa-{attempt_id}-test",
        *limits(attempt_id, "2g", "2", 512),
        "--security-opt", f"seccomp={HERE / 'seccomp.json'}",
        "--log-driver", "none",
        "--network", f"qa-{attempt_id}",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=512m",
        "--env", "HOME=/tmp",
        "--env", f"BASE_URL=https://{environment.host}",
        "--env", f"PROXY_SERVER=http://proxy:{PROXY_PORT}",
        "--env", "NODE_EXTRA_CA_CERTS=/rootCA.pem",
        "--mount", f"type=bind,source={ROOT_CA},target=/rootCA.pem,readonly",
        "--mount", f"type=bind,source={results},target=/e2e/results",
        image_id,
    ]


def check_stop() -> None:
    if stop.is_set():
        raise Blocked("запуск прерван")


def start_proxy(attempt_id: str, image_id: str, environment: Environment) -> None:
    name = f"qa-{attempt_id}-proxy"
    docker(
        "network", "create", "--internal",
        "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated",
        "--label", f"{LABEL}={attempt_id}",
        f"qa-{attempt_id}",
    )
    docker(*proxy_args(attempt_id, image_id, environment))
    docker("network", "connect", STAND_NETWORK, name)
    docker("start", name)
    deadline = time.monotonic() + 15
    while "ready" not in docker("logs", name).splitlines():
        check_stop()
        if time.monotonic() > deadline:
            raise Blocked("прокси не запустился")
        stop.wait(0.1)


def copy_output(source, path: Path) -> None:
    left = OUTPUT_LIMIT
    with path.open("wb") as file:
        while chunk := source.read1(65536):
            file.write(chunk[:left])
            left -= len(chunk[:left])


def run_test(name: str, output: Path, watch) -> int:
    process = subprocess.Popen(
        ["docker", "start", "--attach", name],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    reader = threading.Thread(target=copy_output, args=(process.stdout, output), daemon=True)
    reader.start()
    deadline = time.monotonic() + TIME_LIMIT
    try:
        while True:
            watch("during")
            if process.poll() is not None:
                break
            check_stop()
            if time.monotonic() > deadline:
                raise Blocked(f"истекло время выполнения, предел {TIME_LIMIT} секунд")
            stop.wait(VERSION_INTERVAL)
        reader.join(10)
    finally:
        if process.poll() is None:
            with contextlib.suppress(Blocked, subprocess.TimeoutExpired):
                docker("kill", name)
                process.wait(30)
            reader.join(10)
    state = json.loads(docker("inspect", "--format", "{{json .State}}", name))
    if state["Error"] or state["Status"] != "exited":
        raise Blocked(f"контейнер с тестом не запустился или прерван: {clean(state['Error'] or state['Status'])}")
    if state["OOMKilled"]:
        raise Blocked("контейнеру с тестом не хватило памяти")
    return state["ExitCode"]


def cleanup(attempt_id: str) -> list[str]:
    selector = ("--filter", f"label={LABEL}={attempt_id}")
    errors = []
    for listing, removal in (
        (("ps", "--all", "--quiet", *selector), ("rm", "--force", "--volumes")),
        (("network", "ls", "--quiet", *selector), ("network", "rm")),
    ):
        try:
            found = docker(*listing).split()
            if found:
                docker(*removal, *found)
        except Blocked as error:
            errors.append(str(error))
    return errors


def perform(attempt: dict, directory: Path, problems: list[str]) -> None:
    environment = ENVIRONMENTS[attempt["environment"]]
    attempt_id, versions = attempt["id"], attempt["versions"]
    opener = make_opener(ROOT_CA)

    def watch(phase: str) -> dict:
        versions.append(read_version(opener, f"https://{environment.host}/api/version", phase))
        return versions[-1]

    watch("before")
    if version_reasons(attempt["chat_sha"], versions):
        return
    attempt["image"] = find_image(attempt["test_sha"])
    results = directory / "results"
    results.mkdir()
    name = f"qa-{attempt_id}-test"
    image_id = attempt["image"]["id"]
    try:
        start_proxy(attempt_id, image_id, environment)
        check_stop()
        docker(*test_args(attempt_id, image_id, environment, results))
        check_stop()
        attempt["exit_code"] = run_test(name, directory / "output.log", watch)
    except Blocked as error:
        problems.append(str(error))
    deadline = time.monotonic() + RECOVERY_LIMIT
    while "error" in watch("after") and time.monotonic() < deadline and not stop.is_set():
        stop.wait(1)
    try:
        (directory / "proxy.log").write_text(docker("logs", f"qa-{attempt_id}-proxy"))
    except Blocked as error:
        problems.append(str(error))


def run_attempt(environment: str, chat_sha: str, test_sha: str) -> tuple[dict, Path]:
    started = datetime.now(timezone.utc)
    attempt_id = f"{started:%Y%m%dt%H%M%Sz}-{secrets.token_hex(3)}"
    directory = ATTEMPTS / attempt_id
    directory.mkdir(parents=True)
    attempt = {
        "id": attempt_id,
        "result": None,
        "reasons": [],
        "environment": environment,
        "chat_sha": chat_sha,
        "test_sha": test_sha,
        "image": None,
        "playwright": None,
        "chromium": None,
        "started_at": started.isoformat(timespec="milliseconds"),
        "finished_at": None,
        "exit_code": None,
        "failures": [],
        "versions": [],
        "reported_versions": [],
        "cleanup_errors": [],
    }
    problems: list[str] = []
    try:
        perform(attempt, directory, problems)
    except Blocked as error:
        problems.append(str(error))
    except Exception as error:
        traceback.print_exc()
        problems.append(f"внутренняя ошибка команды запуска: {clean(repr(error))}")
    finally:
        attempt["cleanup_errors"] = cleanup(attempt_id)
    report = None
    results = directory / "results"
    if results.is_dir():
        try:
            removed = remove_special_files(results)
            if removed:
                problems.append(f"в результатах были ссылки или специальные файлы: {', '.join(removed[:10])}")
            report = read_report(results / "report.json")
        except (Blocked, OSError) as error:
            problems.append(clean(error))
    if report:
        attempt |= {key: report[key] for key in ("playwright", "chromium", "failures")}
        attempt["reported_versions"] = report["versions"]
    attempt["result"], attempt["reasons"] = judge(
        chat_sha, attempt["versions"], problems, report, attempt["exit_code"]
    )
    attempt["finished_at"] = now()
    (directory / "attempt.json").write_text(json.dumps(attempt, ensure_ascii=False, indent=2) + "\n")
    return attempt, directory


def full_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError("нужен полный SHA: 40 символов 0-9 и a-f")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="Запускает тесты vibe-chat-e2e один раз в изолированном контейнере")
    parser.add_argument("environment", choices=sorted(ENVIRONMENTS), help="проверяемая среда")
    parser.add_argument("--chat-sha", required=True, type=full_sha, help="ожидаемый SHA сборки чата")
    parser.add_argument("--test-sha", required=True, type=full_sha, help="SHA commit репозитория vibe-chat-e2e")
    args = parser.parse_args()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: stop.set())
    attempt, directory = run_attempt(args.environment, args.chat_sha, args.test_sha)
    print(f"Итог: {attempt['result']}")
    for reason in attempt["reasons"]:
        print(f"  {reason['result']}: {reason['reason']}")
    print(f"Файлы: {directory}")
    for error in attempt["cleanup_errors"]:
        print(f"Не удалось удалить контейнеры или сеть: {error}", file=sys.stderr)
    if stop.is_set():
        return 130
    return 0 if attempt["result"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
