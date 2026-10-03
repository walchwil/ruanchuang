package com.example.help_stu_agent

import android.content.ContentValues
import android.database.sqlite.SQLiteDatabase
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.core.app.ActivityScenario
import androidx.work.WorkManager
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.NetworkType
import androidx.work.WorkInfo
import androidx.work.workDataOf
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.EliteIdeaEntity
import com.example.help_stu_agent.data.db.KnowledgeCardEntity
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.repo.CardReflectionStorage
import com.example.help_stu_agent.data.repo.EliteIdeaRepository
import com.example.help_stu_agent.data.repo.KnowledgeCardRepository
import com.example.help_stu_agent.data.net.KnowledgeCardSnapshot
import com.google.gson.Gson
import com.google.gson.JsonObject
import com.example.help_stu_agent.data.sync.CardReflectionQueue
import com.example.help_stu_agent.data.sync.CardReflectionWorker
import com.example.help_stu_agent.data.sync.RoomMaintenanceWorker
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.io.File
import java.lang.reflect.Proxy
import java.util.UUID
import java.util.concurrent.TimeUnit

/** Runs Android SQLite, Room validation, CursorWindow, files and the real WorkManager scheduler. */
@RunWith(AndroidJUnit4::class)
class StorageRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext

    @Test fun allLegacySchemasMigrateWithoutDiscardingOriginalRowsOrInventingOwners() {
        for (version in 2..15) {
            val name = "runtime-migration-$version-${UUID.randomUUID()}.db"
            val path = context.getDatabasePath(name)
            path.parentFile!!.mkdirs()
            val schema = JSONObject(instrumentation.context.assets.open(
                "com.example.help_stu_agent.data.db.AppDatabase/$version.json").bufferedReader().use { it.readText() })
                .getJSONObject("database")
            val originals = mutableMapOf<String, ContentValues>()
            SQLiteDatabase.openOrCreateDatabase(path, null).use { db ->
                val entities = schema.getJSONArray("entities")
                for (i in 0 until entities.length()) {
                    val entity = entities.getJSONObject(i)
                    val table = entity.getString("tableName")
                    db.execSQL(entity.getString("createSql").replace("\${TABLE_NAME}", table))
                    val indices = entity.getJSONArray("indices")
                    for (j in 0 until indices.length()) db.execSQL(indices.getJSONObject(j).getString("createSql").replace("\${TABLE_NAME}", table))
                    val row = ContentValues()
                    val fields = entity.getJSONArray("fields")
                    for (j in 0 until fields.length()) {
                        val field = fields.getJSONObject(j)
                        if (field.getBoolean("notNull")) {
                            val column = field.getString("columnName")
                            if (field.getString("affinity") == "INTEGER") row.put(column, 1L)
                            else row.put(column, "original-$table-$column")
                        }
                    }
                    db.insertOrThrow(table, null, row)
                    originals[table] = row
                }
                val queries = schema.getJSONArray("setupQueries")
                for (i in 0 until queries.length()) db.execSQL(queries.getString(i))
                db.version = version
            }
            val migrated = AppDatabase.build(context, name)
            try {
                val db = migrated.openHelper.writableDatabase // Generated Room migration/schema validation.
                assertEquals(16, db.version)
                for ((table, row) in originals) db.query("SELECT * FROM `$table`").use { cursor ->
                    assertTrue("$version/$table original missing", cursor.moveToFirst())
                    for (column in row.keySet()) assertEquals("$version/$table/$column", row.getAsString(column), cursor.getString(cursor.getColumnIndexOrThrow(column)))
                    if (table in listOf("knowledge_cards", "knowledge_tree", "elite_ideas") && !row.containsKey("userId")) {
                        assertTrue("$version/$table unknown owner was assigned", cursor.isNull(cursor.getColumnIndexOrThrow("userId")))
                    }
                    assertFalse(cursor.moveToNext())
                }
            } finally { migrated.close(); context.deleteDatabase(name) }
        }
    }

    @Test fun nativeRoomPrunesOnlyRecoverableSummaries() = runBlocking {
        val name = "runtime-prune-${UUID.randomUUID()}.db"
        val db = AppDatabase.build(context, name)
        fun card(id: String, owner: Int?, body: String = "", synced: Boolean = true, time: Long = 1) =
            KnowledgeCardEntity(id, time, null, null, null, null, null, null, null, body, synced, owner)
        try {
            val dao = db.knowledgeCardDao()
            for (i in 1..215) dao.upsert(card("synced-$i", 1, time = i.toLong()))
            dao.upsert(card("pending", 1, "unique original", false))
            dao.upsert(card("unknown", null, "unknown original", false))
            dao.upsert(card("other-owner", 2))
            dao.pruneSyncedMetadata(1, 200, listOf("synced-1"))
            assertEquals(204, dao.getAll().size)
            assertEquals("unique original", dao.getById("pending")!!.rawJson)
            assertNull(dao.getById("unknown")!!.userId)
            assertNotNull(dao.getById("other-owner"))
            assertNotNull(dao.getById("synced-1"))
            assertNull(dao.getById("synced-2"))
        } finally { db.close(); context.deleteDatabase(name) }
    }

    @Test fun largePendingKnowledgeCardSurvivesOfflineReopenAndConfirmedCacheEviction() = runBlocking {
        val name = "runtime-card-${UUID.randomUUID()}.db"
        val root = File(context.cacheDir, "runtime-card-${UUID.randomUUID()}").also { it.mkdirs() }
        val original = """{"key_concepts":"${"课🙂".repeat(450_000)}"}"""
        var offline = true
        var remote: KnowledgeCardSnapshot? = null
        val api = Proxy.newProxyInstance(LearningApi::class.java.classLoader, arrayOf(LearningApi::class.java)) { _, method, args ->
            if (offline) throw java.io.IOException("offline native test")
            when (method.name) {
                "createKnowledgeCard" -> (args!![0] as KnowledgeCardSnapshot).copy(request_version = 1, server_revision = "native-confirmed").also { remote = it }
                "getKnowledgeCard" -> requireNotNull(remote)
                "getKnowledgeCardDates" -> emptyList<String>()
                else -> throw AssertionError("Unexpected card API: ${method.name}")
            }
        } as LearningApi
        var db = AppDatabase.build(context, name)
        fun repository() = KnowledgeCardRepository(db.knowledgeCardDao(), root, api, currentUserId = { 1 })
        try {
            db.knowledgeCardDao().upsert(KnowledgeCardEntity("large-card", 1, null, null, null, null, null, null, null, original, false, 1))
            assertEquals(1, db.knowledgeCardDao().getAll().size)
            assertTrue("Offline large card changed", original == repository().getById("large-card")!!.rawJson)
            repository().compactLegacyPayloads()
            assertNull(remote)
            db.close()
            db = AppDatabase.build(context, name)
            assertTrue("Large card lost on reopen", original == repository().getById("large-card")!!.rawJson)
            offline = false
            repository().compactLegacyPayloads()
            assertEquals(Gson().fromJson(original, JsonObject::class.java), remote!!.raw_json)
            assertTrue(db.knowledgeCardDao().getById("large-card")!!.serverSynced)
            root.listFiles()?.forEach { it.delete() }
            assertTrue("Confirmed card cannot restore after eviction", original == repository().getById("large-card")!!.rawJson)
        } finally { db.close(); context.deleteDatabase(name); root.deleteRecursively() }
    }

    @Test fun largeLegacyEliteBodyCrossesNativeCursorWindowInChunksAndSurvivesReopen() = runBlocking {
        val name = "runtime-large-${UUID.randomUUID()}.db"
        val root = File(context.filesDir, "runtime-large-${UUID.randomUUID()}").also { it.mkdirs() }
        val original = """[{"title":"large original","description":"${"课🙂".repeat(450_000)}"}]"""
        val api = Proxy.newProxyInstance(LearningApi::class.java.classLoader, arrayOf(LearningApi::class.java)) { _, _, _ ->
            throw AssertionError("Unknown-owner original must not use network")
        } as LearningApi
        var db = AppDatabase.build(context, name)
        fun repository() = EliteIdeaRepository(db.eliteIdeaDao(), File(root, "cache"), File(root, "images"),
            File(root, "legacy-images"), api, currentUserId = { 1 })
        try {
            db.eliteIdeaDao().upsert(EliteIdeaEntity("large-original", "category", "title", "description", original, 1))
            assertEquals("", db.eliteIdeaDao().getAll().single().instancesJson)
            assertTrue("Native chunk read changed original", original == repository().getById("large-original")!!.instancesJson)
            val compact = db.eliteIdeaDao().getById("large-original")!!
            assertNull(compact.userId)
            assertNotNull(compact.pendingBodyPath)
            assertEquals(0L, db.eliteIdeaDao().legacyBodyLength("large-original"))
            db.close()
            db = AppDatabase.build(context, name)
            assertTrue("Reopen changed original", original == repository().getById("large-original")!!.instancesJson)
        } finally { db.close(); context.deleteDatabase(name); root.deleteRecursively() }
    }

    @Test fun nativeAtomicReflectionIntentKeepsNetworkConstraintAndRetriesWrongAccount() {
        val storage = CardReflectionStorage(context)
        val task = storage.reserve(777_777, "runtime-card", """{"key_concepts":"original"}""", "runtime reflection ${UUID.randomUUID()}", "2026-10-01")
        val manager = WorkManager.getInstance(context)
        val uniqueName = "card_reflection_${task.userId}_${task.requestId}"
        val accountGuard = OneTimeWorkRequestBuilder<CardReflectionWorker>()
            .setInputData(workDataOf("owner" to task.userId, "request_id" to task.requestId)).build()
        ActivityScenario.launch(MainActivity::class.java).use { _ -> try {
            CardReflectionQueue.enqueue(context, task)
            CardReflectionQueue.enqueue(context, task)
            // Run the account guard without network constraints, since this emulator has unvalidated Wi-Fi.
            // The actual queue's CONNECTED constraint is inspected separately and remains unchanged.
            manager.enqueue(accountGuard).result.get(5, TimeUnit.SECONDS)
            val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(30)
            var attempted = false
            while (System.nanoTime() < deadline) {
                val works = manager.getWorkInfosForUniqueWork(uniqueName).get(5, TimeUnit.SECONDS)
                assertTrue(works.size <= 1)
                works.singleOrNull()?.let { assertEquals(NetworkType.CONNECTED, it.constraints.requiredNetworkType) }
                if ((manager.getWorkInfoById(accountGuard.id).get(5, TimeUnit.SECONDS)?.runAttemptCount ?: 0) > 0) { attempted = true; break }
                Thread.sleep(200)
            }
            assertTrue("Native WorkManager did not execute the account guard", attempted)
            assertEquals(1, manager.getWorkInfosForUniqueWork(uniqueName).get(5, TimeUnit.SECONDS).size)
            assertEquals(task, CardReflectionStorage(context).read(task.userId, task.requestId))
            assertEquals(task, storage.reserve(task.userId, task.cardId, """{"key_concepts":"new cache"}""", task.reflection, task.targetDate))
        } finally {
            manager.cancelUniqueWork(uniqueName).result.get(5, TimeUnit.SECONDS)
            manager.cancelWorkById(accountGuard.id).result.get(5, TimeUnit.SECONDS)
            storage.complete(task)
        } }
    }

    @Test fun realIdleMaintenanceWorkerReclaimsFreePagesWithoutDeletingFacts() = runBlocking {
        val db = AppDatabase.getInstance(context)
        val sqlite = db.openHelper.writableDatabase
        val id = "runtime-maintenance-${UUID.randomUUID()}"
        val protected = KnowledgeCardEntity(id, 1, null, null, null, null, null, null, null, "protected original", false, null)
        val manager = WorkManager.getInstance(context)
        val work = OneTimeWorkRequestBuilder<RoomMaintenanceWorker>().build()
        fun pragma(name: String) = sqlite.query("PRAGMA $name").use { cursor -> check(cursor.moveToFirst()); cursor.getLong(0) }
        try {
            // Explicitly reproduce an old database without automatic reclamation; Android may default to FULL.
            sqlite.execSQL("PRAGMA auto_vacuum=NONE")
            sqlite.execSQL("VACUUM")
            db.knowledgeCardDao().upsert(protected)
            db.eliteIdeaDao().upsert(EliteIdeaEntity(id, "test", "test", "test", "x".repeat(12 * 1024 * 1024), 1))
            db.eliteIdeaDao().deleteById(id)
            sqlite.query("PRAGMA wal_checkpoint(TRUNCATE)").use { it.moveToFirst() }
            val before = context.getDatabasePath("help_stu_agent.db").length()
            assertTrue("Legacy no-vacuum fixture did not leave enough free pages", pragma("freelist_count") * pragma("page_size") >= 8L * 1024 * 1024)
            ActivityScenario.launch(MainActivity::class.java).use { _ ->
                // Execute the same worker in a controlled foreground test; production keeps idle constraints.
                manager.enqueue(work).result.get(5, TimeUnit.SECONDS)
                val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(30)
                var state: WorkInfo.State? = null
                while (System.nanoTime() < deadline) {
                    state = manager.getWorkInfoById(work.id).get(5, TimeUnit.SECONDS)?.state
                    if (state?.isFinished == true) break
                    Thread.sleep(200)
                }
                assertEquals(WorkInfo.State.SUCCEEDED, state)
            }
            assertEquals("protected original", db.knowledgeCardDao().getById(id)!!.rawJson)
            assertNull(db.knowledgeCardDao().getById(id)!!.userId)
            assertEquals(2L, pragma("auto_vacuum"))
            assertTrue("Native SQLite file did not shrink", context.getDatabasePath("help_stu_agent.db").length() < before / 2)
        } finally {
            manager.cancelWorkById(work.id).result.get(5, TimeUnit.SECONDS)
            db.knowledgeCardDao().deleteById(id)
            db.eliteIdeaDao().deleteById(id)
        }
    }
}
