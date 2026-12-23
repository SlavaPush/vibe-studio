import hashlib
import io
import json
import os
import re
import stat
import struct
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

MIB = 1024 * 1024
LIMITS = {"attempt": 5 * MIB, "report": 20 * MIB, "screenshot": 10 * MIB, "trace": 50 * MIB, "video": 50 * MIB}
TOTAL_LIMIT = 200 * MIB
UNPACKED_LIMIT = 100 * MIB
TYPES = {"attempt": "application/json", "report": "application/json", "screenshot": "image/png",
         "trace": "application/zip", "video": "video/webm"}
RECORDINGS = ("trace", "video")
ARTIFACTS = {"screenshot": r"test-failed-\d+\.png", "trace": r"trace\.zip", "video": r"video(?:-\d+)?\.webm"}
COOKIE = b"vc_session="
KEY = re.compile(
    rb"(?:sk-|sb_secret_|sb_publishable_|gh[opusr]_|github_pat_|rnd_|AIza|xox[baprs]-)[a-zA-Z0-9_-]{8,}"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    rb"|eyJ[\w-]{4,1024}\.[\w-]{4,16384}\.[\w-]{4,}|(?i:bearer|basic)\s+[a-zA-Z0-9._~+/=-]{8,}"
    rb"|test-[0-9a-f]{16}|://[^\s/:@]{1,128}:[^\s/@]{1,128}@"
    rb'|(?i:password|api[_-]?key|access[_-]?token)["\x27]?\s*[:=]\s*["\x27]?[\w.+/-]{8,}'
)
HOST_PATH = re.compile(rb"/(?:Users|home|private|Volumes|var/folders)/|[A-Za-z]:\\+Users\\+")
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Refused(Exception):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def invalid_constant(value):
    raise ValueError


def decode(data):
    try:
        return json.loads(data.decode(), object_pairs_hook=unique, parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise Refused("corrupt") from exc


def unescape(data):
    if b"\\u" in data:
        data = re.sub(rb"\\u00([a-fA-F0-9]{2})", lambda m: bytes([int(m[1], 16)]), data)
    return data.replace(rb"\/", b"/")


def contains_credentials(plain, users):
    return any(value.encode() in plain for user in users for value in user.values())


def scan(data, users=(), allow_cookie=False):
    plain = unescape(data)
    if (KEY.search(plain) or HOST_PATH.search(plain) or contains_credentials(plain, users)
            or not allow_cookie and COOKIE in plain):
        raise Refused("unsafe")


def check_trace(data, users=()):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 2048 or sum(item.file_size for item in entries) > UNPACKED_LIMIT:
                raise Refused("too_large")
            trace = False
            for item in entries:
                path = Path(item.filename)
                if (item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or path.is_absolute() or ".." in path.parts or "\\" in item.filename
                        or item.filename != item.orig_filename
                        or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise Refused("unsafe")
                with archive.open(item) as stream:
                    body = stream.read(item.file_size + 1)
                if len(body) != item.file_size or body.startswith(b"PK\x03\x04"):
                    raise Refused("unsafe")
                scan(body, users, allow_cookie=True)
                if item.filename.endswith(".trace"):
                    for line in io.BytesIO(body):
                        event = decode(line)
                        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                            raise Refused("corrupt")
                        trace = True
            if not trace:
                raise Refused("corrupt")
    except (zipfile.BadZipFile, RuntimeError, ValueError, OSError, EOFError, zlib.error, struct.error) as exc:
        raise Refused("corrupt") from exc


def check_png(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise Refused("corrupt")
    pos = 8
    pixels = False
    while pos + 12 <= len(data):
        length = int.from_bytes(data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        end = pos + 8 + length
        if end + 4 > len(data) or zlib.crc32(data[pos + 4:end]) != int.from_bytes(data[end:end + 4]):
            raise Refused("corrupt")
        if pos == 8 and (kind != b"IHDR" or length != 13):
            raise Refused("corrupt")
        if kind in (b"zTXt", b"iTXt", b"iCCP"):
            raise Refused("unsafe")
        if kind == b"IDAT" and length:
            pixels = True
        pos = end + 4
        if kind == b"IEND" and length == 0 and pixels and pos == len(data):
            return
    raise Refused("corrupt")


def filename(kind, artifact):
    if kind == "attempt":
        return "attempt.json"
    if kind == "report":
        return "results/report.json"
    name = r"[^./\\\x00-\x1f][^/\\\x00-\x1f]*/" + ARTIFACTS[kind]
    if not artifact or len(artifact.encode()) > 300 or not re.fullmatch(name, artifact):
        raise Refused("unsafe")
    return "results/artifacts/" + artifact


def is_artifact(path):
    for kind in ARTIFACTS:
        try:
            filename(kind, path)
            return True
        except Refused:
            continue
    return False


@contextmanager
def directory(root, *parts):
    fd = None
    try:
        fd = os.open(root, DIRECTORY)
        for part in parts:
            if part in ("", ".", "..") or "/" in part or "\0" in part:
                raise Refused("unsafe")
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except FileNotFoundError as exc:
        raise Refused("missing") from exc
    except OSError as exc:
        raise Refused("unsafe") from exc
    finally:
        if fd is not None:
            os.close(fd)


def read(root, path, limit):
    if path.is_absolute() or path.name in ("", ".", ".."):
        raise Refused("unsafe")
    with directory(root, *path.parts[:-1]) as parent:
        if not stat.S_ISREG(os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode):
            raise Refused("unsafe")
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise Refused("unsafe")
            if info.st_size > limit:
                raise Refused("too_large")
            data = file.read(limit + 1)
            if len(data) != info.st_size:
                raise Refused("corrupt")
            return data


def walk(parent):
    def failed(exc):
        raise exc

    for path, _, names, fd in os.fwalk(".", dir_fd=parent, onerror=failed):
        for name in names:
            yield Path(path) / name, fd


def check_total(root, attempt_id):
    total = 0
    with directory(root, attempt_id) as parent:
        for path, fd in walk(parent):
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and path.suffix not in (".zip", ".webm"):
                total += info.st_size
                if total > TOTAL_LIMIT:
                    raise Refused("too_large")
    return total


def observations(attempt):
    items = []
    for record in attempt["versions"]:
        instance = record.get("instance")
        error = "version_unavailable" if "error" in record else None
        if instance:
            try:
                scan(instance.encode())
            except Refused:
                instance, error = None, "version_unavailable"
        items.append({"at": record["time"].replace("+00:00", "Z"), "phase": record["phase"],
                      "commit": None if error else record.get("commit"), "instance": instance, "error": error})
    return items


def public_attempt(attempt):
    public = {key: attempt.get(key) for key in (
        "id", "scenario_id", "environment", "chat_sha", "test_sha", "file_sha256", "playwright", "chromium", "result",
    )}
    public["image"] = (attempt["image"] or {}).get("id")
    public["versions"] = observations(attempt)
    for key in ("started_at", "finished_at"):
        public[key] = attempt[key].replace("+00:00", "Z")
    return json.dumps(public, ensure_ascii=False, indent=2).encode()


def verified(root, file, *, original=None, users=()):
    kind = file["kind"]
    path = Path(file["attempt_id"]) / filename(kind, file["artifact"])
    data = read(root, path, LIMITS[kind])
    source = digest(data)
    if original is None:
        if source != file["source_sha256"]:
            raise Refused("corrupt")
    elif kind != "attempt":
        file.update(size_bytes=len(data), sha256=source, source_sha256=source)
    if kind == "attempt":
        attempt = decode(data)
        if original is not None and attempt != original:
            raise Refused("corrupt")
        data = public_attempt(attempt)
        if original is not None:
            file.update(size_bytes=len(data), sha256=digest(data), source_sha256=source)
    elif kind == "report" and original is not None:
        if source != original.get("report_sha256"):
            raise Refused("corrupt")
        fields = {key: original[key] for key in ("steps", "details", "playwright", "chromium")}
        scan(json.dumps(fields, ensure_ascii=False).encode(), users)
    scan(data, users, allow_cookie=kind == "trace")
    if kind == "trace":
        check_trace(data, users)
    elif kind == "screenshot":
        check_png(data)
    elif kind == "video" and not data.startswith(b"\x1a\x45\xdf\xa3"):
        raise Refused("corrupt")
    if original is None and (len(data) != file["size_bytes"] or digest(data) != file["sha256"]):
        raise Refused("corrupt")
    return data
