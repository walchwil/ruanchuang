"""Execute the checked-in Kotlin migration/DAO SQL against real temporary SQLite files.

Run: python test/check_room_migrations.py
This verifies data/schema retention and delete-marker persistence. Android's
Room runtime and WorkManager scheduling still require an instrumented device test.
"""

import json
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DB_SOURCE = ROOT / "help_stu_agent/app/src/main/java/com/example/help_stu_agent/data/db"
SCHEMAS = ROOT / "help_stu_agent/app/schemas/com.example.help_stu_agent.data.db.AppDatabase"


def schema(version):
    return json.loads((SCHEMAS / f"{version}.json").read_text(encoding="utf-8"))["database"]


def migration_sql():
    source = (DB_SOURCE / "AppDatabase.kt").read_text(encoding="utf-8")
    headers = list(re.finditer(r"private val MIGRATION_(\d+)_(\d+)", source))
    result = {}
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(source)
        block = source[header.end():end]
        result[int(header[1])] = [
            triple or single
            for triple, single in re.findall(
                r'db\.execSQL\(\s*(?:"""(.*?)"""\.trimIndent\(\)|"([^"\n]*)")\s*\)',
                block, re.S,
            )
        ]
    return result


def dao_sql(method, filename="MeetingMinutesDao.kt"):
    source = (DB_SOURCE / filename).read_text(encoding="utf-8")
    queries = re.findall(
        r'@Query\(\s*(?:"""(.*?)"""|"([^"\n]*)")\s*\)\s*(?:suspend\s+)?fun\s+(\w+)',
        source, re.S,
    )
    return next(triple or single for triple, single, name in queries if name == method)


class RoomMigrationSqlCheck(unittest.TestCase):
    def test_card_large_body_projection_chunks_and_wrong_synced_flag_preserve_facts(self):
        entity = next(e for e in schema(16)["entities"] if e["tableName"] == "knowledge_cards")
        original = json.dumps({"key_concepts": "汉😀" * 400000}, ensure_ascii=False)
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-card-body-", dir=test_root) as directory:
            with closing(sqlite3.connect(Path(directory) / "check.db")) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "knowledge_cards"))
                db.execute("INSERT INTO knowledge_cards (id,createdAt,rawJson,userId,serverSynced) VALUES ('large',1,?,7,1)", (original,))
                for method in ("getAll", "getById", "observeAll", "observeForUser"):
                    result = db.execute(dao_sql(method, "KnowledgeCardDao.kt"), {"id": "large", "userId": 7})
                    columns = [column[0] for column in result.description]
                    row = result.fetchone()
                    self.assertEqual(row[columns.index("rawJson")], "")
                    self.assertEqual(row[columns.index("serverSynced")], 0)
                size = db.execute(dao_sql("bodyLength", "KnowledgeCardDao.kt"), {"id": "large"}).fetchone()[0]
                chunks = [db.execute(dao_sql("bodyChunk", "KnowledgeCardDao.kt"), {"id": "large", "start": start, "size": 65536}).fetchone()[0]
                    for start in range(1, size + 1, 65536)]
                self.assertTrue(all(0 < len(chunk) <= 65536 for chunk in chunks))
                self.assertEqual(b"".join(chunks).decode("utf-8"), original)
                db.execute(dao_sql("pruneSyncedMetadata", "KnowledgeCardDao.kt"), {"userId": 7, "maxRecords": 0, "protectedIds": ""})
                self.assertEqual(db.execute("SELECT rawJson FROM knowledge_cards WHERE id='large'").fetchone()[0], original)
                db.execute("UPDATE knowledge_cards SET rawJson='small body'")
                result = db.execute(dao_sql("getById", "KnowledgeCardDao.kt"), {"id": "large"})
                columns = [column[0] for column in result.description]
                self.assertEqual(result.fetchone()[columns.index("rawJson")], "small body")

    def test_elite_large_body_reads_are_chunked_and_pending_references_cannot_be_evicted(self):
        entity = next(e for e in schema(16)["entities"] if e["tableName"] == "elite_ideas")
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        original = json.dumps([{"title": "旧正文", "description": "汉😀" * 400000}], ensure_ascii=False)
        with tempfile.TemporaryDirectory(prefix="room-elite-body-", dir=test_root) as directory:
            path = Path(directory) / "check.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "elite_ideas"))
                db.execute("INSERT INTO elite_ideas (id,category,title,description,instancesJson,createdAt,userId,serverSynced,cachedAt) VALUES ('legacy','c','t','d',?,1,7,1,1)", (original,))
                for method in ("getAll", "getById", "observeAll", "observeForUser", "observeByDate", "observeDateForUser"):
                    result = db.execute(dao_sql(method, "EliteIdeaDao.kt"), {"id": "legacy", "userId": 7, "startMillis": 0, "endMillis": 2})
                    columns = [c[0] for c in result.description]
                    rows = result.fetchall()
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0][columns.index("instancesJson")], "")
                    self.assertEqual(rows[0][columns.index("serverSynced")], 0)
                size = db.execute(dao_sql("legacyBodyLength", "EliteIdeaDao.kt"), {"id": "legacy"}).fetchone()[0]
                self.assertGreater(size, 2 * 1024 * 1024)
                chunks = []
                for start in range(1, size + 1, 64 * 1024):
                    chunk = db.execute(dao_sql("legacyBodyChunk", "EliteIdeaDao.kt"), {"id": "legacy", "start": start, "size": 64 * 1024}).fetchone()[0]
                    self.assertLessEqual(len(chunk), 64 * 1024)
                    chunks.append(chunk)
                self.assertEqual(b"".join(chunks).decode("utf-8"), original)
                # A legacy body is protected even if an old version incorrectly marked it synced.
                db.execute(dao_sql("pruneSyncedMetadata", "EliteIdeaDao.kt"), {"userId": 7, "maxRecords": 0, "protectedIds": ""})
                self.assertEqual(db.execute("SELECT instancesJson FROM elite_ideas WHERE id='legacy'").fetchone()[0], original)
                # A durable reference remains protected even if the confirmation flag is wrong.
                db.execute("UPDATE elite_ideas SET instancesJson='', pendingBodyPath='private-pending.json'")
                db.execute(dao_sql("pruneSyncedMetadata", "EliteIdeaDao.kt"), {"userId": 7, "maxRecords": 0, "protectedIds": ""})
                db.commit()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT pendingBodyPath FROM elite_ideas WHERE id='legacy'").fetchone()[0], "private-pending.json")

    def test_tree_metadata_eviction_preserves_pending_unknown_and_open_detail(self):
        entity = next(e for e in schema(15)["entities"] if e["tableName"] == "knowledge_tree")
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-tree-", dir=test_root) as directory:
            path = Path(directory) / "check.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "knowledge_tree"))
                for identity, owner, synced, timestamp in (
                    ("server_1", 7, 1, 1), ("server_2", 7, 1, 100),
                    ("server_3", 7, 1, 0), ("pending", 7, 0, 1),
                    ("server_legacy", 7, 0, 1), ("unknown", None, 0, 1),
                    ("other", 8, 1, 1),
                ):
                    row = {f["columnName"]: 0 if f["affinity"] == "INTEGER" else "" for f in entity["fields"]}
                    row.update(id=identity, userId=owner, serverSynced=synced, createdAt=timestamp, jsonPath="durable.json")
                    names = ",".join(f"`{name}`" for name in row)
                    db.execute(f"INSERT INTO knowledge_tree ({names}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
                db.execute(dao_sql("pruneSyncedMetadata", "KnowledgeTreeDao.kt"), {
                    "userId": 7, "maxRecords": 1, "protectedIds": "server_3"})
                db.commit()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual({r[0] for r in db.execute("SELECT id FROM knowledge_tree")},
                    {"server_2", "server_3", "pending", "server_legacy", "unknown", "other"})
                self.assertEqual(db.execute("SELECT jsonPath FROM knowledge_tree WHERE id='pending'").fetchone()[0], "durable.json")

    def test_photo_metadata_eviction_preserves_pending_originals_and_unknown_owners(self):
        entity = next(e for e in schema(14)["entities"] if e["tableName"] == "photo_logs")
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-photo-", dir=test_root) as directory:
            path = Path(directory) / "check.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "photo_logs"))
                for index in entity["indices"]:
                    db.execute(index["createSql"].replace("${TABLE_NAME}", "photo_logs"))
                for identity, owner, synced, timestamp, complete, needs in (
                    ("old", 7, 1, 1, 1, 0), ("recent", 7, 1, 100, 1, 0),
                    ("pending", 7, 0, 1, 0, 1), (None, 7, 0, 1, 1, 0),
                    ("unknown", 0, 0, 1, 1, 0), ("other", 8, 1, 1, 1, 0),
                ):
                    db.execute("INSERT INTO photo_logs (userId,fileName,localUri,createdAt,stableId,serverSynced,analysisComplete,needsAnalysis,byteSize) VALUES (?,'kept.png','kept-uri',?,?,?,?,?,0)",
                        (owner, timestamp, identity, synced, complete, needs))
                db.execute(dao_sql("pruneSyncedMetadata", "PhotoLogDao.kt"), {"userId": 7, "maxRecords": 1})
                db.commit()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual({row[0] for row in db.execute("SELECT stableId FROM photo_logs")}, {"recent", "pending", None, "unknown", "other"})
                pending = db.execute(dao_sql("getPending", "PhotoLogDao.kt"), {"userId": 7}).fetchall()
                self.assertEqual(len(pending), 2)
                self.assertEqual({row[3] for row in pending}, {"kept-uri"})
                self.assertEqual(len(db.execute(dao_sql("getUploadedDates", "PhotoLogDao.kt"), {"userId": 7}).fetchall()), 1)

    def test_every_known_schema_upgrades_without_losing_records(self):
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        migrations = migration_sql()
        target_version = int(re.search(r"version\s*=\s*(\d+)", (DB_SOURCE / "AppDatabase.kt").read_text(encoding="utf-8"))[1])
        target = schema(target_version)
        with tempfile.TemporaryDirectory(prefix="room-migration-", dir=test_root) as directory:
            for version in range(2, target_version):
                with self.subTest(version=version):
                    path = Path(directory) / f"v{version}.db"
                    before = {}
                    with closing(sqlite3.connect(path)) as db:
                        db.row_factory = sqlite3.Row
                        for entity in schema(version)["entities"]:
                            table = entity["tableName"]
                            db.execute(entity["createSql"].replace("${TABLE_NAME}", table))
                            for index in entity["indices"]:
                                db.execute(index["createSql"].replace("${TABLE_NAME}", table))
                            row = {
                                field["columnName"]: 7 if field["affinity"] == "INTEGER" else f"kept_{table}_{field['columnName']}"
                                for field in entity["fields"]
                            }
                            # Ordinary live records must not be treated as deleted or already synced.
                            for flag in ("serverSynced", "pendingDelete"):
                                if flag in row:
                                    row[flag] = 0
                            names = ",".join(f"`{name}`" for name in row)
                            db.execute(f"INSERT INTO `{table}` ({names}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
                            before[table] = row
                        for current in range(version, target_version):
                            self.assertIn(current, migrations)
                            for sql in migrations[current]:
                                db.execute(sql)
                        for entity in target["entities"]:
                            table = entity["tableName"]
                            actual = {row["name"]: row for row in db.execute(f"PRAGMA table_info(`{table}`)")}
                            for field in entity["fields"]:
                                column = actual[field["columnName"]]
                                self.assertEqual(column["type"], field["affinity"])
                                self.assertEqual(bool(column["notnull"]), field["notNull"])
                            self.assertEqual(set(actual), {field["columnName"] for field in entity["fields"]})
                            if table in before:
                                retained = dict(db.execute(f"SELECT * FROM `{table}`").fetchone())
                                for name, value in before[table].items():
                                    self.assertEqual(retained[name], value)
                        # Upgrade must retain unknown legacy ownership, never guess the current account.
                        for table, filename, method in (
                            ("knowledge_cards", "KnowledgeCardDao.kt", "observeForUser"),
                            ("knowledge_tree", "KnowledgeTreeDao.kt", "listRecentForUser"),
                        ):
                            self.assertEqual(db.execute(f"SELECT userId FROM {table}").fetchone()[0], before[table].get("userId"))
                            db.execute(f"UPDATE {table} SET userId = 7")
                            query = dao_sql(method, filename)
                            self.assertEqual(len(db.execute(query, {"userId": 7, "limit": 20}).fetchall()), 1)
                            self.assertEqual(db.execute(query, {"userId": 8, "limit": 20}).fetchall(), [])
                        # Execute the real Elite cache eviction query: selected-day, pending,
                        # unknown-owner and other-account records must survive eviction.
                        db.executemany(
                            "INSERT INTO elite_ideas (id,category,title,description,instancesJson,createdAt,userId,serverSynced,cachedAt) VALUES (?,'c','t','d','',1,?,?,?)",
                            [
                                ("elite-old", 7, 1, 1), ("elite-new", 7, 1, 2),
                                ("elite-selected", 7, 1, 0), ("elite-pending", 7, 0, 3),
                                ("elite-unknown", None, 0, 0), ("elite-other", 8, 1, 4),
                            ],
                        )
                        db.execute(dao_sql("pruneSyncedMetadata", "EliteIdeaDao.kt"), {
                            "userId": 7, "maxRecords": 1, "protectedIds": "elite-selected",
                        })
                        remaining = {row[0] for row in db.execute("SELECT id FROM elite_ideas")}
                        self.assertNotIn("elite-old", remaining)
                        self.assertTrue({"elite-new", "elite-selected", "elite-pending", "elite-unknown", "elite-other"} <= remaining)
                        # Version 2/3 did not yet have meetings; insert a normal record from the generated schema.
                        if "meeting_minutes" not in before:
                            entity = next(e for e in target["entities"] if e["tableName"] == "meeting_minutes")
                            fields = entity["fields"]
                            values = [0 if f["columnName"] in ("pendingDelete", "serverSynced") else (7 if f["affinity"] == "INTEGER" else f"kept_meeting_minutes_{f['columnName']}") for f in fields]
                            names = ",".join(f"`{f['columnName']}`" for f in fields)
                            db.execute(f"INSERT INTO meeting_minutes ({names}) VALUES ({','.join('?' for _ in fields)})", values)
                        self.assertEqual(db.execute("SELECT pendingDelete FROM meeting_minutes").fetchone()[0], 0)
                        db.execute(dao_sql("markPendingDelete"), {"id": "kept_meeting_minutes_id"})
                        db.commit()
                    # Close and reopen the actual file, proving the marker survives loss of process/cache state.
                    with closing(sqlite3.connect(path)) as db:
                        params = {"userId": 7, "id": "kept_meeting_minutes_id", "limit": 10, "keyword": "kept"}
                        for method in ("observeAll", "observeByUserId", "getAll", "getRecentByUserId", "search"):
                            self.assertEqual(db.execute(dao_sql(method), params).fetchall(), [], method)
                        self.assertEqual(len(db.execute(dao_sql("getPendingDeletes"), params).fetchall()), 1)
                        self.assertEqual(db.execute(dao_sql("getPendingDeletes"), {"userId": 8}).fetchall(), [])
                        self.assertEqual(db.execute("SELECT rawText, minutesMarkdown FROM meeting_minutes").fetchone(), ("", ""))

    def test_sparky_generation_intent_and_body_survive_eviction_and_restart(self):
        target_version = int(re.search(r"version\s*=\s*(\d+)", (DB_SOURCE / "AppDatabase.kt").read_text(encoding="utf-8"))[1])
        entity = next(e for e in schema(target_version)["entities"] if e["tableName"] == "sparky_link_logs")
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-sparky-", dir=test_root) as directory:
            path = Path(directory) / "check.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "sparky_link_logs"))
                for index in entity["indices"]:
                    db.execute(index["createSql"].replace("${TABLE_NAME}", "sparky_link_logs"))
                for identity, timestamp, owner, synced, insight, concepts, request in (
                    ("old", 10, 7, 1, "", "", None), ("recent", 100, 7, 1, "", "", None),
                    ("visible", 1, 7, 1, "", "", None), ("pending", 1, 7, 0, "", "", '{"date_a":"2026-09-01"}'),
                    ("body", 1, 7, 0, "i", "complete", None), ("flagged-body", 200, 7, 1, "i", "complete", None),
                    ("other", 300, 8, 1, "", "", None), (None, 400, 0, 0, "legacy", "original", None),
                ):
                    db.execute("INSERT INTO sparky_link_logs (userId,dateA,dateB,insight,concepts,createdAt,stableId,serverSynced,requestJson) VALUES (?,'2026-09-01','2026-09-02',?,?,?,?,?,?)",
                        (owner, insight, concepts, timestamp, identity, synced, request))
                db.execute(dao_sql("pruneSyncedMetadata", "SparkyLinkLogDao.kt"), {"userId": 7, "maxRecords": 1, "protectedIds": "visible"})
                db.commit()
            with closing(sqlite3.connect(path)) as db:
                remaining = {row[0] for row in db.execute("SELECT stableId FROM sparky_link_logs")}
                self.assertEqual(remaining, {"recent", "visible", "pending", "body", "flagged-body", "other", None})
                pending = db.execute(dao_sql("getByStableId", "SparkyLinkLogDao.kt"), {"stableId": "pending"}).fetchone()
                self.assertEqual(pending[-1], '{"date_a":"2026-09-01"}')
                self.assertEqual(db.execute("SELECT concepts FROM sparky_link_logs WHERE stableId='body'").fetchone()[0], "complete")
                self.assertTrue(all(row[1] == 7 for row in db.execute(dao_sql("getAllForUser", "SparkyLinkLogDao.kt"), {"userId": 7})))

    def test_card_eviction_and_calendar_account_filter_preserve_pending_and_legacy(self):
        target_version = int(re.search(r"version\s*=\s*(\d+)", (DB_SOURCE / "AppDatabase.kt").read_text(encoding="utf-8"))[1])
        entity = next(e for e in schema(target_version)["entities"] if e["tableName"] == "knowledge_cards")
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-card-cache-", dir=test_root) as directory:
            with closing(sqlite3.connect(Path(directory) / "check.db")) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "knowledge_cards"))
                for identity, timestamp, owner, synced, body in (
                    ("old", 10, 7, 1, ""), ("recent", 100, 7, 1, ""), ("editor", 1, 7, 1, ""),
                    ("pending", 500, 7, 0, "durable"), ("unconfirmed", 600, 7, 0, ""),
                    ("body-even-if-flagged", 700, 7, 1, "durable"), ("unknown", 800, None, 0, "legacy"),
                    ("other", 900, 8, 1, ""),
                ):
                    row = {f["columnName"]: 0 if f["affinity"] == "INTEGER" else "" for f in entity["fields"]}
                    row.update(id=identity, createdAt=timestamp, userId=owner, serverSynced=synced, rawJson=body)
                    names = ",".join(f"`{name}`" for name in row)
                    db.execute(f"INSERT INTO knowledge_cards ({names}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
                db.execute(dao_sql("pruneSyncedMetadata", "KnowledgeCardDao.kt"), {"userId": 7, "maxRecords": 1, "protectedIds": "editor"})
                remaining = {row[0] for row in db.execute("SELECT id FROM knowledge_cards")}
                self.assertEqual(remaining, {"recent", "editor", "pending", "unconfirmed", "body-even-if-flagged", "unknown", "other"})
                query = dao_sql("observeForUser", "KnowledgeCardDao.kt")
                self.assertNotIn("other", {row[0] for row in db.execute(query, {"userId": 7})})
                self.assertIn("unknown", {row[0] for row in db.execute(query, {"userId": 7})})

    def test_meeting_metadata_eviction_requires_ack_and_protects_pending_audio(self):
        target_version = int(re.search(r"version\s*=\s*(\d+)", (DB_SOURCE / "AppDatabase.kt").read_text(encoding="utf-8"))[1])
        entity = next(e for e in schema(target_version)["entities"] if e["tableName"] == "meeting_minutes")
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-meeting-cache-", dir=test_root) as directory:
            with closing(sqlite3.connect(Path(directory) / "check.db")) as db:
                db.execute(entity["createSql"].replace("${TABLE_NAME}", "meeting_minutes"))
                for identity, timestamp, owner, synced, deleted, body in (
                    ("old", 10, 7, 1, 0, ""), ("recent", 100, 7, 1, 0, ""),
                    ("audio-task", 1, 7, 1, 0, ""), ("pending-body", 3, 7, 1, 0, "durable"),
                    ("unacknowledged", 500, 7, 0, 0, ""), ("delete-marker", 600, 7, 1, 1, ""),
                    ("other-user", 700, 8, 1, 0, ""),
                ):
                    row = {f["columnName"]: 0 if f["affinity"] == "INTEGER" else "" for f in entity["fields"]}
                    row.update(id=identity, createdAt=timestamp, userId=owner, serverSynced=synced, pendingDelete=deleted, rawText=body)
                    names = ",".join(f"`{name}`" for name in row)
                    db.execute(f"INSERT INTO meeting_minutes ({names}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
                db.execute(dao_sql("pruneSyncedMetadata"), {"userId": 7, "maxRecords": 1, "protectedIds": "audio-task"})
                remaining = {row[0] for row in db.execute("SELECT id FROM meeting_minutes")}
                self.assertNotIn("old", remaining)
                self.assertEqual(remaining, {"recent", "audio-task", "pending-body", "unacknowledged", "delete-marker", "other-user"})

    def test_native_space_reclamation_preserves_facts_and_room_identity(self):
        target_version = int(re.search(r"version\s*=\s*(\d+)", (DB_SOURCE / "AppDatabase.kt").read_text(encoding="utf-8"))[1])
        target = schema(target_version)
        source = (ROOT / "help_stu_agent/app/src/main/java/com/example/help_stu_agent/data/sync/RoomMaintenanceWorker.kt").read_text(encoding="utf-8")
        commands = re.findall(r'db\.execSQL\("([^"]+)"\)', source)
        checkpoint = re.search(r'db\.query\("(PRAGMA wal_checkpoint\([^)]+\))"\)', source)[1]
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="room-reclaim-", dir=test_root) as directory:
            path = Path(directory) / "check.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute(f"PRAGMA user_version={target_version}")
                for entity in target["entities"]:
                    table = entity["tableName"]
                    db.execute(entity["createSql"].replace("${TABLE_NAME}", table))
                    row = {field["columnName"]: 7 if field["affinity"] == "INTEGER" else f"kept_{field['columnName']}" for field in entity["fields"]}
                    if "serverSynced" in row: row["serverSynced"] = 0
                    if table == "knowledge_cards": row["userId"] = None
                    names = ",".join(f"`{name}`" for name in row)
                    db.execute(f"INSERT INTO `{table}` ({names}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
                db.execute("CREATE TABLE room_master_table (id INTEGER PRIMARY KEY, identity_hash TEXT)")
                db.execute("INSERT INTO room_master_table VALUES (42, ?)", (target["identityHash"],))
                db.execute("CREATE TABLE disposable_cache (id INTEGER PRIMARY KEY, body BLOB)")
                db.executemany("INSERT INTO disposable_cache VALUES (?, ?)", ((i, bytes(2 * 1024 * 1024)) for i in range(8)))
                db.commit()
                db.execute(checkpoint).fetchall()
                size_before = path.stat().st_size
                db.execute("DELETE FROM disposable_cache WHERE id > 0")
                db.commit()
                tables = [entity["tableName"] for entity in target["entities"]] + ["room_master_table"]
                facts = {table: db.execute(f"SELECT * FROM `{table}`").fetchall() for table in tables}
                self.assertGreaterEqual(db.execute("PRAGMA freelist_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0], 8 * 1024 * 1024)
                db.execute(next(sql for sql in commands if "auto_vacuum=" in sql))
                db.execute(next(sql for sql in commands if sql == "VACUUM"))
                self.assertEqual(db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
                db.execute(checkpoint).fetchall()
                self.assertLess(path.stat().st_size, size_before / 2)
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], target_version)
                for table in tables:
                    self.assertEqual(db.execute(f"SELECT * FROM `{table}`").fetchall(), facts[table])
                # Verify the subsequent incremental path with the actual source command too.
                db.executemany("INSERT INTO disposable_cache VALUES (?, ?)", ((i, bytes(2 * 1024 * 1024)) for i in range(1, 5)))
                db.commit()
                db.execute(checkpoint).fetchall()
                size_expanded = path.stat().st_size
                db.execute("DELETE FROM disposable_cache WHERE id > 0")
                db.commit()
                db.execute(next(sql for sql in commands if "incremental_vacuum" in sql))
                db.execute(checkpoint).fetchall()
                self.assertLess(path.stat().st_size, size_expanded)
                for table in tables:
                    self.assertEqual(db.execute(f"SELECT * FROM `{table}`").fetchall(), facts[table])


if __name__ == "__main__":
    unittest.main()
