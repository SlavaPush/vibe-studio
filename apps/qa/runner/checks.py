import http.client
import json
import re
import ssl
import tarfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parents[3] / "infra" / "local"
VERSION_TIMEOUT = 5
RESULTS_MB = 64
REPORT_LIMIT = 20 * 1024 * 1024
ORDER = ("stale", "blocked", "failed")


class Blocked(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def clean(value: object, limit: int = 500) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", str(value))
    return "".join(char for char in text if char.isprintable() or char == "\n").strip()[:limit]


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
        if commit is not None and (not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit)):
            raise ValueError("неверный SHA среды")
        if not isinstance(instance, str) or not instance.strip() or "\0" in instance or len(instance) > 256:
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


def walk_tests(suites: list[dict], path: tuple[str, ...] = ()):
    for suite in suites:
        titles = (*path, suite["title"])
        for spec in suite.get("specs", []):
            for test in spec["tests"]:
                yield " › ".join((*titles, spec["title"])), f"{spec['file']}:{spec['line']}", test
        yield from walk_tests(suite.get("suites", []), titles)


def parse_report(report: dict, require_version: bool = True) -> dict:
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
    if require_version and not parsed["versions"]:
        parsed["problems"].append("тест не записал commit и instance среды в отчёт")
    return parsed


def read_report(path: Path, require_version: bool = True) -> dict:
    if not path.exists():
        raise Blocked("файла report.json нет")
    if path.stat().st_size > REPORT_LIMIT:
        raise Blocked("файл report.json больше допустимого размера")
    try:
        return parse_report(json.loads(path.read_bytes()), require_version)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise Blocked(f"файл report.json повреждён: {clean(repr(error))}") from error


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


def unpack_results(source, results: Path, users: list[dict]) -> None:
    left = RESULTS_MB * 1024 * 1024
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
            if users and path != Path("report.json"):
                continue
            data = archive.extractfile(entry).read()
            if any(value.encode() in data for user in users for value in user.values()):
                raise Blocked("отчёт содержит данные входа")
            target = results / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as file:
                file.write(data)
