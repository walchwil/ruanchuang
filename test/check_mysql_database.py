"""Real MySQL validation against an isolated D: runtime, never a business server.

Supply MYSQL_VALIDATION_CONFIG pointing to the private test connection JSON.
Only localhost:13306 and a learning_validation* database are accepted.
"""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT)]


class MySQLCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = json.loads(Path(os.getenv("MYSQL_VALIDATION_CONFIG", ROOT / "data/test/mysql_validation.credentials.json")).read_text())
        if config.get("host") != "127.0.0.1" or config.get("port") != 13306 or not config.get("database", "").startswith("learning_validation"):
            raise RuntimeError("Refusing to test against a business database")
        cls.config = config
        import pymysql
        config["database"] = "learning_validation_" + str(time.time_ns())
        with pymysql.connect(**{key: value for key, value in config.items() if key != "database"}, autocommit=True) as admin:
            with admin.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE {config['database']} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        from sqlalchemy.engine import URL
        cls.url = URL.create("mysql+pymysql", username=config["user"], password=config["password"],
            host=config["host"], port=config["port"], database=config["database"]).render_as_string(hide_password=False)
        os.environ.update(DATABASE_URL=cls.url, JWT_SECRET_KEY="isolated-mysql-validation-signing-key",
            LEARNING_DB_INTERNAL_TOKEN="isolated-mysql-validation-service")
        from main import app
        from fastapi.testclient import TestClient
        from database import engine, SessionLocal, UserInformation
        import utils
        cls.engine = engine
        cls.files = tempfile.TemporaryDirectory(prefix="mysql-check-", dir=ROOT / "data/test")
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            for owner in (1, 2):
                if db.get(UserInformation, owner) is None: db.add(UserInformation(id=owner, email=f"mysql-{owner}@test"))
            db.commit()
        cls.headers = {"Authorization": "Bearer " + utils.create_access_token({"sub": "mysql-1@test", "user_id": 1})}

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def test_schema_legacy_fk_indexes_and_migrations_are_repeatable(self):
        from database import ensure_schema_compatibility, ensure_legacy_parent_indexes
        from sqlalchemy import inspect
        ensure_legacy_parent_indexes()
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        inspector = inspect(self.engine)
        for table, column in (("daily_briefs", "created_at"), ("user_screenshots", "upload_date")):
            self.assertTrue(any(index["column_names"][:1] == [column] for index in inspector.get_indexes(table)))
        for table, columns in (("daily_briefs", ["user_id", "created_at", "id"]),
            ("daily_brief_requests", ["user_id", "daily_brief_id"])):
            self.assertTrue(any(index["column_names"][:len(columns)] == columns for index in inspector.get_indexes(table)))
        created = next(column for column in inspector.get_columns("knowledge_tree_questions") if column["name"] == "created_at")
        self.assertEqual(created["type"].fsp, 6)

    def test_mysql_meeting_publication_preserves_edits_and_delete_wins_concurrent_replays(self):
        from concurrent.futures import ThreadPoolExecutor
        import utils
        foreign = {"Authorization": "Bearer " + utils.create_access_token({"sub": "mysql-2@test", "user_id": 2})}
        memo_id = "mysql-meeting-" + str(time.time_ns())
        payload = {"id": memo_id, "user_id": 1, "minutes_markdown": "generated", "topic": "课堂😀"}
        first = self.client.post("/api/v1/meeting-memos/initial", headers=self.headers, json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        edited = self.client.post("/api/v1/meeting-memos", headers=self.headers, json={**payload, "minutes_markdown": "later edit"})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(self.client.post("/api/v1/meeting-memos/initial", headers=self.headers, json=payload).json(), edited.json())
        self.assertEqual(self.client.get(f"/api/v1/meeting-memos/{memo_id}", headers=foreign).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/v1/meeting-memos/{memo_id}", headers=foreign).status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/meeting-memos/{memo_id}", headers=self.headers).status_code, 200)
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(self.client.post, "/api/v1/meeting-memos/initial", headers=self.headers, json=payload),
                pool.submit(self.client.delete, f"/api/v1/meeting-memos/{memo_id}", headers=self.headers),
                pool.submit(self.client.post, "/api/v1/meeting-memos", headers=self.headers, json=payload)]
            self.assertTrue(all(future.result(10).status_code in {200, 410} for future in futures))
        self.assertEqual(self.client.get(f"/api/v1/meeting-memos/{memo_id}", headers=self.headers).status_code, 404)
        self.assertEqual(self.client.post("/api/v1/meeting-memos/initial", headers=self.headers, json=payload).status_code, 410)
        unknown = {**payload, "id": memo_id + "-pending"}
        self.assertEqual(self.client.delete(f"/api/v1/meeting-memos/{unknown['id']}", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/meeting-memos/initial", headers=self.headers, json=unknown).status_code, 410)

    def test_mysql_auth_isolation_long_metadata_and_idempotent_source_receipts(self):
        identity = "mysql-source-" + str(time.time_ns())
        body = {"user_id": 1, "client_request_id": identity, "file_name": "中文原件" * 600,
            "file_path": "original/" + "课程" * 700, "upload_date": "2026-10-04", "processed_status": "Done"}
        first = self.client.post("/api/v1/source-documents", headers=self.headers, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        repeated = self.client.post("/api/v1/source-documents", headers=self.headers, json=body)
        self.assertEqual(first.json()["id"], repeated.json()["id"])
        self.assertEqual(first.json()["file_name"], body["file_name"])
        import utils
        foreign = {"Authorization": "Bearer " + utils.create_access_token({"sub": "mysql-2@test", "user_id": 2})}
        self.assertEqual(self.client.get(f"/api/v1/source-documents/{first.json()['id']}", headers=foreign).status_code, 404)
        result = self.client.get("/api/v1/source-documents", headers=foreign)
        self.assertNotIn(first.json()["id"], [row["id"] for row in result.json()])

    def test_mysql_microsecond_acceptance_and_clear_receipts(self):
        request_id = "mysql-question-" + str(time.time_ns())
        body = {"session_id": request_id, "user_id": 1, "client_request_id": request_id, "tree_id": "tree",
            "node_id": "node", "query": "模糊的问题", "answer": "完整回答", "accepted_at": "2026-10-04T00:00:00.123456Z"}
        first = self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertIn("123456", first.json()["created_at"])
        repeated = self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=body)
        self.assertEqual(first.json()["id"], repeated.json()["id"])
        response = self.client.delete(f"/api/v1/knowledge-tree/sessions/{request_id}", headers=self.headers,
            params={"user_id": 1, "tree_id": "tree", "cleared_before": "2026-10-04T00:00:00.123456Z"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=body).status_code, 410)

    def test_mysql_original_question_upgrade_enrichment_and_immutable_archive(self):
        import copy
        from database import ensure_schema_compatibility
        from sqlalchemy import inspect, text
        from run.services.knowledge_questions import KnowledgeQuestionStore
        # Upgrade an existing MySQL receipt table, preserving its old rows and hashes.
        with self.engine.begin() as connection:
            connection.execute(text("ALTER TABLE knowledge_tree_question_requests DROP COLUMN archive_client_request_id"))
            connection.execute(text("ALTER TABLE knowledge_tree_question_requests DROP COLUMN archive_request"))
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        self.assertTrue({"archive_client_request_id", "archive_request"} <= {
            column["name"] for column in inspect(self.engine).get_columns("knowledge_tree_question_requests")})
        request = {"session_id": "mysql-origin-" + str(time.time_ns()), "user_id": 1, "tree_id": "课程根节点",
            "map_id": 10, "node_id": "node", "node_title": "当前节点", "node_path": ["课堂", "当前节点"],
            "source": "lesson.pdf", "query": "这个为什么？🧠", "save_analysis": False, "client_request_id": "mobile-original"}
        store = KnowledgeQuestionStore(Path(self.files.name) / request["session_id"])
        identity = store.accept(request)
        store.run(identity, lambda value: {"query": value["query"], "answer": "原始完整回答", "retrieved_node_ids": []})
        body = store.question(identity)
        legacy = {key: value for key, value in body.items() if not key.startswith("archive_")}
        first = self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=legacy)
        self.assertEqual(first.status_code, 200, first.text)
        enriched = self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=body)
        self.assertEqual(enriched.status_code, 200, enriched.text)
        self.assertEqual(enriched.json()["id"], first.json()["id"])
        self.assertEqual(enriched.json()["archive_request"], body["archive_request"])
        self.assertEqual(enriched.json()["archive_client_request_id"], "mobile-original")
        changed = copy.deepcopy(body)
        changed["archive_request"]["save_analysis"] = True
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=changed).status_code, 409)
        archive_path = f"/api/v1/knowledge-tree/sessions/{body['session_id']}/archive"
        archive = self.client.get(archive_path, headers=self.headers, params={"user_id": 1, "tree_id": request["tree_id"], "node_id": "node"})
        self.assertEqual(archive.status_code, 200, archive.text)
        self.assertEqual(len(archive.json()["items"]), 1)
        self.assertEqual(archive.json()["items"][0]["archive_request"], body["archive_request"])
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=legacy).json()["id"], first.json()["id"])
        self.assertEqual(self.client.get(archive_path, headers=self.headers, params={"user_id": 2, "tree_id": request["tree_id"], "node_id": "node"}).status_code, 403)

    def test_named_job_lock_excludes_another_connection_and_releases(self):
        from run.services.job_coordination import coordinate_job
        from unittest.mock import patch
        import pymysql
        import hashlib
        path = Path(self.files.name) / "execution.json"
        key = "edu:" + hashlib.sha256(path.resolve().with_suffix(".lock").relative_to(ROOT).as_posix().encode()).hexdigest()[:60]
        with patch.dict(os.environ, {"JOB_DATABASE_URL": self.url, "JOB_STORAGE_ROOT": str(ROOT)}):
            with coordinate_job(path):
                with pymysql.connect(**self.config) as other:
                    with other.cursor() as cursor:
                        cursor.execute("SELECT GET_LOCK(%s, 0)", (key,))
                        self.assertEqual(cursor.fetchone()[0], 0)
            with pymysql.connect(**self.config) as other:
                with other.cursor() as cursor:
                    cursor.execute("SELECT GET_LOCK(%s, 0)", (key,))
                    self.assertEqual(cursor.fetchone()[0], 1)
                    cursor.execute("SELECT RELEASE_LOCK(%s)", (key,))

    def test_mysql_uploaded_tree_scope_join_and_repeatable_origin_lookup_upgrade(self):
        import hashlib
        from sqlalchemy import text, inspect
        from database import ensure_schema_compatibility
        from run.services.knowledge_questions import KnowledgeQuestionStore
        local_id = "mysql-local-" + str(time.time_ns())
        request = {"session_id": f"tree_chat_{local_id}_1", "user_id": 1, "tree_id": "课程根节点", "map_id": None,
            "node_id": "node", "query": "之前的问题", "save_analysis": False, "client_request_id": "original-local"}
        store = KnowledgeQuestionStore(Path(self.files.name) / local_id)
        identity = store.accept(request)
        store.run(identity, lambda value: {"query": value["query"], "answer": "原始回答"})
        posted = self.client.post("/api/v1/knowledge-tree/questions", headers=self.headers, json=store.question(identity))
        self.assertEqual(posted.status_code, 200, posted.text)
        body = {"user_id": 1, "client_request_id": hashlib.sha256(local_id.encode()).hexdigest(), "map_json": {"id": request["tree_id"]}}
        uploaded = self.client.post("/api/v1/knowledge-maps", headers=self.headers, json=body)
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        scope = {"session_id": f"tree_chat_server_{uploaded.json()['id']}_1", "user_id": 1, "tree_id": request["tree_id"],
            "map_id": uploaded.json()["id"], "include_trajectory": True}
        before = self.client.get("/api/v1/knowledge-tree/scopes", headers=self.headers, params=scope)
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(len(before.json()["scopes"]), 2)
        self.assertEqual(before.json()["recent_questions"][0]["query"], request["query"])
        with self.engine.begin() as connection:
            connection.execute(text("ALTER TABLE knowledge_tree_sessions DROP INDEX idx_question_session_origin"))
            connection.execute(text("ALTER TABLE knowledge_tree_sessions DROP COLUMN archive_map_request_id"))
            connection.execute(text("ALTER TABLE knowledge_tree_sessions DROP COLUMN archive_session_id"))
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        after = self.client.get("/api/v1/knowledge-tree/scopes", headers=self.headers, params=scope)
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json(), before.json())
        self.assertTrue(any(index["column_names"] == ["user_id", "tree_id", "archive_map_request_id"]
            for index in inspect(self.engine).get_indexes("knowledge_tree_sessions")))
        self.assertEqual(self.client.get("/api/v1/knowledge-tree/scopes", headers=self.headers, params={**scope, "user_id": 2}).status_code, 403)

    def test_two_processes_do_not_generate_the_same_pdf_twice(self):
        from run.services.pdf_jobs import PdfJobStore
        import io
        store = PdfJobStore(Path(self.files.name) / "shared-jobs")
        job_id = store.submit(io.BytesIO(b"test PDF input"), "lesson.pdf", 1, "shared-request")
        script = '''import json,sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from run.services.pdf_jobs import PdfJobStore
store=PdfJobStore(sys.argv[2])
def generate(body,filename):
    with (Path(sys.argv[2])/"calls").open("a") as log:log.write("generated\\n")
    time.sleep(.4)
    return {"tree":{"id":"root","title":"recovered"}}
store.run(sys.argv[3],generate)
'''
        environment = {**os.environ, "JOB_DATABASE_URL": self.url, "JOB_STORAGE_ROOT": str(ROOT)}
        processes = [subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(store.directory), job_id], env=environment,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for process in processes:
            output, error = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, error.decode(errors="replace"))
        self.assertEqual((store.directory / "calls").read_text().splitlines(), ["generated"])
        self.assertEqual(store.result(job_id, 1)["title"], "recovered")

    def test_mysql_dump_backup_restore_and_import_preserves_business_rows(self):
        from DB.backup import create_backup, restore_backup, verify_backup
        import pymysql
        config = self.config
        binary = ROOT / ".mysql/mysql-8.0.43-winx64/bin"
        source = Path(self.files.name) / "backup-source"
        (source / "data").mkdir(parents=True)
        (source / "data/original.pdf").write_bytes(b"owned original")
        backup = source / "backup.tar.gz"
        environment = {**os.environ, "MYSQL_PWD": config["password"]}
        connection = ["--host=127.0.0.1", "--port=13306", "--user=" + config["user"]]
        def snapshot(target):
            with target.open("wb") as output:
                subprocess.run([str(binary / "mysqldump.exe"), *connection, "--single-transaction",
                    "--routines", "--events", "--triggers", "--hex-blob", "--set-gtid-purged=OFF",
                    "--no-tablespaces", config["database"]], env=environment, stdout=output, check=True)
        create_backup(source, backup, snapshot, "mysql")
        self.assertEqual(verify_backup(backup)["database"], "mysql")
        restored = restore_backup(backup, source / "restored")
        recovered_name = config["database"] + "_restored"
        with pymysql.connect(**{k: v for k, v in config.items() if k != "database"}, autocommit=True) as admin:
            with admin.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE {recovered_name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        try:
            with (restored / "database/database.sql").open("rb") as input_file:
                subprocess.run([str(binary / "mysql.exe"), *connection, recovered_name],
                    env=environment, stdin=input_file, check=True)
            with pymysql.connect(**{**config, "database": recovered_name}) as recovered:
                with recovered.cursor() as cursor:
                    cursor.execute("SELECT id, email FROM user_information ORDER BY id")
                    self.assertEqual(cursor.fetchall(), ((1, "mysql-1@test"), (2, "mysql-2@test")))
            self.assertEqual((restored / "data/original.pdf").read_bytes(), b"owned original")
        finally:
            with pymysql.connect(**{k: v for k, v in config.items() if k != "database"}, autocommit=True) as admin:
                with admin.cursor() as cursor: cursor.execute(f"DROP DATABASE {recovered_name}")

    def test_classroom_inputs_use_latest_proven_card_and_archive_day(self):
        daily = {"user_id": 1, "client_request_id": "mysql-classroom", "created_at": "2026-10-01T23:59:59Z",
            "posterior_insight": "old", "key_concepts": "old class text", "source_handouts": "lesson", "origin": "PDF"}
        first = self.client.post("/api/v1/daily-briefs", headers=self.headers, json=daily)
        self.assertEqual(first.status_code, 200, first.text)
        body = {"id": "mysql-classroom_card", "user_id": 1, "created_at": daily["created_at"],
            "raw_json": {"data": {"key_concepts": "latest class reflection", "target_date": "2030-01-01"}}}
        self.assertEqual(self.client.post("/api/v1/knowledge-cards", headers=self.headers, json=body).status_code, 200)
        response = self.client.get("/api/v1/daily-briefs/learning-inputs", headers=self.headers,
            params={"user_id": 1, "target_date": "2026-10-01"})
        self.assertEqual(response.status_code, 200, response.text)
        item = next(item for item in response.json() if item["daily_brief_id"] == first.json()["id"])
        self.assertEqual(item["brief"]["key_concepts"], "latest class reflection")
        self.assertEqual(item["brief"]["target_date"], "2026-10-01")
        from sqlalchemy import event
        statements = []
        capture = lambda conn, cursor, sql, params, ctx, many: statements.append(sql)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            metadata = self.client.get("/api/v1/daily-briefs/learning-inputs", headers=self.headers,
                params={"user_id": 1, "include_body": "false", "after_id": first.json()["id"] - 1, "limit": 1})
            self.assertEqual(metadata.status_code, 200, metadata.text)
            self.assertEqual(len(metadata.json()), 1)
            archived = metadata.json()[0]
            self.assertIsNone(archived["brief"])
            self.assertEqual(archived["daily_brief_id"], item["daily_brief_id"])
            self.assertEqual(archived["target_date"], "2026-10-01")
            self.assertEqual(archived["archive_created_at"], "2026-10-01T23:59:59")
            self.assertTrue(all("daily_briefs.key_concepts" not in sql.split("FROM")[0] and
                "raw_json" not in sql.split("FROM")[0] for sql in statements))
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        selected = self.client.get("/api/v1/daily-briefs/learning-inputs", headers=self.headers,
            params={"user_id": 1, "after_id": archived["daily_brief_id"] - 1, "limit": 1})
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()[0]["brief"]["key_concepts"], "latest class reflection")
        self.assertEqual(self.client.get("/api/v1/daily-briefs/learning-inputs", headers=self.headers,
            params={"user_id": 2, "target_date": "2026-10-01"}).status_code, 403)

    def test_sparky_metadata_cursor_and_selected_body_are_compatible(self):
        from database import SessionLocal, SparkyLinkSnapshot
        from datetime import datetime, date
        from sqlalchemy import event
        with SessionLocal() as db:
            db.add_all([SparkyLinkSnapshot(id=f"mysql-sparky-{i:03d}", user_id=1, date_a=date(2026, 10, 2),
                date_b=date(2026, 10, 3), created_at=datetime(2026, 10, 4), insight="长摘要" * 5000,
                concepts="长正文" * 5000) for i in range(103)])
            db.commit()
        statements = []
        capture = lambda conn, cursor, sql, params, ctx, many: statements.append(sql)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            params = {"user_id": 1, "date_a": "2026-10-02", "date_b": "2026-10-03"}
            first = self.client.get("/api/v1/sparky-links", headers=self.headers, params=params)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(len(first.json()), 100)
            cursor = first.json()[-1]
            second = self.client.get("/api/v1/sparky-links", headers=self.headers,
                params={**params, "before_created_at": cursor["created_at"], "before_id": cursor["id"]})
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(len(second.json()), 3)
            self.assertEqual(len({row["id"] for row in first.json() + second.json()}), 103)
            selects = [sql for sql in statements if "FROM sparky_link_snapshots" in sql]
            self.assertEqual(len(selects), 2)
            self.assertTrue(all(".concepts" not in sql.split("FROM")[0] and ".insight" not in sql.split("FROM")[0] for sql in selects))
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        result = self.client.get("/api/v1/sparky-links/" + cursor["id"], headers=self.headers, params={"user_id": 1})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["concepts"], "长正文" * 5000)
        import utils
        foreign = {"Authorization": "Bearer " + utils.create_access_token({"sub": "mysql-2@test", "user_id": 2})}
        self.assertEqual(self.client.get("/api/v1/sparky-links/" + cursor["id"], headers=foreign, params={"user_id": 2}).status_code, 404)

    def test_reflection_receipt_compare_and_set_retry_and_later_edit(self):
        from run.services.card_reflections import digest
        body = {"id": "mysql-reflected-card", "user_id": 1, "created_at": "2026-10-01T00:00:00Z",
            "raw_json": {"key_concepts": "original"}}
        card = self.client.post("/api/v1/knowledge-cards", headers=self.headers, json=body).json()
        result = {"key_concepts": "reflected"}
        mutation = {"user_id": 1, "client_request_id": "mysql-reflection", "input_sha256": digest(body),
            "result_sha256": digest(result), "expected_revision": card["server_revision"], "raw_json": result}
        path = "/api/v1/knowledge-cards/mysql-reflected-card/reflection"
        self.assertEqual(self.client.post(path, headers=self.headers, json=mutation).status_code, 403)
        internal = {"X-Internal-Token": os.environ["LEARNING_DB_INTERNAL_TOKEN"]}
        first = self.client.post(path, headers=internal, json=mutation)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), self.client.post(path, headers=internal, json=mutation).json())
        self.client.post("/api/v1/knowledge-cards", headers=self.headers, json={**body, "raw_json": {"key_concepts": "newer edit"}})
        replay = self.client.post(path, headers=internal, json=mutation)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["superseded"])
        self.assertEqual(replay.json()["card"]["raw_json"], {"key_concepts": "newer edit"})


if __name__ == "__main__": unittest.main()
