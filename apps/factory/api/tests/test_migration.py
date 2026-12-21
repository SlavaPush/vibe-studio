import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest

from app.db import Database
from app.merge_queue import MergeQueue
from app.release_queue import fixes_of, targets_of
from app.schemas import CheckResult, ReleaseKind, TaskStatus
from app.tasks import TaskStore

pytestmark = pytest.mark.pg

OLD_SCHEMA = Path(__file__).with_name("data") / "schema_1cfa9a5.sql"
P51_SCHEMA = Path(__file__).with_name("data") / "schema_36bda3f.sql"
P52_SCHEMA = Path(__file__).with_name("data") / "schema_8dc33dd.sql"
P53_SCHEMA = Path(__file__).with_name("data") / "schema_3f92be1.sql"
CODES_SCHEMA = Path(__file__).with_name("data") / "schema_c944fae.sql"
ACCOUNTS_SCHEMA = Path(__file__).with_name("data") / "schema_bfe5d87.sql"
STAGE_SCHEMA = Path(__file__).with_name("data") / "schema_2e98e91.sql"
MERGE_SCHEMA = Path(__file__).with_name("data") / "schema_26bdb71.sql"
NOW = "2026-10-23T09:00:00.000000Z"
TABLES = (
    "scheduler", "participants", "sessions", "tasks", "task_events", "decisions", "release_candidates",
    "check_reports", "intake_reservations", "operations", "pr_reviews", "check_cache",
)


def create_old(url: str) -> None:
    db = Database(url)
    try:
        with db.transaction() as conn:
            for statement in OLD_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at) VALUES ('prt_1', 'Мария', 'participant', :now)",
                {"now": NOW},
            )
            for task_id, status in (("tsk_old", "developing"), ("tsk_release", "awaiting_release_approval")):
                conn.execute(
                    "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                    "rejection_reason, spec, branch, base_sha, pr_url, changed_files, fix_cycles, model_calls, "
                    "model_calls_limit, input_tokens, output_tokens, event_seq) VALUES (:id, 'prt_1', 'Задача', "
                    "'Текст задачи', :status, 'hybrid', 3, :now, :now, NULL, NULL, :branch, 'abc', NULL, '[]', 1, 4, "
                    "30, 100, 20, 1)",
                    {"id": task_id, "status": status, "now": NOW, "branch": f"factory/{task_id}"},
                )
            conn.execute(
                "INSERT INTO task_events (event_id, task_id, seq, type, occurred_at, role, tool, artifact, payload) "
                "VALUES (1, 'tsk_old', 1, 'task_created', :now, NULL, NULL, NULL, '{}')",
                {"now": NOW},
            )
            conn.execute("UPDATE scheduler SET next_event_id = 2 WHERE id = 1")
    finally:
        db.close()


def dump(db: Database) -> dict[str, list[dict]]:
    with db.connection() as conn:
        return {
            table: conn.fetchall(f"SELECT * FROM {table} ORDER BY 1") for table in TABLES
        }


def test_old_database_is_upgraded_once(database_url):
    create_old(database_url)
    db = Database(database_url)
    try:
        db.init_schema()
        store = TaskStore(db)
        old = store.get_task("tsk_old")
        assert (old.status, old.branch, old.fix_cycles, old.usage.model_calls) == (
            TaskStatus.developing, "factory/tsk_old", 1, 4
        )
        assert (old.pr_number, old.head_sha, old.failure_kind, old.checks) == (None, None, None, None)
        assert (old.usage.input_tokens, old.usage.cost_usd) == (100, 0)
        assert "profile" not in old.model_dump()
        moved = store.get_task("tsk_release")
        assert moved.status == TaskStatus.needs_attention
        assert [event.type for event in store.events_after("tsk_old", 0)] == ["task_created"]
        first = dump(db)
        assert first["operations"] == []
        db.init_schema()
        assert dump(db) == first
    finally:
        db.close()
    again = Database(database_url)
    try:
        again.init_schema()
        assert dump(again) == first
        legacy = '{"version": 1, "spec_hash": "sha256:old", "summary": "s", "acceptance_criteria": ["c"], "sources": []}'
        with again.transaction() as conn:
            conn.execute("UPDATE tasks SET spec = :spec WHERE id = 'tsk_old'", {"spec": legacy})
        spec = TaskStore(again).get_task("tsk_old").spec
        assert (spec.spec_hash, spec.plan) == ("sha256:old", [])
    finally:
        again.close()


def test_old_database_gets_check_cache_with_unique_key(database_url):
    create_old(database_url)
    db = Database(database_url)
    try:
        db.init_schema()
        store = TaskStore(db)
        failed = CheckResult(
            command="npm run lint", exit_code=1, duration_ms=5, artifact_urls=["/api/tasks/tsk_old/artifacts/lint-1.log"]
        )
        passed = failed.model_copy(update={"exit_code": 0})
        store.save_check("tsk_old", "sha256:tree", "npm run lint", failed)
        store.save_check("tsk_old", "sha256:tree", "npm run lint", passed)
        assert store.cached_check("tsk_old", "sha256:tree", "npm run lint") == passed
        assert store.cached_check("tsk_release", "sha256:tree", "npm run lint") is None
        assert store.cached_check("tsk_old", "sha256:other", "npm run lint") is None
        with db.connection() as conn:
            assert len(conn.fetchall("SELECT id FROM check_cache")) == 1
        with pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)):
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO check_cache (id, task_id, tree_hash, step, result, created_at) "
                    "VALUES ('chc_copy', 'tsk_old', :hash, 'npm run lint', '{}', :now)",
                    {"hash": "sha256:tree", "now": NOW},
                )
    finally:
        db.close()


def create_p51(url: str) -> None:
    db = Database(url)
    try:
        with db.transaction() as conn:
            for statement in P51_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at) VALUES ('prt_1', 'Мария', 'participant', :now)",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                "rejection_reason, spec, branch, base_sha, pr_url, changed_files, fix_cycles, model_calls, "
                "model_calls_limit, input_tokens, output_tokens, event_seq, pr_number, head_sha, failure_kind, checks) "
                "VALUES ('tsk_pr', 'prt_1', 'Задача', 'Текст задачи', 'awaiting_integration', 'hybrid', 7, :now, :now, "
                "NULL, NULL, 'factory/tsk_pr', 'abc', 'https://github.com/SlavaPush/vibe-studio/pull/3', '[]', 0, 12, "
                "30, 100, 20, 0, 3, 'def', NULL, NULL)",
                {"now": NOW},
            )
            for index, (kind, status, commit) in enumerate(
                (("release", "released", "c" * 40), ("rollback", "failed", "a" * 40), ("rollback", "revoked", "a" * 40))
            ):
                conn.execute(
                    "INSERT INTO release_candidates (id, task_id, kind, status, version, commit_sha, "
                    "expected_previous_sha, spec_hash, suite_hash, ci_run_ids, pr_url, created_at, approved_by, "
                    "approved_at, is_published, deploy) VALUES (:id, 'tsk_pr', :kind, :status, 1, :commit, :previous, "
                    ":spec, :suite, '[]', NULL, :now, NULL, NULL, :published, NULL)",
                    {
                        "id": f"rel_{index}", "kind": kind, "status": status, "commit": commit,
                        "previous": "c" * 40 if kind == "rollback" else "a" * 40, "now": NOW,
                        "published": kind == "release", "spec": "sha256:spec", "suite": "sha256:suite",
                    },
                )
    finally:
        db.close()


def test_p51_database_gets_review_and_merge_columns(database_url):
    create_p51(database_url)
    db = Database(database_url)
    try:
        db.init_schema()
        store = TaskStore(db)
        task = store.get_task("tsk_pr")
        assert (task.status, task.pr_number, task.head_sha, task.usage.model_calls) == (
            TaskStatus.awaiting_integration, 3, "def", 12
        )
        assert (task.merge_sha, task.pr_review) == (None, None)
        releases = {release.id: release for release in store.list_releases()}
        assert set(releases) == {"rel_0", "rel_1", "rel_2"}
        assert all(release.pr_review_id is None and release.e2e is None for release in releases.values())
        with db.connection() as conn:
            assert store.pr_review_calls_used(conn, "tsk_pr") == 0
            assert conn.fetchall("SELECT * FROM pr_reviews") == []
        with db.locked_transaction() as conn:
            store.create_candidate(
                conn, task_id="tsk_pr", kind=ReleaseKind.rollback, commit_sha="a" * 40,
                expected_previous_sha="c" * 40, spec_hash="sha256:spec", suite_hash="sha256:suite", ci_run_ids=[],
                pr_url=None,
            )
        with pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)):
            with db.locked_transaction() as conn:
                store.create_candidate(
                    conn, task_id="tsk_pr", kind=ReleaseKind.release, commit_sha="c" * 40,
                    expected_previous_sha="a" * 40, spec_hash="sha256:spec", suite_hash="sha256:suite",
                    ci_run_ids=[], pr_url=None,
                )
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
    finally:
        db.close()


def test_p53_database_gets_rework_columns_and_keeps_attempts(database_url):
    db = Database(database_url)
    try:
        with db.transaction() as conn:
            for statement in P53_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at) VALUES ('prt_1', 'Мария', 'participant', :now)",
                {"now": NOW},
            )
            for task_id, status in (("tsk_dev", "developing"), ("tsk_review", "reviewing")):
                conn.execute(
                    "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                    "rejection_reason, spec, branch, base_sha, pr_url, changed_files, fix_cycles, model_calls, "
                    "model_calls_limit, input_tokens, output_tokens, event_seq) VALUES (:id, 'prt_1', 'Задача', "
                    "'Текст задачи', :status, 'hybrid', 5, :now, :now, NULL, NULL, :branch, 'abc', NULL, '[]', 0, 4, "
                    "30, 100, 20, 0)",
                    {"id": task_id, "status": status, "now": NOW, "branch": f"factory/{task_id}"},
                )
            conn.execute(
                "INSERT INTO decisions (id, participant_id, idempotency_key, operation, object_id, request_hash, "
                "decision, expected_version, recorded_at) VALUES ('dec_1', 'prt_1', 'retry-1', 'task_decision', "
                "'tsk_review', 'h', 'retry', 3, :now)",
                {"now": NOW},
            )
            revert = (
                '{"status": "active", "source": "auto", "base_sha": "a", "head_sha": "b", "pr_number": 6, '
                '"pr_url": null, "checks": null, "fix_sha": null, "decision_id": null, "candidate_id": null, '
                '"reason": null, "attempt": 1, "tree": null}'
            )
            conn.execute(
                "INSERT INTO release_candidates (id, task_id, kind, status, version, commit_sha, expected_previous_sha, "
                "spec_hash, suite_hash, ci_run_ids, pr_url, created_at, is_published, revert) VALUES ('rel_0', 'tsk_dev', "
                "'release', 'failed', 3, :commit, :previous, :spec, :suite, '[]', NULL, :now, :no, :revert)",
                {
                    "commit": "c" * 40, "previous": "a" * 40, "now": NOW, "no": False, "revert": revert,
                    "spec": "sha256:spec", "suite": "sha256:suite",
                },
            )
            conn.execute("UPDATE scheduler SET release_blocked_by = 'rel_0' WHERE id = 1")
        db.init_schema()
        store = TaskStore(db)
        for task_id, attempt in (("tsk_dev", 0), ("tsk_review", 1)):
            task = store.get_task(task_id)
            assert (task.rework_count, task.rework_reason, task.version) == (0, None, 5)
            assert store.attempt(task_id) == attempt
        [release] = store.list_releases()
        assert (release.reason, release.revert.targets, release.revert.pr_number) == (None, [], 6)
        [target] = targets_of(release)
        assert (target.source, target.base_sha, target.head_sha) == ("verify_failed", "a" * 40, "c" * 40)
        assert fixes_of(release) is None
        with db.connection() as conn:
            row = conn.fetchone("SELECT rework_priority, rework_context, rework_of FROM tasks WHERE id = 'tsk_dev'")
        assert (bool(row["rework_priority"]), row["rework_context"], row["rework_of"]) == (False, None, None)
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
    finally:
        db.close()


def test_p52_database_gets_release_queue_columns(database_url):
    db = Database(database_url)
    try:
        with db.transaction() as conn:
            for statement in P52_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at) VALUES ('prt_1', 'Мария', 'participant', :now)",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                "rejection_reason, spec, branch, base_sha, pr_url, changed_files, fix_cycles, model_calls, "
                "model_calls_limit, input_tokens, output_tokens, event_seq, merge_sha) VALUES ('tsk_pr', 'prt_1', "
                "'Задача', 'Текст задачи', 'awaiting_release', 'hybrid', 7, :now, :now, NULL, NULL, 'factory/tsk_pr', "
                "'abc', NULL, '[]', 0, 12, 30, 100, 20, 0, :merge)",
                {"now": NOW, "merge": "e" * 40},
            )
            for release_id, status, commit, published in (
                ("rel_0", "released", "c" * 40, True), ("rel_1", "approved", "e" * 40, False)
            ):
                conn.execute(
                    "INSERT INTO release_candidates (id, task_id, kind, status, version, commit_sha, "
                    "expected_previous_sha, spec_hash, suite_hash, ci_run_ids, pr_url, created_at, approved_by, "
                    "approved_at, is_published, deploy, pr_review_id, e2e) VALUES (:id, 'tsk_pr', 'release', :status, "
                    "1, :commit, :previous, :spec, :suite, '[]', NULL, :now, NULL, NULL, :published, NULL, NULL, NULL)",
                    {"id": release_id, "status": status, "commit": commit, "previous": "a" * 40, "now": NOW,
                     "published": published, "spec": "sha256:spec", "suite": "sha256:suite"},
                )
        db.init_schema()
        store = TaskStore(db)
        releases = {release.id: release for release in store.list_releases()}
        assert (releases["rel_1"].status, releases["rel_1"].version) == ("pending", 2)
        assert releases["rel_0"].status == "released" and releases["rel_0"].is_published
        assert all(release.origin == "task" and release.revert is None for release in releases.values())
        with db.connection() as conn:
            assert conn.fetchone("SELECT account_id FROM participants WHERE id = 'prt_1'") == {"account_id": None}
            assert store.queue_state(conn) == {
                "active_release_id": None, "release_blocked_by": None, "published_sha": None,
                "external_wait_since": None,
            }
        with db.locked_transaction() as conn:
            store.update_candidate(conn, "rel_1", status="revoked")
            store.create_candidate(
                conn, task_id="tsk_pr", kind=ReleaseKind.release, commit_sha="e" * 40,
                expected_previous_sha="c" * 40, spec_hash="sha256:spec", suite_hash="sha256:suite", ci_run_ids=[],
                pr_url=None,
            )
        with pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)):
            with db.locked_transaction() as conn:
                store.create_candidate(
                    conn, task_id="tsk_pr", kind=ReleaseKind.release, commit_sha="e" * 40,
                    expected_previous_sha="d" * 40, spec_hash="sha256:spec", suite_hash="sha256:suite",
                    ci_run_ids=[], pr_url=None,
                )
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
    finally:
        db.close()


def test_code_database_keeps_history_and_gets_account_columns(database_url):
    db = Database(database_url)
    try:
        with db.transaction() as conn:
            for statement in CODES_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at, access_code_id) "
                "VALUES ('prt_code', 'Мария', 'participant', :now, 'code-1')",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO sessions (token_hash, participant_id, created_at, expires_at) "
                "VALUES ('hash-1', 'prt_code', :now, '2999-01-01T00:00:00.000000Z')",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                "changed_files, fix_cycles, model_calls, model_calls_limit, input_tokens, output_tokens, event_seq) "
                "VALUES ('tsk_code', 'prt_code', 'Задача', 'Текст задачи', 'cancelled', 'cloud', 3, :now, :now, '[]', "
                "0, 1, 30, 10, 5, 0)",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO decisions (id, participant_id, idempotency_key, operation, object_id, request_hash, "
                "decision, expected_version, recorded_at) VALUES ('dec_code', 'prt_code', 'code-key-1', "
                "'task_decision', 'tsk_code', 'hash', 'cancel', 2, :now)",
                {"now": NOW},
            )
        db.init_schema()
        task = TaskStore(db).get_task("tsk_code")
        assert (task.owner_id, task.owner_name) == ("prt_code", "Мария")
        assert [(item.decision_id, item.participant_name) for item in task.decisions] == [("dec_code", "Мария")]
        with db.connection() as conn:
            assert conn.fetchone("SELECT account_id, access_code_id FROM participants WHERE id = 'prt_code'") == {
                "account_id": None, "access_code_id": "code-1",
            }
            assert conn.fetchone("SELECT account_id, access_version FROM sessions WHERE token_hash = 'hash-1'") == {
                "account_id": None, "access_version": None,
            }
            assert conn.fetchone("SELECT suspension_seq FROM tasks WHERE id = 'tsk_code'") == {"suspension_seq": None}
        profile = (
            "INSERT INTO participants (id, display_name, role, created_at, account_id) "
            "VALUES (:id, 'Мария', 'admin', :now, 'account-1')"
        )
        with db.transaction() as conn:
            conn.execute(profile, {"id": "prt_account", "now": NOW})
        with pytest.raises((sqlite3.IntegrityError, psycopg.errors.UniqueViolation)):
            with db.transaction() as conn:
                conn.execute(profile, {"id": "prt_second", "now": NOW})
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
    finally:
        db.close()


def test_account_database_gets_model_calls_and_rework_wait(database_url):
    db = Database(database_url)
    try:
        with db.transaction() as conn:
            for statement in ACCOUNTS_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at, account_id) "
                "VALUES ('prt_acc', 'Мария', 'admin', :now, 'account-1')",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                "changed_files, fix_cycles, model_calls, model_calls_limit, input_tokens, output_tokens, event_seq, "
                "suspension_seq) VALUES ('tsk_acc', 'prt_acc', 'Задача', 'Текст задачи', 'failed', 'cloud', 3, :now, "
                ":now, '[]', 0, 1, 30, 10, 5, 0, 2)",
                {"now": NOW},
            )
        db.init_schema()
        store = TaskStore(db)
        assert store.get_task("tsk_acc").status == TaskStatus.failed
        assert store.deferred_reworks() == []
        with db.connection() as conn:
            assert conn.fetchone("SELECT suspension_seq, rework_wait FROM tasks WHERE id = 'tsk_acc'") == {
                "suspension_seq": 2, "rework_wait": None,
            }
            assert conn.fetchall("SELECT * FROM model_calls") == []
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
    finally:
        db.close()


def test_release_database_gets_stage_request_columns(database_url):
    db = Database(database_url)
    try:
        with db.transaction() as conn:
            for statement in STAGE_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at) VALUES ('prt_st', 'Мария', 'admin', :now)",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                "changed_files, fix_cycles, model_calls, model_calls_limit, input_tokens, output_tokens, event_seq) "
                "VALUES ('tsk_st', 'prt_st', 'Задача', 'Текст задачи', 'deploying', 'cloud', 3, :now, :now, '[]', 0, "
                "1, 30, 10, 5, 0)",
                {"now": NOW},
            )
            conn.execute(
                "INSERT INTO release_candidates (id, task_id, kind, status, version, commit_sha, expected_previous_sha, "
                "spec_hash, suite_hash, ci_run_ids, created_at, is_published) VALUES ('rel_old1', 'tsk_st', 'release', "
                "'deploying', 2, :sha, :base, :spec, :suite, '[]', :now, :no)",
                {"sha": "c" * 40, "base": "a" * 40, "spec": "sha256:spec", "suite": "sha256:suite", "now": NOW, "no": False},
            )
        db.init_schema()
        store = TaskStore(db)
        assert store.get_candidate("rel_old1").version == 2
        with db.connection() as conn:
            assert conn.fetchone(
                "SELECT stage_request, stage_initiator, stage_state, stage_wait FROM release_candidates WHERE id = 'rel_old1'"
            ) == {"stage_request": None, "stage_initiator": None, "stage_state": None, "stage_wait": None}
        with db.transaction() as conn:
            conn.execute("UPDATE release_candidates SET stage_request = 9007199254740993 WHERE id = 'rel_old1'")
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
        with db.connection() as conn:
            assert conn.fetchone("SELECT stage_request FROM release_candidates")["stage_request"] == 9007199254740993
    finally:
        db.close()


def test_merge_database_gets_queue_columns_and_keeps_running_merges(database_url):
    db = Database(database_url)
    try:
        with db.transaction() as conn:
            for statement in MERGE_SCHEMA.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    conn.execute(statement.strip())
            conn.execute(
                "INSERT INTO participants (id, display_name, role, created_at) VALUES ('prt_mq', 'Мария', 'admin', :now)",
                {"now": NOW},
            )
            for task_id, status, merge_sha, number in (
                ("tsk_merged", "awaiting_integration", "m" * 40, None),
                ("tsk_pending", "awaiting_integration", None, 7),
                ("tsk_unknown", "needs_attention", None, 8),
                ("tsk_waiting", "awaiting_integration", None, 9),
                ("tsk_done", "awaiting_release", "d" * 40, 10),
            ):
                conn.execute(
                    "INSERT INTO tasks (id, owner_id, title, text, status, profile, version, created_at, updated_at, "
                    "changed_files, fix_cycles, model_calls, model_calls_limit, input_tokens, output_tokens, event_seq, "
                    "base_sha, head_sha, merge_sha, pr_number, branch) VALUES (:id, 'prt_mq', 'Задача', 'Текст задачи', "
                    ":status, 'cloud', 3, :now, :now, '[]', 0, 1, 30, 10, 5, 0, :base, :head, :merge, :number, :branch)",
                    {
                        "id": task_id, "status": status, "now": NOW, "base": "b" * 40, "head": "h" * 40,
                        "merge": merge_sha, "number": number, "branch": f"factory/{task_id}",
                    },
                )
            for op_id, task_id, status in (("op_1", "tsk_pending", "started"), ("op_2", "tsk_unknown", "unknown")):
                conn.execute(
                    "INSERT INTO operations (id, task_id, release_id, kind, key, status, attempt, started_at) "
                    "VALUES (:id, :task, NULL, 'merge_pr', :key, :status, 1, :now)",
                    {"id": op_id, "task": task_id, "key": f"merge_pr:{task_id}:{'h' * 40}", "status": status, "now": NOW},
                )
        db.init_schema()
        store = TaskStore(db)
        queue = MergeQueue(store)
        with db.connection() as conn:
            for table, column in (("tasks", "merge_ready_at"), ("tasks", "merge_check"), ("scheduler", "merge_task_id")):
                assert conn.fetchone(f"SELECT COUNT(*) AS n FROM {table} WHERE {column} IS NOT NULL")["n"] == 0
            state = queue.state(conn)
        assert state.slot_task_id in ("tsk_merged", "tsk_pending", "tsk_unknown")
        assert {(entry.task_id, entry.state) for entry in state.entries} == {
            ("tsk_merged", "verifying"), ("tsk_pending", "merging"), ("tsk_unknown", "merging"),
        }
        with db.transaction() as conn:
            reason = queue.claim(conn, "tsk_waiting", datetime.now(timezone.utc))
        assert reason is not None and reason.startswith("Место слияния занято")
        first = dump(db)
        db.init_schema()
        assert dump(db) == first
        with db.connection() as conn:
            assert conn.fetchone("SELECT merge_ready_at FROM tasks WHERE id = 'tsk_waiting'")["merge_ready_at"] is not None
    finally:
        db.close()
