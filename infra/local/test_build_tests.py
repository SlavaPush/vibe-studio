import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMAGE = "sha256:" + "e" * 64
BASE = ["tests/smoke.spec.ts", "tests/login.users.ts"]
PERMANENT = [
    "tests/auth-session.users.ts", "tests/conversation-isolation.users.ts",
    "tests/model-catalog.users.ts", "tests/model-session-boundary.users.ts",
]
RESEARCH = ["research/protocol.mjs", "research/explore.mjs"]
ENV = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "QA", "GIT_AUTHOR_EMAIL": "qa@example.invalid",
    "GIT_COMMITTER_NAME": "QA", "GIT_COMMITTER_EMAIL": "qa@example.invalid",
}
DOCKER = f"""#!/bin/sh
if [ "$1" = build ]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = --iidfile ]; then printf '%s' {IMAGE} > "$2"; fi
    shift
  done
  exit 0
fi
echo {IMAGE}
"""


class BuildTests(unittest.TestCase):
    def build(self, files):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "vibe-studio" / "infra" / "local"
            local.mkdir(parents=True)
            shutil.copy(HERE / "build-tests.sh", local)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "docker").write_text(DOCKER)
            (bin_dir / "docker").chmod(0o755)
            repo = root / "vibe-chat-e2e"
            for name in files:
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(f"test('{name}')\n")
            env = {**os.environ, **ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
            for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "Тесты"]):
                subprocess.run(["git", *command], cwd=repo, env=env, check=True)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            done = subprocess.run(["bash", local / "build-tests.sh", sha], env=env, capture_output=True, text=True)
            record = local / "images" / sha
            lines = record.read_text().splitlines() if record.exists() else None
            agent = local / "images" / f"{sha}.agent"
            self.agent = agent.read_text().strip() if agent.exists() else None
            digests = {name: hashlib.sha256(f"test('{name}')\n".encode()).hexdigest() for name in files}
            return done.returncode, lines, digests

    def test_historical_composition(self):
        code, lines, digests = self.build(BASE)
        self.assertEqual(code, 0)
        self.assertEqual(lines, [IMAGE] + [f"{digests[name]}  {name}" for name in BASE])

    def test_full_composition(self):
        code, lines, digests = self.build(BASE + PERMANENT)
        self.assertEqual(code, 0)
        self.assertEqual(lines, [IMAGE] + [f"{digests[name]}  {name}" for name in BASE + PERMANENT])

    def test_research_program(self):
        code, lines, digests = self.build(BASE + PERMANENT + RESEARCH)
        self.assertEqual(code, 0)
        self.assertEqual(lines, [IMAGE] + [f"{digests[name]}  {name}" for name in BASE + PERMANENT + RESEARCH])

    def test_agent_image(self):
        self.assertEqual(self.build(BASE + PERMANENT)[0], 0)
        self.assertIsNone(self.agent)
        code, lines, digests = self.build(BASE + PERMANENT + ["agent/Dockerfile"])
        self.assertEqual((code, self.agent), (0, IMAGE))
        self.assertEqual(lines, [IMAGE] + [f"{digests[name]}  {name}" for name in BASE + PERMANENT])

    def test_partial_research_rejected(self):
        for present in RESEARCH:
            with self.subTest(present):
                code, lines, _ = self.build(BASE + PERMANENT + [present])
                self.assertNotEqual(code, 0)
                self.assertIsNone(lines)

    def test_partial_composition_rejected(self):
        for missing in PERMANENT:
            with self.subTest(missing):
                code, lines, _ = self.build(BASE + [name for name in PERMANENT if name != missing])
                self.assertNotEqual(code, 0)
                self.assertIsNone(lines)


if __name__ == "__main__":
    unittest.main()
