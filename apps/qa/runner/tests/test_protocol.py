import copy
import json
import os
import unittest
from pathlib import Path

from apps.qa.runner import protocol

ROOT = Path(__file__).resolve().parents[4]
E2E = Path(os.environ.get("VIBE_CHAT_E2E_DIR", ROOT.parent / "vibe-chat-e2e"))
EXAMPLES = json.loads((E2E / "research" / "examples.json").read_text(encoding="utf-8"))
SOURCE = (E2E / "research" / "protocol.mjs").read_text(encoding="utf-8")


def expand(message, rule):
    if not rule:
        return message
    result = copy.deepcopy(message)
    node = result
    for key in rule["path"][:-1]:
        node = node[key]
    node[rule["path"][-1]] = rule["prefix"] + rule["repeat"] * rule["count"]
    return result


def input_reason(example):
    line = example["raw"] if "raw" in example else protocol.encode(expand(example["message"], example.get("expand")))
    value, error = protocol.parse_line(line, protocol.LIMITS["inputLine"])
    return error or protocol.validate_message(value)


class Protocol(unittest.TestCase):
    def test_input_examples(self):
        self.assertGreater(len(EXAMPLES["input"]), 50)
        for example in EXAMPLES["input"]:
            with self.subTest(example["name"]):
                self.assertEqual(input_reason(example), example["reason"])

    def test_output_examples(self):
        for example in EXAMPLES["output"]:
            with self.subTest(example["name"]):
                self.assertEqual(protocol.validate_result(example["message"]) is None, example["valid"])

    def test_same_constants(self):
        for name, value in protocol.LIMITS.items():
            self.assertIn(f"  {name}: {value},", SOURCE)
        for name, values in (("TARGET_ROLES", protocol.TARGET_ROLES), ("SCOPE_ROLES", protocol.SCOPE_ROLES),
                             ("FLAGS", protocol.FLAGS), ("STATUSES", protocol.STATUSES)):
            declared = SOURCE.split(f"export const {name} = Object.freeze([", 1)[1].split("])", 1)[0]
            self.assertEqual(tuple(item.strip().strip("'") for item in declared.split(",") if item.strip()), values)
        for action, (names, roles) in protocol.ACTIONS.items():
            line = next(line for line in SOURCE.splitlines() if line.strip().startswith(f"{action}: {{"))
            self.assertIn("fields: [" + ", ".join(f"'{name}'" for name in names) + "]", line)
            if roles == protocol.TARGET_ROLES:
                self.assertIn("roles: TARGET_ROLES", line)
            else:
                self.assertIn("roles: [" + ", ".join(f"'{role}'" for role in roles) + "]", line)

    def test_line_limits(self):
        self.assertEqual(protocol.parse_line(b"x" * (protocol.LIMITS["inputLine"] + 1), protocol.LIMITS["inputLine"]),
                         (None, "too_large"))
        self.assertEqual(protocol.parse_line(b"\xff", 10), (None, "invalid_message"))
        self.assertEqual(protocol.parse_line(b'{"a": Infinity}', 100), (None, "invalid_message"))
        self.assertEqual(protocol.parse_line(b"[" * 100000 + b"]" * 100000, 1000000), (None, "invalid_message"))


if __name__ == "__main__":
    unittest.main()
