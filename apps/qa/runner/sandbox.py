import contextlib
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import files
from .catalog import Scenario, agent_manifest, manifest
from .checks import ARTIFACTS_MB, Blocked, HERE, RESULTS_MB, clean, unpack_artifacts, unpack_results

EGRESS_NETWORK = os.environ.get("QA_EGRESS_NETWORK") or "qa-stand_default"
IMAGE_REPOSITORY = "vibe-chat-e2e"
LABEL = "vibe.qa.runner"
RUNNER_USER = "1001:1001"
PROXY_PORT = 3128
GATEWAY = os.environ.get("QA_GATEWAY")
GATEWAY_PORT = 8080
MODEL_VARIABLES = {"anthropic": ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"),
                   "openai": ("OPENAI_BASE_URL", "OPENAI_API_KEY")}
if GATEWAY and not re.fullmatch(r"/[\w./-]+|[a-z0-9.-]+:\d{1,5}", GATEWAY):
    raise ValueError("QA_GATEWAY должен содержать абсолютный путь сокета или узел и порт")
TIME_LIMIT = 300
CHECK_LIMIT = 60
VERSION_INTERVAL = 0.5
HOST = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
OUTPUT_LIMIT = 5 * 1024 * 1024
stop = threading.Event()


class TimedOut(Blocked):
    pass


@dataclass(frozen=True)
class Environment:
    host: str
    port: int


ENVIRONMENTS = {
    "stage": Environment("stage.test", 8443),
    "prod": Environment("prod.test", 8444),
}
ROOT_CA = HERE / "certs" / "rootCA.pem"
if HOSTS := {key: host for key in ENVIRONMENTS if (host := os.environ.get(f"QA_{key.upper()}_HOST"))}:
    if len(set(HOSTS.values())) != 2 or not all(re.fullmatch(HOST, host) for host in HOSTS.values()):
        raise ValueError("QA_STAGE_HOST и QA_PROD_HOST должны содержать разные имена узлов без схемы и порта")
    ENVIRONMENTS = {key: Environment(host, 443) for key, host in HOSTS.items()}
    ROOT_CA = None
if os.environ.get("QA_ROOT_CA"):
    ROOT_CA = Path(os.environ["QA_ROOT_CA"])


def docker(*args: str, timeout: float = 60, env: dict | None = None) -> str:
    try:
        done = subprocess.run(
            ["docker", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            start_new_session=True,
            env=os.environ | env if env else None,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Blocked(f"команда docker {args[0]} не выполнена: {clean(error)}") from error
    if done.returncode != 0:
        raise Blocked(f"команда docker {args[0]} завершилась с ошибкой: {clean(done.stderr)}")
    return done.stdout + done.stderr if args[0] == "logs" else done.stdout.strip()


def find_image(test_sha: str) -> tuple[dict, dict]:
    image_id, files = manifest(test_sha)
    name = f"{IMAGE_REPOSITORY}:{test_sha}"
    found = json.loads(docker("image", "inspect", name))[0]
    variables = dict(item.split("=", 1) for item in found["Config"]["Env"])
    if found["Id"] != image_id or variables.get("TEST_SHA") != test_sha or found["Config"].get("Volumes"):
        raise Blocked("идентификатор, SHA тестов или тома образа не соответствуют разрешённым")
    return {"name": name, "id": image_id, "playwright_image": variables.get("PLAYWRIGHT_IMAGE")}, files


def find_agent_image(test_sha: str) -> str:
    image_id = agent_manifest(test_sha)
    config = json.loads(docker("image", "inspect", f"{IMAGE_REPOSITORY}-agent:{test_sha}"))[0]
    if config["Id"] != image_id or f"TEST_SHA={test_sha}" not in config["Config"]["Env"] or config["Config"].get("Volumes"):
        raise Blocked("идентификатор, SHA тестов или тома образа агента не соответствуют разрешённым")
    return image_id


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


def root_ca_args() -> list[str]:
    if ROOT_CA is None:
        return []
    return [
        "--env", "NODE_EXTRA_CA_CERTS=/rootCA.pem",
        "--mount", f"type=bind,source={ROOT_CA},target=/rootCA.pem,readonly",
    ]


def gateway_args(gateway: str | None) -> list[str]:
    if gateway is None:
        return []
    mount = []
    if gateway.startswith("/"):
        path = Path(gateway)
        mount = ["--mount", f"type=bind,source={path.parent},target=/gateway,readonly"]
        gateway = f"/gateway/{path.name}"
    return ["--env", f"GATEWAY={gateway}", "--env", f"GATEWAY_PORT={GATEWAY_PORT}", *mount]


def proxy_args(attempt_id: str, image_id: str, environment: Environment, gateway: str | None = None) -> list[str]:
    return [
        "create",
        "--name", f"qa-{attempt_id}-proxy",
        *limits(attempt_id, "256m", "1", 64),
        "--log-driver", "local", "--log-opt", "max-size=1m", "--log-opt", "max-file=2",
        "--mount", f"type=volume,source=qa-{attempt_id},target=/results,volume-nocopy,readonly",
        "--mount", f"type=volume,source=qa-{attempt_id}-artifacts,target=/artifacts,volume-nocopy,readonly",
        "--network", f"qa-{attempt_id}",
        "--network-alias", "proxy",
        "--sysctl", "net.ipv4.ip_forward=0",
        "--env", f"TARGET={environment.host}:443",
        "--env", f"UPSTREAM={environment.host}:{environment.port}",
        "--env", f"PORT={PROXY_PORT}",
        *gateway_args(gateway),
        "--mount", f"type=bind,source={HERE / 'proxy.mjs'},target=/proxy.mjs,readonly",
        "--entrypoint", "node",
        image_id,
        "/proxy.mjs",
    ]


def test_args(attempt_id: str, image_id: str, environment: Environment, scenario: Scenario,
              generated: Path | None = None) -> list[str]:
    mount = ["--mount", f"type=bind,source={generated},target=/e2e/{scenario.path},readonly"] if generated else []
    return [
        "create", "-i",
        "--name", f"qa-{attempt_id}-test",
        *limits(attempt_id, "2g", "2", 512),
        "--security-opt", f"seccomp={HERE / 'seccomp.json'}",
        "--log-driver", "none",
        "--network", f"qa-{attempt_id}",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=512m",
        "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp",
        "--env", f"BASE_URL=https://{environment.host}",
        "--env", f"PROXY_SERVER=http://proxy:{PROXY_PORT}",
        *root_ca_args(),
        "--mount", f"type=volume,source=qa-{attempt_id},target=/e2e/results,volume-nocopy",
        "--mount", f"type=volume,source=qa-{attempt_id}-artifacts,target=/e2e/results/artifacts,volume-nocopy",
        *mount,
        image_id,
        *(["-c", "playwright.users.config.ts"] if scenario.users != (0,) else []),
        re.escape(scenario.path) + "$",
    ]


def research_args(research_id: str, image_id: str, environment: Environment) -> list[str]:
    return [
        "create", "-i",
        "--name", f"qa-{research_id}-test",
        *limits(research_id, "2g", "2", 512),
        "--security-opt", f"seccomp={HERE / 'seccomp.json'}",
        "--log-driver", "none",
        "--network", f"qa-{research_id}",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=512m",
        "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp",
        "--env", f"BASE_URL=https://{environment.host}",
        "--env", f"PROXY_SERVER=http://proxy:{PROXY_PORT}",
        *root_ca_args(),
        image_id,
        "research",
    ]


def agent_args(run_id: str, image_id: str, environment: Environment, provider: str = "anthropic") -> list[str]:
    address, token = MODEL_VARIABLES[provider]
    owner = "uid=1001,gid=1001,mode=0700"
    return [
        "create", "-i",
        "--name", f"qa-{run_id}-test",
        *limits(run_id, "3g", "2", 512),
        "--security-opt", f"seccomp={HERE / 'seccomp.json'}",
        "--log-driver", "none",
        "--network", f"qa-{run_id}",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size=1g,{owner}",
        "--tmpfs", f"/e2e/results:rw,noexec,nosuid,nodev,size=256m,{owner}",
        "--tmpfs", f"/e2e/tests:rw,noexec,nosuid,nodev,size=8m,{owner}",
        "--tmpfs", f"/e2e/specs:rw,noexec,nosuid,nodev,size=8m,{owner}",
        "--env", "HOME=/tmp", "--env", "TMPDIR=/tmp",
        "--env", f"BASE_URL=https://{environment.host}",
        "--env", f"PROXY_SERVER=http://proxy:{PROXY_PORT}",
        "--env", f"{address}=http://proxy:{GATEWAY_PORT}",
        "--env", token,
        *root_ca_args(),
        image_id,
    ]


def check_stop() -> None:
    if stop.is_set():
        raise Blocked("запуск прерван")


def start_proxy(attempt_id: str, image_id: str, environment: Environment, gateway: str | None = None) -> None:
    name = f"qa-{attempt_id}-proxy"
    docker(
        "network", "create", "--internal",
        "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated",
        "--label", f"{LABEL}={attempt_id}",
        f"qa-{attempt_id}",
    )
    for volume, size, inodes in ((f"qa-{attempt_id}", RESULTS_MB, 1024), (f"qa-{attempt_id}-artifacts", ARTIFACTS_MB, 4096)):
        docker(
            "volume", "create", "--label", f"{LABEL}={attempt_id}",
            "--opt", "type=tmpfs", "--opt", "device=tmpfs",
            "--opt", f"o=size={size}m,nr_inodes={inodes},uid=1001,gid=1001,mode=0700,noexec,nosuid,nodev",
            volume,
        )
    docker(*proxy_args(attempt_id, image_id, environment, gateway))
    docker("network", "connect", EGRESS_NETWORK, name)
    docker("start", name)
    deadline = time.monotonic() + 15
    while "ready" not in docker("logs", name).splitlines():
        check_stop()
        if time.monotonic() > deadline:
            raise Blocked("прокси не запустился")
        stop.wait(0.1)


def check_file(ident: str, image_id: str, content: bytes) -> dict:
    try:
        done = subprocess.run(
            ["docker", "run", "--rm", "-i", "--name", f"qa-{ident}-check", *limits(ident, "1g", "2", 128),
             "--log-driver", "none", "--network", "none", "--entrypoint", "node", image_id, "agent/check.mjs"],
            input=content, capture_output=True, timeout=CHECK_LIMIT, start_new_session=True,
        )
        result = files.decode(done.stdout)
    except (OSError, subprocess.TimeoutExpired, files.Refused) as error:
        cleanup(ident)
        raise Blocked("проверка файла теста не выполнена") from error
    if not isinstance(result, dict) or done.returncode != (0 if result.get("ok") is True else 1) \
            or result.get("sha256") != files.digest(content) or not isinstance(result.get("reason"), str | None):
        raise Blocked("проверка файла теста завершилась сбоем")
    return result


def copy_output(source, path: Path) -> None:
    left = OUTPUT_LIMIT
    with path.open("wb") as file:
        while chunk := source.read1(65536):
            file.write(chunk[:left])
            left -= len(chunk[:left])


def run_test(name: str, output: Path, watch, users: list[dict], *, payload: bytes | None = None,
             limit: float | None = None) -> int:
    limit = limit or TIME_LIMIT
    process = subprocess.Popen(
        ["docker", "start", "-ai", name],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL if users and payload is None else subprocess.PIPE,
        stderr=subprocess.STDOUT if payload is None else subprocess.DEVNULL,
        start_new_session=True,
    )
    expired = threading.Event()

    def timeout():
        if process.poll() is None:
            expired.set()
            with contextlib.suppress(Blocked):
                docker("kill", name, timeout=10)

    timer = threading.Timer(limit, timeout)
    timer.start()
    reader = None
    try:
        if process.stdout:
            reader = threading.Thread(target=copy_output, args=(process.stdout, output), daemon=True)
            reader.start()
        with process.stdin:
            if users or payload:
                process.stdin.write(payload or json.dumps(users).encode())
        while process.poll() is None and not expired.is_set():
            stop.wait(VERSION_INTERVAL)
            check_stop()
            if process.poll() is None and not expired.is_set():
                watch("during")
    finally:
        timer.cancel()
        timer.join()
        if process.poll() is None:
            with contextlib.suppress(Blocked, subprocess.TimeoutExpired):
                docker("kill", name, timeout=10)
                process.wait(10)
            if process.poll() is None:
                process.kill()
                process.wait()
        if reader:
            reader.join(10)
            process.stdout.close()
    if expired.is_set():
        raise TimedOut(f"истекло время выполнения, предел {limit} секунд")
    state = json.loads(docker("inspect", "--format", "{{json .State}}", name))
    if state["Error"] or state["Status"] != "exited":
        raise Blocked(f"контейнер с тестом не запустился или прерван: {clean(state['Error'] or state['Status'])}")
    if state["OOMKilled"]:
        raise Blocked("контейнеру с тестом не хватило памяти")
    return state["ExitCode"]


def copy_volume(attempt_id: str, source: str, unpack) -> None:
    with subprocess.Popen(
        ["docker", "cp", f"qa-{attempt_id}-proxy:{source}/.", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
    ) as process:
        timer = threading.Timer(30, process.kill)
        timer.start()
        try:
            unpack(process.stdout)
            while process.stdout.read(65536):
                pass
            if process.wait() != 0:
                raise Blocked("не удалось прочитать результаты контейнера")
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()


def collect_results(attempt_id: str, results: Path, users: list[dict]) -> None:
    copy_volume(attempt_id, "/results", lambda source: unpack_results(source, results, users))
    try:
        copy_volume(attempt_id, "/artifacts", lambda source: unpack_artifacts(source, results / "artifacts"))
    except (Blocked, tarfile.TarError, OSError) as error:
        print(f"Записи попытки {attempt_id} скопированы не полностью: {type(error).__name__}", file=sys.stderr)


def cleanup(attempt_id: str | None = None) -> list[str]:
    selector = ("--filter", f"label={LABEL}={attempt_id}" if attempt_id else f"label={LABEL}")
    errors = []
    for listing, removal in (
        (("ps", "--all", "--quiet", *selector), ("rm", "--force", "--volumes")),
        (("volume", "ls", "--quiet", *selector), ("volume", "rm")),
        (("network", "ls", "--quiet", *selector), ("network", "rm")),
    ):
        try:
            found = docker(*listing).split()
            if found:
                docker(*removal, *found)
        except Blocked as error:
            errors.append(str(error))
    return errors
