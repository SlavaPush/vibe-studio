import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from app.branch_check import DELETED_MODE, parse_raw, run_git

KNOWN = "секрет из настроек фабрики"
RULES = tuple(
    (name, re.compile(pattern, re.ASCII))
    for name, pattern in (
        ("ключ Anthropic", r"(?<![\w-])sk-ant-(?=[\w-]*[A-Z])(?=[\w-]*\d)[\w-]{20,}"),
        ("ключ OpenAI", r"(?<![\w-])sk-(?=[\w-]*[A-Z])(?=[\w-]*\d)[\w-]{20,}"),
        ("токен GitHub", r"(?<![\w-])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{40,})"),
        ("ключ Supabase", r"(?<![\w-])sb_secret_[\w-]{20,}"),
        ("ключ Render", r"(?<![\w-])rnd_[A-Za-z0-9]{20,}"),
        ("ключ AWS", r"(?<![\w-])(?:AKIA|ASIA)[0-9A-Z]{16}(?![\w-])"),
        ("ключ Google", r"(?<![\w-])AIza[\w-]{35}"),
        ("токен Slack", r"(?<![\w-])xox[abposr]-[A-Za-z0-9-]{10,}"),
        ("ключ Stripe", r"(?<![\w-])[rs]k_live_[A-Za-z0-9]{20,}"),
        ("закрытый ключ", r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY"),
        ("JWT", r"(?<![\w-])eyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}"),
    )
)
CREDENTIALS = re.compile(r"\b[a-z][a-z0-9+.-]{0,30}://[^\s/:@'\"`]*:([^\s/@'\"`]+)@([^\s/:?#'\"`]+)", re.IGNORECASE)
PLACEHOLDER = re.compile(r"[$<{%]|[x*.]+$", re.IGNORECASE)
LOCAL_HOST = re.compile(
    r"[^.]*|127(?:\.\d+){3}|0\.0\.0\.0|(?:.+\.)?(?:test|example|invalid|localhost|local|internal)"
    r"|(?:.+\.)?example\.(?:com|net|org)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Leak:
    rule: str
    place: str


def find_secret(text: str, known: Iterable[str] = ()) -> str | None:
    if any(value and value in text for value in known):
        return KNOWN
    for name, pattern in RULES:
        if pattern.search(text):
            return name
    for match in CREDENTIALS.finditer(text):
        local = all(LOCAL_HOST.fullmatch(host) for host in match.group(2).split(","))
        if not PLACEHOLDER.match(match.group(1)) and not local:
            return "пароль в адресе"
    return None


def scan_range(repo: Path, base: str, head: str, known: Iterable[str] = ()) -> Leak | None:
    known = list(known)
    for line in run_git("rev-list", "--reverse", "--parents", f"{base}..{head}", cwd=repo).decode().splitlines():
        sha, *parents = line.split()
        if rule := find_secret(run_git("cat-file", "commit", sha, cwd=repo).decode("utf-8", "replace"), known):
            return Leak(rule, f"сообщении commit {sha[:7]}")
        diffs = [
            parse_raw(run_git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", parent, sha, cwd=repo))
            for parent in parents or [f"{sha}^"]
        ]
        shared = set.intersection(*({change.path for change in changes} for changes in diffs))
        for change in diffs[0]:
            if change.path not in shared or change.new_mode == DELETED_MODE:
                continue
            if rule := find_secret(change.path, known):
                return Leak(rule, f"имени файла в commit {sha[:7]}")
            content = run_git("cat-file", "blob", change.new_sha, cwd=repo).decode("utf-8", "replace")
            if rule := find_secret(content, known):
                return Leak(rule, f"файле {change.path} в commit {sha[:7]}")
    return None
