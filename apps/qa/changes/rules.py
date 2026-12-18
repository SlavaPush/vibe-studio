import hashlib
from fnmatch import fnmatchcase
from pathlib import Path

from .reader import TRIGGERS, ChangesError

SOURCE = Path(__file__).read_bytes()
RULES_SHA = hashlib.sha1(b"blob %d\0" % len(SOURCE) + SOURCE).hexdigest()

SMOKE = "smoke"
SMOKE_FILE = "tests/smoke.spec.ts"
CAVEAT_AREAS = ("routing",)
UNKNOWN_EXAMPLES = 3
TEST_STATES = ("present", "file_missing", "no_test")
DIFF_REASONS = {
    "base_unknown": "база сборки не задана",
    "base_missing": "базового commit нет в локальной копии",
    "base_not_ancestor": "база не является предком сборки",
    "shallow": "история локальной копии обрезана",
    "diff_failed": "не удалось получить diff",
}
TRIGGER_REASONS = {
    "task": "Выбирается только как сценарий задачи.",
    "separate_task": "Запускается только по отдельной задаче: ответ модели платный.",
}


def _invalid(message: str) -> ChangesError:
    return ChangesError("rules_input_invalid", message)


def _text(value) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _areas_phrase(titles) -> str:
    names = ", ".join(f"«{title}»" for title in titles)
    return f"в области {names}" if len(titles) == 1 else f"в областях {names}"


def _validate(changes, task_scenario, separate_task) -> tuple[list, list, list | None, str | None, list]:
    if not isinstance(changes, dict):
        raise _invalid("нужен результат read_changes")
    catalog = changes.get("catalog")
    scenarios = catalog.get("scenarios") if isinstance(catalog, dict) else None
    if not isinstance(scenarios, list) or not scenarios:
        raise _invalid("нет каталога сценариев")
    ids = set()
    for item in scenarios:
        if not isinstance(item, dict) or not _text(item.get("scenario_id")) or item.get("trigger") not in TRIGGERS \
                or type(item.get("permanent")) is not bool or type(item.get("required")) is not bool \
                or item.get("test_state") not in TEST_STATES:
            raise _invalid("неверная запись каталога")
        if item["scenario_id"] in ids or item["scenario_id"] == SMOKE:
            raise _invalid(f"повтор сценария {item['scenario_id']}")
        if item["permanent"] and item["trigger"] != "rules":
            raise _invalid(f"сценарий постоянного набора {item['scenario_id']} должен выбираться по правилам")
        ids.add(item["scenario_id"])
    coverage = changes.get("coverage_map")
    areas = coverage.get("areas") if isinstance(coverage, dict) else None
    if not isinstance(areas, list) or not areas:
        raise _invalid("нет карты покрытия")
    for area in areas:
        if not isinstance(area, dict) or not _text(area.get("id")) or not _text(area.get("title")) \
                or area.get("effect") not in ("permanent", "scenarios") \
                or not isinstance(area.get("paths"), list) or not all(_text(path) for path in area["paths"]):
            raise _invalid("неверная область карты покрытия")
        if area["effect"] == "scenarios" and (not isinstance(area.get("scenarios"), list)
                                              or not set(area["scenarios"]) <= ids):
            raise _invalid(f"область {area['id']} ссылается на сценарий вне каталога")
    tests = changes.get("tests")
    if not isinstance(tests, list):
        raise _invalid("нет списка тестов")
    known, paths, reason = changes.get("diff_known"), changes.get("paths"), changes.get("diff_reason")
    if known is True:
        if not isinstance(paths, list) or not all(_text(path) for path in paths) or reason is not None:
            raise _invalid("при diff_known = true нужен список путей")
    elif known is False:
        if paths is not None or reason not in DIFF_REASONS:
            raise _invalid("при diff_known = false нужна известная причина diff_reason и paths = null")
    else:
        raise _invalid("diff_known должен быть true или false")
    if type(separate_task) is not bool:
        raise _invalid("признак отдельной задачи должен быть true или false")
    if task_scenario is not None and (not isinstance(task_scenario, str) or task_scenario not in ids):
        raise _invalid(f"сценария задачи {task_scenario} нет в каталоге")
    trigger = next((item["trigger"] for item in scenarios if item["scenario_id"] == task_scenario), None)
    if (trigger == "separate_task") != separate_task:
        raise _invalid("отдельная задача должна иметь сценарий с trigger = separate_task, и наоборот")
    return scenarios, areas, paths, reason, tests


def select_checks(changes, task_scenario=None, separate_task=False, additions=()) -> dict:
    scenarios, areas, paths, diff_reason, tests = _validate(changes, task_scenario, separate_task)
    by_id = {item["scenario_id"]: item for item in scenarios}
    permanent_areas, linked, caveat_areas, unknown = {}, {}, {}, []
    for path in paths or []:
        matched = [area for area in areas if any(fnmatchcase(path, pattern) for pattern in area["paths"])]
        if not matched:
            unknown.append(path)
        for area in matched:
            if area["effect"] == "permanent":
                permanent_areas[area["title"]] = None
            for scenario_id in area.get("scenarios", []):
                linked.setdefault(scenario_id, {})[area["title"]] = None
            if area["id"] in CAVEAT_AREAS:
                caveat_areas[area["title"]] = None

    causes = []
    if paths is None:
        causes.append(f"Весь постоянный набор: diff неизвестен, {DIFF_REASONS[diff_reason]}.")
    if permanent_areas:
        causes.append(f"Весь постоянный набор: изменения {_areas_phrase(list(permanent_areas))}.")
    if unknown:
        examples = ", ".join(unknown[:UNKNOWN_EXAMPLES])
        rest = f" и ещё {len(unknown) - UNKNOWN_EXAMPLES}" if len(unknown) > UNKNOWN_EXAMPLES else ""
        label = "пути нет" if len(unknown) == 1 else "путей нет"
        causes.append(f"Весь постоянный набор: {label} в карте покрытия: {examples}{rest}.")

    reasons = {SMOKE: ["Обязательный минимум: здоровье, версия и экран входа."]}
    if task_scenario is not None:
        reasons[task_scenario] = ["Сценарий задачи."]
    for item in scenarios:
        scenario_id = item["scenario_id"]
        if item["trigger"] != "rules":
            continue
        if item["permanent"]:
            for cause in causes:
                reasons.setdefault(scenario_id, []).append(cause)
        if scenario_id in linked:
            reasons.setdefault(scenario_id, []).append(f"Связан с изменениями {_areas_phrase(list(linked[scenario_id]))}.")

    for addition in additions or ():
        scenario_id, text = _addition(addition, by_id)
        if scenario_id not in reasons:
            reasons[scenario_id] = [f"Добавлено моделью: {text}"]

    checks = []
    for scenario_id in [SMOKE, *by_id]:
        item = by_id.get(scenario_id)
        has_test = SMOKE_FILE in tests if item is None else item["test_state"] == "present"
        if scenario_id in reasons:
            checks.append({"scenario_id": scenario_id, "selection": "required",
                           "reason": " ".join(reasons[scenario_id]), "has_test": has_test})
        else:
            checks.append({"scenario_id": scenario_id, "selection": "excluded",
                           "reason": _excluded_reason(item, linked, paths), "has_test": has_test})

    blocks = [check["scenario_id"] for check in checks if check["selection"] == "required" and (
        check["scenario_id"] in (SMOKE, task_scenario) or by_id[check["scenario_id"]]["required"])]

    caveat = None
    if caveat_areas:
        caveat = f"Качество ответов не проверялось: изменения {_areas_phrase(list(caveat_areas))}."
    elif paths is None or unknown:
        caveat = "Качество ответов не проверялось: изменения маршрутизации и провайдеров не исключены."

    return {"rules_sha": RULES_SHA, "checks": checks, "blocks_if_missing": blocks, "answer_quality_caveat": caveat}


def _addition(addition, by_id) -> tuple[str, str]:
    if not isinstance(addition, dict) or set(addition) != {"scenario_id", "reason"}:
        raise ChangesError("addition_rejected", "добавление модели должно содержать только scenario_id и reason")
    scenario_id, text = addition["scenario_id"], addition["reason"]
    if not _text(text):
        raise ChangesError("addition_rejected", f"добавление {scenario_id} без обоснования")
    if scenario_id == SMOKE:
        return scenario_id, text.strip()
    item = by_id.get(scenario_id) if isinstance(scenario_id, str) else None
    if item is None:
        raise ChangesError("addition_rejected", f"сценария {scenario_id} нет в каталоге")
    if item["trigger"] != "rules":
        raise ChangesError("addition_rejected", f"{scenario_id}: {TRIGGER_REASONS[item['trigger']]}")
    return scenario_id, text.strip()


def _excluded_reason(item, linked, paths) -> str:
    scenario_id = item["scenario_id"]
    if item["trigger"] != "rules":
        reason = TRIGGER_REASONS[item["trigger"]]
        if scenario_id in linked:
            reason += f" Связан с изменениями {_areas_phrase(list(linked[scenario_id]))}, но по правилам не выбирается."
        return reason
    if item["permanent"]:
        return "Изменённые пути не связаны со сценарием и не требуют постоянного набора."
    if paths is None:
        return "Не входит в постоянный набор, а diff неизвестен: связь с изменениями не установлена."
    return "Не входит в постоянный набор, изменённые пути с ним не связаны."
