import asyncio
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from apps.qa.changes import reader
from apps.qa.changes.reader import ChangesError
from apps.qa.runner import files as safety
from apps.qa.runner import generate as files
from app import actions, github, queries
from app.db import access_timeout, many, one

LIMIT = 20
RETRY_SECONDS = 60
REFRESH_SECONDS = 60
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
SHA = re.compile(r"[0-9a-f]{40}")
EXISTING = re.compile(r"tests/(?:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.ts")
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
RETRYABLE = actions.RETRYABLE
SENT =("diff", "diff_sha256", "commit_sha", "commit_message", "pr_title", "pr_body", "report_url")
NOTES = {
    "unknown": "Проверяем результат отправки.",
    "created": "Открыт черновик PR.",
    "found_draft": "Найден черновик PR.",
    "found": "Найден PR публикации.",
    "ambiguous": "Сверка неоднозначна: нужна проверка владельцем репозитория.",
    "refreshed": "Обновлено состояние PR или CI.",
    "github_rejected": "GitHub отклонил публикацию. Можно повторить.",
    "not_created": "PR не создан. Можно повторить.",
    "branch_conflict": "Ветка публикации в GitHub занята. Ветка не перезаписана.",
    "check_failed": "Перед отправкой не совпали проверенные данные публикации.",
    "access_suspended": "Доступ автора приостановлен. Публикация отменена.",
    "access_revoked": "Доступ автора отозван. Публикация отменена.",
    **STALE,
}
SENDING = "SELECT FROM qa.publication_operations o WHERE o.publication_id = b.id AND o.step = 'pull'"
FIELDS = """
    r.id AS run_id, r.task_id, r.test_id, r.file_sha256, t.path, t.scenario_id, t.content, t.assertions,
    t.observations, p.criteria, p.data, p.test_sha, k.text, k.history, t.research_id IS NULL AS by_agent, (
        SELECT a.plan_md FROM qa.agent_runs a WHERE a.task_id = t.task_id AND a.plan_version = t.plan_version
          AND a.kind = 'planner' AND a.outcome = 'done' ORDER BY a.created_at DESC, a.id LIMIT 1
    ) AS plan_md
"""
CANDIDATES = f"""
    SELECT {FIELDS}, c.catalog_sha AS base_sha
    {queries.PUBLICATION_SOURCE} CROSS JOIN qa.catalog c
    WHERE {queries.PUBLISHABLE}
      AND NOT EXISTS (SELECT FROM qa.previews w WHERE w.run_id = r.id AND w.base_sha = c.catalog_sha)
      AND NOT r.id = ANY(%s)
    ORDER BY r.finished_at, r.id LIMIT 1
"""
STALE_REQUESTS = f"""
    SELECT b.run_id, b.file_sha256 FROM qa.publications b JOIN qa.previews v ON v.id = b.preview_id
    CROSS JOIN qa.catalog c
    WHERE b.status = 'requested' AND v.base_sha <> c.catalog_sha
      AND EXISTS (SELECT FROM qa.previews w WHERE w.run_id = b.run_id AND w.base_sha = c.catalog_sha)
      AND NOT EXISTS ({SENDING})
    ORDER BY b.created_at, b.id
"""
PENDING = """
    SELECT id FROM qa.publications
    WHERE status IN ('requested', 'unknown') OR status = 'failed' AND reason = ANY(%s)
       OR status = 'opened' AND (pr_status IN ('draft', 'open') OR ci_status IS NULL OR ci_status = 'pending')
    ORDER BY created_at, id
"""
PUBLICATION = """
    SELECT b.id, b.version, b.task_id, b.run_id, b.file_sha256, b.status, b.reason, b.branch, b.pr_url, b.pr_status,
           b.ci_status, v.base_sha, v.diff, v.diff_sha256, v.commit_sha, v.committed_at, v.commit_message,
           v.pr_title, v.pr_body, v.report_url, o.id AS operation, o.step, o.reason AS note
    FROM qa.publications b JOIN qa.previews v ON v.id = b.preview_id
    LEFT JOIN qa.publication_operations o ON o.publication_id = b.id AND o.step <> 'done'
    WHERE b.id = %s
"""
SOURCE = f"""
    SELECT {FIELDS}, %s::text AS base_sha,
           coalesce(({queries.PUBLISHABLE}), false) AS publishable
    {queries.PUBLICATION_SOURCE} WHERE r.id = %s
"""
ACCOUNT = """
    SELECT s.state, s.is_test, s.suspension_seq = b.suspension_seq AS current
    FROM qa.publications b JOIN qa.profiles p ON p.id = b.initiator_id
    LEFT JOIN LATERAL access.account_status(p.account_id) s ON true WHERE b.id = %s
"""
BASE = """
    SELECT c.catalog_sha, w.status FROM qa.catalog c
    LEFT JOIN qa.previews w ON w.run_id = %s AND w.base_sha = c.catalog_sha
"""
WORKER = "hashtext('qa.publication'), hashtext(%s)"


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


def plan_path(item):
    return f"specs/{item['scenario_id']}.plan.md"


def contents(item):
    result = {item["path"]: item["content"]}
    if item["by_agent"]:
        result[plan_path(item)] = item["plan_md"].strip().encode() + b"\n"
    return result


def texts(item, title, publishing):
    report_url = f"{publishing.origin}/qa/#/tasks/{item['task_id']}/runs/{item['run_id']}"
    subject = f"QA {item['task_id']}: {' '.join(title.split())[:TITLE_LENGTH]}"
    message = "\n".join([subject, "", f"Сценарий: {item['scenario_id']}", f"Файл: {item['path']}",
                         f"SHA-256 файла: {item['file_sha256']}", ""])
    origin = "Тест написан агентами Playwright по подтверждённым критериям. Проверка файла пройдена." \
        if item["by_agent"] else "Сверка с подтверждённым критерием пройдена."
    source = "" if item["by_agent"] else " из проверенных операций исследования"
    body = "\n".join([
        f"Тест создан QA Studio по задаче `{item['task_id']}`{source}. {origin}",
        "",
        f"- Сценарий: `{item['scenario_id']}`",
        f"- Файл: `{item['path']}`",
        *([f"- План: `{plan_path(item)}`"] if item["by_agent"] else []),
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
    if item["by_agent"]:
        if not item["plan_md"]:
            raise Withheld("composition")
        return "\n".join([text, item["plan_md"]]), []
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
    *added, tail = text.split("\n")
    added = [f"+{line}" for line in added] + ([f"+{tail}", "\\ No newline at end of file"] if tail else [])
    if old is None:
        count = len(added) - bool(tail)
        head += ["new file mode 100644", f"index {'0' * 40}..{blob}", "--- /dev/null", f"+++ b/{path}",
                 f"@@ -0,0 +1,{count} @@" if count != 1 else "@@ -0,0 +1 @@"]
    else:
        head += [f"index {old}..{blob} 100644", f"--- a/{path}", f"+++ b/{path}"]
    body = lines[len(head):-1]
    if lines[:len(head)] != head or lines[-1] != "" or "\ndiff --git " in diff:
        raise Withheld("composition")
    if old is None and body != added:
        raise Withheld("composition")


def duplicate(workspace, base, path, blob):
    found = []
    for entry in git(workspace, "ls-tree", "-r", "-z", "--full-tree", base, "--", "tests").split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        if not entry or meta.split()[1:] != [b"blob", blob.encode()] or meta.split()[0] not in (b"100644", b"100755"):
            continue
        name = name.decode("utf-8", "replace")
        if EXISTING.fullmatch(name):
            found.append(name)
    return path if path in found else min(found, default=None)


def prepare_commit(context, item, message, committed_at, directory):
    base = item["base_sha"]
    workspace = Path(directory) / "repository"
    workspace.mkdir()
    git(workspace, "init", "--quiet", "--bare")
    git(workspace, *FETCH, str(context.repositories._paths[reader.TESTS]), base)
    if git(workspace, "cat-file", "-t", base) != b"commit\n":
        raise Deferred("commit_missing")
    changed = {}
    for path, content in contents(item).items():
        old = None
        if listed := git(workspace, "ls-tree", "-z", "--full-tree", base, "--", path):
            meta, _, name = listed.removesuffix(b"\0").partition(b"\t")
            mode, kind, old = meta.decode().split()
            if name != path.encode() or (mode, kind) != ("100644", "blob"):
                raise Withheld("composition")
        blob = git(workspace, "hash-object", "-w", "--no-filters", "--stdin", stdin=content).decode().strip()
        if path == item["path"] and (existing := duplicate(workspace, base, path, blob)):
            return None, None, existing
        if blob != old:
            changed[path] = old, blob, content
    index = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
    git(workspace, "read-tree", base, env=index)
    for path, (_, blob, _) in changed.items():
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
    paths = sorted(changed)
    if raw.pop() or raw[1::2] != [path.encode() for path in paths]:
        raise Withheld("composition")
    for path, meta in zip(paths, raw[::2], strict=True):
        _, blob, content = changed[path]
        old_mode, new_mode, _, new_blob, status = meta.decode().removeprefix(":").split()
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
    first, *sections = re.split(r"^(?=diff --git )", diff, flags=re.M)
    if first or len(sections) != len(paths):
        raise Withheld("composition")
    for path, section in zip(paths, sections, strict=True):
        old, blob, content = changed[path]
        check_diff(section, path, old, blob, content.decode())
    return commit, diff, None


def build(context, item, directory, committed_at):
    text, steps = check_file(context, item)
    try:
        catalog = reader.read_catalog(context.repositories, item["test_sha"])
    except ChangesError as error:
        raise Deferred(error.code) from None
    scenarios = {entry["scenario_id"]: entry for entry in catalog["catalog"]["scenarios"]}
    public = texts(item, scenarios.get(item["scenario_id"], {}).get("title") or NEW_SCENARIO, context.publishing)
    commit, diff, existing = prepare_commit(context, item, public["commit_message"], committed_at, directory)
    if existing:
        existing_url = f"{context.publishing.tests_url}/blob/{item['base_sha']}/{existing}"
        try:
            safety.scan(existing_url.encode())
        except safety.Refused:
            raise Withheld("unsafe") from None
        return {"status": "exists", "existing_url": existing_url}
    try:
        for value in (diff, *public.values()):
            safety.scan(value.encode())
    except safety.Refused:
        raise Withheld("unsafe") from None
    template = texts(dict.fromkeys(("task_id", "run_id", "scenario_id", "path", "file_sha256", "base_sha"), "")
                     | {"by_agent": item["by_agent"]}, NEW_SCENARIO, Publishing("", ""))
    known = [entry.get("question") for entry in item["history"]] + [catalog["product"], *template.values()] + [
        value for entry in scenarios.values() for value in (entry["title"], entry["criterion"])] + list(labels(steps))
    sources = [item["text"], *(entry.get("text") for entry in item["history"])]
    if copied(sources, known, "\n".join([text, *public.values()])):
        raise Withheld("source_text")
    return {"status": "ready", "diff": diff, "diff_sha256": files.digest(diff.encode()), "commit_sha": commit,
            "committed_at": committed_at, **public}


def build_preview(context, item):
    try:
        with tempfile.TemporaryDirectory(prefix="qa-publish-") as directory:
            return build(context, item, directory, datetime.now(UTC).replace(microsecond=0))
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
    stale = await many(conn, f"""
        UPDATE qa.publications b SET status = 'failed', reason = %s, version = b.version + 1
        FROM qa.previews v
        WHERE v.id = b.preview_id AND b.run_id = %s AND b.status = 'requested' AND v.base_sha <> %s
          AND NOT EXISTS ({SENDING})
        RETURNING b.id
    """, (reason, run_id, base))
    for row in stale:
        await conn.execute("""
            UPDATE qa.publication_operations SET step = 'done', outcome = 'failed', reason = %s
            WHERE publication_id = %s AND step <> 'done'
        """, (reason, row["id"]))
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


async def read(function, *args):
    try:
        return await asyncio.to_thread(function, *args)
    except (github.Denied, github.Limited):
        raise
    except Exception:
        raise github.Unavailable() from None


async def write(function, *args):
    try:
        return await asyncio.to_thread(function, *args)
    except (github.Rejected, github.Limited):
        raise
    except Exception:
        raise github.Unavailable() from None


async def tip_of(client, item):
    tip = await read(client.branch, item["branch"])
    if tip is not None and not (isinstance(tip, str) and SHA.fullmatch(tip)):
        raise github.Unavailable()
    return tip


async def pulls_of(client, item):
    pulls = await read(client.pulls, item["branch"])
    if not isinstance(pulls, list) or not all(isinstance(pull, github.Pull) for pull in pulls):
        raise github.Unavailable()
    return pulls


async def on_main(client, item):
    found = await read(client.on_main, item["base_sha"])
    if not isinstance(found, bool):
        raise github.Unavailable()
    return found


def ours(item, pull):
    return (pull.branch, pull.base, pull.head) == (item["branch"], github.MAIN, item["commit_sha"])


def single(item, pulls):
    return pulls[0] if len(pulls) == 1 and ours(item, pulls[0]) else None


def found(pull):
    return NOTES["found_draft"] if pull.status == "draft" else NOTES["found"]


async def author_denied(conn, publication_id):
    async with access_timeout():
        row = await one(conn, ACCOUNT, (publication_id,))
    if row["state"] == "active" and row["current"] and not row["is_test"]:
        return None
    return "access_suspended" if row["state"] in ("active", "suspended") else "access_revoked"


async def locked(conn, item):
    await conn.execute(actions.PUBLICATION_LOCK, (item["file_sha256"],))
    await conn.execute("SELECT 1 FROM qa.publications WHERE id = %s FOR UPDATE", (item["id"],))
    return await one(conn, PUBLICATION, (item["id"],))


async def settle(conn, item, status, reason=None, pull=None, url=None, note=None):
    await conn.execute("""
        UPDATE qa.publications SET status = %s, reason = %s, pr_url = %s, pr_status = %s, version = version + 1
        WHERE id = %s
    """, (status, reason, url, pull and pull.status, item["id"]))
    if item["operation"]:
        await conn.execute("""
            UPDATE qa.publication_operations SET step = 'done', outcome = %s, reason = %s, pr_number = %s WHERE id = %s
        """, (status, reason, pull and pull.number, item["operation"]))
    await actions.event(conn, None, item["task_id"], "publication_changed", item["id"], status, note or NOTES[reason])


async def conclude(conn, item, status, reason=None):
    async with conn.transaction():
        current = await locked(conn, item)
        if (current["status"], current["operation"]) == (item["status"], item["operation"]):
            await settle(conn, current, status, reason)


async def opened(conn, context, item, pull, note):
    url = f"{context.publishing.tests_url}/pull/{pull.number}"
    async with conn.transaction():
        current = await locked(conn, item)
        if (current["status"], current["operation"]) == (item["status"], item["operation"]):
            await settle(conn, current, "opened", pull=pull, url=url, note=note)


async def mark_unknown(conn, item):
    async with conn.transaction():
        current = await locked(conn, item)
        if (current["status"], current["step"]) == ("requested", "pull"):
            await conn.execute("UPDATE qa.publications SET status = 'unknown', version = version + 1 WHERE id = %s",
                               (current["id"],))
            await actions.event(conn, None, current["task_id"], "publication_changed", current["id"], "unknown",
                                NOTES["unknown"])
        return await one(conn, PUBLICATION, (current["id"],))


async def check_author(conn, item):
    async with conn.transaction():
        current = await locked(conn, item)
        waiting = current["status"] == "requested" and current["step"] != "pull" \
            or current["status"] == "failed" and current["reason"] in RETRYABLE
        if waiting and (denied := await author_denied(conn, current["id"])):
            await settle(conn, current, "cancelled", denied)
            return await one(conn, PUBLICATION, (current["id"],))
        return current


async def step(conn, item, name):
    async with conn.transaction():
        current = await locked(conn, item)
        if (current["status"], current["operation"]) != ("requested", item["operation"]):
            return None
        if denied := await author_denied(conn, current["id"]):
            await settle(conn, current, "cancelled", denied)
            return None
        base = await one(conn, BASE, (current["run_id"],))
        if not base or base["catalog_sha"] != current["base_sha"]:
            return None
        if name == "intent":
            await conn.execute("""
                INSERT INTO qa.publication_operations (publication_id, attempt, branch, commit_sha)
                SELECT %s, count(*) + 1, %s, %s FROM qa.publication_operations WHERE publication_id = %s
            """, (current["id"], current["branch"], current["commit_sha"], current["id"]))
        else:
            await conn.execute("UPDATE qa.publication_operations SET step = %s WHERE id = %s",
                               (name, current["operation"]))
        return await one(conn, PUBLICATION, (current["id"],))


def report_refusal(item, action, error):
    print(f"Публикация {item['id']}: GitHub отклонил {action}, код {error.status}.", file=sys.stderr)


async def push(conn, context, item, directory):
    client = context.github
    source = await one(conn, SOURCE, (item["base_sha"], item["run_id"]))
    try:
        built = source["publishable"] and await asyncio.to_thread(build, context, source, directory,
                                                                  item["committed_at"])
    except Withheld:
        built = None
    if not built or built["status"] != "ready" or any(built[key] != item[key] for key in SENT):
        await conclude(conn, item, "failed", "check_failed")
        return None
    if not await on_main(client, item):
        await conclude(conn, item, "failed", "diff_changed")
        return None
    tip = await tip_of(client, item)
    if tip is None:
        if not (item := await step(conn, item, "push")):
            return None
        try:
            await write(client.push, Path(directory) / "repository", item["commit_sha"], item["branch"])
        except github.Rejected as error:
            report_refusal(item, "отправку ветки", error)
        if (tip := await tip_of(client, item)) is None:
            await conclude(conn, item, "failed", "github_rejected")
            return None
    if tip != item["commit_sha"]:
        await conclude(conn, item, "failed", "branch_conflict")
        return None
    return item


async def send(conn, context, item):
    client = context.github
    base = await one(conn, BASE, (item["run_id"],))
    if not base or base["catalog_sha"] != item["base_sha"]:
        return
    if item["operation"] is None and not (item := await step(conn, item, "intent")):
        return
    with tempfile.TemporaryDirectory(prefix="qa-publish-") as directory:
        if not (item := await push(conn, context, item, directory)):
            return
    pulls = await pulls_of(client, item)
    if pull := single(item, pulls):
        await opened(conn, context, item, pull, found(pull))
        return
    if pulls:
        await conclude(conn, item, "failed", "branch_conflict")
        return
    if not await on_main(client, item):
        await conclude(conn, item, "failed", "diff_changed")
        return
    if await tip_of(client, item) != item["commit_sha"]:
        await conclude(conn, item, "failed", "branch_conflict")
        return
    if not (item := await step(conn, item, "pull")):
        return
    try:
        pull = await write(client.create_pull, item["branch"], github.MAIN, item["pr_title"], item["pr_body"])
    except github.Rejected as error:
        report_refusal(item, "создание PR", error)
        await refused(conn, context, item)
        return
    except github.Unavailable:
        await mark_unknown(conn, item)
        return
    if not isinstance(pull, github.Pull) or not single(item, [pull]):
        await mark_unknown(conn, item)
        return
    await opened(conn, context, item, pull, NOTES["created"])


async def refused(conn, context, item):
    try:
        pulls = await pulls_of(context.github, item)
    except (github.Denied, github.Unavailable):
        await mark_unknown(conn, item)
        return
    if pull := single(item, pulls):
        await opened(conn, context, item, pull, found(pull))
    else:
        await conclude(conn, item, "failed", "branch_conflict" if pulls else "github_rejected")


async def reconcile(conn, context, item):
    pulls = await pulls_of(context.github, item)
    if pull := single(item, pulls):
        await opened(conn, context, item, pull, found(pull))
        return
    async with conn.transaction():
        current = await locked(conn, item)
        if (current["status"], current["operation"]) != ("unknown", item["operation"]):
            return
        if pulls:
            if current["operation"] and current["note"] != "ambiguous":
                await conn.execute("UPDATE qa.publication_operations SET reason = 'ambiguous' WHERE id = %s",
                                   (current["operation"],))
                await actions.event(conn, None, current["task_id"], "publication_changed", current["id"], "unknown",
                                    NOTES["ambiguous"])
            return
        if denied := await author_denied(conn, current["id"]):
            await settle(conn, current, "cancelled", denied)
            return
        base = await one(conn, BASE, (current["run_id"],))
        if base and base["catalog_sha"] != current["base_sha"]:
            reason = "already_exists" if base["status"] == "exists" else "diff_changed"
        else:
            reason = "not_created"
        await settle(conn, current, "failed", reason)


async def refresh(conn, context, item):
    if item["pr_status"] not in ("draft", "open") and item["ci_status"] not in (None, "pending"):
        return
    postpone(context, item["id"])
    number = int(item["pr_url"].rsplit("/", 1)[1])
    pull = await read(context.github.pull, number)
    if not isinstance(pull, github.Pull) or pull.number != number or not ours(item, pull):
        return
    ci = await read(context.github.ci, item["commit_sha"])
    if ci not in github.CHECKS or (pull.status, ci) == (item["pr_status"], item["ci_status"]):
        return
    async with conn.transaction():
        current = await locked(conn, item)
        if (current["status"], current["version"]) != ("opened", item["version"]):
            return
        await conn.execute("""
            UPDATE qa.publications SET pr_status = %s, ci_status = %s, version = version + 1 WHERE id = %s
        """, (pull.status, ci, current["id"]))
        await actions.event(conn, None, current["task_id"], "publication_changed", current["id"], "opened",
                            NOTES["refreshed"])


async def access_denied(conn, context, publication_id):
    item = await one(conn, PUBLICATION, (publication_id,))
    if item["status"] == "requested" and item["step"] != "pull":
        await conclude(conn, item, "failed", "github_rejected")
    else:
        postpone(context, publication_id)


def postpone(context, publication_id):
    context.refreshed[publication_id] = asyncio.get_running_loop().time() + REFRESH_SECONDS


async def process(conn, context, publication_id):
    if not (await one(conn, f"SELECT pg_try_advisory_lock({WORKER}) AS free", (publication_id,)))["free"]:
        return
    try:
        item = await one(conn, PUBLICATION, (publication_id,))
        if (item["status"], item["step"]) == ("requested", "pull"):
            item = await mark_unknown(conn, item)
        if item["status"] in ("requested", "failed"):
            item = await check_author(conn, item)
        if context.github is None or context.publishing is None:
            return
        if context.refreshed.get(publication_id, 0) > asyncio.get_running_loop().time():
            return
        if item["status"] == "requested":
            await send(conn, context, item)
        elif item["status"] == "unknown":
            await reconcile(conn, context, item)
        elif item["status"] == "opened":
            await refresh(conn, context, item)
    except github.Denied:
        await access_denied(conn, context, publication_id)
        raise
    except github.Limited:
        postpone(context, publication_id)
        raise
    finally:
        if not conn.closed and not conn.broken:
            await conn.execute(f"SELECT pg_advisory_unlock({WORKER})", (publication_id,))


async def pending(conn):
    return [row["id"] for row in await many(conn, PENDING, (list(RETRYABLE),))]
