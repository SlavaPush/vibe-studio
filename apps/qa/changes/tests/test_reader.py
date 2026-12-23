import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.qa.changes import reader
from apps.qa.changes.reader import CHAT, TESTS, ChangesError, Repositories, read_catalog, read_changes

ROOT = Path(__file__).resolve().parents[4]
ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA",
    "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA",
    "GIT_COMMITTER_EMAIL": "qa@example.invalid",
    "LC_ALL": "C",
}

COVERAGE = {
    "format": 1,
    "repository": "vibe-chat-app",
    "areas": [
        {"id": "shared", "title": "Общее состояние", "effect": "permanent", "paths": ["app/store.ts"]},
        {"id": "models", "title": "Модели", "effect": "scenarios", "scenarios": ["alpha", "beta"], "paths": ["app/models/*"]},
        {"id": "docs", "title": "Документация", "effect": "scenarios", "scenarios": [], "paths": ["README.md"]},
    ],
}


def scenario(scenario_id, test_file=None, **changes):
    return {
        "scenario_id": scenario_id,
        "title": "Название",
        "criterion": "Критерий",
        "required": True,
        "permanent": True,
        "trigger": "rules",
        "users": 1,
        "areas": ["models"],
        "preconditions": ["Тестовый пользователь"],
        "test_file": test_file,
        "status": "no_test" if test_file is None else "automated",
    } | changes


def catalog(*scenarios):
    return json.dumps({"format": 1, "scenarios": list(scenarios)}, ensure_ascii=False).encode()


def git(path, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], env=ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit_files(path: Path, files: dict, message: str) -> str:
    for name, content in files.items():
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.is_symlink() or file.exists():
            file.unlink()
        if isinstance(content, tuple):
            file.symlink_to(content[1])
        else:
            file.write_bytes(content)
    git(path, "add", "-A")
    git(path, "commit", "-q", "--allow-empty", "-m", message)
    return git(path, "rev-parse", "HEAD")


def init(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    return path


def snapshot(path: Path) -> dict:
    return {
        str(item.relative_to(path)): item.lstat().st_mtime_ns
        for item in sorted(path.rglob("*"))
    }


class Fixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        base = Path(self.directory.name).resolve()
        self.chat = init(base / CHAT)
        self.root = commit_files(self.chat, {"README.md": b"chat\n"}, "Первый commit")
        self.base = commit_files(self.chat, {"app/store.ts": b"export {}\n"}, "Хранилище")
        self.commit = commit_files(self.chat, {
            "app/models/list.ts": b"export const list = []\n",
            "README.md": b"chat 2\n",
        }, "Список моделей")
        self.tests = init(base / TESTS)
        self.test_sha = self.commit_tests(catalog(
            scenario("alpha", "tests/alpha.spec.ts"),
            scenario("beta", "tests/beta.users.ts"),
            scenario("gamma", areas=[], permanent=False, required=False, trigger="separate_task"),
        ), {"tests/alpha.spec.ts": b"test\n", "tests/fixtures.ts": b"fixture\n"})
        self.repositories = Repositories({CHAT: str(self.chat), TESTS: str(self.tests)})

    def commit_tests(self, catalog_bytes, extra=None, coverage=COVERAGE) -> str:
        files = {
            "specs/scenarios.json": catalog_bytes,
            "coverage-map.json": json.dumps(coverage, ensure_ascii=False).encode(),
            "specs/product.md": "# Описание\n".encode(),
        } | (extra or {})
        return commit_files(self.tests, files, "Каталог")

    def target(self, **changes):
        return {
            "environment": "prod", "version_no": 1, "commit_sha": self.commit,
            "base_sha": self.base, "release_ref": None,
        } | changes

    def read(self, **changes):
        return read_changes(self.target(**changes), self.test_sha, self.repositories)

    def assert_error(self, code, call, *args, **kwargs):
        with self.assertRaises(ChangesError) as context:
            call(*args, **kwargs)
        self.assertEqual(context.exception.code, code)


class Changes(Fixture):
    def test_target_without_factory_task(self):
        result = self.read()
        self.assertTrue(result["diff_known"])
        self.assertIsNone(result["diff_reason"])
        self.assertEqual(result["paths"], ["README.md", "app/models/list.ts"])
        self.assertEqual([item["sha"] for item in result["history"]["commits"]], [self.commit])
        self.assertEqual(result["history"]["commits"][0]["subject"], "Список моделей")
        self.assertEqual(result["history"]["commits"][0]["parents"], [self.base])
        self.assertFalse(result["history"]["truncated"])
        self.assertEqual(result["target"], self.target())
        self.assertEqual(result["catalog"]["catalog_sha"], self.test_sha)
        self.assertEqual([item["scenario_id"] for item in result["catalog"]["scenarios"]], ["alpha", "beta", "gamma"])
        self.assertEqual(result["tests"], ["tests/alpha.spec.ts"])
        self.assertEqual(result["product"], "# Описание\n")
        json.dumps(result)

    def test_factory_fields_are_rejected(self):
        for field in ("factory_task", "url", "path", "repository"):
            with self.subTest(field):
                self.assert_error("invalid_target", read_changes, self.target(**{field: "x"}), self.test_sha, self.repositories)

    def test_history_between_base_and_build(self):
        result = self.read(base_sha=self.root)
        self.assertEqual([item["sha"] for item in result["history"]["commits"]], [self.commit, self.base])
        self.assertEqual(result["paths"], ["README.md", "app/models/list.ts", "app/store.ts"])

    def test_history_limit(self):
        for number in range(3):
            commit_files(self.chat, {f"app/n{number}.ts": b"x\n"}, f"Шаг {number}")
        head = git(self.chat, "rev-parse", "HEAD")
        limit = reader.HISTORY_LIMIT
        reader.HISTORY_LIMIT = 2
        self.addCleanup(setattr, reader, "HISTORY_LIMIT", limit)
        result = self.read(commit_sha=head)
        self.assertEqual(len(result["history"]["commits"]), 2)
        self.assertTrue(result["history"]["truncated"])
        self.assertIn("app/n2.ts", result["paths"])

    def test_invalid_sha(self):
        tree = git(self.chat, "rev-parse", f"{self.commit}^{{tree}}")
        blob = git(self.tests, "rev-parse", f"{self.test_sha}:specs/scenarios.json")
        cases = {
            "invalid_sha": [
                {"commit_sha": self.commit[:7]}, {"commit_sha": self.commit.upper()}, {"commit_sha": "main"},
                {"commit_sha": "HEAD"}, {"commit_sha": "-" + self.commit[1:]}, {"commit_sha": self.commit + "\n"},
                {"commit_sha": None}, {"base_sha": self.base[:12]}, {"base_sha": "main"}, {"base_sha": 1},
            ],
            "commit_missing": [{"commit_sha": "0" * 40}],
            "not_commit": [{"commit_sha": tree}, {"base_sha": tree}],
        }
        for code, items in cases.items():
            for changes in items:
                with self.subTest(changes):
                    self.assert_error(code, self.read, **changes)
        for test_sha, code in (
            (self.test_sha[:7], "invalid_sha"), ("main", "invalid_sha"), ("--all", "invalid_sha"),
            ("1" * 40, "commit_missing"), (blob, "not_commit"),
        ):
            with self.subTest(test_sha):
                self.assert_error(code, read_changes, self.target(), test_sha, self.repositories)

    def test_invalid_target(self):
        for changes in (
            {"environment": "production"}, {"version_no": 0}, {"version_no": True}, {"release_ref": "x"},
            {"base_sha": None, "commit_sha": None}, {"base_sha": self.commit},
        ):
            with self.subTest(changes):
                with self.assertRaises(ChangesError):
                    self.read(**changes)
        self.assert_error("invalid_target", read_changes, [], self.test_sha, self.repositories)

    def assert_unknown(self, result, reason):
        self.assertFalse(result["diff_known"])
        self.assertEqual(result["diff_reason"], reason)
        self.assertIsNone(result["paths"])
        self.assertIsNone(result["history"])
        self.assertEqual(len(result["catalog"]["scenarios"]), 3)

    def test_unknown_base(self):
        self.assert_unknown(self.read(base_sha=None), "base_unknown")

    def test_base_outside_copy(self):
        self.assert_unknown(self.read(base_sha="f" * 40), "base_missing")

    def test_base_not_ancestor(self):
        git(self.chat, "switch", "-q", "-c", "side", self.root)
        side = commit_files(self.chat, {"app/side.ts": b"x\n"}, "Ветка")
        git(self.chat, "switch", "-q", "main")
        self.assert_unknown(self.read(base_sha=side), "base_not_ancestor")
        self.assert_unknown(self.read(base_sha=self.commit, commit_sha=self.base), "base_not_ancestor")

    def test_shallow_copy(self):
        shallow = Path(self.directory.name).resolve() / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "2", "--no-local", f"file://{self.chat}", str(shallow)],
            env=ENV, check=True, capture_output=True,
        )
        repositories = Repositories({CHAT: str(shallow), TESTS: str(self.tests)})
        result = read_changes(self.target(), self.test_sha, repositories)
        self.assert_unknown(result, "shallow")

    def test_diff_failure(self):
        original = Repositories.changed_paths
        Repositories.changed_paths = lambda *args: None
        self.addCleanup(setattr, Repositories, "changed_paths", original)
        self.assert_unknown(self.read(), "diff_failed")


class Catalog(Fixture):
    def test_test_states(self):
        self.test_sha = self.commit_tests(catalog(
            scenario("alpha", "tests/alpha.spec.ts"),
            scenario("beta", "tests/beta.users.ts"),
            scenario("gamma", "tests/gamma.spec.ts", areas=[]),
            scenario("delta", areas=[]),
        ), {"tests/gamma.spec.ts": ("link", "../../outside.spec.ts")})
        states = {item["scenario_id"]: item["test_state"] for item in read_catalog(self.repositories, self.test_sha)["catalog"]["scenarios"]}
        self.assertEqual(states, {"alpha": "present", "beta": "file_missing", "gamma": "file_missing", "delta": "no_test"})

    def test_broken_catalog(self):
        valid, beta = scenario("alpha"), scenario("beta")

        def broken(**changes):
            return catalog(valid | changes, beta)

        cases = {
            "catalog_invalid": [
                b"{", b"[]", "{\"format\": 1, \"scenarios\": []}".encode(),
                b'{"format": 1, "format": 1, "scenarios": []}',
                broken(extra=1), broken(status="automated"),
                broken(test_file="tests/alpha.spec.ts", status="no_test"),
                broken(test_file="../outside.spec.ts", status="automated"),
                broken(test_file="/etc/passwd.spec.ts", status="automated"),
                broken(test_file="tests/../x.spec.ts", status="automated"),
                broken(test_file="tests/alpha.ts", status="automated"),
                broken(users=3), broken(users=True), broken(required=1), broken(trigger="always"),
                broken(trigger="separate_task", required=False), broken(trigger="separate_task", permanent=False),
                broken(areas=["models", "shared"]), broken(areas=["models", "unknown"]),
                broken(areas=["models", "models"]), broken(preconditions=[]), broken(preconditions=[""]),
                broken(scenario_id="--help"), broken(criterion=" "), broken(title=None),
                catalog(valid, scenario("beta", areas=[])),
                b'{"format": 1, "scenarios": [{"scenario_id": NaN}]}', b"\xff",
            ],
            "catalog_duplicate": [catalog(valid, beta, valid | {"title": "Другое"})],
        }
        for code, items in cases.items():
            for data in items:
                with self.subTest(data[:80]):
                    sha = self.commit_tests(data)
                    self.assert_error(code, read_catalog, self.repositories, sha)

    def test_broken_coverage(self):
        broken = [
            COVERAGE | {"repository": "other"},
            COVERAGE | {"areas": COVERAGE["areas"] + [COVERAGE["areas"][0]]},
            COVERAGE | {"areas": [{"id": "x", "title": "X", "effect": "permanent", "paths": ["../a"]}]},
            COVERAGE | {"areas": [{"id": "x", "title": "X", "effect": "permanent", "paths": ["/a"]}]},
            COVERAGE | {"areas": [{"id": "x", "title": "X", "effect": "permanent", "scenarios": [], "paths": ["a"]}]},
            COVERAGE | {"areas": [{"id": "x", "title": "X", "effect": "scenarios", "paths": ["a"]}]},
            COVERAGE | {"format": True},
        ]
        for coverage in broken:
            with self.subTest(coverage):
                sha = self.commit_tests(catalog(scenario("alpha"), scenario("beta")), coverage=coverage)
                with self.assertRaises(ChangesError):
                    read_catalog(self.repositories, sha)

    def test_missing_and_linked_files(self):
        git(self.tests, "rm", "-q", "specs/scenarios.json")
        git(self.tests, "commit", "-q", "-m", "Без каталога")
        self.assert_error("catalog_missing", read_catalog, self.repositories, git(self.tests, "rev-parse", "HEAD"))
        outside = Path(self.directory.name).resolve() / "outside.json"
        outside.write_bytes(catalog(scenario("alpha"), scenario("beta")))
        sha = commit_files(self.tests, {"specs/scenarios.json": ("link", str(outside))}, "Ссылка")
        self.assert_error("catalog_invalid", read_catalog, self.repositories, sha)


class Registry(Fixture):
    def test_closed_list(self):
        other = init(Path(self.directory.name).resolve() / "other")
        commit_files(other, {"a": b"a\n"}, "Другой")
        for paths in (
            {CHAT: str(self.chat)},
            {CHAT: str(self.chat), TESTS: str(self.tests), "other": str(other)},
            {CHAT: str(self.chat), str(other): str(self.tests)},
            {CHAT: "relative/path", TESTS: str(self.tests)},
            {CHAT: str(self.chat / "app"), TESTS: str(self.tests)},
            {CHAT: str(Path(self.directory.name) / "missing"), TESTS: str(self.tests)},
            {CHAT: str(Path(self.directory.name)), TESTS: str(self.tests)},
            [],
        ):
            with self.subTest(paths), self.assertRaises(ChangesError):
                Repositories(paths)
        for name in (str(other), "other", "-C", None, "../vibe-chat-app"):
            with self.subTest(name):
                self.assert_error("repository_not_registered", self.repositories.object_types, name, [self.commit])

    def test_symlinked_copy(self):
        link = Path(self.directory.name).resolve() / "link"
        link.symlink_to(self.chat)
        self.assert_error("repository_invalid", Repositories, {CHAT: str(link), TESTS: str(self.tests)})

    def test_environment_settings(self):
        repositories = Repositories.from_environment({"VIBE_CHAT_APP_DIR": str(self.chat), "VIBE_CHAT_E2E_DIR": str(self.tests)})
        self.assertEqual(read_changes(self.target(), self.test_sha, repositories)["paths"], ["README.md", "app/models/list.ts"])

    def test_tests_copy_only(self):
        settings = {"VIBE_CHAT_APP_DIR": str(self.chat / "missing"), "VIBE_CHAT_E2E_DIR": str(self.tests)}
        self.assert_error("repository_invalid", Repositories.from_environment, settings)
        repositories = Repositories.from_environment(settings, (TESTS,))
        self.assertEqual(read_catalog(repositories, self.test_sha), read_catalog(self.repositories, self.test_sha))
        self.assert_error("repository_not_registered", repositories.object_types, CHAT, [self.commit])

    def test_copy_of_another_owner(self):
        environment = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
        refused = subprocess.run(["git", "-C", self.tests, "rev-parse", "HEAD"], env=ENV | environment, capture_output=True)
        self.assertIn(b"dubious ownership", refused.stderr)
        with patch.dict(reader.GIT_ENV, environment):
            repositories = Repositories({CHAT: str(self.chat), TESTS: str(self.tests)})
            self.assertEqual(read_catalog(repositories, self.test_sha), read_catalog(self.repositories, self.test_sha))

    def test_copies_are_unchanged(self):
        (self.chat / "untracked.txt").write_text("x")
        before = {
            path: (snapshot(path), git(path, "rev-parse", "HEAD"), git(path, "for-each-ref"), git(path, "status", "--porcelain"))
            for path in (self.chat, self.tests)
        }
        mtimes = {path: snapshot(path) for path in before}
        self.read()
        self.read(base_sha=None)
        self.read(base_sha="f" * 40)
        with self.assertRaises(ChangesError):
            self.read(commit_sha="0" * 40)
        for path in before:
            self.assertEqual(snapshot(path), mtimes[path])
            self.assertEqual(git(path, "rev-parse", "HEAD"), before[path][1])
            self.assertEqual(git(path, "for-each-ref"), before[path][2])
            self.assertEqual(git(path, "status", "--porcelain"), before[path][3])
        self.assertEqual(git(self.tests, "status", "--porcelain"), "")


def mvp_criteria() -> dict:
    text = (ROOT / "docs" / "qa-studio" / "MVP.md").read_text()
    section = text.split("## P0. Набор проверок", 1)[1].split("\n## ", 1)[0]
    return dict(re.findall(r"^\| `([a-z-]+)` \| (.+) \|$", section, re.MULTILINE))


HISTORICAL = "2c04549"
DESCRIPTIONS = ["specs/scenarios.json", "coverage-map.json", "specs/product.md"]
PERMANENT = {
    "auth-session": "tests/auth-session.users.ts",
    "conversation-isolation": "tests/conversation-isolation.users.ts",
    "model-catalog": "tests/model-catalog.users.ts",
    "model-session-boundary": "tests/model-session-boundary.users.ts",
}


class RealCatalog(unittest.TestCase):
    def source(self) -> Path:
        source = Path(os.environ.get("VIBE_CHAT_E2E_DIR") or ROOT.parent / TESTS)
        if not all((source / name).is_file() for name in DESCRIPTIONS):
            self.skipTest(f"в {source} нет каталога, задайте VIBE_CHAT_E2E_DIR")
        return source

    def read(self, files: dict) -> list[dict]:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            chat = init(base / CHAT)
            commit_files(chat, {"README.md": b"x\n"}, "Чат")
            tests = init(base / TESTS)
            sha = commit_files(tests, files, "Каталог")
            return read_catalog(Repositories({CHAT: str(chat), TESTS: str(tests)}), sha)["catalog"]["scenarios"]

    def assert_composition(self, scenarios: list[dict]):
        expected = mvp_criteria()
        self.assertEqual(len(expected), 6)
        self.assertEqual({item["scenario_id"]: item["criterion"] for item in scenarios}, expected)
        self.assertEqual([item["scenario_id"] for item in scenarios], list(expected))
        self.assertEqual(
            {item["scenario_id"] for item in scenarios if item["permanent"]},
            {"auth-session", "conversation-isolation", "model-catalog", "model-session-boundary"},
        )
        self.assertEqual({item["scenario_id"]: item["trigger"] for item in scenarios if not item["permanent"]},
                         {"model-reload": "task", "chat-reply": "separate_task"})

    def test_e2e_catalog(self):
        source = self.source()
        catalog_data = json.loads((source / "specs/scenarios.json").read_bytes())
        names = DESCRIPTIONS + [item["test_file"] for item in catalog_data["scenarios"] if item["test_file"]]
        scenarios = self.read({name: (source / name).read_bytes() for name in names})
        self.assert_composition(scenarios)
        self.assertEqual({item["scenario_id"]: item["test_file"] for item in scenarios if item["test_file"]}, PERMANENT)
        self.assertEqual({item["scenario_id"]: item["test_state"] for item in scenarios},
                         dict.fromkeys(PERMANENT, "present") | {"model-reload": "no_test", "chat-reply": "no_test"})
        self.assertEqual({item["scenario_id"] for item in scenarios if item["status"] == "automated"}, set(PERMANENT))

        missing = self.read({name: (source / name).read_bytes() for name in DESCRIPTIONS})
        self.assertEqual({item["scenario_id"]: item["test_state"] for item in missing},
                         dict.fromkeys(PERMANENT, "file_missing") | {"model-reload": "no_test", "chat-reply": "no_test"})

    def test_historical_catalog(self):
        source = self.source()
        files = {name: subprocess.run(
            ["git", "-C", str(source), "show", f"{HISTORICAL}:{name}"], env=ENV, check=True, capture_output=True,
        ).stdout for name in DESCRIPTIONS}
        scenarios = self.read(files)
        self.assert_composition(scenarios)
        self.assertEqual({item["test_state"] for item in scenarios}, {"no_test"})
        self.assertEqual({item["test_file"] for item in scenarios}, {None})


if __name__ == "__main__":
    unittest.main()
