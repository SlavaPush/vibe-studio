import json
import os
import re
import subprocess
from pathlib import Path

CHAT = "vibe-chat-app"
TESTS = "vibe-chat-e2e"
SETTINGS = {CHAT: "VIBE_CHAT_APP_DIR", TESTS: "VIBE_CHAT_E2E_DIR"}
SOURCE = "QA_CHAT_SOURCE"
CATALOG = "specs/scenarios.json"
COVERAGE = "coverage-map.json"
PRODUCT = "specs/product.md"
FILE_LIMIT = 1024 * 1024
HISTORY_LIMIT = 200
GIT_TIMEOUT = 30

SHA = re.compile(r"[0-9a-f]{40}")
SCENARIO_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
AREA_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
TEST_FILE = re.compile(r"tests/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:spec|users)\.ts")
PATTERN = re.compile(r"[A-Za-z0-9_.*-]+(?:/[A-Za-z0-9_.*-]+)*")
RELEASE_REF = re.compile(r"rel_[A-Za-z0-9]{1,60}")
REGULAR = ("100644", "100755")
TRIGGERS = ("rules", "task", "separate_task")
SCENARIO_FIELDS = {
    "scenario_id", "title", "criterion", "required", "permanent", "trigger",
    "users", "areas", "preconditions", "test_file", "status",
}
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_PAGER": "cat",
    "LC_ALL": "C",
}
GIT_CONFIG = (
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=" + os.devnull,
    "-c", "log.showSignature=false",
    "-c", "core.quotePath=false",
)


class ChangesError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Repositories:
    def __init__(self, paths: dict, names=(CHAT, TESTS)):
        if not isinstance(paths, dict) or set(paths) != set(names):
            raise ChangesError("repository_not_registered", f"нужны ровно репозитории: {', '.join(names)}")
        self._paths = {}
        for name, value in paths.items():
            path = Path(value)
            if not path.is_absolute() or path.is_symlink() or not path.is_dir():
                raise ChangesError("repository_invalid", f"копия {name} должна быть каталогом с абсолютным путём")
            resolved = path.resolve()
            self._paths[name] = resolved
            top = self._git(name, "rev-parse", "--show-toplevel", ceiling=resolved.parent)
            if top.returncode != 0 or Path(top.stdout.decode().strip()).resolve() != resolved:
                raise ChangesError("repository_invalid", f"{name} не является корнем рабочей копии Git")

    @classmethod
    def from_environment(cls, environ=os.environ, names=(CHAT, TESTS)) -> "Repositories":
        root = Path(__file__).resolve().parents[3].parent
        return cls({name: environ.get(SETTINGS[name]) or str(root / name) for name in names}, names)

    def _git(self, name, *args, stdin: bytes = b"", ceiling: Path | None = None) -> subprocess.CompletedProcess:
        path = self._paths.get(name) if isinstance(name, str) else None
        if path is None:
            raise ChangesError("repository_not_registered", "репозиторий не зарегистрирован")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **GIT_ENV}
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling or path.parent)
        try:
            return subprocess.run(
                ["git", "-C", str(path), "-c", f"safe.directory={path}", *GIT_CONFIG, *args],
                input=stdin, capture_output=True, env=env, timeout=GIT_TIMEOUT, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ChangesError("git_failed", f"Git недоступен: {type(error).__name__}") from error

    def object_types(self, name: str, shas: list[str]) -> dict[str, str | None]:
        result = self._git(name, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                           stdin="".join(f"{sha}\n" for sha in shas).encode())
        lines = result.stdout.decode(errors="replace").splitlines()
        if result.returncode != 0 or len(lines) != len(shas):
            raise ChangesError("git_failed", "не удалось проверить объекты Git")
        types = {}
        for sha, line in zip(shas, lines):
            found, _, kind = line.partition(" ")
            types[sha] = kind if found == sha and kind != "missing" else None
        return types

    def fetch(self, name: str, source: Path, sha: str) -> bool:
        result = self._git(
            name, "-c", "protocol.allow=never", "-c", "protocol.file.allow=always", "fetch", "--quiet", "--no-tags",
            "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc", "--", str(source), sha,
        )
        return result.returncode == 0

    def is_shallow(self, name: str) -> bool:
        result = self._git(name, "rev-parse", "--is-shallow-repository")
        if result.returncode != 0:
            raise ChangesError("git_failed", "не удалось проверить историю копии")
        return result.stdout.strip() != b"false"

    def is_ancestor(self, name: str, base: str, commit: str) -> bool | None:
        code = self._git(name, "merge-base", "--is-ancestor", base, commit).returncode
        return {0: True, 1: False}.get(code)

    def changed_paths(self, name: str, base: str, commit: str) -> list[str] | None:
        result = self._git(name, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", "--name-only", base, commit)
        if result.returncode != 0:
            return None
        try:
            return sorted(path.decode() for path in result.stdout.split(b"\0") if path)
        except UnicodeDecodeError:
            return None

    def history(self, name: str, base: str, commit: str) -> dict | None:
        result = self._git(
            name, "log", "-z", "--no-decorate", "--no-color", "--encoding=UTF-8",
            "--format=%H%n%P%n%s", f"--max-count={HISTORY_LIMIT + 1}", f"{base}..{commit}",
        )
        if result.returncode != 0:
            return None
        commits = []
        for record in result.stdout.decode(errors="replace").split("\0"):
            if not record:
                continue
            sha, parents, subject = (record.split("\n", 2) + ["", ""])[:3]
            commits.append({"sha": sha, "parents": parents.split(), "subject": subject})
        return {"commits": commits[:HISTORY_LIMIT], "truncated": len(commits) > HISTORY_LIMIT}

    def tree(self, name: str, commit: str) -> dict[str, tuple[str, str, str, str]]:
        result = self._git(name, "ls-tree", "-r", "-l", "-z", "--full-tree", commit)
        if result.returncode != 0:
            raise ChangesError("git_failed", "не удалось прочитать дерево commit")
        entries = {}
        for record in result.stdout.split(b"\0"):
            if not record:
                continue
            meta, _, path = record.partition(b"\t")
            mode, kind, oid, size = meta.decode().split()
            entries[path.decode(errors="surrogateescape")] = (mode, kind, oid, size)
        return entries

    def blob(self, name: str, entries: dict, path: str) -> bytes:
        entry = entries.get(path)
        if entry is None:
            raise ChangesError("catalog_missing", f"в репозитории тестов нет {path}")
        mode, kind, oid, size = entry
        if mode not in REGULAR or kind != "blob":
            raise ChangesError("catalog_invalid", f"{path} должен быть обычным файлом, а не ссылкой")
        if int(size) > FILE_LIMIT:
            raise ChangesError("catalog_invalid", f"{path} больше {FILE_LIMIT} байт")
        result = self._git(name, "cat-file", "blob", oid)
        if result.returncode != 0:
            raise ChangesError("git_failed", f"не удалось прочитать {path}")
        return result.stdout


def _strict_object(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("повтор поля")
    return dict(pairs)


def _reject_constant(value):
    raise ValueError(f"недопустимое значение {value}")


def _load_json(data: bytes, path: str):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ChangesError("catalog_invalid", f"{path}: неверный JSON") from error


def _text(value) -> bool:
    return isinstance(value, str) and value.strip() != "" and "\0" not in value


def _texts(value) -> bool:
    return isinstance(value, list) and len(value) > 0 and all(_text(item) for item in value)


def parse_coverage(data: bytes) -> dict:
    document = _load_json(data, COVERAGE)
    if not isinstance(document, dict) or set(document) != {"format", "repository", "areas"} \
            or document["format"] != 1 or type(document["format"]) is not int \
            or document["repository"] != CHAT or not isinstance(document["areas"], list) or not document["areas"]:
        raise ChangesError("catalog_invalid", f"{COVERAGE}: неверная структура")
    seen = set()
    for area in document["areas"]:
        fields = {"id", "title", "effect", "paths"} | ({"scenarios"} if isinstance(area, dict) and area.get("effect") == "scenarios" else set())
        if not isinstance(area, dict) or set(area) != fields or area["effect"] not in ("permanent", "scenarios") \
                or not isinstance(area["id"], str) or not AREA_ID.fullmatch(area["id"]) or not _text(area["title"]) \
                or not _texts(area["paths"]) or not all(_pattern(path) for path in area["paths"]):
            raise ChangesError("catalog_invalid", f"{COVERAGE}: неверная область")
        if area["id"] in seen:
            raise ChangesError("catalog_duplicate", f"{COVERAGE}: повтор области {area['id']}")
        seen.add(area["id"])
        if "scenarios" in area:
            scenarios = area["scenarios"]
            if not isinstance(scenarios, list) or not all(isinstance(item, str) for item in scenarios) \
                    or len(set(scenarios)) != len(scenarios):
                raise ChangesError("catalog_invalid", f"{COVERAGE}: неверный список сценариев области {area['id']}")
    return document


def _pattern(path) -> bool:
    return isinstance(path, str) and PATTERN.fullmatch(path) is not None and ".." not in path.split("/")


def parse_catalog(data: bytes, coverage: dict) -> list[dict]:
    document = _load_json(data, CATALOG)
    if not isinstance(document, dict) or set(document) != {"format", "scenarios"} \
            or document["format"] != 1 or type(document["format"]) is not int \
            or not isinstance(document["scenarios"], list) or not document["scenarios"]:
        raise ChangesError("catalog_invalid", f"{CATALOG}: неверная структура")
    areas = {area["id"]: area for area in coverage["areas"]}
    scenarios, seen = [], set()
    for item in document["scenarios"]:
        if not isinstance(item, dict) or set(item) != SCENARIO_FIELDS or not _valid_scenario(item, areas):
            raise ChangesError("catalog_invalid", f"{CATALOG}: неверная запись сценария")
        if item["scenario_id"] in seen:
            raise ChangesError("catalog_duplicate", f"{CATALOG}: повтор сценария {item['scenario_id']}")
        seen.add(item["scenario_id"])
        scenarios.append(item)
    for area in areas.values():
        if area["effect"] == "scenarios":
            linked = {item["scenario_id"] for item in scenarios if area["id"] in item["areas"]}
            if set(area["scenarios"]) != linked:
                raise ChangesError("catalog_invalid", f"связь области {area['id']} с каталогом не совпадает")
    return scenarios


def _valid_scenario(item: dict, areas: dict) -> bool:
    test_file = item["test_file"]
    return (
        isinstance(item["scenario_id"], str) and SCENARIO_ID.fullmatch(item["scenario_id"]) is not None
        and _text(item["title"]) and _text(item["criterion"])
        and type(item["required"]) is bool and type(item["permanent"]) is bool
        and item["trigger"] in TRIGGERS
        and not (item["trigger"] == "separate_task" and (item["required"] or item["permanent"]))
        and type(item["users"]) is int and item["users"] in (1, 2)
        and isinstance(item["areas"], list) and len(set(item["areas"])) == len(item["areas"])
        and all(isinstance(area, str) and areas.get(area, {}).get("effect") == "scenarios" for area in item["areas"])
        and _texts(item["preconditions"])
        and (test_file is None or isinstance(test_file, str) and TEST_FILE.fullmatch(test_file) is not None)
        and item["status"] == ("no_test" if test_file is None else "automated")
    )


def _full_sha(value, label: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ChangesError("invalid_sha", f"{label}: нужен полный SHA из 40 символов [0-9a-f]")
    return value


def _validate_target(target) -> dict:
    if not isinstance(target, dict) or set(target) != {"environment", "version_no", "commit_sha", "base_sha", "release_ref"}:
        raise ChangesError("invalid_target", "неверные поля записи среды")
    if target["environment"] not in ("stage", "prod") or type(target["version_no"]) is not int or target["version_no"] < 1:
        raise ChangesError("invalid_target", "неверная запись среды")
    release_ref = target["release_ref"]
    if release_ref is not None and (not isinstance(release_ref, str) or not RELEASE_REF.fullmatch(release_ref)):
        raise ChangesError("invalid_target", "неверный release_ref")
    _full_sha(target["commit_sha"], "commit_sha")
    if target["base_sha"] is not None:
        _full_sha(target["base_sha"], "base_sha")
        if target["base_sha"] == target["commit_sha"]:
            raise ChangesError("invalid_target", "base_sha совпадает с commit_sha")
    return dict(target)


def _require_commit(kind: str | None, label: str) -> None:
    if kind is None:
        raise ChangesError("commit_missing", f"{label}: commit отсутствует в локальной копии")
    if kind != "commit":
        raise ChangesError("not_commit", f"{label}: объект не является commit")


def _diff(repositories: Repositories, commit: str, base: str | None) -> dict:
    unknown = {"diff_known": False, "paths": None, "history": None}
    if base is None:
        return unknown | {"diff_reason": "base_unknown"}
    base_type = repositories.object_types(CHAT, [base])[base]
    if base_type is None:
        return unknown | {"diff_reason": "base_missing"}
    if base_type != "commit":
        raise ChangesError("not_commit", "base_sha: объект не является commit")
    if repositories.is_shallow(CHAT):
        return unknown | {"diff_reason": "shallow"}
    ancestor = repositories.is_ancestor(CHAT, base, commit)
    if ancestor is None:
        return unknown | {"diff_reason": "diff_failed"}
    if not ancestor:
        return unknown | {"diff_reason": "base_not_ancestor"}
    paths = repositories.changed_paths(CHAT, base, commit)
    history = repositories.history(CHAT, base, commit)
    if paths is None or history is None:
        return unknown | {"diff_reason": "diff_failed"}
    return {"diff_known": True, "diff_reason": None, "paths": paths, "history": history}


def source_from_environment(environ=os.environ) -> Path | None:
    value = environ.get(SOURCE)
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ChangesError("repository_invalid", f"{SOURCE} должен указывать на каталог с абсолютным путём")
    return path.resolve()


def fetch_commit(repositories: Repositories, source: Path | None, sha: str) -> bool:
    _full_sha(sha, "commit_sha")
    if repositories.object_types(CHAT, [sha])[sha] is not None:
        return True
    if source is None or source == repositories._paths[CHAT]:
        return False
    repositories.fetch(CHAT, source, sha)
    return repositories.object_types(CHAT, [sha])[sha] is not None


def read_catalog(repositories: Repositories, test_sha: str) -> dict:
    _full_sha(test_sha, "test_sha")
    _require_commit(repositories.object_types(TESTS, [test_sha])[test_sha], "test_sha")
    entries = repositories.tree(TESTS, test_sha)
    coverage = parse_coverage(repositories.blob(TESTS, entries, COVERAGE))
    scenarios = parse_catalog(repositories.blob(TESTS, entries, CATALOG), coverage)
    try:
        product = repositories.blob(TESTS, entries, PRODUCT).decode("utf-8")
    except UnicodeDecodeError as error:
        raise ChangesError("catalog_invalid", f"{PRODUCT}: нужен UTF-8") from error
    tests = sorted(
        path for path, (mode, kind, _, _) in entries.items()
        if mode in REGULAR and kind == "blob" and TEST_FILE.fullmatch(path)
    )
    for scenario in scenarios:
        if scenario["test_file"] is None:
            scenario["test_state"] = "no_test"
        else:
            scenario["test_state"] = "present" if scenario["test_file"] in tests else "file_missing"
    return {
        "catalog": {"catalog_sha": test_sha, "path": CATALOG, "scenarios": scenarios},
        "coverage_map": coverage,
        "tests": tests,
        "product": product,
    }


def read_changes(target, test_sha, repositories: Repositories | None = None) -> dict:
    target = _validate_target(target)
    _full_sha(test_sha, "test_sha")
    repositories = repositories or Repositories.from_environment()
    commit = target["commit_sha"]
    _require_commit(repositories.object_types(CHAT, [commit])[commit], "commit_sha")
    return {"target": target, "test_sha": test_sha} | _diff(repositories, commit, target["base_sha"]) \
        | read_catalog(repositories, test_sha)
