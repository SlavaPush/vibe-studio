import base64
import hashlib
import hmac
import json
import os
import re
import unicodedata
import unittest
from pathlib import Path

ACCESS = Path(__file__).resolve().parents[1]
EXAMPLES = ACCESS / "contracts" / "password-examples.json"
CONTRACT = ACCESS / "contracts" / "access.md"
COPY = Path("apps/chat/contracts/password-examples.json")
DATA = json.loads(EXAMPLES.read_text(encoding="utf-8"))


def b64decode(text):
    return base64.b64decode(text + "=" * (-len(text) % 4))


def verify(password, stored):
    if not re.fullmatch(DATA["hash_pattern"], stored):
        return False
    params = DATA["scrypt"]
    salt, key = stored.split("$")[3:]
    actual = hashlib.scrypt(
        password.encode("utf-8"), salt=b64decode(salt), n=params["n"], r=params["r"], p=params["p"], dklen=params["dklen"]
    )
    return hmac.compare_digest(actual, b64decode(key))


class PasswordExamples(unittest.TestCase):
    def test_parameters(self):
        params = DATA["scrypt"]
        self.assertEqual(params["n"], 2 ** params["ln"])
        for example in DATA["verify"]:
            salt, key = example["hash"].split("$")[3:]
            self.assertEqual(len(b64decode(salt)), params["salt_bytes"])
            self.assertEqual(len(b64decode(key)), params["dklen"])

    def test_required_cases(self):
        verify = {example["name"]: example for example in DATA["verify"]}
        ascii_password = verify["ascii"]["password"]
        unicode_password = verify["non-ascii"]["password"]
        derived = {
            "other-case": ("ascii", ascii_password.upper()),
            "trailing-space": ("ascii", ascii_password + " "),
            "leading-space": ("ascii", " " + ascii_password),
            "other-password": ("ascii", None),
            "decomposed-unicode": ("non-ascii", unicodedata.normalize("NFD", unicode_password)),
        }
        self.assertEqual(set(verify), {"ascii", "inner-space", "non-ascii", *derived})
        self.assertIn(" ", verify["inner-space"]["password"].strip())
        self.assertFalse(unicode_password.isascii())
        self.assertEqual(unicode_password, unicodedata.normalize("NFC", unicode_password))
        for name, (source, password) in derived.items():
            with self.subTest(name):
                self.assertEqual(verify[name]["hash"], verify[source]["hash"])
                self.assertNotEqual(verify[name]["password"], verify[source]["password"])
                if password is not None:
                    self.assertEqual(verify[name]["password"], password)
        self.assertEqual(
            {example["name"] for example in DATA["rejected_hashes"]},
            {
                "ln-15", "r-16", "p-1", "other-algorithm", "salt-15-bytes", "key-31-bytes", "padding",
                "char-outside-alphabet", "non-canonical-last-char", "trailing-newline", "prefix", "suffix", "empty",
            },
        )
        self.assertEqual(
            {example["name"] for example in DATA["logins"]},
            {"edge-spaces", "upper-case", "too-short", "invalid-char", "non-ascii", "nul"},
        )

    def test_verify(self):
        for example in DATA["verify"]:
            with self.subTest(example["name"]):
                self.assertEqual(verify(example["password"], example["hash"]), example["valid"])

    def test_hash_pattern(self):
        for example in DATA["verify"]:
            with self.subTest(example["name"]):
                self.assertTrue(re.fullmatch(DATA["hash_pattern"], example["hash"]))
        for example in DATA["rejected_hashes"]:
            with self.subTest(example["name"]):
                self.assertIsNone(re.fullmatch(DATA["hash_pattern"], example["hash"]))

    def test_login_normalization(self):
        for example in DATA["logins"]:
            with self.subTest(example["name"]):
                login = example["input"].strip().lower()
                lookup = login if re.fullmatch(DATA["login_pattern"], login) else ""
                self.assertEqual(lookup, example["lookup"])

    def test_contract_json_blocks(self):
        blocks = re.findall(r"^```json\n(.*?)^```$", CONTRACT.read_text(encoding="utf-8"), re.M | re.S)
        self.assertTrue(blocks)
        for index, block in enumerate(blocks):
            with self.subTest(index):
                json.loads(block)

    def test_chat_copy(self):
        configured = os.environ.get("VIBE_CHAT_APP_DIR")
        if configured is None:
            root = ACCESS.parents[1] / "vibe-chat-app"
            if not root.is_dir():
                self.skipTest(f"{root} не найден, задайте VIBE_CHAT_APP_DIR")
        else:
            self.assertTrue(configured, "VIBE_CHAT_APP_DIR задана пустой")
            root = Path(configured)
        self.assertEqual((root / COPY).read_bytes(), EXAMPLES.read_bytes())


if __name__ == "__main__":
    unittest.main()
