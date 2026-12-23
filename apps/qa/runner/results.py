import os
import secrets
import shutil
import unicodedata

from . import files
from .generate import CHAT_REPLY


def attachments(data):
    seen = set()
    for item in data.get("attachments", []):
        kind = item["name"]
        path = item["path"]
        prefix = "/e2e/results/artifacts/"
        artifact = path[len(prefix):] if item["contentType"] == files.TYPES[kind] and path.startswith(prefix) else None
        try:
            files.filename(kind, artifact)
        except files.Refused:
            artifact = None
        if (kind, artifact) not in seen:
            seen.add((kind, artifact))
            yield kind, artifact, "unsafe" if artifact is None else None, item["title"]
    if data["failures"]:
        for kind in ("trace",) if data["user_count"] else ("screenshot", "trace"):
            if not any(k == kind for k, _ in seen):
                yield kind, None, "missing", None


def collect(root, data, users):
    problems = []
    records = []
    total = 0
    total_error = None
    try:
        total = files.check_total(root, data["id"])
    except files.Refused as exc:
        total_error = str(exc)

    def register(kind, artifact=None, reason=None, title=None):
        nonlocal total
        record = {"attempt_id": data["id"], "kind": kind, "artifact": artifact, "title": title,
                  "size_bytes": None, "sha256": None, "source_sha256": None, "reason": reason or total_error}
        if not record["reason"]:
            try:
                files.verified(root, record, original=data, users=users)
                if kind in files.RECORDINGS:
                    if total + record["size_bytes"] > files.TOTAL_LIMIT:
                        raise files.Refused("too_large")
                    total += record["size_bytes"]
            except files.Refused as exc:
                record["reason"] = str(exc)
        records.append(record)
        return record["reason"]

    attempt_error = register("attempt")
    if attempt_error:
        problems.append(f"attempt.json: {attempt_error}")
    details = {}
    report_error = None
    if data["exit_code"] is not None:
        report_error = register("report", reason=data.get("report_error"))
        if report_error:
            problems.append(f"report.json: {report_error}")
            if report_error == "missing":
                details["omission"] = "missing"
            data = data | {"playwright": None, "chromium": None}
        else:
            problems.extend(data["report_problems"])
            details = data["details"] | {"steps": data["steps"]}
            if data["skipped"]:
                details["omission"] = "skipped"
                problems.append("skipped")
            if any(failure["status"] == "timedOut" for failure in data["failures"]):
                problems.append("timedOut")
        for kind, artifact, reason, title in attachments(data):
            register(kind, artifact, reason, None if report_error else title)
    if data["scenario_id"] == CHAT_REPLY:
        chat = {} if report_error else data.get("chat", {})
        details |= {"chat_sent": None if users else 0} | chat
    if (attempt_error or report_error) and data["result"] != "stale":
        data = data | {"result": "blocked"}
    return data | {"details": details, "problems": problems, "files": records}


def save(conn, records):
    for record in records:
        conn.execute("""
            INSERT INTO qa.evidence (id, attempt_id, kind, artifact, title, size_bytes, sha256, source_sha256, status, reason)
            VALUES (%(id)s, %(attempt_id)s, %(kind)s, %(artifact)s, %(title)s, %(size_bytes)s, %(sha256)s,
                    %(source_sha256)s, %(status)s, %(reason)s)
        """, record | {"id": "fil_" + secrets.token_hex(12), "status": "withheld" if record["reason"] else "pending"})


def remove(root, row):
    if not row["keep"]:
        with files.directory(root) as parent:
            shutil.rmtree(row["attempt_id"], dir_fd=parent)
        return
    keep = {
        unicodedata.normalize("NFC", files.filename(kind, artifact))
        for kind, artifact in row["keep"] if artifact or kind in ("attempt", "report")
    }
    with files.directory(root, row["attempt_id"]) as parent:
        for path, fd in files.walk(parent):
            if unicodedata.normalize("NFC", str(path)) not in keep:
                os.unlink(path.name, dir_fd=fd)


def maintain(conn, root):
    conn.execute("""
        UPDATE qa.evidence SET status = 'expired', reason = 'expired'
        WHERE status <> 'expired' AND NOT is_sample AND expires_at <= statement_timestamp()
    """)
    conn.execute("""
        UPDATE qa.evidence e SET status = 'available'
        FROM qa.evidence_access v WHERE v.id = e.id AND e.status = 'pending'
          AND v.available_at <= statement_timestamp()
          AND (v.expires_at IS NULL OR v.expires_at > statement_timestamp())
    """)
    expired = conn.execute("""
        SELECT attempt_id, array_agg(id) FILTER (WHERE status = 'expired' AND deleted_at IS NULL) AS ids,
               jsonb_agg(jsonb_build_array(kind, artifact)) FILTER (WHERE status <> 'expired') AS keep
        FROM qa.evidence WHERE attempt_id IN (
            SELECT attempt_id FROM qa.evidence WHERE status = 'expired' AND deleted_at IS NULL
            ORDER BY created_at LIMIT 100
        ) GROUP BY attempt_id
    """).fetchall()
    for row in expired:
        try:
            remove(root, row)
        except files.Refused as exc:
            if str(exc) != "missing":
                continue
        conn.execute("UPDATE qa.evidence SET deleted_at = clock_timestamp() WHERE id = ANY(%s)", (row["ids"],))
