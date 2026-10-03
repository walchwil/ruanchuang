package com.example.help_stu_agent.data.repo

import android.content.Context
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.SparkyLinkLogDao
import com.example.help_stu_agent.data.db.SparkyLinkLogEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.SparkyLinkSnapshot
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.example.help_stu_agent.ui.sparkyLink.SparkLinkBriefRequest
import com.example.help_stu_agent.ui.sparkyLink.SparkLinkBriefResponse
import com.example.help_stu_agent.ui.sparkyLink.SparkyLinkApi
import com.example.help_stu_agent.ui.sparkyLink.SparkyLinkNetwork
import com.google.gson.Gson
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.time.Instant
import java.time.LocalDate
import java.util.UUID

data class SparkyHistoryCursor(val createdAt: Long, val id: String)
data class SparkyHistoryPage(val items: List<SparkyLinkLogEntity>, val nextCursor: SparkyHistoryCursor?)

class SparkyLinkRepository internal constructor(
    private val dao: SparkyLinkLogDao,
    private val cacheDir: File,
    private val historyApi: LearningApi,
    private val api: SparkyLinkApi,
    private val enqueueSync: (Int) -> Unit = {},
    private val storageDispatcher: CoroutineDispatcher = Dispatchers.IO,
    private val currentUserId: suspend () -> Int?
) {
    constructor(context: Context) : this(
        AppDatabase.getInstance(context).sparkyLinkLogDao(),
        File(context.applicationContext.cacheDir, "sparky_links"),
        PdfRetrofitClient.api, SparkyLinkNetwork.api,
        enqueueSync = { LearningHistorySyncWorker.enqueue(context.applicationContext, it) },
        currentUserId = { UserManager(context.applicationContext).userIdFlow.first() }
    )

    /** The request itself is durable before HTTP; both foreground and WorkManager replay the same identity. */
    suspend fun generateBrief(request: SparkLinkBriefRequest): SparkLinkBriefResponse = withStorageLock {
        val owner = request.user_id.toIntOrNull()?.takeIf { it > 0 } ?: throw IOException("用户未登录")
        LocalDate.parse(request.date_a)
        LocalDate.parse(request.date_b)
        val id = request.client_request_id ?: UUID.randomUUID().toString()
        requireSafeId(id)
        val existing = dao.getByStableId(id)
        if (existing != null && existing.userId != owner) throw IOException("SparkyLink identity ownership conflict")
        if (existing != null && (existing.dateA != request.date_a || existing.dateB != request.date_b))
            throw IOException("SparkyLink identity input conflict")
        val prepared = request.copy(client_request_id = id)
        val json = Gson().toJson(prepared)
        if (existing?.requestJson != null && existing.requestJson != json) throw IOException("SparkyLink identity input conflict")
        val intent = existing ?: SparkyLinkLogEntity(userId = owner, dateA = request.date_a, dateB = request.date_b,
            insight = "", concepts = "", stableId = id, requestJson = json).let { persist(it) }
        enqueueSync(owner)
        if (currentUserId() != owner) throw IOException("请求已按原账号保存，登录后继续")
        val complete = if (intent.requestJson != null) runGeneration(intent) else resolveDetail(id, owner)
            ?: throw IOException("SparkyLink result unavailable")
        uploadAndCompact(complete)
        SparkLinkBriefResponse(complete.insight, complete.concepts, id, Instant.ofEpochMilli(complete.createdAt).toString())
    }

    suspend fun syncPending() = withStorageLock {
        val owner = currentUserId()?.takeIf { it > 0 } ?: return@withStorageLock
        var pending = false
        dao.getAllForUser(owner).forEach { original ->
            if (currentUserId() != owner) throw IOException("Account changed during sync")
            if (original.serverSynced) return@forEach
            var entry = original
            if (entry.stableId == null) {
                // Legacy rows already carry their recorded account. userId=0 remains unowned and is never uploaded.
                // Room's numeric IDs are device-local; two phones may both have a different row #1.
                entry = entry.copy(stableId = "legacy-${UUID.randomUUID()}")
                dao.insert(entry)
            }
            try {
                if (entry.requestJson != null) entry = runGeneration(entry)
                if (!hasBody(entry) || !uploadAndCompact(entry)) pending = true
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                pending = true
            }
        }
        pruneCache()
        if (pending) throw IOException("SparkyLink operations are still pending")
    }

    private suspend fun runGeneration(intent: SparkyLinkLogEntity): SparkyLinkLogEntity {
        if (currentUserId() != intent.userId) throw IOException("Original account is not logged in")
        val request = Gson().fromJson(intent.requestJson, SparkLinkBriefRequest::class.java)
        if (request.user_id.toIntOrNull() != intent.userId || request.client_request_id != intent.stableId)
            throw IOException("Invalid durable SparkyLink request")
        if (request.date_a != intent.dateA || request.date_b != intent.dateB) throw IOException("SparkyLink request dates conflict")
        val response = api.generateSparkLinkBrief(request)
        if (response.id != null && response.id != intent.stableId) throw IOException("Invalid generation receipt")
        if (response.posterior_insight.isBlank() && response.key_concepts.isBlank()) throw IOException("Empty SparkyLink result")
        // Even after an account switch, persist the response for its original owner before touching UI or uploading.
        val result = intent.copy(insight = response.posterior_insight, concepts = response.key_concepts,
            requestJson = null, createdAt = response.created_at?.let(::parseServerTimestamp) ?: intent.createdAt)
        dao.insert(result)
        return result
    }

    private suspend fun uploadAndCompact(entry: SparkyLinkLogEntity): Boolean {
        if (currentUserId() != entry.userId || !hasBody(entry) || entry.requestJson != null) return false
        val id = entry.stableId ?: return false
        val payload = entry.toPayload()
        val receipt = try {
            historyApi.saveSparkyLink(payload)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            return false
        }
        if (receipt.id != id || receipt.user_id != entry.userId || receipt.date_a != entry.dateA || receipt.date_b != entry.dateB ||
            receipt.insight != entry.insight || receipt.concepts != entry.concepts) throw IOException("Invalid history receipt")
        runCatching { writeCache(id, payload) }
        dao.insert(entry.copy(insight = "", concepts = "", serverSynced = true))
        dao.pruneSyncedMetadata(entry.userId, 200, listOf(id))
        pruneCache()
        return true
    }

    suspend fun getById(id: String): SparkyLinkLogEntity? = withStorageLock {
        val owner = currentUserId() ?: return@withStorageLock null
        resolveDetail(id, owner)
    }

    fun observeResult(id: String) = dao.observeByStableId(id)

    private suspend fun resolveDetail(id: String, owner: Int): SparkyLinkLogEntity? {
        requireSafeId(id)
        val local = dao.getByStableId(id)
        if (local != null && local.userId != owner) return null
        if (local?.requestJson != null) return null
        if (local != null && hasBody(local)) return local
        val cached = runCatching { Gson().fromJson(cacheFile(id).readText(Charsets.UTF_8), SparkyLinkSnapshot::class.java) }.getOrNull()
        if (cached != null && cached.id == id && cached.user_id == owner && cached.insight != null && cached.concepts != null &&
            (cached.insight.isNotBlank() || cached.concepts.isNotBlank()) &&
            runCatching { LocalDate.parse(cached.date_a); LocalDate.parse(cached.date_b); require(cached.created_at.isNotBlank()) }.isSuccess) {
            return cached.toEntity(local?.id ?: 0).copy(insight = cached.insight, concepts = cached.concepts)
        }
        val remote = try { historyApi.getSparkyLink(id, owner) } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { return null }
        if (currentUserId() != owner || remote.id != id || remote.user_id != owner || remote.insight == null || remote.concepts == null) return null
        val summary = persist(remote.toEntity(local?.id ?: 0))
        runCatching { writeCache(id, remote) }
        dao.pruneSyncedMetadata(owner, 200, listOf(id))
        pruneCache()
        return summary.copy(insight = remote.insight, concepts = remote.concepts)
    }

    /** Restore the last visible result on a new phone; failure retains the device's durable results. */
    suspend fun loadLatest(): SparkyLinkLogEntity? = withStorageLock {
        val owner = currentUserId()?.takeIf { it > 0 } ?: return@withStorageLock null
        val local = dao.getAllForUser(owner).filter { it.requestJson == null }
            .maxWithOrNull(compareBy<SparkyLinkLogEntity> { it.createdAt }.thenBy { it.stableId.orEmpty() }.thenBy { it.id })
        val remote = try { historyApi.getSparkyLinkSummaries(owner, 1).firstOrNull() }
            catch (cancelled: CancellationException) { throw cancelled } catch (_: Exception) { null }
        if (currentUserId() != owner) return@withStorageLock null
        if (remote != null && remote.user_id != owner) throw IOException("Wrong history owner")
        val remoteTime = remote?.let { parseServerTimestamp(it.created_at) }
        if (local != null && (remote == null || local.createdAt > remoteTime!! ||
            local.createdAt == remoteTime && local.stableId.orEmpty() >= remote.id)) {
            if (hasBody(local)) return@withStorageLock local
            local.stableId?.let { resolveDetail(it, owner)?.let { result -> return@withStorageLock result } }
        }
        remote?.let { resolveDetail(it.id, owner) }
    }

    suspend fun loadHistoryPage(cursor: SparkyHistoryCursor? = null, limit: Int = 100): SparkyHistoryPage = withStorageLock {
        val owner = currentUserId() ?: return@withStorageLock SparkyHistoryPage(emptyList(), null)
        require(limit in 1..100)
        val remote = historyApi.getSparkyLinkSummaries(owner, limit, cursor?.let { Instant.ofEpochMilli(it.createdAt).toString() }, cursor?.id)
        if (currentUserId() != owner) return@withStorageLock SparkyHistoryPage(emptyList(), null)
        val result = remote.map { snapshot ->
            requireSafeId(snapshot.id)
            val timestamp = parseServerTimestamp(snapshot.created_at)
            if (snapshot.user_id != owner) throw IOException("Wrong history owner")
            if (cursor != null && (timestamp > cursor.createdAt || timestamp == cursor.createdAt && snapshot.id >= cursor.id))
                throw IOException("Server ignored history cursor")
            val local = dao.getByStableId(snapshot.id)
            if (local != null && local.userId != owner) throw IOException("History identity ownership conflict")
            if (local != null && !local.serverSynced) local else persist(snapshot.toEntity(local?.id ?: 0))
        }
        dao.pruneSyncedMetadata(owner, 200, emptyList())
        val next = remote.lastOrNull()?.takeIf { remote.size == limit }?.let { SparkyHistoryCursor(parseServerTimestamp(it.created_at), it.id) }
        SparkyHistoryPage(result, next)
    }

    private suspend fun persist(entry: SparkyLinkLogEntity): SparkyLinkLogEntity {
        val id = dao.insert(entry)
        return if (entry.id == 0L) entry.copy(id = id) else entry
    }

    private fun hasBody(entry: SparkyLinkLogEntity) = entry.insight.isNotBlank() || entry.concepts.isNotBlank()
    private fun SparkyLinkLogEntity.toPayload() = SparkyLinkSnapshot(stableId!!, userId, dateA, dateB,
        Instant.ofEpochMilli(createdAt).toString(), insight, concepts)
    private fun SparkyLinkSnapshot.toEntity(localId: Long) = SparkyLinkLogEntity(id = localId, userId = user_id,
        dateA = date_a, dateB = date_b, insight = "", concepts = "", createdAt = parseServerTimestamp(created_at), stableId = id, serverSynced = true)
    private fun requireSafeId(id: String) = require(id.matches(Regex("[A-Za-z0-9_-]{1,64}")))
    private fun cacheFile(id: String): File { requireSafeId(id); return File(cacheDir, "$id.json") }
    private fun writeCache(id: String, payload: SparkyLinkSnapshot) {
        cacheDir.mkdirs()
        val temporary = File(cacheDir, "$id.pending")
        try {
            temporary.writeText(Gson().toJson(payload), Charsets.UTF_8)
            Files.move(temporary.toPath(), cacheFile(id).toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        } finally { temporary.delete() }
    }
    private fun pruneCache() {
        cacheDir.listFiles { file -> file.isFile && file.extension == "pending" }?.forEach { it.delete() }
        pruneRecoverableJsonCache(cacheDir, 20, 20L * 1024 * 1024)
    }
    private suspend fun <T> withStorageLock(block: suspend () -> T): T = withContext(storageDispatcher) { storageMutex.withLock { block() } }
    companion object {
        // ponytail: serialize this module's mutations; use per-account locks if sync contention becomes measurable.
        private val storageMutex = Mutex()
    }
}
