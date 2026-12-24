import http.client
import json
import os
import re
import shutil
import ssl
import tarfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import files

HERE = Path(__file__).resolve().parents[3] / "infra" / "local"
DATA = Path(os.environ.get("QA_DATA_DIR") or HERE)
TEST_AUTHOR = os.environ.get("QA_TEST_AUTHOR") or "operations"
if TEST_AUTHOR not in ("operations", "agents"):
    raise ValueError("QA_TEST_AUTHOR должен быть operations или agents")
VERSION_TIMEOUT = 5
WAKE_LIMIT = 120
WAKE_INTERVAL = 1
RESULTS_MB = 64
ARTIFACTS_MB = 256
REPORT_LIMIT = files.LIMITS["report"]
MESSAGE_LIMIT = 128 * 1024
ORDER = ("stale", "blocked", "failed")


class Blocked(Exception):
    pass


class ReportError(Blocked):
    def __init__(self, reason):
        self.reason = reason
        super().__init__({
            "missing": "файла report.json нет",
            "too_large": "файл report.json больше допустимого размера",
            "unsafe": "проверка безопасности report.json не пройдена",
            "corrupt": "файл report.json повреждён",
        }[reason])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def clean(value: object, limit: int = 500) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", str(value))
    return "".join(char for char in text if char.isprintable() or char == "\n").strip()[:limit]


def make_opener(root_ca: Path | None) -> urllib.request.OpenerDirector:
    try:
        context = ssl.create_default_context(cafile=root_ca)
    except OSError as error:
        raise Blocked(f"не загружен {root_ca}, его создаёт команда ./create-certs.sh: {clean(error)}") from error
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context), NoRedirect
    )


def wake(opener: urllib.request.OpenerDirector, url: str, tick) -> bool:
    deadline = time.monotonic() + WAKE_LIMIT
    while True:
        tick()
        try:
            with opener.open(f"{url}/healthz", timeout=VERSION_TIMEOUT) as response:
                if json.loads(response.read(64 * 1024)) == {"status": "ok"}:
                    return True
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(WAKE_INTERVAL)


def read_version(opener: urllib.request.OpenerDirector, url: str, phase: str) -> dict:
    record = {"time": now(), "phase": phase}
    try:
        with opener.open(url, timeout=VERSION_TIMEOUT) as response:
            data = json.loads(response.read(64 * 1024))
        commit, instance = data["commit"], data["instance"]
        if commit is not None and (not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit)):
            raise ValueError("неверный SHA среды")
        if not isinstance(instance, str) or not instance.strip() or not instance.isprintable() or len(instance) > 256:
            raise ValueError("неверные значения commit или instance")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError) as error:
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


def items(value):
    if not isinstance(value, list) or len(value) > 1024 or not all(isinstance(item, dict) for item in value):
        raise ValueError
    return value


def text(value):
    if not isinstance(value, str) or "\0" in value:
        raise ValueError
    value.encode()
    return value


def walk_tests(suites: list[dict], path: tuple[str, ...] = ()):
    for suite in items(suites):
        titles = (*path, text(suite["title"]))
        for spec in items(suite.get("specs", [])):
            if not spec["tests"] or not text(spec["file"]) or type(spec["line"]) is not int:
                raise ValueError
            for test in items(spec["tests"]):
                yield (*titles, text(spec["title"])), f"{spec['file']}:{spec['line']}", test
        yield from walk_tests(suite.get("suites", []), titles)


def step_titles(steps):
    for step in items(steps):
        yield clean(text(step["title"]))
        yield from step_titles(step.get("steps", []))


def failure_details(result, notes, file=None):
    error = result.get("error") or next(iter(items(result.get("errors", []))), {})
    message = clean(text(error.get("message", "")), MESSAGE_LIMIT)
    details = {}
    for field, label in (("expected", "Expected"), ("actual", "Received|Actual")):
        match = re.search(rf"^(?:{label})(?: string| pattern| substring| length)?:[ \t]*(.+)$", message, re.M)
        value = error.get(field, notes.get(field, match[1] if match else None))
        if value is not None:
            details[field] = clean(value)
    missing = "element(s) not found" in message
    if result["status"] == "timedOut" or missing or "TimeoutError:" in message or "strict mode violation" in message \
            or "Locator:" in message and "expect(" not in message:
        details["category"] = "test"
        if missing:
            details["actual"] = "Элемент не найден."
    elif "expect(" in message or "assertion_id" in notes or "assertion_id" in error:
        details["category"] = "assertion"
        assertion = error.get("assertion_id") or notes.get("assertion_id")
        if assertion:
            details["assertion_id"] = clean(assertion)
        place = error.get("location") or {}
        if file and type(place.get("line")) is int and Path(text(place.get("file", ""))).name == Path(file).name:
            details["line"] = place["line"]
    else:
        details["category"] = "unknown"
    return details


def chat_details(notes):
    sent, model, elapsed = notes["chat_sent"], notes.get("chat_model"), notes.get("chat_response_ms")
    if sent not in ("0", "1", "unknown") or model is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", model) \
            or elapsed is not None and not re.fullmatch(r"[0-9]{1,9}", elapsed):
        raise ValueError
    return {"chat_sent": None if sent == "unknown" else int(sent), "chat_model": model,
            "chat_response_ms": None if elapsed is None else int(elapsed)}


def parse_report(report: dict, require_version: bool = True) -> dict:
    if not text(report["config"]["version"]).strip():
        raise ValueError
    parsed = {
        "playwright": clean(report["config"]["version"], 50),
        "chromium": None,
        "passed": 0,
        "failures": [],
        "versions": [],
        "problems": ["ошибка запуска Playwright"] if items(report["errors"]) else [],
        "steps": [],
        "attachments": [],
        "skipped": False,
        "details": {},
        "chat": {},
    }
    stopped = False
    for titles, location, test in walk_tests(report["suites"]):
        name = clean(" › ".join(titles), 300)
        notes = {}
        for note in items(test["annotations"]):
            notes.setdefault(text(note["type"]), note.get("description"))
        if "chromium" in notes:
            parsed["chromium"] = clean(text(notes["chromium"]), 50)
        if "chat_sent" in notes:
            parsed["chat"] = chat_details(notes)
        commit, instance = notes.get("commit"), notes.get("instance")
        if (commit is None or isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit)) and (
            isinstance(instance, str) and instance.strip() and instance.isprintable() and len(instance) <= 256
        ):
            parsed["versions"].append({"commit": commit, "instance": instance})
        statuses = [result["status"] for result in items(test["results"])]
        for result in test["results"]:
            if result["status"] not in ("passed", "failed", "timedOut", "skipped", "interrupted"):
                raise ValueError
            if result["status"] != "skipped":
                parsed["steps"].extend(list(step_titles(result.get("steps", []))) or [name])
            for item in items(result.get("attachments", [])):
                kind = text(item["name"])
                if kind in files.RECORDINGS or kind == "screenshot" and result["status"] in ("failed", "timedOut"):
                    parsed["attachments"].append({
                        "name": kind, "contentType": text(item["contentType"]), "path": text(item.get("path", "")),
                        "title": clean(titles[-1], 300),
                    })
            if len(parsed["steps"]) > 1024 or len(parsed["attachments"]) > 1024:
                raise ValueError
        if statuses == ["passed"]:
            parsed["passed"] += 1
        elif len(statuses) == 1 and statuses[0] in ("failed", "timedOut") and "blocked" in notes:
            stopped = True
            parsed["problems"].append(clean(text(notes["blocked"])))
        elif len(statuses) == 1 and statuses[0] in ("failed", "timedOut"):
            error = test["results"][0].get("error") or {}
            if not parsed["failures"]:
                parsed["details"] = failure_details(test["results"][0], notes, location.rsplit(":", 1)[0])
            parsed["failures"].append(
                {
                    "test": name,
                    "location": clean(location, 300),
                    "status": statuses[0],
                    "error": clean(error.get("message", "")),
                }
            )
        else:
            parsed["skipped"] |= "skipped" in statuses
            parsed["problems"].append(f"тест не выполнен до конца, состояния: {clean(statuses)}")
    if not parsed["passed"] and not parsed["failures"] and not stopped:
        parsed["problems"].append("в отчёте нет выполненных тестов")
    if require_version and not parsed["versions"]:
        parsed["problems"].append("тест не записал commit и instance среды в отчёт")
    return parsed


def read_report(path: Path, require_version: bool = True) -> dict:
    try:
        data = files.read(path.parent.parent, Path(path.parent.name, path.name), REPORT_LIMIT)
        report = parse_report(files.decode(data), require_version)
        if not report["steps"] and not report["skipped"] and not report["failures"]:
            raise ValueError
        return report | {"sha256": files.digest(data)}
    except files.Refused as exc:
        raise ReportError(str(exc)) from exc
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ReportError("corrupt") from exc


def judge(
    expected: str, versions: list[dict], problems: list[str], report: dict | None, exit_code: int | None
) -> tuple[str, list[dict]]:
    reasons = version_reasons(expected, versions + (report["versions"] if report else []))
    if not versions and report and report["versions"]:
        reasons += version_reasons(expected, versions)
    reasons += [("blocked", problem) for problem in problems]
    if report:
        reasons += [("blocked", problem) for problem in report["problems"]]
        reasons += [("failed", f"тест не прошёл: {failure['test']}") for failure in report["failures"]]
    if not reasons and (report is None or exit_code != 0):
        reasons.append(("blocked", f"результат тестов не подтверждён, код выхода Playwright: {exit_code}"))
    reasons.sort(key=lambda reason: ORDER.index(reason[0]))
    result = reasons[0][0] if reasons else "passed"
    return result, [{"result": kind, "reason": text} for kind, text in reasons]


def unpack(source, limit: int):
    left = limit * files.MIB
    with tarfile.open(fileobj=source, mode="r|") as archive:
        for entry in archive:
            path = Path(entry.name)
            if path.is_absolute() or ".." in path.parts or len(path.parts) > 20:
                raise Blocked("недопустимый путь в результатах")
            if entry.isdir():
                continue
            if not entry.isfile() or entry.issparse() or not 0 <= entry.size <= left:
                raise Blocked("недопустимый тип или размер файла в результатах")
            left -= entry.size
            yield path, archive.extractfile(entry)


def unpack_results(source, results: Path, users: list[dict]) -> None:
    for path, content in unpack(source, RESULTS_MB):
        if path != Path("report.json"):
            continue
        data = content.read()
        if users and files.contains_credentials(files.unescape(data), users):
            raise ReportError("unsafe")
        with (results / path).open("xb") as file:
            file.write(data)


def unpack_artifacts(source, artifacts: Path) -> None:
    for path, content in unpack(source, ARTIFACTS_MB):
        if files.is_artifact(str(path)):
            target = artifacts / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as file:
                shutil.copyfileobj(content, file)
