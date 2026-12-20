import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from apps.qa.changes import reader
from apps.qa.changes.reader import ChangesError
from apps.qa.runner import files as safety
from apps.qa.runner import generate as files
from app import actions, queries
from app.db import many, one

LIMIT = 20
RETRY_SECONDS = 60
DIFF_LIMIT = 262144
SOURCE_LENGTH = 40
TITLE_LENGTH = 200
AUTHOR = ("Vibe QA Studio", "qa-studio@vibe-studio.invalid")
NEW_SCENARIO = "новый сценарий"
REPOSITORY = r"(?:/[A-Za-z0-9][A-Za-z0-9_.-]*){2}"
SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n")
EDGES = " .,;:!?…«»\"'()-"
WORD = re.compile(r"\w+")
LETTERS = re.compile(r"[^\W\d_]{2}")
FETCH = ("-c", "protocol.allow=never", "-c", "protocol.file.allow=always", "fetch", "--quiet", "--no-tags",
         "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc", "--depth=1", "--")
DIFF = ("diff-tree", "-p", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--src-prefix=a/", "--dst-prefix=b/")
DETAILS = {
    "ready": "Подготовлен diff.",
    "exists": "Такой же файл уже есть в репозитории тестов.",
    "withheld": "Публикация запрещена проверкой файла.",
}
REPLACED = "Подготовлен новый diff: изменилась версия репозитория тестов."
STALE = {
    "diff_changed": "База или diff изменились после подтверждения. Нужно новое подтверждение.",
    "already_exists": "Такой же файл уже есть в репозитории тестов. Нового diff нет.",
}
CANDIDATES = f"""
    SELECT r.id AS run_id, r.task_id, r.test_id, r.file_sha256, t.path, t.scenario_id, t.content, t.assertions,
           t.observations, p.criteria, p.data, p.test_sha, k.text, k.history, c.catalog_sha AS base_sha
    {queries.PUBLICATION_SOURCE} CROSS JOIN qa.catalog c
    WHERE {queries.PUBLISHABLE}
      AND NOT EXISTS (SELECT FROM qa.previews w WHERE w.run_id = r.id AND w.base_sha = c.catalog_sha)
      AND NOT r.id = ANY(%s)
    ORDER BY r.finished_at, r.id LIMIT 1
"""
STALE_REQUESTS = """
    SELECT b.run_id, b.file_sha256 FROM qa.publications b JOIN qa.previews v ON v.id = b.preview_id
    CROSS JOIN qa.catalog c
    WHERE b.status = 'requested' AND v.base_sha <> c.catalog_sha
      AND EXISTS (SELECT FROM qa.previews w WHERE w.run_id = b.run_id AND w.base_sha = c.catalog_sha)
    ORDER BY b.created_at, b.id
"""


@dataclass(frozen=True)
class Publishing:
    origin: str
    tests_url: str


class Deferred(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Withheld(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def checked_url(value, schemes, path, name):
    url = urlsplit(value)
    if url.scheme not in schemes or not url.hostname or "@" in url.netloc or not re.fullmatch(path, url.path) \
            or value != f"{url.scheme}://{url.netloc}{url.path}":
        raise ValueError(f"Неверное значение {name}.")
    return value


def settings(environ=os.environ):
    tests_url = environ.get("VIBE_CHAT_E2E_URL")
    if not tests_url:
        return None
    return Publishing(checked_url(environ.get("QA_ORIGIN", ""), ("http", "https"), "", "QA_ORIGIN"),
                      checked_url(tests_url, ("https",), REPOSITORY, "VIBE_CHAT_E2E_URL"))


def git(directory, *args, stdin=b"", env=None):
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **reader.GIT_ENV,
                   "GIT_CEILING_DIRECTORIES": str(directory.parent), **(env or {})}
    try:
        done = subprocess.run(["git", "-C", str(directory), *reader.GIT_CONFIG, *args], input=stdin,
                              capture_output=True, env=environment, timeout=reader.GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise Deferred("git_failed") from None
    if done.returncode != 0:
        raise Deferred("git_failed")
    return done.stdout


def phrase(text):
    return " " + " ".join(WORD.findall(text.replace('\\"', '"').casefold())) + " "


def parts(text):
    if LETTERS.search(text):
        yield text
    for part in SENTENCE.split(text):
        if len(" ".join(part.split()).strip(EDGES)) >= SOURCE_LENGTH:
            yield part


def copied(sources, known, published):
    known = [phrase(text) for text in known if text]
    published = phrase(published)
    for source in sources:
        for part in parts(source or ""):
            value = phrase(part)
            if value.strip() and value in published and not any(value in text for text in known):
                return True
    return False


def texts(item, title, publishing):
    report_url = f"{publishing.origin}/#/tasks/{item['task_id']}/runs/{item['run_id']}"
    subject = f"QA {item['task_id']}: {' '.join(title.split())[:TITLE_LENGTH]}"
    message = "\n".join([subject, "", f"Сценарий: {item['scenario_id']}", f"Файл: {item['path']}",
                         f"SHA-256 файла: {item['file_sha256']}", ""])
    body = "\n".join([
        f"Тест создан QA Studio по задаче `{item['task_id']}` из проверенных операций исследования. "
        "Сверка с подтверждённым критерием пройдена.",
        "",
        f"- Сценарий: `{item['scenario_id']}`",
        f"- Файл: `{item['path']}`",
        f"- SHA-256 файла: `{item['file_sha256']}`",
        f"- Базовый commit: `{item['base_sha']}`",
        f"- Отчёт: {report_url}",
        "",
        "Черновик открыт после подтверждения автором задачи. Слияние и добавление теста в постоянный набор "
        "выполняет владелец.",
        "",
    ])
    return {"commit_message": message, "pr_title": subject, "pr_body": body, "report_url": report_url}


def check_file(context, item):
    content, path = item["content"], item["path"]
    if path != f"tests/{item['scenario_id']}{files.SUFFIX}" or files.digest(content) != item["file_sha256"]:
        raise Withheld("composition")
    try:
        text = content.decode("utf-8")
        safety.scan(content)
    except UnicodeDecodeError:
        raise Withheld("check_failed") from None
    except safety.Refused:
        raise Withheld("unsafe") from None
    try:
        result = files.check_file(content, item["base_sha"], context.repositories)
        steps = files.parsed_steps(result) if result["ok"] else None
    except files.CheckerFailed:
        raise Deferred("check_unavailable") from None
    if steps is None:
        raise Withheld("check_failed")
    plan = {"criteria": item["criteria"], "data": item["data"]}
    try:
        files.structure(steps, plan, item["assertions"], item["scenario_id"], item["observations"])
    except files.Rejected:
        raise Withheld("check_failed") from None
    return text, steps


def labels(steps):
    for op in steps:
        if "target" in op:
            yield op["target"]["name"]
            yield from (level["name"] for level in op["target"].get("scope", []) if "name" in level)
        if "option" in op:
            yield op["option"]


def check_diff(diff, path, old, blob, text):
    lines = diff.split("\n")
    head = [f"diff --git a/{path} b/{path}"]
    if old is None:
        count = text.count("\n")
        head += ["new file mode 100644", f"index {'0' * 40}..{blob}", "--- /dev/null", f"+++ b/{path}",
                 f"@@ -0,0 +1,{count} @@" if count != 1 else "@@ -0,0 +1 @@"]
    else:
        head += [f"index {old}..{blob} 100644", f"--- a/{path}", f"+++ b/{path}"]
    body = lines[len(head):-1]
    if lines[:len(head)] != head or lines[-1] != "" or "\ndiff --git " in diff:
        raise Withheld("composition")
    if old is None and (not all(line.startswith("+") for line in body)
                        or "".join(line[1:] + "\n" for line in body) != text):
        raise Withheld("composition")


def prepare_commit(context, item, message, committed_at):
    content, path, base = item["content"], item["path"], item["base_sha"]
    with tempfile.TemporaryDirectory(prefix="qa-publish-") as directory:
        workspace = Path(directory) / "repository"
        workspace.mkdir()
        git(workspace, "init", "--quiet", "--bare")
        git(workspace, *FETCH, str(context.repositories._paths[reader.TESTS]), base)
        if git(workspace, "cat-file", "-t", base) != b"commit\n":
            raise Deferred("commit_missing")
        old = None
        if listed := git(workspace, "ls-tree", "-z", "--full-tree", base, "--", path):
            meta, _, name = listed.removesuffix(b"\0").partition(b"\t")
            mode, kind, old = meta.decode().split()
            if name != path.encode() or (mode, kind) != ("100644", "blob"):
                raise Withheld("composition")
            if git(workspace, "cat-file", "blob", old) == content:
                return None
        blob = git(workspace, "hash-object", "-w", "--no-filters", "--stdin", stdin=content).decode().strip()
        index = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        git(workspace, "read-tree", base, env=index)
        git(workspace, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=index)
        tree = git(workspace, "write-tree", env=index).decode().strip()
        stamp = f"{int(committed_at.timestamp())} +0000"
        identity = {"GIT_AUTHOR_NAME": AUTHOR[0], "GIT_AUTHOR_EMAIL": AUTHOR[1], "GIT_AUTHOR_DATE": "@" + stamp,
                    "GIT_COMMITTER_NAME": AUTHOR[0], "GIT_COMMITTER_EMAIL": AUTHOR[1], "GIT_COMMITTER_DATE": "@" + stamp}
        commit = git(workspace, "commit-tree", tree, "-p", base, "-F", "-", stdin=message.encode(),
                     env=identity).decode().strip()
        person = f"{AUTHOR[0]} <{AUTHOR[1]}> {stamp}"
        expected = f"tree {tree}\nparent {base}\nauthor {person}\ncommitter {person}\n\n{message}".encode()
        if git(workspace, "cat-file", "commit", commit) != expected:
            raise Withheld("composition")
        raw = git(workspace, "diff-tree", "-r", "-z", "--no-renames", "--raw", base, commit).split(b"\0")
        if len(raw) != 3 or raw[1] != path.encode() or raw[2]:
            raise Withheld("composition")
        old_mode, new_mode, _, new_blob, status = raw[0].decode().removeprefix(":").split()
        if (new_mode, new_blob) != ("100644", blob) or (status, old_mode) not in (("A", "000000"), ("M", "100644")):
            raise Withheld("composition")
        if git(workspace, "cat-file", "blob", f"{commit}:{path}") != content:
            raise Withheld("composition")
        data = git(workspace, *DIFF, base, commit)
    if len(data) > DIFF_LIMIT:
        raise Withheld("composition")
    try:
        diff = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Withheld("composition") from None
    check_diff(diff, path, old, blob, content.decode())
    return commit, diff


def build(context, item):
    text, steps = check_file(context, item)
    try:
        catalog = reader.read_catalog(context.repositories, item["test_sha"])
    except ChangesError as error:
        raise Deferred(error.code) from None
    scenarios = {entry["scenario_id"]: entry for entry in catalog["catalog"]["scenarios"]}
    public = texts(item, scenarios.get(item["scenario_id"], {}).get("title") or NEW_SCENARIO, context.publishing)
    committed_at = datetime.now(UTC).replace(microsecond=0)
    prepared = prepare_commit(context, item, public["commit_message"], committed_at)
    if prepared is None:
        existing_url = f"{context.publishing.tests_url}/blob/{item['base_sha']}/{item['path']}"
        try:
            safety.scan(existing_url.encode())
        except safety.Refused:
            raise Withheld("unsafe") from None
        return {"status": "exists", "existing_url": existing_url}
    commit, diff = prepared
    try:
        for value in (diff, *public.values()):
            safety.scan(value.encode())
    except safety.Refused:
        raise Withheld("unsafe") from None
    template = texts(dict.fromkeys(("task_id", "run_id", "scenario_id", "path", "file_sha256", "base_sha"), ""),
                     NEW_SCENARIO, Publishing("", ""))
    known = [entry.get("question") for entry in item["history"]] + [catalog["product"], *template.values()] + [
        value for entry in scenarios.values() for value in (entry["title"], entry["criterion"])] + list(labels(steps))
    sources = [item["text"], *(entry.get("text") for entry in item["history"])]
    if copied(sources, known, "\n".join([text, *public.values()])):
        raise Withheld("source_text")
    return {"status": "ready", "diff": diff, "diff_sha256": files.digest(diff.encode()), "commit_sha": commit,
            "committed_at": committed_at, **public}


def build_preview(context, item):
    try:
        return build(context, item)
    except Withheld as refusal:
        return {"status": "withheld", "reason": refusal.reason}


async def claim(conn, skipped):
    return await one(conn, CANDIDATES, (list(skipped),))


async def store(conn, item, result):
    run_id, base = item["run_id"], item["base_sha"]
    fields = ("status", "reason", "diff", "diff_sha256", "commit_sha", "committed_at", "commit_message", "pr_title",
              "pr_body", "report_url", "existing_url")
    async with conn.transaction():
        await conn.execute(actions.PUBLICATION_LOCK, (item["file_sha256"],))
        current = await one(conn, "SELECT catalog_sha FROM qa.catalog")
        if not current or current["catalog_sha"] != base or await one(conn, """
            SELECT 1 FROM qa.previews WHERE run_id = %s AND base_sha = %s
        """, (run_id, base)):
            return False
        replaced = await one(conn, "SELECT 1 FROM qa.previews WHERE run_id = %s", (run_id,))
        await conn.execute(f"""
            INSERT INTO qa.previews (run_id, task_id, test_id, base_sha, file_sha256, path, {', '.join(fields)})
            VALUES (%s, %s, %s, %s, %s, %s, {', '.join(['%s'] * len(fields))})
        """, (run_id, item["task_id"], item["test_id"], base, item["file_sha256"], item["path"],
              *(result.get(field) for field in fields)))
        status = result["status"]
        detail = REPLACED if replaced and status == "ready" else DETAILS[status]
        await actions.event(conn, None, item["task_id"], "preview_changed", run_id, None, detail)
        await expire(conn, item["task_id"], run_id, base, status)
    return True


async def expire(conn, task_id, run_id, base, status):
    reason = "already_exists" if status == "exists" else "diff_changed"
    stale = await many(conn, """
        UPDATE qa.publications b SET status = 'failed', reason = %s, version = b.version + 1
        FROM qa.previews v
        WHERE v.id = b.preview_id AND b.run_id = %s AND b.status = 'requested' AND v.base_sha <> %s
        RETURNING b.id
    """, (reason, run_id, base))
    for row in stale:
        await actions.event(conn, None, task_id, "publication_changed", row["id"], "failed", STALE[reason])


async def expire_stale(conn):
    for row in await many(conn, STALE_REQUESTS):
        async with conn.transaction():
            await conn.execute(actions.PUBLICATION_LOCK, (row["file_sha256"],))
            current = await one(conn, """
                SELECT w.task_id, w.base_sha, w.status FROM qa.previews w
                JOIN qa.catalog c ON c.catalog_sha = w.base_sha WHERE w.run_id = %s
            """, (row["run_id"],))
            if current:
                await expire(conn, current["task_id"], row["run_id"], current["base_sha"], current["status"])
