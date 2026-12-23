import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from apps.qa.changes.reader import TESTS, ChangesError
from . import protocol

FILE_LIMIT = 65536
SUFFIX = ".generated.users.ts"
TITLE_LIMIT = 200
IMPORT = "import { test } from './qa'"
OPEN_PREFIX = "test("
OPEN_SUFFIX = ", async ({ chat }) => {"
CLOSE = "})"
STEP_PREFIX = "  await chat."
METHODS = {
    "open": ("open", ()),
    "reload": ("reload", ()),
    "click": ("click", ("target",)),
    "fill": ("fill", ("target", "value")),
    "press": ("press", ("target", "key")),
    "select": ("select", ("target", "option")),
    "visible": ("expectVisible", ("assertion", "criterion", "target")),
    "hidden": ("expectHidden", ("assertion", "criterion", "target")),
    "text": ("expectText", ("assertion", "criterion", "target", "expected")),
    "value": ("expectValue", ("assertion", "criterion", "target", "expected")),
    "checked": ("expectChecked", ("assertion", "criterion", "target", "expected")),
    "optionsEqualCatalog": ("expectOptionsEqualCatalog", ("assertion", "criterion", "target")),
    "send": ("send", ()),
    "replyReceived": ("expectReplyReceived", ("assertion", "criterion")),
}
ACTIONS = ("click", "fill", "press", "select")
CHECKER = "generated/check.mjs"
CHECKER_FILES = (CHECKER, "generated/format.mjs", "research/protocol.mjs")
CHECK_TIMEOUT = 10
OUTPUT_LIMIT = 1048576
MODEL_FIELD = ("combobox", protocol.CATALOG_FIELD)
MESSAGE_FIELD = ("textbox", "Сообщение")
RENAME_FIELD = ("textbox", protocol.PRESS_FIELD)
DEFAULTS = {("text", MODEL_FIELD): "Авто", ("value", MESSAGE_FIELD): ""}
NEW_DIALOG = "Новый диалог"
PERSIST_WORDS = re.compile(r"\b(?:обновлен|обновит|обновля|перезагруз|reload)", re.I)
REPLY_WORDS = re.compile(r"\b(?:ответ(?!ствен)|отвеча)", re.I)
SEND_WORDS = re.compile(r"\b(?:отправ|сообщени)", re.I)
TOGGLES = ("checkbox", "radio", "switch")
SETTERS = {"text": "select", "value": "fill", "checked": "click"}
AUTO = "Авто"
CHAT_REPLY = "chat-reply"
SCENARIO_KINDS = {"model-reload": "persist", "model-catalog": "catalog", CHAT_REPLY: "reply"}
ASSERTIONS = protocol.ASSERTIONS


class Rejected(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class CheckerFailed(Exception):
    pass


def literal(value) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def canonical_target(target: dict) -> dict:
    result = {"role": target["role"], "name": target["name"]}
    if "scope" in target:
        result["scope"] = [{"role": level["role"], **({"name": level["name"]} if "name" in level else {})}
                           for level in target["scope"]]
    return result


def render_step(op: dict, step: int) -> str:
    method, names = METHODS[op["action"]]
    values = []
    for name in names:
        if name == "assertion":
            values.append(f"a{step}")
        elif name == "target":
            values.append(canonical_target(op["target"]))
        else:
            values.append(op[name])
    return f"{STEP_PREFIX}{method}({', '.join(literal(value) for value in values)})"


def render(title: str, steps: list[dict]) -> bytes:
    if not protocol.is_text(title, 1, TITLE_LIMIT):
        raise Rejected("invalid_title", "заголовок теста не соответствует правилам")
    if not 1 <= len(steps) <= protocol.LIMITS["operations"]:
        raise Rejected("invalid_steps", "число шагов вне допустимых пределов")
    for index, op in enumerate(steps, 1):
        if reason := protocol.validate_message({"type": "operation", "id": index, "op": op}):
            raise Rejected("invalid_steps", f"шаг {index} не соответствует протоколу: {reason}")
        if (index == 1) != (op["action"] == "open"):
            raise Rejected("invalid_steps", "открыть чат можно только первым шагом")
    lines = [IMPORT, "", f"{OPEN_PREFIX}{literal(title)}{OPEN_SUFFIX}"]
    lines += [render_step(op, index) for index, op in enumerate(steps, 1)]
    lines.append(CLOSE)
    data = ("\n".join(lines) + "\n").encode()
    if len(data) > FILE_LIMIT:
        raise Rejected("too_large", f"файл теста больше {FILE_LIMIT} байт")
    return data


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def label(level: dict) -> str:
    return level["role"] if "name" not in level else f"{level['role']} «{level['name']}»"


def describe(target: dict) -> str:
    return " › ".join(label(level) for level in [*target.get("scope", []), target])


def condition(op: dict, after_reload: bool) -> str:
    if op["action"] == "replyReceived":
        return "Задание чата завершено, текст ответа из API показан в области «Ответ ассистента»"
    target = describe(op["target"])
    text = {
        "visible": f"{target} есть на странице",
        "hidden": f"{target} нет на странице",
        "text": f"{target} показывает «{op.get('expected')}»",
        "value": f"{target} содержит «{op.get('expected')}»",
        "checked": f"{target} {'выбран' if op.get('expected') else 'не выбран'}",
        "optionsEqualCatalog": "группа «Текстовые модели» совпадает с GET /api/models",
    }[op["action"]]
    return f"После обновления: {text}" if after_reload else text


def assertions(steps: list[dict]) -> list[dict]:
    result, reloaded = [], False
    for index, op in enumerate(steps, 1):
        if op["action"] == "reload":
            reloaded = True
        if op["action"] in ASSERTIONS:
            result.append({"assertion_id": f"a{index}", "criterion_id": op["criterion"], "step": index,
                           "condition": condition(op, reloaded)})
    return result


def executed(result: dict) -> tuple[list[dict], list[dict]]:
    if not isinstance(result, dict) or not isinstance(result.get("operations"), list):
        raise Rejected("research_invalid", "в результате исследования нет операций")
    steps, observations = [], []
    for entry in result["operations"]:
        if not isinstance(entry, dict) or entry.get("status") not in ("ok", "mismatch"):
            continue
        op = entry.get("op")
        steps.append(op)
        if entry["status"] == "mismatch":
            observations.append({
                "step": len(steps), "assertion_id": f"a{len(steps)}", "criterion_id": entry.get("criterion"),
                "expected_source": entry.get("expected_source"), "expected": entry.get("expected"),
                "observed": entry.get("observed"), "truncated": entry.get("truncated") is True,
            })
    if not steps:
        raise Rejected("research_invalid", "исследование не выполнило ни одной операции")
    return steps, observations


def title_for(plan: dict) -> str:
    text = " ".join(str(plan["criteria"][0].get("requirement", "")).split())
    return "".join(list(text)[:TITLE_LIMIT]) or "Проверка задачи"


def task_scenario(plan: dict, task_id: str) -> str:
    for check in plan["checks"]:
        if check["selection"] == "required" and (
            check["scenario_id"] == task_id or str(check.get("reason", "")).startswith("Сценарий задачи.")
        ):
            return check["scenario_id"]
    raise Rejected("task_scenario_missing", "в плане нет сценария задачи")


def build(research: dict, plan: dict, task_id: str) -> dict:
    steps, observations = executed(research)
    scenario = task_scenario(plan, task_id)
    data = render(title_for(plan), steps)
    return {
        "scenario_id": scenario, "path": f"tests/{scenario}{SUFFIX}", "data": data, "file_sha256": digest(data),
        "assertions": assertions(steps), "observations": observations,
    }


def checker_node() -> str:
    node = os.environ.get("QA_NODE") or shutil.which("node")
    if not node or not Path(node).is_absolute():
        raise CheckerFailed("не найден Node.js для скрипта проверки")
    return node


def check_file(data: bytes, test_sha: str, repositories) -> dict:
    try:
        entries = repositories.tree(TESTS, test_sha)
        sources = {path: repositories.blob(TESTS, entries, path) for path in CHECKER_FILES}
    except ChangesError as error:
        raise CheckerFailed(f"скрипт проверки недоступен в репозитории тестов: {error}") from None
    with tempfile.TemporaryDirectory(prefix="qa-check-") as directory:
        root = Path(directory)
        for path, content in sources.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(content)
        try:
            done = subprocess.run(
                [checker_node(), "--disallow-code-generation-from-strings", CHECKER], cwd=root, input=data,
                capture_output=True, env={"NODE_OPTIONS": ""}, timeout=CHECK_TIMEOUT, start_new_session=True,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CheckerFailed(f"скрипт проверки не выполнен: {type(error).__name__}") from None
    if len(done.stdout) > OUTPUT_LIMIT or done.returncode not in (0, 1):
        raise CheckerFailed(f"скрипт проверки завершился с кодом {done.returncode}")
    try:
        lines = done.stdout.decode().split("\n")
        if len(lines) != 2 or lines[1]:
            raise ValueError
        result = json.loads(lines[0])
        if not isinstance(result, dict) or result.get("ok") is not (done.returncode == 0) \
                or result.get("sha256") != digest(data):
            raise ValueError
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise CheckerFailed("скрипт проверки вернул неверный ответ") from None
    return result


def parsed_steps(result: dict) -> list[dict]:
    steps = result.get("steps")
    if not isinstance(steps, list):
        raise CheckerFailed("скрипт проверки вернул неверный ответ")
    ops = []
    for index, item in enumerate(steps, 1):
        if not isinstance(item, dict) or item.get("step") != index or not isinstance(item.get("op"), dict):
            raise CheckerFailed("скрипт проверки вернул неверный ответ")
        ops.append(item["op"])
    return ops


def key(op: dict) -> tuple:
    return op["target"]["role"], op["target"]["name"]


def same(left: dict, right: dict) -> bool:
    return canonical_target(left["target"]) == canonical_target(right["target"])


def criterion_text(plan: dict) -> str:
    return " ".join(" ".join(str(item.get(field, "")) for field in ("requirement", "action", "expected"))
                    for item in plan["criteria"]).casefold()


def kinds(steps: list[dict], plan: dict, scenario: str) -> set[str]:
    text = criterion_text(plan)
    found = set()
    if SCENARIO_KINDS.get(scenario):
        found.add(SCENARIO_KINDS[scenario])
    actions = {op["action"] for op in steps}
    if "reload" in actions or PERSIST_WORDS.search(text):
        found.add("persist")
    if "optionsEqualCatalog" in actions or "/api/models" in text or ("совпада" in text and "каталог" in text):
        found.add("catalog")
    if actions & {"send", "replyReceived"} or (REPLY_WORDS.search(text) and SEND_WORDS.search(text)):
        found.add("reply")
    return found


def check_links(steps, plan, stored):
    ids = [item["id"] for item in plan["criteria"]]
    fields = ("assertion_id", "criterion_id", "step")
    if [{k: a[k] for k in fields} for a in assertions(steps)] != [{k: a.get(k) for k in fields} for a in stored]:
        raise Rejected("assertion_link", "связь утверждений с критериями и шагами не совпадает с записью теста")
    used = {op["criterion"] for op in steps if op["action"] in ASSERTIONS}
    if not used <= set(ids):
        raise Rejected("unknown_criterion", "утверждение ссылается на критерий вне подтверждённого плана")
    if missing := [item for item in ids if item not in used]:
        raise Rejected("criterion_unchecked", f"для критерия {missing[0]} нет утверждения")


def check_data(steps, plan):
    values = set(plan["data"].values())
    for index, op in enumerate(steps, 1):
        for name in ("value", "option"):
            if name in op and op[name] not in values:
                raise Rejected("not_in_plan", f"шаг {index}: значение не взято из данных плана")
        if op["action"] in ("text", "value") and op["expected"] not in values:
            raise Rejected("expected_not_in_plan", f"шаг {index}: ожидание не взято из данных плана")


def check_after_action(steps, plan, strict):
    actions = [index for index, op in enumerate(steps) if op["action"] in (*ACTIONS, "reload", "send")] or [0]
    if not any(op["action"] in ASSERTIONS for op in steps[actions[-1] + 1:]):
        raise Rejected("no_assertion_after_action", "после последнего действия нет утверждения")
    start = actions[-1] if strict else actions[0]
    for item in plan["criteria"]:
        if not any(op["action"] in ASSERTIONS and op["criterion"] == item["id"] for op in steps[start + 1:]):
            raise Rejected("no_assertion_after_action", f"для критерия {item['id']} нет утверждения после ключевого действия")


def changes_before(steps, end):
    return [index for index in range(end) if steps[index]["action"] in ACTIONS]


def set_value(steps, index, reload_at):
    op = steps[index]
    changes = changes_before(steps, reload_at)
    if op["action"] == "text":
        found = [i for i in changes if steps[i]["action"] == "select" and same(steps[i], op)]
        return found[-1] if found and steps[found[-1]]["option"] == op["expected"] else None
    if op["action"] == "value":
        found = [i for i in changes if steps[i]["action"] == "fill" and same(steps[i], op)]
        return found[-1] if found and steps[found[-1]]["value"] == op["expected"] else None
    if op["action"] == "checked":
        found = [i for i in changes if steps[i]["action"] == "click" and same(steps[i], op)]
        return found[-1] if found else None
    if op["action"] == "visible":
        filled = [i for i in changes if steps[i]["action"] == "fill" and key(steps[i]) == RENAME_FIELD
                  and steps[i]["value"] == op["target"]["name"]]
        pressed = [i for i in changes if steps[i]["action"] == "press" and key(steps[i]) == RENAME_FIELD
                   and steps[i]["key"] == "Enter" and filled and i > filled[-1]]
        return pressed[-1] if pressed else None
    return None


def observed_before(previous, op, actual):
    if "target" not in previous or not same(previous, op):
        return None
    if op["action"] == "visible" and previous["action"] in ("visible", "hidden"):
        value = "present" if previous["action"] == "visible" else "absent"
    elif previous["action"] == op["action"]:
        value = previous["expected"]
    else:
        return None
    return value if actual is None else actual


def first_change(steps, op, change, reload_at):
    for index in changes_before(steps, reload_at):
        item = steps[index]
        if op["action"] == "visible" and key(item) == RENAME_FIELD:
            return index
        if op["action"] != "visible" and item["action"] == steps[change]["action"] and same(item, op):
            return index
    return change


def initial_value(steps, op, first_change, change, observed):
    for index in reversed(range(first_change)):
        if (value := observed_before(steps[index], op, observed.get(index + 1))) is not None:
            return True, value
    if (op["action"], key(op)) in DEFAULTS:
        return True, DEFAULTS[(op["action"], key(op))]
    if op["action"] == "visible":
        return op["target"]["name"] != NEW_DIALOG, "absent"
    if op["action"] == "checked" and steps[change]["action"] == "click" and steps[change]["target"]["role"] in TOGGLES:
        return True, not op["expected"]
    return False, None


def changes_value(item, op):
    if op["action"] == "visible":
        return key(item) == RENAME_FIELD
    return item["action"] == SETTERS[op["action"]] and same(item, op)


def returned_to_initial(steps, op, changes, reload_at, observed):
    if op["action"] == "visible" or not changes:
        return False
    known, initial = initial_value(steps, op, changes[0], changes[-1], observed)
    return known and initial == op["expected"] and any(
        item["action"] == op["action"] and same(item, op) and item["expected"] != op["expected"]
        for item in steps[changes[-1] + 1:reload_at])


def rechecked(steps, reload_at):
    before = [op for op in steps[:reload_at] if op["action"] in ASSERTIONS and "target" in op]
    return any(op["action"] in ASSERTIONS and "target" in op and any(same(op, item) for item in before)
               for op in steps[reload_at + 1:])


def check_persist(steps, plan, observed, strict):
    reloads = [index for index, op in enumerate(steps) if op["action"] == "reload"]
    if not reloads:
        raise Rejected("reload_missing", "для сохранения состояния нужен reload после установки значения")
    first = reloads[0]
    before = changes_before(steps, first)
    if strict and any(op["action"] in ACTIONS for op in steps[first:]):
        raise Rejected("value_set_after_reload", "после reload значение устанавливается заново")
    if not strict and not before:
        return
    values = set(plan["data"].values())
    persisted = [index for index in range(first + 1, len(steps)) if steps[index]["action"] in ("text", "value", "checked")
                 or (steps[index]["action"] == "visible" and steps[index]["target"]["name"] in values)]
    if not persisted:
        if not strict and rechecked(steps, first):
            return
        raise Rejected("persisted_value_unchecked", "после reload не проверено установленное значение")
    for index in persisted:
        op = steps[index]
        own = [i for i in before if changes_value(steps[i], op)]
        if any(steps[i]["action"] in ACTIONS and changes_value(steps[i], op) for i in range(first, index)):
            if own:
                raise Rejected("value_set_after_reload", "после reload значение устанавливается заново")
            continue
        if not strict and returned_to_initial(steps, op, own, first, observed):
            continue
        indirect = not strict and not own
        if indirect:
            checked = next((i for i in range(before[0] + 1, first) if steps[i] == op), None)
            if checked is None:
                raise Rejected("not_checked_before_reload", f"шаг {index + 1}: значение не проверено до reload")
            change = changes_before(steps, checked)[-1]
        else:
            change = set_value(steps, index, first)
        if change is None:
            raise Rejected("value_not_set", f"шаг {index + 1}: ожидание после reload не равно значению, установленному до него")
        if not any(steps[i] == op for i in range(change + 1, first)):
            raise Rejected("not_checked_before_reload", f"шаг {index + 1}: значение не проверено до reload")
        if op["action"] == "text" and key(op) == MODEL_FIELD and op["expected"] == AUTO:
            raise Rejected("auto_selected", f"шаг {index + 1}: «{AUTO}» не является выбранной текстовой моделью")
        known, initial = initial_value(steps, op, first_change(steps, op, change, first), change, observed)
        if not known and indirect:
            continue
        if not known:
            raise Rejected("initial_unknown", f"шаг {index + 1}: исходное значение не проверено до изменения")
        if initial == op.get("expected", "present"):
            raise Rejected("value_unchanged", f"шаг {index + 1}: значение не отличается от исходного")


def check_catalog(steps):
    compared = [index for index, op in enumerate(steps) if op["action"] == "optionsEqualCatalog"]
    if not compared:
        raise Rejected("catalog_not_compared", "список моделей не сравнивается с каталогом API")
    for index in compared:
        previous = steps[index - 1]
        if previous["action"] != "click" or key(previous) != MODEL_FIELD:
            raise Rejected("listbox_not_opened", f"шаг {index + 1}: перед сравнением не открыт список «Модель»")
    for index, op in enumerate(steps, 1):
        if op["action"] in ("select", "fill", "press", "reload"):
            raise Rejected("catalog_value_changed", f"шаг {index}: проверка каталога не меняет значение и не обновляет вкладку")
        if op["action"] == "click" and key(op) != MODEL_FIELD:
            raise Rejected("catalog_value_changed", f"шаг {index}: проверка каталога нажимает другой элемент")


def check_reply(steps, scenario):
    sends = [index for index, op in enumerate(steps) if op["action"] == "send"]
    replies = [index for index, op in enumerate(steps) if op["action"] == "replyReceived"]
    if scenario != CHAT_REPLY and (sends or replies):
        raise Rejected("reply_scenario", f"отправка сообщения разрешена только в сценарии {CHAT_REPLY}")
    if len(sends) != 1:
        raise Rejected("send_count", "для ответа чата нужен ровно один send")
    if len(replies) != 1:
        raise Rejected("reply_count", "для ответа чата нужен ровно один replyReceived")
    if replies[0] != len(steps) - 1:
        raise Rejected("reply_not_last", "replyReceived должен быть последним шагом")
    for index, op in enumerate(steps, 1):
        if op["action"] == "click" and op["target"]["name"] in protocol.SEND_NAMES:
            raise Rejected("plain_send", f"шаг {index}: обычная отправка запрещена")
        if op["action"] == "press" and key(op) == MESSAGE_FIELD:
            raise Rejected("plain_send", f"шаг {index}: Enter в поле «Сообщение» запрещён")
    send = sends[0]
    if any(op["action"] != "replyReceived" for op in steps[send + 1:]):
        raise Rejected("own_message_checked", "после send проверяется не ответ, а собственное сообщение или страница")
    fill, value = steps[max(send - 2, 0)], steps[send - 1]
    if fill["action"] != "fill" or key(fill) != MESSAGE_FIELD or not fill["value"].strip() \
            or value["action"] != "value" or not same(value, fill) or value["expected"] != fill["value"]:
        raise Rejected("send_without_fill", "перед send нужны fill в «Сообщение» и value с тем же текстом")


def violations(steps: list[dict], plan: dict, stored: list[dict], scenario: str, observations=()):
    observed = {item["step"]: item.get("observed") for item in observations
                if isinstance(item, dict) and type(item.get("step")) is int}
    if not steps or steps[0]["action"] != "open":
        yield Rejected("not_opened", "тест не открывает чат первым шагом")
        return
    if not any(op["action"] in ASSERTIONS for op in steps):
        yield Rejected("no_assertions", "в тесте нет утверждений")
        return
    found = kinds(steps, plan, scenario)
    strict = SCENARIO_KINDS.get(scenario) == "persist"
    checks = [(check_links, steps, plan, stored), (check_data, steps, plan),
              (check_after_action, steps, plan, strict)]
    if "reply" in found:
        checks.append((check_reply, steps, scenario))
    if "catalog" in found:
        checks.append((check_catalog, steps))
    if "persist" in found:
        checks.append((check_persist, steps, plan, observed, strict))
    for check, *args in checks:
        try:
            check(*args)
        except Rejected as error:
            yield error


def structure(steps: list[dict], plan: dict, stored: list[dict], scenario: str, observations=()) -> None:
    for error in violations(steps, plan, stored, scenario, observations):
        raise error
