import json
import re

LIMITS = {
    "inputLine": 16384,
    "outputLine": 262144,
    "output": 4194304,
    "operations": 20,
    "timeMs": 180000,
    "text": 200,
    "scope": 3,
    "elements": 200,
    "elementScope": 8,
    "candidates": 20,
    "options": 100,
}
TARGET_ROLES = ("button", "checkbox", "combobox", "heading", "link", "option", "radio", "switch", "tab", "textbox")
SCOPE_ROLES = (
    "alertdialog", "article", "banner", "complementary", "dialog", "form", "group", "list", "listbox", "listitem",
    "log", "main", "navigation", "radiogroup", "region", "tablist",
)
ACTIONS = {
    "open": ((), ()),
    "reload": ((), ()),
    "click": (("target",), ("button", "checkbox", "combobox", "link", "option", "radio", "switch", "tab")),
    "fill": (("target", "value"), ("textbox",)),
    "press": (("target", "key"), ("textbox",)),
    "select": (("target", "option"), ("combobox",)),
    "visible": (("target", "criterion"), TARGET_ROLES),
    "hidden": (("target", "criterion"), TARGET_ROLES),
    "text": (("target", "expected", "criterion"), ("button", "combobox", "heading", "link", "option", "tab")),
    "value": (("target", "expected", "criterion"), ("textbox",)),
    "checked": (("target", "expected", "criterion"), ("checkbox", "radio", "switch")),
    "optionsEqualCatalog": (("target", "criterion"), ("combobox",)),
}
ASSERTIONS = ("visible", "hidden", "text", "value", "checked", "optionsEqualCatalog")
FORBIDDEN_ACTIONS = ("send", "replyReceived")
SEND_NAMES = ("Отправить", "В очередь")
PRESS_FIELD = "Название диалога"
PRESS_KEYS = ("Enter", "Escape")
CATALOG_FIELD = "Модель"
STATUSES = ("ok", "mismatch", "unresolved", "blocked", "rejected")
FLAGS = ("checked", "disabled", "expanded", "pressed", "selected")
CONVERSATIONS = ("loaded", "failed", "pending")

LOGIN = re.compile(r"test-[a-f0-9]{16}")
PASSWORD = re.compile(r"[abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789]{16}")
CRITERION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
REASON = re.compile(r"[a-z_]{1,40}")
ROLE = re.compile(r"[a-z]{1,20}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class Invalid(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def fail(reason):
    raise Invalid(reason)


def is_integer(value):
    if type(value) is int:
        return True
    return type(value) is float and value.is_integer()


def is_text(value, low, high):
    if type(value) is not str or CONTROL.search(value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return low <= len(value) <= high


def fields(value, required, optional=()):
    for key in value:
        if key not in required and key not in optional:
            fail("unknown_field")
    for key in required:
        if key not in value:
            fail("missing_field")


def check_target(target):
    if type(target) is not dict:
        fail("invalid_target")
    if any(key not in ("role", "name", "scope") for key in target) or "role" not in target or "name" not in target:
        fail("invalid_target")
    if target["role"] not in TARGET_ROLES:
        fail("invalid_role")
    if not is_text(target["name"], 1, LIMITS["text"]):
        fail("invalid_target")
    if "scope" not in target:
        return
    scope = target["scope"]
    if type(scope) is not list or not 1 <= len(scope) <= LIMITS["scope"]:
        fail("invalid_target")
    for level in scope:
        if type(level) is not dict or "role" not in level or any(key not in ("role", "name") for key in level):
            fail("invalid_target")
        if level["role"] not in SCOPE_ROLES:
            fail("invalid_role")
        if "name" in level and not is_text(level["name"], 1, LIMITS["text"]):
            fail("invalid_target")


def check_operation(op):
    if type(op) is not dict:
        fail("invalid_value")
    action = op.get("action")
    if type(action) is not str:
        fail("unknown_action")
    if action in FORBIDDEN_ACTIONS:
        fail("forbidden_action")
    if action not in ACTIONS:
        fail("unknown_action")
    names, roles = ACTIONS[action]
    fields(op, ("action", *names))
    if "target" not in names:
        return
    check_target(op["target"])
    target = op["target"]
    if target["role"] not in roles:
        fail("invalid_role")
    if "criterion" in names and (type(op["criterion"]) is not str or not CRITERION.fullmatch(op["criterion"])):
        fail("invalid_value")
    if action == "click" and target["role"] == "button" and target["name"] in SEND_NAMES:
        fail("send_forbidden")
    if action == "fill" and not is_text(op["value"], 0, LIMITS["text"]):
        fail("invalid_value")
    if action == "press":
        if target["name"] != PRESS_FIELD:
            fail("invalid_target")
        if op["key"] not in PRESS_KEYS:
            fail("invalid_value")
    if action == "select" and not is_text(op["option"], 1, LIMITS["text"]):
        fail("invalid_value")
    if action in ("text", "value") and not is_text(op["expected"], 0, LIMITS["text"]):
        fail("invalid_value")
    if action == "checked" and type(op["expected"]) is not bool:
        fail("invalid_value")
    if action == "optionsEqualCatalog" and target["name"] != CATALOG_FIELD:
        fail("invalid_target")


def check_users(users):
    if type(users) is not list or len(users) != 1:
        fail("invalid_users")
    for user in users:
        if (type(user) is not dict or len(user) != 2
                or type(user.get("login")) is not str or not LOGIN.fullmatch(user["login"])
                or type(user.get("password")) is not str or not PASSWORD.fullmatch(user["password"])):
            fail("invalid_users")


def validate_message(message):
    try:
        if type(message) is not dict:
            fail("invalid_message")
        kind = message.get("type")
        if kind == "start":
            fields(message, ("type", "users"))
            check_users(message["users"])
        elif kind == "operation":
            fields(message, ("type", "id", "op"))
            number = message["id"]
            if type(number) is bool or not is_integer(number) or not 1 <= number <= LIMITS["operations"]:
                fail("invalid_value")
            check_operation(message["op"])
        elif kind == "close":
            fields(message, ("type",))
        else:
            fail("unknown_type")
    except Invalid as error:
        return error.reason
    return None


def check_value(value):
    if value is None or type(value) is bool:
        return
    if type(value) is str:
        if not is_text(value, 0, LIMITS["text"]):
            fail("invalid_result")
        return
    if type(value) is not list or len(value) > LIMITS["options"]:
        fail("invalid_result")
    for item in value:
        if not is_text(item, 0, LIMITS["text"]):
            fail("invalid_result")


def check_element(element):
    if type(element) is not dict:
        fail("invalid_result")
    fields(element, ("role", "name", "scope", "flags"))
    if type(element["role"]) is not str or not ROLE.fullmatch(element["role"]):
        fail("invalid_result")
    if not is_text(element["name"], 0, LIMITS["text"]):
        fail("invalid_result")
    scope = element["scope"]
    if type(scope) is not list or len(scope) > LIMITS["elementScope"]:
        fail("invalid_result")
    for level in scope:
        if type(level) is not dict:
            fail("invalid_result")
        fields(level, ("role", "name"))
        if level["role"] not in SCOPE_ROLES or not is_text(level["name"], 0, LIMITS["text"]):
            fail("invalid_result")
    flags = element["flags"]
    if type(flags) is not list or len(set(map(str, flags))) != len(flags):
        fail("invalid_result")
    for flag in flags:
        if flag not in FLAGS:
            fail("invalid_result")


def check_elements(items, limit):
    if type(items) is not list or len(items) > limit:
        fail("invalid_result")
    for element in items:
        check_element(element)


def check_page(page):
    if page is None:
        return
    if type(page) is not dict:
        fail("invalid_result")
    fields(page, ("session", "catalog", "conversations"))
    for key in ("session", "catalog"):
        if page[key] is not None and type(page[key]) is not bool:
            fail("invalid_result")
    if page["conversations"] is not None and page["conversations"] not in CONVERSATIONS:
        fail("invalid_result")


def counter(value, low, high=None):
    return type(value) is not bool and is_integer(value) and value >= low and (high is None or value <= high)


def validate_result(message):
    try:
        if type(message) is not dict:
            fail("invalid_result")
        kind = message.get("type")
        if kind == "ready":
            fields(message, ("type", "chromium"))
            if not is_text(message["chromium"], 1, 50):
                fail("invalid_result")
        elif kind == "error":
            fields(message, ("type", "reason"))
            if type(message["reason"]) is not str or not REASON.fullmatch(message["reason"]):
                fail("invalid_result")
        elif kind == "result":
            fields(message, ("type", "id", "status", "reason", "expected", "observed", "truncated", "enabled",
                             "candidates", "elements", "page", "denied"))
            if not counter(message["id"], 1, LIMITS["operations"]):
                fail("invalid_result")
            if message["status"] not in STATUSES:
                fail("invalid_result")
            reason = message["reason"]
            if message["status"] in ("ok", "mismatch"):
                if reason is not None:
                    fail("invalid_result")
            elif type(reason) is not str or not REASON.fullmatch(reason):
                fail("invalid_result")
            check_value(message["expected"])
            check_value(message["observed"])
            if type(message["truncated"]) is not bool:
                fail("invalid_result")
            if message["enabled"] is not None and type(message["enabled"]) is not bool:
                fail("invalid_result")
            check_elements(message["candidates"], LIMITS["candidates"])
            check_elements(message["elements"], LIMITS["elements"])
            check_page(message["page"])
            if not counter(message["denied"], 0):
                fail("invalid_result")
        else:
            fail("invalid_result")
    except Invalid:
        return "invalid_result"
    return None


def reject_constant(name):
    raise ValueError(name)


def parse_line(line, limit):
    if isinstance(line, str):
        try:
            line = line.encode("utf-8")
        except UnicodeEncodeError:
            return None, "invalid_message"
    if len(line) > limit:
        return None, "too_large"
    try:
        return json.loads(line.decode("utf-8"), parse_constant=reject_constant), None
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "invalid_message"


def encode(message):
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
