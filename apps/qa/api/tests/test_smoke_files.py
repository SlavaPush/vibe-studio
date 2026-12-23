import hashlib
import io
import json
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from access.tests import test_registry as registry
from apps.qa.runner import catalog, sandbox, worker
from apps.qa.runner.tests import test_docker
from conftest import STAGE_SHA


def test_failed_smoke_files(db, user, clients, monkeypatch):
    class BrokenChat(test_docker.DockerCase):
        broken_heading = True

        @classmethod
        def init_database(cls):
            cls.conn = cls.enterClassContext(registry.connect("qa_runner"))

    monkeypatch.setattr(test_docker, "CHAT_SHA", STAGE_SHA)
    db.execute("TRUNCATE environments.stage_requests")
    other = clients().login()
    shutdown = threading.Event()
    try:
        BrokenChat.setUpClass()
        catalog.publish_catalog(BrokenChat.conn, BrokenChat.sha, sandbox.find_image(BrokenChat.sha)[1])
        run = user.create(test_sha=BrokenChat.sha)["first_run_id"]
        base = "/api/runs/" + run
        with registry.connect("qa_runner") as conn, ThreadPoolExecutor(1) as pool:
            future = pool.submit(worker.serve, conn, BrokenChat.conn, shutdown)
            try:
                deadline = time.monotonic() + 120
                while user.request("GET", base)["status"] != "finished":
                    assert not future.done() and time.monotonic() < deadline
                    time.sleep(0.2)
                report = other.request("GET", base + "/report")
                first, second = report["attempts"]
                assert (first["number"], second["number"]) == (1, 2) and first["id"] != second["id"]
                assert datetime.fromisoformat(second["started_at"]) >= datetime.fromisoformat(first["finished_at"])
                for attempt in (first, second):
                    assert attempt["result"] == "failed" and attempt["category"] == "test"
                    assert attempt["expected"] == "visible" and attempt["actual"] == "Элемент не найден."
                    assert attempt["duration_ms"] > 0 and len(attempt["steps"]) == 3
                scenario, = report["results"]
                assert (scenario["result"], scenario["category"], scenario["flaky"]) == ("blocked", "test", False)
                assert "retry_missing" not in scenario["reasons"]
                run = other.request("GET", base)
                assert run["conclusion"] == "blocked" and "retry_missing" not in run["reasons"]
                finished = {attempt["id"]: attempt["finished_at"] for attempt in (first, second)}
                assert {(file["attempt_id"], file["kind"]) for file in report["files"]} == {
                    (ident, kind) for ident in finished for kind in ("attempt", "report", "trace", "screenshot", "video")}
                assert all(bool(file["title"]) == (file["kind"] not in ("attempt", "report")) for file in report["files"])
                for file in report["files"]:
                    ident = file["attempt_id"]
                    delay = datetime.fromisoformat(file["available_at"]) - datetime.fromisoformat(finished[ident])
                    assert delay.total_seconds() == 10
                    if ident == second["id"]:
                        assert file["status"] == "pending", file
                        other.request("GET", base + "/files/" + file["id"], status=409, error="file_pending")
                while any(f["status"] == "pending" for f in other.request("GET", base + "/report")["files"]):
                    assert not future.done() and time.monotonic() < deadline
                    time.sleep(0.25)
                mimes = {"screenshot": "image/png", "trace": "application/zip", "attempt": "application/json",
                         "report": "application/json", "video": "video/webm"}
                scripts = set()
                for file in report["files"]:
                    ident, kind = file["attempt_id"], file["kind"]
                    with other.connect("GET", base + "/files/" + file["id"]) as response:
                        assert response.status == 200
                        assert response.getheader("Content-Type") == mimes[kind]
                        assert response.getheader("Content-Disposition").startswith("attachment")
                        assert response.getheader("X-Content-Type-Options") == "nosniff"
                        assert response.getheader("X-Frame-Options") == "DENY"
                        data = response.read()
                        assert len(data) == file["size_bytes"] and hashlib.sha256(data).hexdigest() == file["sha256"]
                        if kind == "trace":
                            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                                resources = (archive.read(name) for name in archive.namelist() if name.startswith("resources/"))
                                if any(b"addEventListener" in body and b"identifierPrefix" in body for body in resources):
                                    scripts.add(ident)
                        if kind == "video":
                            assert data.startswith(b"\x1a\x45\xdf\xa3")
                        if kind == "attempt":
                            public = json.loads(data)
                            assert (public["id"], public["file_sha256"], public["image"]) == (ident, run["file_sha256"], run["image"])
                assert scripts == set(finished)
            finally:
                shutdown.set()
                future.result(timeout=20)
    finally:
        BrokenChat.doClassCleanups()
        sandbox.stop.clear()
        assert not BrokenChat.tearDown_exceptions
