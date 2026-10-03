package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.db.KnowledgeCardDao
import com.example.help_stu_agent.data.db.KnowledgeCardEntity
import com.example.help_stu_agent.data.net.KnowledgeCardSnapshot
import com.example.help_stu_agent.data.net.LearningApi
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.async
import kotlinx.coroutines.yield
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy
import kotlin.coroutines.Continuation
import kotlin.coroutines.resume
import kotlin.coroutines.intrinsics.COROUTINE_SUSPENDED

class KnowledgeCardRepositoryTest {
    @get:Rule val temporaryFolder = TemporaryFolder()
    private val local = linkedMapOf<String, KnowledgeCardEntity>()
    private val remote = linkedMapOf<String, KnowledgeCardSnapshot>()
    private var offline = false
    private var legacyServer = false
    private var holdDetailResponse = false
    private var detailContinuation: Continuation<KnowledgeCardSnapshot>? = null
    private var failChunksFor: String? = null
    private var truncateEditsFor: String? = null

    private fun projected(entity: KnowledgeCardEntity): KnowledgeCardEntity =
        if (entity.rawJson.toByteArray(Charsets.UTF_8).size > 65536) entity.copy(rawJson = "", serverSynced = false) else entity

    private val dao = proxy(KnowledgeCardDao::class.java) { name, args ->
        when (name) {
            "upsert" -> { val e = args[0] as KnowledgeCardEntity; local[e.id] = e; Unit }
            "getById" -> local[args[0] as String]?.let(::projected)
            "getAll" -> local.values.map(::projected)
            "bodyLength" -> local[args[0] as String]?.rawJson?.toByteArray(Charsets.UTF_8)?.size?.toLong()
            "bodyChunk" -> local[args[0] as String]?.rawJson?.toByteArray(Charsets.UTF_8)?.let { bytes ->
                if (args[0] == failChunksFor) throw IOException("damaged chunk")
                val start = (args[1] as Long).toInt() - 1
                bytes.copyOfRange(start, minOf(bytes.size, start + args[2] as Int))
            }
            "pruneSyncedMetadata" -> {
                val owner = args[0] as Int
                val limit = args[1] as Int
                @Suppress("UNCHECKED_CAST") val protected = (args[2] as List<String>).toSet()
                val candidates = local.values.filter { it.userId == owner && it.serverSynced && it.rawJson.isBlank() }
                    .sortedWith(compareByDescending<KnowledgeCardEntity> { it.createdAt }.thenByDescending { it.id })
                val kept = candidates.take(limit).map { it.id }.toSet() + protected
                candidates.filter { it.id !in kept }.forEach { local.remove(it.id) }
                Unit
            }
            else -> error("Unexpected DAO call: $name")
        }
    }
    private val api = proxy(LearningApi::class.java) { name, args ->
        if (offline) throw IOException("offline")
        when (name) {
            "createKnowledgeCard" -> (args[0] as KnowledgeCardSnapshot).let { request ->
                (remote[request.id] ?: request.copy(server_revision = java.util.UUID.randomUUID().toString())
                    .also { remote[it.id] = it }).copy(request_version = 1)
            }
            "upsertKnowledgeCard" -> (args[0] as KnowledgeCardSnapshot).let { request ->
                request.copy(created_at = remote[request.id]?.created_at ?: request.created_at,
                    server_revision = java.util.UUID.randomUUID().toString()).also { remote[it.id] = it }.let {
                        if (request.id == truncateEditsFor) it.copy(raw_json = com.google.gson.JsonObject().apply { addProperty("key_concepts", "truncated") }) else it
                    }
            }
            "getKnowledgeCard" -> if (holdDetailResponse) {
                @Suppress("UNCHECKED_CAST")
                val continuation = args.last() as Continuation<KnowledgeCardSnapshot>
                detailContinuation = continuation
                COROUTINE_SUSPENDED
            } else remote[args[0] as String] ?: throw IOException("Missing card")
            "getKnowledgeCardSummaries" -> {
                val asc = args[3] == "asc" && !legacyServer
                val cursorTime = (args[4] as String?)?.let { com.example.help_stu_agent.data.net.parseServerTimestamp(it) }
                val cursorId = args[5] as String?
                val start = (args[6] as String?)?.let { com.example.help_stu_agent.data.net.parseServerTimestamp(it) }
                val end = (args[7] as String?)?.let { com.example.help_stu_agent.data.net.parseServerTimestamp(it) }
                val sorted = remote.values.filter { it.user_id == args[0] }.sortedWith(
                    compareBy<KnowledgeCardSnapshot> { com.example.help_stu_agent.data.net.parseServerTimestamp(it.created_at) }.thenBy { it.id })
                (if (asc) sorted else sorted.asReversed()).filter {
                    val time = com.example.help_stu_agent.data.net.parseServerTimestamp(it.created_at)
                    val compare = cursorTime?.let { boundary -> compareValues(time, boundary).takeIf { it != 0 } ?: it.id.compareTo(cursorId!!) }
                    (compare == null || if (asc) compare > 0 else compare < 0) &&
                        (start == null || time >= start) && (end == null || time < end)
                }.drop(args[1] as Int).take(args[2] as Int).map { it.copy(raw_json = null) }
            }
            "getKnowledgeCardDates" -> {
                if (legacyServer) throw IOException("Calendar API not deployed")
                remote.values.filter { it.user_id == args[0] }
                .map { java.time.Instant.ofEpochMilli(com.example.help_stu_agent.data.net.parseServerTimestamp(it.created_at)).atZone(java.time.ZoneOffset.UTC).toLocalDate().toString() }
                .filter { it >= args[1] as String && it < args[2] as String }.distinct()
            }
            else -> error("Unexpected API call: $name")
        }
    }

    @Test fun cardsFromSameDayRestoreTheirOwnPayloadAfterCacheIsCleared() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val firstJson = """{"posterior_insight":"first","key_concepts":"first lesson"}"""
        val secondJson = """{"posterior_insight":"second","key_concepts":"second lesson"}"""
        val first = repository.saveNewCard(firstJson)
        val second = repository.saveNewCard(secondJson)
        assertEquals(2, remote.size)
        assertEquals("", local[first]?.rawJson)
        cache.listFiles()?.forEach { it.delete() }
        assertEquals(firstJson, repository.getById(first)?.rawJson)
        assertEquals(secondJson, repository.getById(second)?.rawJson)
    }

    @Test fun serverCreationWinsOverStalePhoneGenerationAndSurvivesCacheEviction() = runBlocking {
        val cache = temporaryFolder.newFolder()
        remote["server-first_card"] = KnowledgeCardSnapshot("server-first_card", 7, "2026-09-01T08:00:00Z",
            pdf_display_name = "original.pdf", raw_json = com.google.gson.Gson().fromJson(
                """{"key_concepts":"server current","User_reflect":"later reflection"}""", com.google.gson.JsonObject::class.java),
            server_revision = "current-server")
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        repository.saveNewCard("""{"key_concepts":"stale generated"}""", ownerId = 7, clientRequestId = "server-first_card")
        assertEquals(com.example.help_stu_agent.data.net.parseServerTimestamp("2026-09-01T08:00:00Z"), local.getValue("server-first_card").createdAt)
        assertEquals("original.pdf", local.getValue("server-first_card").pdfDisplayName)
        assertTrue(repository.getById("server-first_card")!!.rawJson.contains("later reflection"))
        cache.listFiles()?.forEach { it.delete() }
        assertTrue(repository.getById("server-first_card")!!.rawJson.contains("later reflection"))
    }

    @Test fun reflectionBeforeInitialAcknowledgementRemainsAnExplicitEditAfterRestart() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        offline = true
        repository.saveNewCard("""{"key_concepts":"generated"}""", clientRequestId = "early-edit_card")
        repository.updateCardJson("early-edit_card", """{"key_concepts":"generated","User_reflect":"my offline edit"}""")
        assertEquals("pending-local-edit", local.getValue("early-edit_card").serverRevision)
        remote["early-edit_card"] = KnowledgeCardSnapshot("early-edit_card", 7, "2026-09-01T08:00:00Z",
            raw_json = com.google.gson.Gson().fromJson("""{"key_concepts":"server generated"}""", com.google.gson.JsonObject::class.java),
            server_revision = "server-first")
        offline = false
        KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }.compactLegacyPayloads()
        assertTrue(remote.getValue("early-edit_card").raw_json!!.toString().contains("my offline edit"))
        assertTrue(local.getValue("early-edit_card").serverSynced)
    }

    @Test fun pdfRetryAfterCardCommitPreservesLaterReflectionAndCreationTime() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"original"}""", ownerId = 7, clientRequestId = "pdf-work_card")
        val originalTime = local.getValue(id).createdAt
        repository.updateCardJson(id, """{"key_concepts":"original","user_reflect":"later reflection"}""")
        assertEquals(id, repository.saveNewCard("""{"key_concepts":"retry old generation"}""", ownerId = 7, clientRequestId = id))
        assertEquals(originalTime, local.getValue(id).createdAt)
        assertTrue(repository.getById(id)!!.rawJson.contains("later reflection"))
        assertTrue(remote.getValue(id).raw_json!!.toString().contains("later reflection"))
    }

    @Test fun offlineCardSurvivesAndItsReflectionIsUploadedOnRetry() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val queuedUsers = mutableListOf<Int>()
        val repository = KnowledgeCardRepository(dao, cache, api, enqueueSync = { userId ->
            assertTrue(local.values.any { it.userId == userId && it.rawJson.isNotBlank() })
            queuedUsers += userId
        }, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        offline = true
        val id = repository.saveNewCard("""{"key_concepts":"lesson"}""")
        val updated = """{"key_concepts":"lesson","user_reflect":"my reflection"}"""
        repository.updateCardJson(id, updated)
        assertEquals(listOf(7, 7), queuedUsers)
        cache.listFiles()?.forEach { it.delete() }
        assertEquals(updated, local[id]?.rawJson)
        offline = false
        repository.syncRemoteSummaries()
        assertEquals("my reflection", remote[id]?.raw_json?.get("user_reflect")?.asString)
        assertEquals("", local[id]?.rawJson)
    }

    @Test fun legacyMigrationDoesNotEvictUnprocessedCacheOnlyCards() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        repeat(25) { index ->
            val id = "legacy-$index"
            local[id] = KnowledgeCardEntity(id, 1234, null, null, null, null, null, null, null, "", userId = 7)
            File(cache, "$id.json").writeText("""{"key_concepts":"lesson-$index"}""")
        }
        repository.compactLegacyPayloads()
        assertEquals(25, remote.size)
        assertEquals(20, cache.listFiles()?.size)
        cache.listFiles()?.forEach { it.delete() }
        assertEquals("""{"key_concepts":"lesson-24"}""", repository.getById("legacy-24")?.rawJson)
    }

    @Test fun failedLegacyUploadPromotesCacheIntoDurableRoomPayload() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        local["legacy"] = KnowledgeCardEntity("legacy", 1234, null, null, null, null, null, null, null, "", userId = 7)
        val json = """{"key_concepts":"legacy lesson"}"""
        File(cache, "legacy.json").writeText(json)
        offline = true
        repository.compactLegacyPayloads()
        cache.listFiles()?.forEach { it.delete() }
        assertEquals(json, repository.getById("legacy")?.rawJson)
    }

    @Test fun refreshingHistoryDoesNotUploadStaleSyncedCacheOverRemoteUpdates() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"old"}""")
        val updated = remote.getValue(id).copy(
            raw_json = com.google.gson.Gson().fromJson(
                """{"key_concepts":"new from another device"}""", com.google.gson.JsonObject::class.java
            )
        )
        remote[id] = updated
        repository.syncRemoteSummaries()
        assertEquals("new from another device", remote[id]?.raw_json?.get("key_concepts")?.asString)
        assertTrue(local[id]?.serverSynced == true)
    }

    @Test fun accountSwitchCannotReadEditOrUploadAnotherOwnersPendingCard() = runBlocking {
        var activeUser = 7
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { activeUser }
        offline = true
        val json = """{"key_concepts":"private lesson"}"""
        val id = repository.saveNewCard(json)
        activeUser = 8
        assertNull(repository.getById(id))
        assertNull(repository.getCachedJson(id))
        repository.updateCardJson(id, """{"key_concepts":"wrong account"}""")
        assertEquals(json, local[id]?.rawJson)
        offline = false
        repository.syncRemoteSummaries()
        assertFalse(remote.containsKey(id))
        activeUser = 7
        repository.syncRemoteSummaries()
        assertEquals(7, remote[id]?.user_id)
        assertEquals("", local[id]?.rawJson)
    }

    @Test fun unownedLegacyCacheIsNotUploadedOrEvictedBeforeAttribution() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        local["unowned"] = KnowledgeCardEntity("unowned", 1234, null, null, null, null, null, null, null, "")
        val file = File(cache, "unowned.json").apply { writeText("""{"key_concepts":"legacy"}""") }
        repeat(25) { repository.saveNewCard("""{"key_concepts":"new-$it"}""") }
        repository.compactLegacyPayloads()
        assertFalse(remote.containsKey("unowned"))
        cache.listFiles()?.forEach { it.delete() }
        assertEquals("""{"key_concepts":"legacy"}""", repository.getCachedJson("unowned"))
    }

    @Test fun remoteDetailRecoveryCannotEraseAnEditQueuedDuringItsRequest() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"old"}""")
        cache.listFiles()?.forEach { it.delete() }
        holdDetailResponse = true
        val read = async { repository.getById(id) }
        yield()
        assertNotNull(detailContinuation)
        val updated = """{"key_concepts":"new reflection"}"""
        val edit = async { repository.updateCardJson(id, updated) }
        yield()
        assertFalse(edit.isCompleted)
        detailContinuation!!.resume(remote.getValue(id))
        read.await()
        edit.await()
        assertEquals("new reflection", remote[id]?.raw_json?.get("key_concepts")?.asString)
        assertEquals(updated, repository.getCachedJson(id))
    }

    @Test fun lateGenerationResultKeepsOriginalOwnerAndStableRequestId() = runBlocking {
        var activeUser = 8
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { activeUser }
        val json = """{"key_concepts":"owner seven lesson"}"""
        val id = repository.saveNewCard(json, ownerId = 7, clientRequestId = "work-card")
        assertEquals("work-card", id)
        assertEquals(7, local[id]?.userId)
        assertTrue(remote.isEmpty())
        assertNull(repository.getById(id))
        activeUser = 7
        repository.syncRemoteSummaries()
        assertEquals(7, remote[id]?.user_id)
        repository.saveNewCard(json, ownerId = 7, clientRequestId = "work-card")
        assertEquals(1, remote.size)
    }

    @Test fun completeOldestFirstHistoryAndCalendarRemainAvailableWithBoundedMetadata() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        repeat(205) { index ->
            val id = "history-${index.toString().padStart(3, '0')}"
            remote[id] = KnowledgeCardSnapshot(id, 7, "2026-09-01T10:00:00Z", pdf_display_name = id,
                raw_json = com.google.gson.JsonObject().apply { addProperty("key_concepts", id) }, server_revision = "v1")
            local[id] = KnowledgeCardEntity(id, 1000L + index, id, null, null, null, null, null, null, "", true, 7)
        }
        local["unknown"] = KnowledgeCardEntity("unknown", 1, null, null, null, null, null, null, null, "legacy")
        local["pending"] = KnowledgeCardEntity("pending", 2, null, null, null, null, null, null, null, "pending", userId = 7)
        local["other"] = KnowledgeCardEntity("other", 3, null, null, null, null, null, null, null, "", true, 8)
        val first = repository.loadHistoryPage()
        val second = repository.loadHistoryPage(first.nextCursor)
        val third = repository.loadHistoryPage(second.nextCursor)
        assertEquals(205, (first.items + second.items + third.items).map { it.id }.distinct().size)
        assertEquals("history-000", first.items.first().id)
        assertNull(third.nextCursor)
        assertEquals(200, local.values.count { it.userId == 7 && it.serverSynced && it.rawJson.isBlank() })
        assertTrue(local.keys.containsAll(listOf("unknown", "pending", "other")))
        assertFalse(local.containsKey("history-000"))
        val evictedDetail = repository.getById("history-000")!!
        assertTrue(evictedDetail.rawJson.contains("history-000"))
        assertTrue(repository.loadCalendarDates(java.time.YearMonth.of(2026, 9)).contains(java.time.LocalDate.of(2026, 9, 1)))
        assertEquals(205, repository.loadDateRange(java.time.Instant.parse("2026-09-01T00:00:00Z").toEpochMilli(),
            java.time.Instant.parse("2026-09-02T00:00:00Z").toEpochMilli()).size)
        // An open editor carries metadata even if another screen evicts its summary while offline.
        local.remove("history-000")
        offline = true
        repository.updateCardJson("history-000", """{"user_reflect":"offline edit"}""", evictedDetail)
        assertTrue(local.getValue("history-000").rawJson.contains("offline edit"))
        assertFalse(local.getValue("history-000").serverSynced)
    }

    @Test fun revisedSummaryInvalidatesCachedBodyAndMalformedIdsAreRejected() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"old"}""")
        remote[id] = remote.getValue(id).copy(server_revision = "another-device-v2",
            raw_json = com.google.gson.JsonObject().apply { addProperty("key_concepts", "new") })
        repository.syncRemoteSummaries()
        assertNull(repository.getCachedJson(id))
        assertTrue(repository.getById(id)!!.rawJson.contains("new"))
        try { repository.getById("../outside"); fail("unsafe ID accepted") } catch (_: IllegalArgumentException) { }
    }

    @Test fun oldServerCannotTriggerMetadataPruningOrPretendToProvideOldestFirstHistory() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        repeat(205) { index ->
            val id = "old-server-${index.toString().padStart(3, '0')}"
            remote[id] = KnowledgeCardSnapshot(id, 7, "2026-09-01T10:00:00Z")
            local[id] = KnowledgeCardEntity(id, 1000L + index, id, null, null, null, null, null, null, "", true, 7)
        }
        legacyServer = true
        repository.syncRemoteSummaries()
        assertEquals(205, local.size)
        try { repository.loadHistoryPage(); fail("old server ordering accepted") } catch (_: IOException) { }
        assertEquals(205, local.size)
        legacyServer = false
        repository.syncRemoteSummaries()
        assertEquals(200, local.size)
    }

    @Test fun interruptedConfirmedCacheRestoresFromServerAndReclaimsItsTemporaryFile() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"complete"}""")
        File(cache, "$id.json").writeText("{unfinished")
        File(cache, "$id.pending").writeText("{unfinished")
        assertTrue(repository.getById(id)!!.rawJson.contains("complete"))
        assertFalse(File(cache, "$id.pending").exists())
        assertTrue(repository.getCachedJson(id)!!.contains("complete"))
    }

    @Test fun openingConfirmedCardUsesLatestRemoteBodyAndOfflineKeepsCache() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"first version"}""")
        remote[id] = remote.getValue(id).copy(server_revision = "another-phone",
            raw_json = com.google.gson.JsonObject().apply { addProperty("key_concepts", "latest remote") })
        assertTrue(repository.getById(id)!!.rawJson.contains("latest remote"))
        offline = true
        assertTrue(repository.getById(id)!!.rawJson.contains("latest remote"))
    }

    @Test fun lateReflectionStaysWithOriginalOwnerAndNeverOverwritesNewLocalEdit() = runBlocking {
        var owner = 7
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { owner }
        val original = """{"key_concepts":"original"}"""
        val id = repository.saveNewCard(original)
        val task = CardReflectionStorage(temporaryFolder.newFolder()).reserve(7, id, original, "confusion", "2026-10-01")
        val result = remote.getValue(id).copy(raw_json = com.google.gson.JsonObject().apply { addProperty("key_concepts", "reflected") }, server_revision = "reflected-version")
        owner = 8
        repository.acceptReflection(result, task)
        assertEquals(7, local.getValue(id).userId)
        assertNull(repository.getById(id))
        owner = 7
        offline = true
        assertTrue(repository.getById(id)!!.rawJson.contains("reflected"))
        repository.updateCardJson(id, """{"key_concepts":"new unique local edit"}""")
        try { repository.acceptReflection(result, task); fail("newer local edit overwritten") } catch (_: IOException) { }
        assertTrue(local.getValue(id).rawJson.contains("new unique local edit"))
        assertFalse(local.getValue(id).serverSynced)
    }

    @Test fun largePendingBodyReadsLosslesslyWithoutCacheAndRespectsOwnerBeforeUpload() = runBlocking {
        var owner = 7
        val original = """{"key_concepts":"${"课🙂".repeat(350_000)}"}"""
        local["large-pending"] = KnowledgeCardEntity("large-pending", 1, null, null, null, null, null, null, null, original, false, 7)
        val cache = temporaryFolder.newFolder()
        fun repository() = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { owner }
        offline = true
        assertTrue(original == repository().getCachedJson("large-pending"))
        assertTrue(original == repository().getById("large-pending")!!.rawJson)
        owner = 8
        assertNull(repository().getCachedJson("large-pending"))
        assertNull(repository().getById("large-pending"))
        repository().compactLegacyPayloads()
        assertTrue(original == local.getValue("large-pending").rawJson)
        assertFalse(remote.containsKey("large-pending"))
        owner = 7
        offline = false
        repository().compactLegacyPayloads()
        assertTrue(local.getValue("large-pending").serverSynced)
        assertEquals("", local.getValue("large-pending").rawJson)
        cache.listFiles()?.forEach { it.delete() }
        assertTrue(original == repository().getById("large-pending")!!.rawJson)
    }

    @Test fun unreadableLargeBodyCannotBlockAnotherCardOrBeReplacedByItsStaleCache() = runBlocking {
        val original = """{"key_concepts":"${"large".repeat(25_000)}"}"""
        local["damaged"] = KnowledgeCardEntity("damaged", 1, null, null, null, null, null, null, null, original, false, 7)
        local["healthy"] = KnowledgeCardEntity("healthy", 1, null, null, null, null, null, null, null, """{"key_concepts":"healthy"}""", false, 7)
        val cache = temporaryFolder.newFolder()
        File(cache, "damaged.json").writeText("""{"key_concepts":"stale cache"}""")
        failChunksFor = "damaged"
        val repository = KnowledgeCardRepository(dao, cache, api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        repository.compactLegacyPayloads()
        assertTrue(original == local.getValue("damaged").rawJson)
        assertFalse(remote.containsKey("damaged"))
        assertTrue(local.getValue("healthy").serverSynced)
        failChunksFor = null
        repository.compactLegacyPayloads()
        assertTrue(remote.getValue("damaged").raw_json!!.toString() == original)
    }

    @Test fun largeUnconfirmedEditRejectsPartialReceiptAndLateReflectionWithoutLosingOriginal() = runBlocking {
        val repository = KnowledgeCardRepository(dao, temporaryFolder.newFolder(), api, storageDispatcher = kotlinx.coroutines.Dispatchers.Unconfined) { 7 }
        val id = repository.saveNewCard("""{"key_concepts":"original"}""", clientRequestId = "edited-large")
        val task = CardReflectionStorage(temporaryFolder.newFolder()).reserve(7, id, """{"key_concepts":"original"}""", "confusion", "2026-10-01")
        val oldReply = remote.getValue(id)
        val edit = """{"key_concepts":"${"新课🙂".repeat(20_000)}"}"""
        offline = true
        repository.updateCardJson(id, edit)
        try { repository.acceptReflection(oldReply, task); fail("large local edit overwritten") } catch (_: IOException) { }
        assertTrue(edit == local.getValue(id).rawJson)
        offline = false
        truncateEditsFor = id
        repository.compactLegacyPayloads()
        assertFalse(local.getValue(id).serverSynced)
        assertTrue(edit == local.getValue(id).rawJson)
        truncateEditsFor = null
        repository.compactLegacyPayloads()
        assertTrue(local.getValue(id).serverSynced)
        assertTrue(edit == repository.getById(id)!!.rawJson)
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> proxy(type: Class<T>, handler: (String, Array<out Any?>) -> Any?): T =
        Proxy.newProxyInstance(type.classLoader, arrayOf(type)) { _, method, args ->
            handler(method.name, args ?: emptyArray())
        } as T
}
