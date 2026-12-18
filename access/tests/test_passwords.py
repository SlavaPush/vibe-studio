import json
import re
import unittest
from pathlib import Path
from unittest import mock

from access import passwords

ACCESS = Path(__file__).resolve().parents[1]
DATA = json.loads((ACCESS / "contracts" / "password-examples.json").read_text(encoding="utf-8"))
CONTRACT = (ACCESS / "contracts" / "access.md").read_text(encoding="utf-8")


class Passwords(unittest.TestCase):
    def test_constants_match_examples(self):
        self.assertEqual(passwords.SCRYPT, DATA["scrypt"])
        self.assertEqual(passwords.HASH_PATTERN, DATA["hash_pattern"])
        self.assertEqual(passwords.LOGIN_PATTERN, DATA["login_pattern"])
        alphabet = re.search(r"16 символов из алфавита `([^`]+)`", CONTRACT)
        self.assertIsNotNone(alphabet)
        self.assertEqual(passwords.ALPHABET, alphabet.group(1))

    def test_verify_examples(self):
        for example in DATA["verify"]:
            with self.subTest(example["name"]):
                self.assertEqual(passwords.verify_password(example["password"], example["hash"]), example["valid"])

    def test_rejected_hashes_without_scrypt(self):
        password = DATA["verify"][0]["password"]
        with mock.patch.object(passwords.hashlib, "scrypt") as scrypt:
            for example in DATA["rejected_hashes"]:
                with self.subTest(example["name"]):
                    self.assertFalse(passwords.verify_password(password, example["hash"]))
            scrypt.assert_not_called()

    def test_login_normalization(self):
        for example in DATA["logins"]:
            with self.subTest(example["name"]):
                self.assertEqual(passwords.normalize_login(example["input"]), example["lookup"])

    def test_generated_password_and_hash(self):
        password = passwords.generate_password()
        self.assertEqual(len(password), 16)
        self.assertTrue(set(password) <= set(passwords.ALPHABET))
        self.assertNotEqual(password, passwords.generate_password())
        stored = passwords.hash_password(password)
        self.assertTrue(re.fullmatch(DATA["hash_pattern"], stored))
        self.assertNotEqual(stored, passwords.hash_password(password))
        self.assertTrue(passwords.verify_password(password, stored))
        self.assertFalse(passwords.verify_password(password + "x", stored))


if __name__ == "__main__":
    unittest.main()
