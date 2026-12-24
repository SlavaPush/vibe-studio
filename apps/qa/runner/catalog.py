import re
import subprocess
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from apps.qa.changes.reader import CATALOG, TESTS, ChangesError, Repositories, read_catalog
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
    "auth-session": Scenario(
        "tests/auth-session.users.ts", (1,), "Сеанс после выхода и повторного входа",
        "Создать диалог, выйти, проверить прежнюю cookie и войти снова в новом контексте Chromium.",
        "Тестовый пользователь создаёт диалог и выходит. Прежняя cookie больше не действует. После входа "
        "с тем же логином и паролем в другом профиле браузера пользователь видит созданный диалог",
    ),
    "conversation-isolation": Scenario(
        "tests/conversation-isolation.users.ts", (2,), "Изоляция диалогов пользователей",
        "Первый пользователь создаёт диалог, второй открывает свой список и запрашивает сообщения диалога.",
        "Второй тестовый пользователь не видит диалог первого и не может получить его через API",
    ),
    "model-catalog": Scenario(
        "tests/model-catalog.users.ts", (1,), "Список моделей совпадает с каталогом API",
        "Открыть выбор модели и сравнить варианты с GET /api/models той же среды.",
        "Группа «Текстовые модели» совпадает с моделями из `GET /api/models`, у которых `kind = text` "
        "и `selectable = true`. Отдельно присутствуют «Авто» и «Генерация изображения»",
    ),
    "model-session-boundary": Scenario(
        "tests/model-session-boundary.users.ts", (2,), "Выбор модели при смене пользователя",
        "Выбрать текстовую модель, выйти и войти вторым пользователем в той же вкладке.",
        "Выбрать текстовую модель, выйти и войти вторым пользователем в той же вкладке без перезагрузки "
        "страницы. Выбрано «Авто»",
    ),
}
BASE = ("smoke", "login")
COMPOSITIONS = (
    frozenset(SCENARIOS[key].path for key in BASE),
    frozenset(scenario.path for scenario in SCENARIOS.values()),
)
RESEARCH_FILES = frozenset(("research/protocol.mjs", "research/explore.mjs"))
GENERATED_FILES = frozenset(("tests/qa.ts", "tests/fixtures.ts"))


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
            if path in files:
                raise ValueError
            files[path] = digest
        research, generated = set(files) & RESEARCH_FILES, set(files) & GENERATED_FILES
        if (not re.fullmatch("sha256:[0-9a-f]{64}", image_id) or set(files) - research - generated not in COMPOSITIONS
                or research not in (set(), RESEARCH_FILES) or generated not in (set(), GENERATED_FILES)):
            raise ValueError
        return image_id, files
    except (ValueError, OSError) as error:
        raise Blocked("SHA тестов отсутствует в списке разрешённых образов или запись повреждена") from error


def agent_manifest(test_sha: str) -> str:
    manifest(test_sha)
    try:
        image_id = (HERE / "images" / f"{test_sha}.agent").read_text().strip()
    except OSError:
        image_id = ""
    if not re.fullmatch("sha256:[0-9a-f]{64}", image_id):
        raise Blocked("для SHA тестов нет разрешённого образа агента")
    return image_id


def catalog_ids(test_sha: str, repositories=None) -> list[str]:
    try:
        repositories = repositories or Repositories.from_environment(names=(TESTS,))
        try:
            catalog = read_catalog(repositories, test_sha)["catalog"]
        except ChangesError as error:
            if error.code == "catalog_missing" and CATALOG not in repositories.tree(TESTS, test_sha):
                return []
            raise
    except ChangesError as error:
        raise Blocked(f"каталог не прочитан, запись не изменена: {error}") from error
    return [item["scenario_id"] for item in catalog["scenarios"]]


def record_catalog(conn, test_sha: str, ids: list[str]) -> None:
    if not ids:
        conn.execute("DELETE FROM qa.catalog")
        return
    conn.execute("""
        INSERT INTO qa.catalog (catalog_sha, scenario_ids) VALUES (%s, %s)
        ON CONFLICT (id) DO UPDATE SET catalog_sha = excluded.catalog_sha, scenario_ids = excluded.scenario_ids,
                                       recorded_at = clock_timestamp()
    """, (test_sha, ids))


def publish_catalog(conn, test_sha: str, files: dict, repositories=None) -> list[str]:
    rules_sha = subprocess.check_output(
        ["git", "-c", f"safe.directory={HERE.parents[1]}", "rev-parse", "HEAD"], cwd=HERE, text=True,
    ).strip()
    published = [key for key, scenario in SCENARIOS.items() if scenario.path in files]
    ids = catalog_ids(test_sha, repositories)
    with conn.transaction():
        record_catalog(conn, test_sha, ids)
        conn.execute("DELETE FROM qa.saved_scenarios WHERE NOT scenario_id = ANY(%s)", (published,))
        for key in published:
            scenario = SCENARIOS[key]
            criteria = [{
                "id": key, "source": "catalog", "requirement": scenario.title,
                "precondition": "Открыта новая сессия.", "action": scenario.action,
                "expected": scenario.expected, "scope": "Выбранная среда.",
            }]
            assertions = [{
                "assertion_id": key, "criterion_id": key, "step": 1, "condition": scenario.expected,
            }]
            checks = [{"scenario_id": "smoke", "selection": "required", "has_test": True, "reason": "Обязательный минимум"}]
            if key != "smoke":
                checks.append({"scenario_id": key, "selection": "required", "has_test": True, "reason": "Выбранный сценарий"})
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
    return ids
