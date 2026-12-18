import base64
import hashlib
import hmac
import re
import secrets

ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PASSWORD_LENGTH = 16
SCRYPT = {"n": 16384, "ln": 14, "r": 8, "p": 5, "dklen": 32, "salt_bytes": 16}
HASH_PATTERN = r"\$scrypt\$ln=14,r=8,p=5\$[A-Za-z0-9+/]{21}[AQgw]\$[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]"
LOGIN_PATTERN = r"[a-z0-9][a-z0-9._-]{2,31}"


def generate_password():
    return "".join(secrets.choice(ALPHABET) for _ in range(PASSWORD_LENGTH))


def _derive(password, salt):
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT["n"], r=SCRYPT["r"], p=SCRYPT["p"], dklen=SCRYPT["dklen"]
    )


def _encode(data):
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _decode(text):
    return base64.b64decode(text + "=" * (-len(text) % 4))


def hash_password(password):
    salt = secrets.token_bytes(SCRYPT["salt_bytes"])
    params = f"ln={SCRYPT['ln']},r={SCRYPT['r']},p={SCRYPT['p']}"
    return f"$scrypt${params}${_encode(salt)}${_encode(_derive(password, salt))}"


def verify_password(password, stored):
    if not re.fullmatch(HASH_PATTERN, stored):
        return False
    salt, key = stored.split("$")[3:]
    return hmac.compare_digest(_derive(password, _decode(salt)), _decode(key))


def normalize_login(login):
    login = login.strip().lower()
    return login if re.fullmatch(LOGIN_PATTERN, login) else ""
