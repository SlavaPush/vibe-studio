import re
import secrets
import time
from pathlib import Path

from . import files, registry, results, sandbox, verdict
from .catalog import GENERATED_FILES, SCENARIOS, SHA, Scenario
from .generate import CHAT_REPLY, FILE_LIMIT, SUFFIX, digest
from .checks import (
    Blocked, DATA, HERE, ReportError, judge, make_opener, now, read_report, read_version, version_reasons, wake,
)

ATTEMPTS = DATA / "attempts"
DIRECTORY_MODE = 0o700 if DATA == HERE else 0o750
RECOVERY_LIMIT = 30
GENERATED_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,67}"


def generated_scenario(scenario_id: str, generated: dict) -> Scenario:
    if not isinstance(generated, dict) or set(generated) != {"path", "content"} \
            or not isinstance(scenario_id, str) or not re.fullmatch(GENERATED_ID, scenario_id) \
            or generated["path"] != f"tests/{scenario_id}{SUFFIX}" or not isinstance(generated["content"], bytes) \
            or not 1 <= len(generated["content"]) <= FILE_LIMIT:
        raise Blocked("неверный созданный тест")
    return Scenario(generated["path"], (1,), "Созданный тест задачи", "", "")


def validate(target, scenario_id, user_count, test_sha, generated=None):
    if not isinstance(target, dict) or set(target) != {"environment", "version_no", "commit_sha", "base_sha", "release_ref"}:
        raise Blocked("неверные поля записи среды")
    if not (
        target["environment"] in ("stage", "prod")
        and type(target["version_no"]) is int and target["version_no"] >= 1
        and isinstance(target["commit_sha"], str) and re.fullmatch(SHA, target["commit_sha"])
    ):
        raise Blocked("неверная запись среды")
    for key, pattern in (("base_sha", SHA), ("release_ref", r"rel_[A-Za-z0-9]{1,60}")):
        value = target[key]
        if value is not None and (not isinstance(value, str) or not re.fullmatch(pattern, value)):
            raise Blocked("неверная запись среды")
    if not isinstance(test_sha, str) or not re.fullmatch(SHA, test_sha):
        raise Blocked("нужен полный SHA тестов")
    if generated is not None:
        scenario = generated_scenario(scenario_id, generated)
    elif not isinstance(scenario_id, str) or scenario_id not in SCENARIOS:
        raise Blocked("неизвестный сценарий")
    else:
        scenario = SCENARIOS[scenario_id]
    if type(user_count) is not int or user_count not in scenario.users:
        raise Blocked("неверное число тестовых пользователей для сценария")


def prepare_generated(directory: Path, generated: dict, hashes: dict, lease) -> tuple[Scenario, Path, str]:
    if not GENERATED_FILES <= set(hashes):
        raise Blocked("в образе тестов нет фикстуры созданных тестов")
    scenario = generated_scenario(Path(generated["path"]).name.removesuffix(SUFFIX), generated)
    sha256 = digest(generated["content"])
    if not lease or lease.file_sha256 != sha256:
        raise Blocked("хеш созданного файла не совпадает с проверенным")
    folder = directory / "generated"
    folder.mkdir(mode=0o755)
    path = folder / Path(scenario.path).name
    with path.open("xb") as file:
        file.write(generated["content"])
    path.chmod(0o444)
    if digest(path.read_bytes()) != sha256:
        raise Blocked("записанный файл теста не совпадает с проверенным")
    return scenario, path, sha256


def measure_unconfirmed(conn) -> None:
    for row in registry.versions(conn):
        environment = sandbox.ENVIRONMENTS.get(row["environment"])
        if row["confirmed"] or environment is None or row["url"] != f"https://{environment.host}":
            continue
        record = read_version(make_opener(sandbox.ROOT_CA), f"{row['url']}/api/version", "before")
        registry.measure(conn, row, record)


def perform(conn, attempt: dict, directory: Path, lease: registry.Lease | None, users: list[dict],
            generated: dict | None = None) -> None:
    environment = sandbox.ENVIRONMENTS[attempt["environment"]]
    target = attempt["target"]
    attempt_id, versions = attempt["id"], attempt["versions"]
    current, url = registry.current(conn, attempt["environment"])
    if current != target:
        attempt["registry_changed"] = True
        return
    if url != f"https://{environment.host}":
        raise Blocked("адрес реестра не соответствует настроенной среде")
    opener = make_opener(sandbox.ROOT_CA)

    def watch(phase: str) -> dict:
        record = read_version(opener, f"{url}/api/version", phase)
        if users and any(files.contains_credentials(record.get(key, "").encode(), users) for key in ("instance", "error")):
            record = {"time": record["time"], "phase": phase, "error": "version_unavailable"}
        versions.append(record)
        if phase != "during":
            with conn.transaction():
                if lease:
                    lease.check(conn)
                registry.measure(conn, target, record)
        return record

    awake = wake(opener, url, sandbox.check_stop)
    watch("before")
    if not awake:
        attempt["unavailable"] = True
        raise Blocked(verdict.UNAVAILABLE)
    try:
        if version_reasons(attempt["chat_sha"], versions):
            return
        attempt["image"], hashes = sandbox.find_image(attempt["test_sha"])
        mount = None
        if generated is not None:
            scenario, mount, attempt["file_sha256"] = prepare_generated(directory, generated, hashes, lease)
        else:
            scenario = SCENARIOS[attempt["scenario_id"]]
            if scenario.path not in hashes:
                raise Blocked("в образе тестов нет файла выбранного сценария")
            attempt["file_sha256"] = hashes[scenario.path]
        output = directory / "results"
        output.mkdir()
        name = f"qa-{attempt_id}-test"
        image_id = attempt["image"]["id"]
        if lease:
            if lease.image and lease.image != image_id:
                raise Blocked("образ исходного запуска недоступен")
            if lease.file_sha256 and lease.file_sha256 != attempt["file_sha256"]:
                raise Blocked("хеш файла не совпадает с сохранённым")
            lease.check(conn)
        sandbox.check_stop()
        sandbox.start_proxy(attempt_id, image_id, environment)
        sandbox.check_stop()
        sandbox.docker(*sandbox.test_args(attempt_id, image_id, environment, scenario, mount))
        sandbox.check_stop()
        users.extend(registry.create_users(conn, directory, attempt["environment"], attempt["user_count"], lease,
                                           messages=int(attempt["scenario_id"] == CHAT_REPLY)))
        if lease:
            lease.check(conn)
        sandbox.check_stop()
        attempt["exit_code"] = sandbox.run_test(name, directory / "output.log", watch, users)
        if mount and digest(mount.read_bytes()) != attempt["file_sha256"]:
            raise Blocked("файл теста изменился во время попытки")
        sandbox.collect_results(attempt_id, output, users)
        if not users:
            (directory / "proxy.log").write_text(sandbox.docker("logs", f"qa-{attempt_id}-proxy"))
    finally:
        deadline = time.monotonic() + RECOVERY_LIMIT
        while "error" in watch("after") and time.monotonic() < deadline and not sandbox.stop.is_set():
            sandbox.stop.wait(1)
        if registry.current(conn, attempt["environment"]) != (target, url):
            attempt["registry_changed"] = True


def run_attempt(conn, *, target: dict, test_sha: str, scenario_id: str, user_count: int,
                lease: registry.Lease | None = None, generated: dict | None = None) -> tuple[dict, Path]:
    validate(target, scenario_id, user_count, test_sha, generated)
    registry.check_role(conn)
    attempt_id = lease.attempt_id if lease else "att_" + secrets.token_hex(12)
    if not re.fullmatch("att_[0-9a-f]{24}", attempt_id):
        raise Blocked("неверный идентификатор попытки")
    directory = ATTEMPTS / attempt_id
    directory.mkdir(mode=DIRECTORY_MODE, parents=True)
    attempt = {
        "id": attempt_id,
        "target": target,
        "environment": target["environment"],
        "chat_sha": target["commit_sha"],
        "test_sha": test_sha,
        "scenario_id": scenario_id,
        "user_count": user_count,
        "image": None,
        "playwright": None,
        "chromium": None,
        "started_at": now(),
        "exit_code": None,
        "failures": [],
        "versions": [],
        "reported_versions": [],
    }
    problems = []
    users = []
    try:
        sandbox.check_stop()
        perform(conn, attempt, directory, lease, users, generated)
    except Blocked as error:
        problems.append(str(error))
        if isinstance(error, ReportError):
            attempt["report_error"] = error.reason
    except Exception as error:
        problems.append(f"ошибка исполнителя ({type(error).__name__})")
    finally:
        try:
            errors = registry.revoke_users(conn, directory / "users.json") if user_count else []
        finally:
            cleanup_errors = sandbox.cleanup(attempt_id)
        errors.extend(cleanup_errors)
        attempt["cleanup_errors"] = errors
        problems.extend(errors)
    report = None
    if attempt["exit_code"] is not None and "report_error" not in attempt:
        try:
            report = read_report(directory / "results" / "report.json", require_version=scenario_id == "smoke")
        except ReportError as error:
            problems.append(str(error))
            attempt["report_error"] = error.reason
    if report:
        attempt |= {key: report[key] for key in (
            "playwright", "chromium", "failures", "steps", "details", "skipped", "attachments", "chat",
        )}
        attempt["reported_versions"] = report["versions"]
        attempt["report_sha256"] = report["sha256"]
        attempt["report_problems"] = report["problems"]
    attempt["result"], attempt["reasons"] = judge(
        attempt["chat_sha"], attempt["versions"], problems, report, attempt["exit_code"]
    )
    if attempt.get("registry_changed"):
        attempt["result"] = "stale"
        attempt["reasons"].insert(0, {"result": "stale", "reason": "запись среды в реестре изменилась"})
    attempt["finished_at"] = now()
    if lease:
        with conn.transaction():
            if lease.lock(conn):
                registry.save(directory / "attempt.json", attempt)
        attempt = results.collect(directory.parent, attempt, users)
    else:
        registry.save(directory / "attempt.json", attempt)
    return attempt, directory


def recover(conn) -> list[str]:
    errors = sandbox.cleanup()
    registry.revoke_pending(conn)
    for path in ATTEMPTS.glob("*/users.json"):
        errors.extend(registry.update_copy(conn, path))
    return errors
