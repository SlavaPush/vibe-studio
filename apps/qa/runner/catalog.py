import re
import subprocess
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from .checks import Blocked, HERE

SHA = r"[0-9a-f]{40}"


@dataclass(frozen=True)
class Scenario:
    path: str
    users: tuple[int, ...]
    title: str
    action: str
    expected: str


SCENARIOS = {
    "smoke": Scenario(
        "tests/smoke.spec.ts", (0,), "Здоровье, версия и экран входа",
        "Запросить /healthz и /api/version, открыть чат.",
        "Сервис отвечает ok, версия подтверждена, видна форма входа.",
    ),
    "login": Scenario(
        "tests/login.users.ts", (1, 2), "Вход тестовых пользователей",
        "Войти через API и открыть чат в отдельных контекстах Chromium.",
        "Для каждого контекста /api/me возвращает свой идентификатор пользователя.",
    ),
}


def manifest(test_sha: str) -> tuple[str, dict]:
    if not isinstance(test_sha, str) or not re.fullmatch(SHA, test_sha):
        raise Blocked("нужен полный SHA тестов")
    try:
        image_id, *lines = (HERE / "images" / test_sha).read_text().splitlines()
        files = {}
        for line in lines:
            digest, path = line.split()
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError
            files[path] = digest
        if not re.fullmatch("sha256:[0-9a-f]{64}", image_id) or set(files) != {s.path for s in SCENARIOS.values()}:
            raise ValueError
        return image_id, files
    except (ValueError, OSError) as error:
        raise Blocked("SHA тестов отсутствует в списке разрешённых образов или запись повреждена") from error


def publish_catalog(conn, test_sha: str, files: dict) -> None:
    rules_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=HERE, text=True).strip()
    with conn.transaction():
        for key, scenario in SCENARIOS.items():
            criteria = [{
                "id": key, "source": "catalog", "requirement": scenario.title,
                "precondition": "Открыта новая сессия.", "action": scenario.action,
                "expected": scenario.expected, "scope": "Выбранная среда.",
            }]
            assertions = [{
                "assertion_id": key, "criterion_id": key, "step": 1, "condition": scenario.expected,
            }]
            checks = [
                {"scenario_id": name, "selection": "required", "has_test": True, "reason": reason}
                for name, reason in (("smoke", "Обязательный минимум"), ("login", "Выбранный сценарий"))
                if name == "smoke" or name == key
            ]
            conn.execute("""
                INSERT INTO qa.saved_scenarios (
                    scenario_id, title, test_sha, file_sha256, path, rules_sha, diff_known, criteria, checks, data, assertions
                ) VALUES (%s, %s, %s, %s, %s, %s, false, %s, %s, '{}', %s)
                ON CONFLICT (scenario_id) DO UPDATE SET
                    title = excluded.title, test_sha = excluded.test_sha, file_sha256 = excluded.file_sha256,
                    path = excluded.path, rules_sha = excluded.rules_sha, diff_known = excluded.diff_known,
                    criteria = excluded.criteria, checks = excluded.checks, data = excluded.data,
                    assertions = excluded.assertions
                """, (key, scenario.title, test_sha, files[scenario.path], scenario.path, rules_sha,
                      Jsonb(criteria), Jsonb(checks), Jsonb(assertions)))
