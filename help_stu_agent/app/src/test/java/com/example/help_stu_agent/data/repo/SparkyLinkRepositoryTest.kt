package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.db.SparkyLinkLogDao
import com.example.help_stu_agent.data.db.SparkyLinkLogEntity
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.SparkyLinkSnapshot
import com.example.help_stu_agent.ui.sparkyLink.SparkLinkBriefRequest
import com.example.help_stu_agent.ui.sparkyLink.SparkLinkBriefResponse
import com.example.help_stu_agent.ui.sparkyLink.SparkyLinkApi
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.yield
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy
import kotlin.coroutines.Continuation
import kotlin.coroutines.intrinsics.COROUTINE_SUSPENDED
import kotlin.coroutines.resume

class SparkyLinkRepositoryTest {
    @get:Rule val temporary = TemporaryFolder()
    private val local = linkedMapOf<Long, SparkyLinkLogEntity>()
    private val remote = linkedMapOf<String, SparkyLinkSnapshot>()
    private val observations = mutableMapOf<String, MutableStateFlow<SparkyLinkLogEntity?>>()
    private val requests = mutableListOf<SparkLinkBriefRequest>()
    private var owner = 7
    private var offline = false
    private var failHistory = false
    private var loseHistoryReceipt = false
    private var holdGeneration = false
    private var failResultCommit = false
    private var continuation: Continuation<SparkLinkBriefResponse>? = null
    private var nextId = 1L
    private val dao = proxy(SparkyLinkLogDao::class.java) { name, args ->
        when (name) {
            "insert" -> {
                val row = args[0] as SparkyLinkLogEntity
                if (failResultCommit && row.requestJson == null && row.concepts.isNotBlank()) {
                    failResultCommit = false
                    throw IOException("result Room commit failed")
                }
                val id = if (row.id == 0L) nextId++ else row.id
                local[id] = row.copy(id = id)
                row.stableId?.let { observations.getOrPut(it) { MutableStateFlow(null) }.value = local[id] }
                id
            }
            "getByStableId" -> local.values.firstOrNull { it.stableId == args[0] }
            "observeByStableId" -> observations.getOrPut(args[0] as String) { MutableStateFlow(local.values.firstOrNull { it.stableId == args[0] }) }
            "getAllForUser" -> local.values.filter { it.userId == args[0] }
            "pruneSyncedMetadata" -> {
                @Suppress("UNCHECKED_CAST") val protected = (args[2] as List<String>).toSet()
                val candidates = local.values.filter { it.userId == args[0] && it.serverSynced && it.requestJson == null && it.insight.isBlank() && it.concepts.isBlank() }
                    .sortedWith(compareByDescending<SparkyLinkLogEntity> { it.createdAt }.thenByDescending { it.stableId }.thenByDescending { it.id })
                val kept = candidates.take(args[1] as Int).map { it.id }.toSet()
                candidates.filter { it.id !in kept && it.stableId !in protected }.forEach { local.remove(it.id) }
                Unit
            }
            else -> error("Unexpected DAO: $name")
        }
    }
    private val generator = proxy(SparkyLinkApi::class.java) { name, args ->
        assertEquals("generateSparkLinkBrief", name)
        val request = args[0] as SparkLinkBriefRequest
        assertTrue(local.values.any { it.stableId == request.client_request_id && it.requestJson != null })
        requests += request
        if (offline) throw IOException("offline")
        if (holdGeneration) {
            @Suppress("UNCHECKED_CAST")
            continuation = args.last() as Continuation<SparkLinkBriefResponse>
            COROUTINE_SUSPENDED
        } else SparkLinkBriefResponse("insight", "complete", request.client_request_id, "2026-09-03T10:00:00Z")
    }
    private val history = proxy(LearningApi::class.java) { name, args ->
        if (offline || failHistory) throw IOException("history unavailable")
        when (name) {
            "saveSparkyLink" -> {
                val payload = args[0] as SparkyLinkSnapshot
                val receipt = remote[payload.id] ?: payload.also { remote[it.id] = it }
                if (loseHistoryReceipt) { loseHistoryReceipt = false; throw IOException("receipt lost") }
                receipt
            }
            "getSparkyLink" -> remote[args[0]]?.takeIf { it.user_id == args[1] } ?: throw IOException("not found")
            "getSparkyLinkSummaries" -> {
                val boundary = (args[2] as String?)?.let { com.example.help_stu_agent.data.net.parseServerTimestamp(it) }
                remote.values.filter { it.user_id == args[0] }.sortedWith(compareByDescending<SparkyLinkSnapshot> {
                    com.example.help_stu_agent.data.net.parseServerTimestamp(it.created_at) }.thenByDescending { it.id })
                    .filter { boundary == null || com.example.help_stu_agent.data.net.parseServerTimestamp(it.created_at) < boundary ||
                        com.example.help_stu_agent.data.net.parseServerTimestamp(it.created_at) == boundary && it.id < args[3] as String }
                    .take(args[1] as Int).map { it.copy(insight = null, concepts = null) }
            }
            else -> error("Unexpected API: $name")
        }
    }
    private fun repository(cache: File) = SparkyLinkRepository(dao, cache, history, generator,
        enqueueSync = { account -> assertTrue(local.values.any { it.userId == account }) }, storageDispatcher = Dispatchers.Unconfined) { owner }
    private fun request(id: String) = SparkLinkBriefRequest("2026-09-01", "2026-09-02", "7", client_request_id = id)

    @Test fun offlineIntentSurvivesCacheLossAndNewRepositoryRetriesTheSameIdentity() = runBlocking {
        val cache = temporary.newFolder()
        val repo = repository(cache)
        val observed = async { repo.observeResult("offline-job").first { it?.requestJson == null && it != null } }
        yield()
        offline = true
        try { repo.generateBrief(request("offline-job")); fail("offline generation succeeded") }
        catch (error: Exception) { assertTrue(error is IOException || error.cause is IOException) }
        assertNotNull(local.values.single().requestJson)
        assertFalse(observed.isCompleted)
        cache.listFiles()?.forEach { it.delete() }
        offline = false
        val restarted = repository(cache)
        restarted.syncPending()
        assertEquals(listOf("offline-job", "offline-job"), requests.map { it.client_request_id })
        assertEquals("offline-job", observed.await()!!.stableId)
        assertEquals(1, remote.size)
        assertTrue(local.values.single().serverSynced)
        assertEquals("", local.values.single().concepts)
        cache.listFiles()?.forEach { it.delete() }
        assertEquals("complete", restarted.getById("offline-job")!!.concepts)
    }

    @Test fun generationCompletionKeepsItsOriginalAccountAfterLoginChanges() = runBlocking {
        val repo = repository(temporary.newFolder())
        holdGeneration = true
        val generating = async { repo.generateBrief(request("account-job")) }
        yield()
        assertNotNull(continuation)
        owner = 8
        continuation!!.resume(SparkLinkBriefResponse("owner seven", "private", "account-job", "2026-09-03T10:00:00Z"))
        generating.await()
        assertEquals(7, local.values.single().userId)
        assertEquals("private", local.values.single().concepts)
        assertFalse(local.values.single().serverSynced)
        assertTrue(remote.isEmpty())
        assertNull(repo.getById("account-job"))
        assertNull(repo.loadLatest())
        owner = 7
        repo.syncPending()
        assertEquals(7, remote.getValue("account-job").user_id)
    }

    @Test fun lostHistoryAcknowledgementRetainsBodyAndDoesNotRegenerate() = runBlocking {
        val cache = temporary.newFolder()
        val repo = repository(cache)
        loseHistoryReceipt = true
        assertEquals("complete", repo.generateBrief(request("lost-receipt")).key_concepts)
        assertEquals("complete", local.values.single().concepts)
        cache.listFiles()?.forEach { it.delete() }
        repository(cache).syncPending()
        assertEquals(1, requests.size)
        assertEquals(1, remote.size)
        assertEquals("", local.values.single().concepts)
        local.clear() // A fresh phone has no Room records or cache.
        cache.listFiles()?.forEach { it.delete() }
        assertEquals("complete", repository(cache).loadLatest()!!.concepts)
    }

    @Test fun historyIsPagedAndBoundedWhilePendingLegacyAndOtherAccountsArePreserved() = runBlocking {
        val cache = temporary.newFolder()
        val repo = repository(cache)
        repeat(205) { index ->
            val id = "page-${index.toString().padStart(3, '0')}"
            remote[id] = SparkyLinkSnapshot(id, 7, "2026-09-01", "2026-09-02", "2026-09-03T10:00:00Z", "insight", "body-$index")
        }
        local[1000] = SparkyLinkLogEntity(1000, 7, "2026-09-01", "2026-09-02", "pending", "durable", 1)
        local[1001] = SparkyLinkLogEntity(1001, 0, "2026-09-01", "2026-09-02", "unknown", "legacy", 1)
        local[1002] = SparkyLinkLogEntity(1002, 8, "2026-09-01", "2026-09-02", "other", "private", 1)
        val first = repo.loadHistoryPage()
        val second = repo.loadHistoryPage(first.nextCursor)
        val third = repo.loadHistoryPage(second.nextCursor)
        assertEquals(205, (first.items + second.items + third.items).map { it.stableId }.distinct().size)
        assertNull(third.nextCursor)
        assertEquals(200, local.values.count { it.serverSynced })
        assertTrue(local.keys.containsAll(listOf(1000L, 1001L, 1002L)))
        val evicted = third.items.last().stableId!!
        assertNull(local.values.firstOrNull { it.stableId == evicted })
        assertEquals("body-0", repo.getById(evicted)!!.concepts)
        repeat(25) { repo.getById("page-${it.toString().padStart(3, '0')}") }
        assertTrue((cache.listFiles()?.size ?: 0) <= 20)
        owner = 8
        assertNull(repo.getById(evicted))
    }

    @Test fun legacyKnownOwnerMigratesButUnownedRowsAndFailedBodyDeliveryStayDurable() = runBlocking {
        val cache = temporary.newFolder()
        local[1000] = SparkyLinkLogEntity(1000, 7, "2026-09-01", "2026-09-02", "legacy", "saved", 1)
        local[1001] = SparkyLinkLogEntity(1001, 0, "2026-09-01", "2026-09-02", "unknown", "original", 1)
        val repo = repository(cache)
        failHistory = true
        try { repo.syncPending(); fail("pending delivery accepted") } catch (_: IOException) { }
        val migratedId = local.getValue(1000).stableId!!
        assertTrue(migratedId.startsWith("legacy-"))
        assertEquals("saved", local.getValue(1000).concepts)
        failHistory = false
        repo.syncPending()
        assertEquals(1, remote.size)
        assertEquals(migratedId, remote.keys.single())
        assertEquals("", local.getValue(1000).concepts)
        assertEquals("original", local.getValue(1001).concepts)
        assertNull(local.getValue(1001).stableId)
        // Another installation can have a different legacy row with the same numeric Room ID.
        local[1000] = SparkyLinkLogEntity(1000, 7, "2026-09-01", "2026-09-02", "second phone", "different result", 2)
        repository(cache).syncPending()
        assertEquals(2, remote.size)
        assertNotEquals(migratedId, local.getValue(1000).stableId)
    }

    @Test fun failedResultCommitKeepsIntentAndMalformedRecoverableCacheCanBeRefetched() = runBlocking {
        val cache = temporary.newFolder()
        val repo = repository(cache)
        failResultCommit = true
        try { repo.generateBrief(request("commit-job")); fail("commit failure swallowed") }
        catch (error: Exception) { assertTrue(error is IOException || error.cause is IOException) }
        assertNotNull(local.values.single().requestJson)
        assertTrue(remote.isEmpty())
        repository(cache).syncPending()
        assertEquals(listOf("commit-job", "commit-job"), requests.map { it.client_request_id })
        File(cache, "commit-job.json").writeText("{unfinished")
        assertEquals("complete", repo.getById("commit-job")!!.concepts)
        local.clear()
        File(cache, "commit-job.json").writeText("""{"id":"commit-job","user_id":7,"insight":"bad","concepts":"bad"}""")
        assertEquals("complete", repo.getById("commit-job")!!.concepts)
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> proxy(type: Class<T>, handler: (String, Array<out Any?>) -> Any?): T =
        Proxy.newProxyInstance(type.classLoader, arrayOf(type)) { _, method, args -> handler(method.name, args ?: emptyArray()) } as T
}
