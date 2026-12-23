import io
import json
import os
import re
import secrets
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from access import passwords
from apps.qa.runner import attempt, catalog, checks, registry, sandbox

ROOT = Path(__file__).resolve().parents[4]
SHA = "a" * 40
IMAGE = "sha256:" + "b" * 64
TARGET = {"environment": "stage", "version_no": 1, "commit_sha": SHA, "base_sha": None, "release_ref": None}
REQUEST = {"target": TARGET, "test_sha": SHA, "scenario_id": "smoke", "user_count": 0}


class Inputs(unittest.TestCase):
    def test_closed_request(self):
        for field in ("command", "image", "path", "url", "args", "playwright", "extra"):
            with self.subTest(field):
                with self.assertRaises(TypeError):
                    attempt.run_attempt(None, **(REQUEST | {field: "other"}))
                with self.assertRaises(checks.Blocked):
                    attempt.run_attempt(None, **(REQUEST | {"target": TARGET | {field: "other"}}))

    def test_invalid_values(self):
        for changes in (
            {"target": TARGET | {"environment": "qa"}}, {"target": TARGET | {"version_no": True}},
            {"target": TARGET | {"base_sha": "../"}}, {"target": TARGET | {"release_ref": "x"}},
            {"target": TARGET | {"commit_sha": None}}, {"target": {}},
            {"test_sha": "latest"}, {"test_sha": "../" + SHA}, {"scenario_id": "--help"},
            {"scenario_id": "tests/login.users.ts"}, {"scenario_id": "smoke; id"},
            {"user_count": False}, {"user_count": 1}, {"user_count": "0"},
            {"scenario_id": "login"}, {"scenario_id": "login", "user_count": 3},
            {"scenario_id": "auth-session"}, {"scenario_id": "auth-session", "user_count": 2},
            {"scenario_id": "model-catalog", "user_count": 2},
            {"scenario_id": "conversation-isolation", "user_count": 1},
            {"scenario_id": "model-session-boundary", "user_count": 1},
            {"scenario_id": "model-reload", "user_count": 1}, {"scenario_id": "chat-reply", "user_count": 1},
            {"scenario_id": "tests/auth-session.users.ts", "user_count": 1},
        ):
            with self.subTest(changes), self.assertRaises(checks.Blocked):
                attempt.run_attempt(None, **(REQUEST | changes))

    def test_unknown_image_or_moved_tag(self):
        with tempfile.TemporaryDirectory() as root, patch.object(catalog, "HERE", Path(root)), \
                patch.object(sandbox, "docker") as docker:
            with self.assertRaises(checks.Blocked):
                sandbox.find_image(SHA)
            docker.assert_not_called()
            images = Path(root) / "images"
            images.mkdir()
            (images / SHA).write_text(IMAGE + "".join(
                f"\n{'d' * 64}  {scenario.path}" for scenario in catalog.SCENARIOS.values()
            ))
            for image, sha, volumes in ((IMAGE, "b" * 40, {}), ("sha256:" + "c" * 64, SHA, {}),
                                        (IMAGE, SHA, {"/data": {}})):
                docker.return_value = json.dumps([{
                    "Id": image, "Config": {"Env": [f"TEST_SHA={sha}"], "Volumes": volumes},
                }])
                with self.assertRaises(checks.Blocked):
                    sandbox.find_image(SHA)

    def test_manifest_compositions(self):
        base = [catalog.SCENARIOS[key].path for key in catalog.BASE]
        full = [scenario.path for scenario in catalog.SCENARIOS.values()]
        extra = [path for path in full if path not in base]
        research = sorted(catalog.RESEARCH_FILES)
        generated = sorted(catalog.GENERATED_FILES)
        cases = (
            (base, True), (full, True), (list(reversed(full)), True),
            (full + research, True), (base + research, True), (research, False),
            (full + research + generated, True), (full + research + generated[:1], False), (generated, False),
            (full + research[:1], False), (full + research + ["research/other.mjs"], False),
            (base[:1], False), (base + extra[:1], False), (full[:-1], False), (full + full[:1], False),
            (base + ["tests/models-api.spec.ts"], False), (full + ["tests/other.users.ts"], False), ([], False),
        )
        with tempfile.TemporaryDirectory() as root, patch.object(catalog, "HERE", Path(root)):
            images = Path(root) / "images"
            images.mkdir()
            for paths, valid in cases:
                with self.subTest(paths=paths):
                    (images / SHA).write_text(IMAGE + "".join(f"\n{'d' * 64}  {path}" for path in paths))
                    if valid:
                        self.assertEqual(catalog.manifest(SHA), (IMAGE, dict.fromkeys(paths, "d" * 64)))
                    else:
                        with self.assertRaises(checks.Blocked):
                            catalog.manifest(SHA)
            (images / SHA).write_text(IMAGE + "".join(f"\n{'D' * 64}  {path}" for path in full))
            with self.assertRaises(checks.Blocked):
                catalog.manifest(SHA)

    def test_scenarios_match_approved_catalog(self):
        source = Path(os.environ.get("VIBE_CHAT_E2E_DIR") or ROOT.parent / "vibe-chat-e2e") / "specs" / "scenarios.json"
        if not source.is_file():
            self.skipTest(f"нет {source}, задайте VIBE_CHAT_E2E_DIR")
        approved = {item["scenario_id"]: item for item in json.loads(source.read_bytes())["scenarios"]}
        automated = {key for key, item in approved.items() if item["status"] == "automated"}
        self.assertEqual(automated, set(catalog.SCENARIOS) - set(catalog.BASE))
        self.assertTrue(set(catalog.BASE).isdisjoint(approved))
        for key in automated:
            with self.subTest(key):
                item, scenario = approved[key], catalog.SCENARIOS[key]
                self.assertEqual((scenario.path, scenario.users, scenario.title, scenario.expected),
                                 (item["test_file"], (item["users"],), item["title"], item["criterion"]))
        for key in set(approved) - automated:
            self.assertEqual((approved[key]["test_file"], approved[key]["status"]), (None, "no_test"))

    def test_research_container(self):
        args = sandbox.research_args("rsh_id", IMAGE, sandbox.ENVIRONMENTS["prod"])
        for flag, expected in (
            ("--network", "qa-rsh_id"), ("--cap-drop", "ALL"), ("--user", "1001:1001"), ("--pull", "never"),
            ("--memory", "2g"), ("--pids-limit", "512"), ("--log-driver", "none"), ("--label", f"{sandbox.LABEL}=rsh_id"),
        ):
            self.assertEqual(args[args.index(flag) + 1], expected)
        self.assertTrue({"--read-only", "-i", "--init", "no-new-privileges"} <= set(args))
        self.assertFalse({"-t", "--tty", "--entrypoint", "-v", "-p", "--privileged", "--env-file"} & set(args))
        self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--mount"],
                         [f"type=bind,source={sandbox.ROOT_CA},target=/rootCA.pem,readonly"])
        self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--env"], [
            "HOME=/tmp", "TMPDIR=/tmp", "BASE_URL=https://prod.test", "PROXY_SERVER=http://proxy:3128",
            "NODE_EXTRA_CA_CERTS=/rootCA.pem",
        ])
        self.assertEqual(args[args.index(IMAGE) + 1:], ["research"])

    def test_container(self):
        for key, scenario in catalog.SCENARIOS.items():
            args = sandbox.test_args("id", IMAGE, sandbox.ENVIRONMENTS["stage"], scenario)
            for flag, expected in (
                ("--network", "qa-id"), ("--cap-drop", "ALL"), ("--user", "1001:1001"),
                ("--pull", "never"), ("--cpus", "2"), ("--memory", "2g"), ("--memory-swap", "2g"),
                ("--pids-limit", "512"), ("--log-driver", "none"), ("--label", f"{sandbox.LABEL}=id"),
                ("--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=512m"),
            ):
                self.assertEqual(args[args.index(flag) + 1], expected)
            self.assertTrue({"--read-only", "-i", "--init", "no-new-privileges",
                             f"seccomp={checks.HERE / 'seccomp.json'}"} <= set(args))
            self.assertFalse({"-t", "--tty", "--entrypoint", "-v", "--privileged", "--env-file"} & set(args))
            self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--mount"], [
                f"type=bind,source={sandbox.ROOT_CA},target=/rootCA.pem,readonly",
                "type=volume,source=qa-id,target=/e2e/results,volume-nocopy",
            ])
            self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--env"], [
                "HOME=/tmp", "TMPDIR=/tmp", "BASE_URL=https://stage.test", "PROXY_SERVER=http://proxy:3128",
                "NODE_EXTRA_CA_CERTS=/rootCA.pem",
            ])
            expected = [r"tests/smoke\.spec\.ts$"] if key == "smoke" else [
                "-c", "playwright.users.config.ts", re.escape(scenario.path) + "$",
            ]
            self.assertTrue(key == "smoke" or scenario.path.endswith(".users.ts"))
            self.assertEqual(args[args.index(IMAGE) + 1:], expected)

    def test_login_report_not_copied_with_credentials(self):
        for value in (passwords.generate_password(), "test-" + secrets.token_hex(8)):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w") as archive:
                entry = tarfile.TarInfo("report.json")
                entry.size = len(value)
                archive.addfile(entry, io.BytesIO(value.encode()))
            data.seek(0)
            with tempfile.TemporaryDirectory() as root:
                with self.assertRaises(checks.Blocked) as caught:
                    checks.unpack_results(data, Path(root), [{"value": value}])
                self.assertFalse(value in str(caught.exception))
                self.assertFalse(list(Path(root).iterdir()))

    def test_password_sent_only_via_stdin(self):
        value = passwords.generate_password()
        users = [{"login": "test-" + secrets.token_hex(8), "password": value}]
        with patch.object(sandbox.subprocess, "Popen") as launch, patch.object(sandbox, "docker") as docker:
            process = launch.return_value
            process.poll.return_value = 0
            process.stdout = None
            docker.return_value = json.dumps({"Error": "", "Status": "exited", "OOMKilled": False, "ExitCode": 0})
            sandbox.run_test("container", None, None, users)
            self.assertEqual(launch.call_args.args[0], ["docker", "start", "-ai", "container"])
            self.assertNotIn("env", launch.call_args.kwargs)
            self.assertTrue(json.loads(process.stdin.write.call_args.args[0]) == users)
            self.assertEqual(launch.call_args.kwargs["stdout"], sandbox.subprocess.DEVNULL)

    def test_verification_requires_runner(self):
        version = {"commit": SHA, "instance": "a"}
        report = {"versions": [version], "problems": [], "failures": []}
        self.assertEqual(checks.judge(SHA, [], [], report, 0)[0], "blocked")

    def test_registry_change_or_unknown_url(self):
        conn = Mock(autocommit=True)
        conn.cursor.return_value.execute.return_value.fetchone.return_value = ("qa_runner", "qa_runner")
        with tempfile.TemporaryDirectory() as root, patch.object(attempt, "ATTEMPTS", Path(root)), \
                patch.object(sandbox, "cleanup", return_value=[]), patch.object(attempt, "read_version") as read:
            for row, expected in (((TARGET | {"version_no": 2}, "https://stage.test"), "stale"),
                                  ((TARGET, "https://prod.test"), "blocked")):
                with patch.object(registry, "current", return_value=row):
                    self.assertEqual(attempt.run_attempt(conn, **REQUEST)[0]["result"], expected)
                read.assert_not_called()
