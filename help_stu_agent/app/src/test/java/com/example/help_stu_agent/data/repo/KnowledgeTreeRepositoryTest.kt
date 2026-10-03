package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.db.KnowledgeTreeDao
import com.example.help_stu_agent.data.db.KnowledgeTreeEntity
import com.example.help_stu_agent.data.net.KnowledgeMapCreateRequest
import com.example.help_stu_agent.data.net.KnowledgeMapResponse
import com.example.help_stu_agent.data.net.KnowledgeMapSummaryResponse
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.google.gson.Gson
import com.google.gson.JsonObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy

class KnowledgeTreeRepositoryTest {
    @get:Rule val temporaryFolder = TemporaryFolder()
    private val rows = linkedMapOf<String, KnowledgeTreeEntity>()
    private val remote = linkedMapOf<String, KnowledgeMapResponse>()
    private var loseAcknowledgement = false
    private var cancelUpload = false
    private var failRoomWrite = false
    private var activeUser = 7
    private var oldServer = false
    private var ignoreHistoryCursor = false
    private var switchDuringSummary = false
    private val queuedUsers = mutableListOf<Int>()
    private lateinit var durableDir: File
    private lateinit var cacheDir: File

    private val dao = proxy(KnowledgeTreeDao::class.java) { name, args ->
        when (name) {
            "upsert" -> {
                if (failRoomWrite) throw IllegalStateException("process stopped before Room commit")
                val e = args[0] as KnowledgeTreeEntity; rows[e.id] = e; Unit
            }
            "getById" -> rows[args[0] as String]
            "listAll" -> rows.values.toList()
            "listRecentForUser" -> rows.values.filter { it.userId == null || it.userId == args[0] }.take(args[1] as Int)
            "deleteById" -> { rows.remove(args[0] as String); Unit }
            "acknowledgeUpload" -> {
                if (failRoomWrite) throw IllegalStateException("ack Room commit interrupted")
                val e = args[1] as KnowledgeTreeEntity
                rows[e.id] = e
                rows.remove(args[0] as String)
                Unit
            }
            "pruneSyncedMetadata" -> {
                @Suppress("UNCHECKED_CAST") val protected = (args[2] as List<String>).toSet()
                val confirmed = rows.values.filter { it.userId == args[0] && it.serverSynced }.sortedWith(
                    compareByDescending<KnowledgeTreeEntity> { it.createdAt }.thenByDescending { it.id })
                confirmed.drop(args[1] as Int).filter { it.id !in protected }.forEach { rows.remove(it.id) }
                Unit
            }
            else -> error("Unexpected DAO call: $name")
        }
    }
    private val api = proxy(LearningApi::class.java) { name, args ->
        when (name) {
            "createKnowledgeMap" -> {
                // A durable pending file must already exist when the network request starts.
                assertTrue(durableDir.listFiles()?.any { it.extension == "json" } == true)
                assertTrue(queuedUsers.isNotEmpty())
                if (cancelUpload) throw CancellationException("process stopped")
                val request = args[0] as KnowledgeMapCreateRequest
                val key = "${request.user_id}:${request.client_request_id}"
                val response = remote.getOrPut(key) {
                    KnowledgeMapResponse(remote.size + 1, request.user_id, request.source_doc_id, request.map_json, request.created_at,
                        if (oldServer) null else "revision-${remote.size + 1}")
                }
                if (loseAcknowledgement) throw IOException("response lost after server commit")
                response
            }
            "getKnowledgeMapSummaries" -> {
                val boundary = (args[3] as String?)?.let { parseServerTimestamp(it, Long.MIN_VALUE) }
                val boundaryId = args[4] as Int?
                val ordered = remote.values.filter { it.user_id == args[0] }.sortedWith(compareByDescending<KnowledgeMapResponse> {
                    it.created_at?.let { time -> parseServerTimestamp(time, Long.MIN_VALUE) } ?: Long.MIN_VALUE }.thenByDescending { it.id })
                val page = (if (ignoreHistoryCursor) ordered else ordered.filter {
                    val time = it.created_at?.let { time -> parseServerTimestamp(time, Long.MIN_VALUE) }
                    boundaryId == null || (boundary == null && time == null && it.id < boundaryId) ||
                        boundary != null && (time == null || time < boundary || time == boundary && it.id < boundaryId)
                }.drop(args[1] as Int)).take(args[2] as Int).map {
                    KnowledgeMapSummaryResponse(it.id, it.user_id, it.source_doc_id, null, "lesson", 1, null, it.created_at,
                        if (oldServer) null else it.server_revision)
                }
                if (switchDuringSummary) activeUser = 8
                page
            }
            "getKnowledgeMapRequest" -> remote["${args[1]}:${args[0]}"] ?: throw IOException("request not found")
            "getKnowledgeMap" -> remote.values.firstOrNull { it.id == args[0] && it.user_id == args[1] } ?: throw IOException("not found")
            else -> error("Unexpected API call: $name")
        }
    }

    private fun repository(): KnowledgeTreeRepository {
        if (!::durableDir.isInitialized) {
            durableDir = temporaryFolder.newFolder("durable")
            cacheDir = temporaryFolder.newFolder("cache")
        }
        return KnowledgeTreeRepository(dao, cacheDir, durableDir, api, currentUserId = { activeUser },
            enqueueSync = { userId ->
                assertTrue(rows.values.any { it.userId == userId && File(it.jsonPath).exists() })
                queuedUsers += userId
            })
    }

    @Test fun lostAcknowledgementRetriesOneTreeAfterCacheLossAndRepositoryRecreation() = runBlocking {
        val json = """{"title":"lesson"}"""
        loseAcknowledgement = true
        val id = repository().saveAndSyncNewTree(7, 99, "stable-work-id", "lesson.pdf", null, null, json)
        assertEquals("stable-work-id", id)
        assertEquals(json, File(rows.getValue(id).jsonPath).readText())
        assertEquals(1, remote.size)
        cacheDir.listFiles()?.forEach { it.delete() }
        loseAcknowledgement = false
        val recreated = repository()
        recreated.syncRemoteSummaries(7)
        assertEquals(1, remote.size)
        assertFalse(rows.containsKey(id))
        assertEquals("server_1", recreated.resolveRequestTreeId(id, 7))
        activeUser = 8
        try { recreated.resolveRequestTreeId(id, 7); fail("wrong active account resolved the request") } catch (_: IOException) { }
        activeUser = 7
        assertEquals(99, remote.values.single().source_doc_id)
        assertTrue(durableDir.listFiles().isNullOrEmpty())
        cacheDir.listFiles()?.forEach { it.delete() }
        assertEquals(json, recreated.loadJsonById("server_1"))
        assertEquals(json, recreated.loadJsonById("server_1"))
    }

    @Test fun cancellationRetainsPendingBodyAndCanBeRetried() = runBlocking {
        cancelUpload = true
        val repository = repository()
        try {
            repository.saveAndSyncNewTree(7, null, "cancelled-work", null, null, null, """{"title":"pending"}""")
            fail("Expected cancellation")
        } catch (_: CancellationException) { }
        assertTrue(File(rows.getValue("cancelled-work").jsonPath).exists())
        cancelUpload = false
        repository.syncRemoteSummaries(7)
        assertEquals(1, remote.size)
        assertFalse(rows.containsKey("cancelled-work"))
    }

    @Test fun accountSwitchCannotReadOrUploadAnotherOwnersPendingTree() = runBlocking {
        loseAcknowledgement = true
        val repository = repository()
        val id = repository.saveAndSyncNewTree(7, 99, "owned", null, null, null, """{"title":"private"}""")
        activeUser = 8
        assertNull(repository.loadJsonById(id))
        assertTrue(repository.listAll().isEmpty())
        loseAcknowledgement = false
        repository.syncRemoteSummaries(8)
        assertTrue(rows.containsKey(id))
        assertEquals(1, remote.size)
        assertEquals(7, remote.values.single().user_id)
        activeUser = 7
        repository.syncRemoteSummaries(7)
        assertFalse(rows.containsKey(id))
    }

    @Test fun unownedLegacyTreeIsPreservedWithoutGuessingItsAccount() = runBlocking {
        val repository = repository()
        val file = File(durableDir, "legacy.json").apply { writeText("""{"title":"legacy"}""") }
        rows["legacy"] = KnowledgeTreeEntity("legacy", "legacy", 1, null, null, file.absolutePath)
        repository.syncRemoteSummaries(7)
        assertTrue(remote.isEmpty())
        assertTrue(rows.containsKey("legacy"))
        assertTrue(file.exists())
    }

    @Test fun lateGenerationResultStaysPendingForItsOriginalOwnerAfterLoginChanges() = runBlocking {
        activeUser = 8
        val repository = repository()
        val id = repository.saveAndSyncNewTree(7, 99, "late-result", null, null, null, """{"title":"owner seven"}""")
        assertEquals(7, rows.getValue(id).userId)
        assertTrue(File(rows.getValue(id).jsonPath).exists())
        assertTrue(remote.isEmpty())
        assertNull(repository.loadJsonById(id))
        activeUser = 7
        repository.syncRemoteSummaries(7)
        assertEquals(7, remote.values.single().user_id)
    }

    @Test fun journalRecoversOwnerAndBodyAfterFileWriteBeforeRoomCommit() = runBlocking {
        val repository = repository()
        val json = """{"title":"interrupted"}"""
        failRoomWrite = true
        try {
            repository.saveAndSyncNewTree(7, 99, "interrupted", "lesson.pdf", null, "Original title", json)
            fail("Expected interrupted Room commit")
        } catch (_: IllegalStateException) { }
        assertTrue(rows.isEmpty())
        assertTrue(File(durableDir, "interrupted.intent").exists())
        failRoomWrite = false
        activeUser = 8
        val recreated = repository()
        assertTrue(recreated.listAll().isEmpty())
        val recovered = rows.getValue("interrupted")
        assertEquals(7, recovered.userId)
        assertEquals(99, recovered.sourceDocId)
        assertEquals("Original title", recovered.title)
        assertEquals(json, File(recovered.jsonPath).readText())
        assertFalse(File(durableDir, "interrupted.intent").exists())
        recreated.syncRemoteSummaries(8)
        assertTrue(remote.isEmpty())
        activeUser = 7
        recreated.syncRemoteSummaries(7)
        assertEquals(1, remote.size)
        assertTrue(durableDir.listFiles().isNullOrEmpty())
    }

    @Test fun completePendingFileIsRecoveredButMalformedAndUnownedFilesAreNeverUploaded() = runBlocking {
        val repository = repository()
        val json = """{"title":"pending move"}"""
        failRoomWrite = true
        try {
            repository.saveAndSyncNewTree(7, null, "rename-window", null, null, null, json)
        } catch (_: IllegalStateException) { }
        failRoomWrite = false
        // The body was fsynced but the final rename had not yet happened when the process stopped.
        assertTrue(File(durableDir, "rename-window.json").renameTo(File(durableDir, "rename-window.json.pending")))
        val unowned = File(durableDir, "old-orphan.json.pending").apply { writeText("""{"title":"old"}""") }
        val malformed = File(durableDir, "partial.json.pending").apply { writeText("{\"title\":") }
        val corruptJournal = File(durableDir, "unknown.intent").apply { writeText("{\"version\":1") }
        val unknownBody = File(durableDir, "unknown.json").apply { writeText("{}") }
        val acknowledgedName = File(durableDir, "server_999.json").apply { writeText("{}") }
        repository.listAll()
        assertFalse(unowned.exists())
        assertTrue(malformed.exists())
        assertTrue(corruptJournal.exists())
        assertTrue(unknownBody.exists())
        assertFalse(rows.containsKey("unknown"))
        assertFalse(rows.containsKey("partial"))
        assertFalse(rows.containsKey("server_999"))
        assertTrue(rows.values.any { it.jsonPath == acknowledgedName.absolutePath && it.userId == null && !it.id.startsWith("server_") })
        assertNull(rows.getValue("old-orphan").userId)
        assertEquals(json, repository.loadJsonById("rename-window"))
        repository.syncRemoteSummaries(7)
        assertEquals(1, remote.size)
        assertTrue(rows.containsKey("old-orphan"))
        assertTrue(malformed.exists())
        assertTrue(acknowledgedName.exists())
    }

    @Test fun pendingBodyForExistingRoomRowRetainsItsKnownOwner() = runBlocking {
        val repository = repository()
        val pending = File(durableDir, "existing.json.pending").apply { writeText("""{"title":"existing"}""") }
        rows["existing"] = KnowledgeTreeEntity("existing", "existing", 1, null, null,
            File(durableDir, "existing.json").absolutePath, userId = 7)
        repository.listAll()
        assertFalse(pending.exists())
        assertEquals(7, rows.getValue("existing").userId)
        assertEquals("""{"title":"existing"}""", repository.loadJsonById("existing"))
        repository.syncRemoteSummaries(7)
        assertEquals(7, remote.values.single().user_id)
    }

    @Test fun unsafeTreeIdentityCannotWriteOutsideStorageDirectory() = runBlocking {
        val repository = repository()
        try {
            repository.saveAndSyncNewTree(7, null, "../outside", null, null, null, "{}")
            fail("Expected invalid identity rejection")
        } catch (_: IllegalArgumentException) { }
        assertTrue(durableDir.listFiles().isNullOrEmpty())
        assertTrue(rows.isEmpty())
    }

    @Test fun fullHistoryPagesAreIndependentOfBoundedRoomAndOldDetailRestoresById() = runBlocking {
        val repository = repository()
        repeat(205) { index ->
            val identity = index + 1
            val body = Gson().fromJson("""{"title":"tree-$identity","children":[]}""", JsonObject::class.java)
            remote["history-$identity"] = KnowledgeMapResponse(identity, 7, null, body,
                if (index < 5) null else "2026-09-01T10:00:00Z", "revision-$identity")
        }
        val unowned = File(durableDir, "unknown.json").apply { writeText("{}") }
        rows["unknown"] = KnowledgeTreeEntity("unknown", "unknown", 1, null, null, unowned.absolutePath)
        val pending = File(durableDir, "pending.json").apply { writeText("{}") }
        rows["pending"] = KnowledgeTreeEntity("pending", "pending", 1, null, null, pending.absolutePath, userId = 7)
        val other = File(durableDir, "other.json").apply { writeText("{}") }
        rows["other"] = KnowledgeTreeEntity("other", "other", 1, null, null, other.absolutePath, userId = 8)
        val all = mutableListOf<KnowledgeTreeEntity>()
        var cursor: TreeHistoryCursor? = null
        do {
            val page = repository.loadHistoryPage(cursor, 100)
            all += page.items
            cursor = page.nextCursor
        } while (cursor != null)
        assertEquals((205 downTo 6).map { "server_$it" } + (5 downTo 1).map { "server_$it" }, all.map { it.id })
        assertEquals(200, rows.values.count { it.userId == 7 && it.serverSynced })
        assertTrue(listOf("unknown", "pending", "other").all { rows.containsKey(it) })
        rows.clear() // A fresh phone/deep link has no local summary.
        val restored = repository().loadJsonById("server_1")!!
        assertEquals("tree-1", Gson().fromJson(restored, JsonObject::class.java).get("title").asString)
        assertTrue(rows.getValue("server_1").serverSynced)
        activeUser = 8
        assertNull(repository.loadJsonById("server_1"))
    }

    @Test fun serverRevisionInvalidatesBodyAndRetryCachesLaterServerEdit() = runBlocking {
        val repository = repository()
        loseAcknowledgement = true
        repository.saveAndSyncNewTree(7, null, "edited", null, null, null, """{"title":"original"}""")
        val key = remote.keys.single()
        remote[key] = remote.getValue(key).copy(map_json = Gson().fromJson("""{"title":"newer edit"}""", JsonObject::class.java), server_revision = "edited-revision")
        loseAcknowledgement = false
        repository.syncRemoteSummaries(7)
        assertEquals("newer edit", Gson().fromJson(repository.loadJsonById("server_1"), JsonObject::class.java).get("title").asString)
        remote[key] = remote.getValue(key).copy(map_json = Gson().fromJson("""{"title":"another edit"}""", JsonObject::class.java), server_revision = "latest-revision")
        repository.syncRemoteSummaries(7)
        assertEquals("another edit", Gson().fromJson(repository.loadJsonById("server_1"), JsonObject::class.java).get("title").asString)
        File(rows.getValue("server_1").jsonPath).writeText("{interrupted")
        assertNotNull(repository.loadJsonById("server_1"))
        assertEquals("latest-revision", rows.getValue("server_1").serverRevision)
    }

    @Test fun oldServerOffsetPagingIsCompleteAndIgnoredCursorDoesNotLoop() = runBlocking {
        val repository = repository()
        oldServer = true
        repeat(205) { index ->
            remote["old-$index"] = KnowledgeMapResponse(index + 1, 7, null,
                Gson().fromJson("{}", JsonObject::class.java), "2026-09-01T10:00:00Z")
        }
        val first = repository.loadHistoryPage(limit = 100)
        assertFalse(first.nextCursor!!.useCursor)
        val second = repository.loadHistoryPage(first.nextCursor, 100)
        val third = repository.loadHistoryPage(second.nextCursor, 100)
        assertNull(third.nextCursor)
        assertEquals(205, (first.items + second.items + third.items).distinctBy { it.id }.size)
        assertEquals(205, rows.size) // No pruning before new cursor support is evidenced.
        ignoreHistoryCursor = true
        try { repository.loadHistoryPage(first.nextCursor, 100); fail("ignored cursor not rejected") } catch (_: IOException) { }
    }

    @Test fun unownedServerIdCollisionPreservesOriginalWithoutAssigningItsOwner() = runBlocking {
        val repository = repository()
        val original = File(cacheDir, "server_1.json").apply { writeText("""{"title":"unowned original"}""") }
        rows["server_1"] = KnowledgeTreeEntity("server_1", "unowned", 1, null, null, original.absolutePath)
        remote["current-owned"] = KnowledgeMapResponse(1, 7, null, Gson().fromJson("""{"title":"server current"}""", JsonObject::class.java),
            "2026-09-01T10:00:00Z", "current")
        // Interruption between fsynced preservation copy and Room replacement is recoverable.
        failRoomWrite = true
        try { repository.syncRemoteSummaries(7); fail("interrupted Room commit swallowed") } catch (_: IllegalStateException) { }
        assertTrue(original.exists())
        failRoomWrite = false
        repository().listAll()
        val kept = rows.values.single { it.id.startsWith("legacy-") }
        assertNull(kept.userId)
        assertFalse(kept.serverSynced)
        assertEquals("unowned original", Gson().fromJson(File(kept.jsonPath).readText(), JsonObject::class.java).get("title").asString)
        assertFalse(original.exists())
        repository.syncRemoteSummaries(7)
        assertEquals(2, rows.size)
        assertEquals(7, rows.getValue("server_1").userId)
        assertEquals("server current", Gson().fromJson(repository.loadJsonById("server_1"), JsonObject::class.java).get("title").asString)
        assertEquals(1, rows.values.count { it.userId == null })
    }

    @Test fun lateSummaryResponseDoesNotReattributeOrDisplayOtherAccountsHistory() = runBlocking {
        val repository = repository()
        remote["owned"] = KnowledgeMapResponse(1, 7, null, Gson().fromJson("{}", JsonObject::class.java),
            "2026-09-01T10:00:00Z", "r")
        switchDuringSummary = true
        assertTrue(repository.loadHistoryPage().items.isEmpty())
        assertTrue(rows.isEmpty())
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> proxy(type: Class<T>, handler: (String, Array<out Any?>) -> Any?): T =
        Proxy.newProxyInstance(type.classLoader, arrayOf(type)) { _, method, args ->
            handler(method.name, args ?: emptyArray())
        } as T
}
