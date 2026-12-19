import hashlib
import re
import stat
import tempfile
import unittest
from pathlib import Path

from apps.qa.runner import attempt, catalog, checks, queue, registry, sandbox

SHA = "a" * 40
IMAGE = "sha256:" + "b" * 64
TARGET = {"environment": "stage", "version_no": 1, "commit_sha": SHA, "base_sha": None, "release_ref": None}
CONTENT = b"import { test } from './qa'\n"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
TASK = "tsk_" + "f" * 32
HASHES = dict.fromkeys([*catalog.GENERATED_FILES, "tests/smoke.spec.ts"], "d" * 64)


def check(scenario, selection="required", has_test=True):
    return {"scenario_id": scenario, "selection": selection, "has_test": has_test, "reason": "x"}


def run(selected, checks_, blocks, generated=True):
    return {"selected": selected, "checks": checks_, "blocks_if_missing": blocks,
            "generated_content": CONTENT if generated else None}


def lease(file_sha256=DIGEST):
    return registry.Lease("run_x", "att_" + "0" * 24, 1, None, file_sha256)


class Scenarios(unittest.TestCase):
    def test_generated_task_scenario_runs_without_catalog_test(self):
        item = run(TASK, [check("smoke"), check(TASK, has_test=False), check("auth-session"),
                          check("chat-reply", "excluded", False)], ["smoke", TASK, "auth-session"])
        self.assertEqual(queue.scenarios_for(item), (["smoke", TASK, "auth-session"], []))

    def test_same_name_catalog_scenario_uses_generated_file(self):
        item = run("model-catalog", [check("smoke"), check("model-catalog")], ["smoke", "model-catalog"])
        self.assertEqual(queue.scenarios_for(item), (["smoke", "model-catalog"], []))

    def test_missing_tests(self):
        base = [check("smoke"), check("model-reload", has_test=False)]
        self.assertEqual(queue.scenarios_for(run("model-reload", base, ["smoke", "model-reload"]))[0],
                         ["smoke", "model-reload"])
        self.assertEqual(queue.scenarios_for(run("model-reload", base, ["smoke"], generated=False)),
                         (None, ["model-reload"]))
        optional = run(TASK, [check("smoke"), check(TASK, has_test=False), check("model-reload", has_test=False)],
                       ["smoke", TASK])
        self.assertEqual(queue.scenarios_for(optional), (["smoke", TASK], ["model-reload"]))
        blocking = run(TASK, optional["checks"], ["smoke", TASK, "model-reload"])
        self.assertEqual(queue.scenarios_for(blocking), (None, ["model-reload"]))
        self.assertEqual(queue.scenarios_for(run(TASK, [check(TASK, has_test=False)], [TASK]))[0], None)
        self.assertEqual(queue.scenarios_for(run("unknown", [check("smoke"), check("unknown")], ["smoke"],
                                                 generated=False))[0], None)


class Generated(unittest.TestCase):
    def test_scenario_validation(self):
        good = {"path": f"tests/{TASK}.generated.users.ts", "content": CONTENT}
        attempt.validate(TARGET, TASK, 1, SHA, good)
        for scenario, generated, users in (
            (TASK, good, 2), (TASK, good, 0), ("../x", good, 1), (TASK, good | {"path": f"tests/{TASK}.users.ts"}, 1),
            (TASK, good | {"path": f"tests/../{TASK}.generated.users.ts"}, 1), (TASK, good | {"content": "text"}, 1),
            (TASK, good | {"content": b""}, 1), (TASK, good | {"extra": 1}, 1),
            (TASK, good | {"content": b"x" * 65537}, 1), ("model-catalog", good, 1),
        ):
            with self.subTest(scenario=scenario, generated=generated, users=users), self.assertRaises(checks.Blocked):
                attempt.validate(TARGET, scenario, users, SHA, generated)

    def test_prepare_checks_hash_and_fixture(self):
        good = {"path": f"tests/{TASK}.generated.users.ts", "content": CONTENT}
        for hashes, current in (({"tests/smoke.spec.ts": "d" * 64}, lease()), (HASHES, lease("e" * 64)),
                                (HASHES, None)):
            with self.subTest(current=current), tempfile.TemporaryDirectory() as root, \
                    self.assertRaises(checks.Blocked):
                attempt.prepare_generated(Path(root), good, hashes, current)
        with tempfile.TemporaryDirectory() as root:
            scenario, path, digest = attempt.prepare_generated(Path(root), good, HASHES, lease())
            self.assertEqual((scenario.path, scenario.users, digest), (good["path"], (1,), DIGEST))
            self.assertEqual(path.read_bytes(), CONTENT)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o444)

    def test_container_mounts_only_verified_file(self):
        scenario = attempt.generated_scenario(TASK, {"path": f"tests/{TASK}.generated.users.ts", "content": CONTENT})
        source = Path("/tmp/att/generated") / f"{TASK}.generated.users.ts"
        args = sandbox.test_args("id", IMAGE, sandbox.ENVIRONMENTS["stage"], scenario, source)
        mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
        self.assertEqual(mounts[-1], f"type=bind,source={source},target=/e2e/tests/{TASK}.generated.users.ts,readonly")
        self.assertEqual(args[args.index(IMAGE) + 1:], [
            "-c", "playwright.users.config.ts", re.escape(f"tests/{TASK}.generated.users.ts") + "$"])
        self.assertTrue({"--read-only", "--cap-drop"} <= set(args))
        canned = sandbox.test_args("id", IMAGE, sandbox.ENVIRONMENTS["stage"], catalog.SCENARIOS["model-catalog"])
        self.assertEqual(len([arg for arg in canned if arg == "--mount"]), 2)
        self.assertNotEqual(canned[-1], args[-1])


if __name__ == "__main__":
    unittest.main()
