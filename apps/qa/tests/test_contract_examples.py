import hashlib
import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CONTRACT = (ROOT / "apps/qa/contracts/api.md").read_text(encoding="utf-8")
ARCHITECTURE = (ROOT / "docs/qa-studio/ARCHITECTURE.md").read_text(encoding="utf-8")
RUNNER = (ROOT / "infra/local/README.md").read_text(encoding="utf-8")
EXAMPLE = re.compile(r"^<!-- example: (\S+) -->\n```json\n(.*?)^```$", re.M | re.S)


def rows(document, header):
    table = document.split(header, 1)[1].split("\n\n", 1)[0]
    return [line.strip("|").split("|") for line in table.splitlines()[2:]]


def values(cell):
    return set(re.findall(r"`(\w+)`", cell))


class ContractExamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.examples = {}
        for name, body in EXAMPLE.findall(CONTRACT):
            data = json.loads(body)
            items = data if name.endswith("[]") else [data]
            cls.examples.setdefault(name.removesuffix("[]"), []).extend(items)

    def test_markers(self):
        count = len(EXAMPLE.findall(CONTRACT))
        self.assertGreater(count, 0)
        self.assertEqual(count, CONTRACT.count("```json"))
        self.assertEqual(count, CONTRACT.count("<!-- example:"))

    def test_states(self):
        for model, title, heading in (
            ("Task", "задачи", "Задача"),
            ("Run", "запуска", "Запуск"),
            ("Publication", "публикации", "Публикация"),
        ):
            with self.subTest(model):
                reference = rows(ARCHITECTURE, "| Состояние " + title)
                section = CONTRACT.split(f"### {heading}\n", 1)[1]
                transitions = rows(section, "| Из состояния |")
                expected = set().union(*(values(row[0]) for row in reference))
                self.assertEqual(expected, set().union(*(values(row[2]) for row in transitions)))
                self.assertTrue(set().union(*(values(row[0]) for row in transitions)) <= expected)
                self.assertTrue({item["status"] for item in self.examples[model]} <= expected)
                for state, _, *targets in reference:
                    if targets:
                        actual = set().union(*(values(row[2]) for row in transitions if state.strip() in row[0]))
                        self.assertEqual(actual, values(targets[0]))

    def test_attempts(self):
        pairs = rows(CONTRACT, "| `status` | `result` |")
        allowed = {
            (status.strip(" `"), None if result.strip() == "`null`" else result.strip(" `"))
            for status, result, _ in pairs
        }
        outcomes = rows(RUNNER, "| Итог | Когда |")
        self.assertEqual({b for a, b in allowed if a == "finished"}, {row[0].strip(" `") for row in outcomes})
        attempts = self.examples["Attempt"] + [a for report in self.examples["Report"] for a in report["attempts"]]
        self.assertEqual({(a["status"], a["result"]) for a in attempts}, allowed)

    def test_overview_before_measurement(self):
        offline, = [item for item in self.examples["Overview"] if item["runner"] == "offline"]
        self.assertEqual(offline["last_event_id"], 0)
        by_name = {env["environment"]: env for env in offline["environments"]}
        self.assertEqual(by_name["stage"]["status"], "unavailable")
        self.assertIsNotNone(by_name["stage"]["target"])
        self.assertEqual(by_name["demo-a"]["status"], "unregistered")
        self.assertIsNone(by_name["demo-a"]["target"])
        for env in by_name.values():
            for field in ("commit", "instance", "checked_at"):
                self.assertIsNone(env[field])
        self.assertEqual(offline["saved"], [])
        self.assertIsNone(offline["limits"])

    def test_overview_queue_and_cursor(self):
        for overview in self.examples["Overview"]:
            self.assertIs(type(overview["last_event_id"]), int)
            self.assertGreaterEqual(overview["last_event_id"], 0)
            for item in overview["queue"]:
                if item["kind"] == "run":
                    self.assertGreater(overview["last_event_id"], 0)
                    self.assertRegex(item["object_id"], r"^run_[A-Za-z0-9_-]{1,64}$")

    def test_error_table(self):
        errors = rows(CONTRACT, "| HTTP | `code` |")
        retry = {code.strip(" `"): flag.strip(" `") == "true" for _, code, flag, _ in errors}
        self.assertEqual(len(errors), len(retry))
        for error in self.examples["ApiError"]:
            self.assertEqual(retry[error["code"]], error["retryable"])
        self.assertTrue(retry["access_unavailable"])
        self.assertTrue(retry["internal_error"])
        self.assertFalse(retry["forbidden_origin"])

    def test_conclusions(self):
        priority = [row[0].strip(" `") for row in rows(ARCHITECTURE, "| Итог | Условие |")]
        self.assertEqual([row[0].strip(" `") for row in rows(CONTRACT, "| `conclusion` | Условие |")], priority)
        for run in self.examples["Run"]:
            if run["status"] == "finished":
                self.assertIn(run["conclusion"], priority)
            else:
                self.assertIsNone(run["conclusion"])

    def test_stream(self):
        types = {row[0].strip(" `") for row in rows(CONTRACT, "| `type` | Объект |")}
        self.assertEqual({event["type"] for event in self.examples["Event"]}, types)
        section = CONTRACT.split("### Отмена и восстановление потока", 1)[1]
        events = next(json.loads(body) for name, body in EXAMPLE.findall(section) if name == "Event[]")
        for previous, current in zip(events, events[1:]):
            self.assertGreater(current["event_id"], previous["event_id"])
            self.assertEqual(current["seq"], previous["seq"] + 1)
        cursor = int(re.search(r"^Last-Event-ID: (\d+)$", CONTRACT, re.M)[1])
        first = next(event for event in events if event["event_id"] > cursor)
        self.assertEqual(json.loads(re.search(r"^data: (.+)$", CONTRACT, re.M)[1]), first)

    def test_publication(self):
        preview = self.examples["Preview"][0]
        diff = preview["diff"]
        content = "".join(line[1:] for line in diff.split("@@\n", 1)[1].splitlines(keepends=True))
        self.assertEqual(hashlib.sha256(content.encode()).hexdigest(), preview["file_sha256"])
        self.assertEqual(hashlib.sha256(diff.encode()).hexdigest(), preview["diff_sha256"])
        self.assertEqual(self.examples["Test"][0]["file_sha256"], preview["file_sha256"])
        for item in self.examples["Publication"]:
            self.assertEqual(item["preview"], preview)
        for field in ("file_sha256", "diff_sha256", "base_sha"):
            self.assertEqual(self.examples["ConfirmPublication"][0][field], preview[field])


if __name__ == "__main__":
    unittest.main()
