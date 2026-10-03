package com.example.help_stu_agent.data.repo

import android.content.Context
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.KnowledgeCardEntity
import com.example.help_stu_agent.data.db.KnowledgeCardDao
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.KnowledgeCardSnapshot
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.google.gson.Gson
import com.google.gson.JsonObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.io.File
import java.io.IOException
import java.io.ByteArrayOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.time.Instant
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneOffset
import java.util.UUID

data class CardHistoryCursor(val createdAt: Long, val id: String)
data class CardHistoryPage(val items: List<KnowledgeCardEntity>, val nextCursor: CardHistoryCursor?)

class KnowledgeCardRepository internal constructor(
    private val dao: KnowledgeCardDao,
    private val cacheDir: File,
    private val api: LearningApi,
    private val enqueueSync: (Int) -> Unit = {},
    private val userIdFlow: Flow<Int?>? = null,
    private val storageDispatcher: CoroutineDispatcher = Dispatchers.IO,
    private val currentUserId: suspend () -> Int?
) {
    private var verifiedCalendarUser: Int? = null
    constructor(context: Context) : this(
        AppDatabase.getInstance(context).knowledgeCardDao(),
        File(context.applicationContext.cacheDir, "knowledge_cards"),
        PdfRetrofitClient.api,
        enqueueSync = { LearningHistorySyncWorker.enqueue(context.applicationContext, it) },
        userIdFlow = UserManager(context.applicationContext).userIdFlow,
        currentUserId = { UserManager(context.applicationContext).userIdFlow.first() }
    )

    @OptIn(ExperimentalCoroutinesApi::class)
    fun observeAll(): Flow<List<KnowledgeCardEntity>> =
        (userIdFlow ?: flow { emit(currentUserId()) }).flatMapLatest { dao.observeForUser(it) }

    suspend fun getCachedJson(id: String): String? = withStorageLock {
        val entity = dao.getById(id) ?: return@withStorageLock null
        if (entity.userId != null && entity.userId != currentUserId()) return@withStorageLock null
        storedJson(entity)?.let { return@withStorageLock it }
        readCache(entity)
    }

    suspend fun getById(id: String): KnowledgeCardEntity? = withStorageLock {
        requireSafeId(id)
        val entity = dao.getById(id)
        var cached: KnowledgeCardEntity? = null
        if (entity != null) {
            if (entity.userId != null && entity.userId != currentUserId()) return@withStorageLock null
            cached = (storedJson(entity) ?: readCache(entity))?.let { entity.copy(rawJson = it) }
            if (!entity.serverSynced && cached != null) return@withStorageLock cached
            if (entity.userId == null) return@withStorageLock cached ?: entity
        }
        val userId = currentUserId() ?: return@withStorageLock entity
        val remote = try {
            api.getKnowledgeCard(id, userId)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            return@withStorageLock if (currentUserId() == userId) cached ?: entity else null
        }
        if (currentUserId() != userId || remote.user_id != userId || remote.id != id) return@withStorageLock null
        val restored = mergeSummary(remote, userId)
        val json = remote.raw_json?.toString().orEmpty()
        if (json.isNotBlank()) runCatching { writeCache(id, json) }
        pruneCache()
        pruneMetadata(userId, listOf(id))
        restored.copy(rawJson = json.ifBlank { cached?.takeIf { it.serverRevision == remote.server_revision }?.rawJson.orEmpty() })
    }

    suspend fun saveNewCard(
        rawJson: String,
        pdfDisplayName: String? = null,
        pdfUri: String? = null,
        ownerId: Int? = null,
        clientRequestId: String? = null
    ): String = withStorageLock {
        val now = System.currentTimeMillis()
        val id = clientRequestId ?: UUID.randomUUID().toString()
        require(id.length in 1..64 && id.matches(Regex("[A-Za-z0-9_-]+"))) { "Invalid knowledge card identity" }
        val userId = ownerId ?: currentUserId()
        if (clientRequestId != null) {
            val existing = dao.getById(id)
            if (existing != null) {
                require(existing.userId == userId) { "Knowledge card request belongs to another account" }
                // A PDF retry after Room commit must retain later reflections and its original creation time.
                if (!existing.serverSynced) userId?.let { enqueueSync(it) }
                return@withStorageLock id
            }
        }

        val root = runCatching { Json.parseToJsonElement(rawJson).jsonObject }.getOrNull()

        val dataNode = root?.get("data")?.jsonObject ?: root

        fun getStr(path1: String, path2: String): String? {
            val o1 = dataNode?.get(path1)?.jsonObject ?: return null
            return o1[path2]?.jsonPrimitive?.contentOrNull
        }

        val colorHex = getStr("meta", "color")
        val category = getStr("meta", "category")
        val headerTitle = getStr("header", "title")
        val headerSubtitle = getStr("header", "subtitle")
        val footerQuote = getStr("footer", "quote")

        val entity = KnowledgeCardEntity(
            id = id,
            createdAt = now,
            pdfDisplayName = pdfDisplayName,
            pdfUri = pdfUri,
            category = category,
            colorHex = colorHex,
            headerTitle = headerTitle,
            headerSubtitle = headerSubtitle,
            footerQuote = footerQuote,
            // 上传成功前正文是待同步数据，必须留在 Room，不能交给可回收缓存。
            rawJson = rawJson,
            userId = userId
        )
        dao.upsert(entity)
        userId?.let {
            enqueueSync(it)
            if (currentUserId() == it) uploadAndCompact(entity, it)
        }
        id
    }

    /** 旧正文补传成功后才压缩；也补传早期重构已移入缓存的卡片。 */
    suspend fun compactLegacyPayloads() = withStorageLock {
        compactLegacyPayloadsUnlocked()
    }

    private suspend fun compactLegacyPayloadsUnlocked() {
        val userId = currentUserId() ?: return
        dao.getAll().forEach { original ->
            try {
                var entity = original
                if (entity.serverSynced) return@forEach
                // Even unowned legacy cache-only cards need a durable copy before Android reclaims cacheDir.
                val json = storedJson(entity).orEmpty().ifBlank {
                    val file = cacheFile(entity.id)
                    if (file.exists()) file.readText(Charsets.UTF_8) else ""
                }
                if (json.isBlank()) return@forEach
                if (entity.rawJson.isBlank()) {
                    entity = entity.copy(rawJson = json)
                    dao.upsert(entity)
                }
                if (entity.userId != userId) return@forEach
                uploadAndCompact(entity.copy(rawJson = json), userId, prune = false)
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { /* This original remains; one damaged card must not block other uploads. */ }
        }
        pruneCache()
    }

    suspend fun syncRemoteSummaries() = withStorageLock {
        val userId = currentUserId() ?: return@withStorageLock
        compactLegacyPayloadsUnlocked()
        val page = api.getKnowledgeCardSummaries(userId, limit = 100)
        if (currentUserId() != userId) return@withStorageLock
        page.forEach { mergeSummary(it, userId) }
        pruneMetadata(userId)
        if (dao.getAll().any { it.userId == userId && !it.serverSynced }) {
            throw IOException("Knowledge card uploads are still pending")
        }
    }

    suspend fun loadHistoryPage(
        cursor: CardHistoryCursor? = null,
        limit: Int = 100,
        ascending: Boolean = true,
        startAt: Long? = null,
        endAt: Long? = null
    ): CardHistoryPage = withStorageLock {
        val userId = currentUserId() ?: return@withStorageLock CardHistoryPage(emptyList(), null)
        require(limit in 1..100)
        val page = api.getKnowledgeCardSummaries(userId, 0, limit,
            if (ascending) "asc" else "desc",
            cursor?.let { Instant.ofEpochMilli(it.createdAt).toString() }, cursor?.id,
            startAt?.let { Instant.ofEpochMilli(it).toString() }, endAt?.let { Instant.ofEpochMilli(it).toString() })
        if (currentUserId() != userId) return@withStorageLock CardHistoryPage(emptyList(), null)
        val chronological = page.map { CardHistoryCursor(parseServerTimestamp(it.created_at), it.id) }
        if (chronological.zipWithNext().any { (a, b) ->
            val comparison = compareValues(a.createdAt, b.createdAt).takeIf { it != 0 } ?: a.id.compareTo(b.id)
            if (ascending) comparison >= 0 else comparison <= 0
        }) throw IOException("Server ignored card history order")
        val mapped = page.map { item ->
            val timestamp = parseServerTimestamp(item.created_at)
            if (cursor != null) {
                val comparison = compareValues(timestamp, cursor.createdAt).takeIf { it != 0 }
                    ?: item.id.compareTo(cursor.id)
                if (if (ascending) comparison <= 0 else comparison >= 0) throw IOException("Server ignored card history cursor")
            }
            if (startAt != null && timestamp < startAt || endAt != null && timestamp >= endAt)
                throw IOException("Server ignored card date range")
            mergeSummary(item, userId)
        }
        pruneMetadata(userId)
        val next = if (page.size == limit) page.last().let { CardHistoryCursor(parseServerTimestamp(it.created_at), it.id) } else null
        CardHistoryPage(mapped, next)
    }

    /** Pages are kept by the screen, not persisted as an ever-growing Room history. */
    suspend fun loadDateRange(startAt: Long, endAt: Long): List<KnowledgeCardEntity> {
        val userId = currentUserId()
        val result = linkedMapOf<String, KnowledgeCardEntity>()
        var cursor: CardHistoryCursor? = null
        try {
            do {
                val page = loadHistoryPage(cursor, ascending = false, startAt = startAt, endAt = endAt)
                page.items.forEach { result[it.id] = it }
                cursor = page.nextCursor
            } while (cursor != null)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            // Offline: retain the bounded cache and all unsynced operations.
        }
        return withStorageLock {
            if (currentUserId() != userId) return@withStorageLock emptyList()
            dao.getAll().filter { (it.userId == userId || it.userId == null) && it.createdAt >= startAt && it.createdAt < endAt }
                .forEach { if (!it.serverSynced || it.rawJson.isNotBlank() || it.id !in result) result[it.id] = it }
            result.values.sortedWith(compareByDescending<KnowledgeCardEntity> { it.createdAt }.thenByDescending { it.id })
        }
    }

    suspend fun loadCalendarDates(month: YearMonth): Set<LocalDate> = withStorageLock {
        val userId = currentUserId()
        val start = month.atDay(1)
        val end = month.plusMonths(1).atDay(1)
        val localDates = dao.getAll().filter { it.userId == userId || it.userId == null }
            .map { Instant.ofEpochMilli(it.createdAt).atZone(ZoneOffset.UTC).toLocalDate() }
            .filter { !it.isBefore(start) && it.isBefore(end) }.toSet()
        val remoteDates = if (userId == null) emptySet() else try {
            api.getKnowledgeCardDates(userId, start.toString(), end.toString()).map(LocalDate::parse).toSet().also { dates ->
                if (dates.any { it.isBefore(start) || !it.isBefore(end) }) throw IOException("Server ignored calendar range")
                verifiedCalendarUser = userId
            }
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            emptySet()
        }
        if (currentUserId() != userId) emptySet() else localDates + remoteDates
    }

    private suspend fun mergeSummary(item: KnowledgeCardSnapshot, userId: Int): KnowledgeCardEntity {
        requireSafeId(item.id)
        if (item.user_id != userId) throw IOException("Wrong card owner in response")
        val existing = dao.getById(item.id)
        if (existing != null && existing.userId != userId) throw IOException("Card identity ownership conflict")
        if (existing?.rawJson?.isNotBlank() == true) return existing
        if (existing != null && (dao.bodyLength(existing.id) ?: 0) > 0) return existing
        if (existing != null && !existing.serverSynced && cacheFile(item.id).exists()) {
            val pending = existing.copy(rawJson = cacheFile(item.id).readText(Charsets.UTF_8))
            dao.upsert(pending)
            enqueueSync(userId)
            return pending
        }
        if (existing == null || existing.serverRevision != item.server_revision) cacheFile(item.id).delete()
        return item.toEntity().also { dao.upsert(it) }
    }

    private suspend fun pruneMetadata(userId: Int, protectedIds: List<String> = emptyList()) {
        if (verifiedCalendarUser != userId) {
            val today = LocalDate.now(ZoneOffset.UTC)
            try {
                val dates = api.getKnowledgeCardDates(userId, today.toString(), today.plusDays(1).toString())
                if (dates.any { it != today.toString() }) return
                verifiedCalendarUser = userId
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                // Keep old metadata until the server can restore calendar availability.
                return
            }
        }
        dao.pruneSyncedMetadata(userId, 200, protectedIds)
    }

    internal suspend fun acceptReflection(card: KnowledgeCardSnapshot, task: CardReflectionTask) = withStorageLock {
        require(card.user_id == task.userId && card.id == task.cardId)
        val previous = dao.getById(task.cardId)
        if (previous != null) {
            require(previous.userId == task.userId)
            val previousJson = if (!previous.serverSynced) storedJson(previous) else null
            if (!previousJson.isNullOrBlank() &&
                Gson().fromJson(previousJson, JsonObject::class.java) != Gson().fromJson(task.originalJson, JsonObject::class.java) &&
                Gson().fromJson(previousJson, JsonObject::class.java) != card.raw_json) {
                throw IOException("Newer local card edit retained")
            }
        }
        val json = requireNotNull(card.raw_json).toString()
        // A late response is persisted into the original account, never the current login.
        runCatching { writeCache(card.id, json) }
        dao.upsert(card.toEntity())
        pruneCache()
    }

    suspend fun updateCardJson(id: String, newRawJson: String, source: KnowledgeCardEntity? = null) = withStorageLock {
        // 1. 获取数据库中现有的卡片
        val existing = dao.getById(id) ?: source?.takeIf { it.id == id } ?: throw IOException("Card metadata unavailable")
        val userId = currentUserId()
        if (existing.userId != null && existing.userId != userId) return@withStorageLock
        // Persist explicit edits even if the initial creation response has not arrived yet.
        val updatedEntity = existing.copy(rawJson = newRawJson, serverSynced = false,
            serverRevision = existing.serverRevision ?: "pending-local-edit")
        dao.upsert(updatedEntity)
        // Unknown legacy ownership must be resolved before uploading into any account.
        if (userId != null && updatedEntity.userId == userId) {
            enqueueSync(userId)
            uploadAndCompact(updatedEntity, userId)
        }
    }

    private suspend fun uploadAndCompact(entity: KnowledgeCardEntity, userId: Int, prune: Boolean = true) {
        // 兼容上一版只保留缓存的记录：请求前先恢复成持久待同步正文。
        dao.upsert(entity)
        val creation = entity.serverRevision == null
        val receipt = try {
            val request = KnowledgeCardSnapshot(
                    id = entity.id, user_id = userId,
                    created_at = Instant.ofEpochMilli(entity.createdAt).toString(),
                    pdf_display_name = entity.pdfDisplayName, pdf_uri = entity.pdfUri,
                    category = entity.category, color_hex = entity.colorHex,
                    header_title = entity.headerTitle, header_subtitle = entity.headerSubtitle,
                    footer_quote = entity.footerQuote,
                    raw_json = Gson().fromJson(entity.rawJson, JsonObject::class.java)
                )
            if (creation) api.createKnowledgeCard(request) else api.upsertKnowledgeCard(request)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            // 未确认上传的卡片永久保留在 Room，下一次同步重试。
            if (dao.getById(entity.id)?.rawJson.isNullOrBlank()) dao.upsert(entity)
            return
        }
        if (receipt.id != entity.id || receipt.user_id != userId) throw IOException("Invalid card upload acknowledgement")
        if (creation && receipt.request_version != 1) throw IOException("Server has not acknowledged card creation protocol")
        val acknowledgedJson = receipt.raw_json?.toString() ?: throw IOException("Card acknowledgement has no body")
        if (!creation && receipt.raw_json != Gson().fromJson(entity.rawJson, JsonObject::class.java)) {
            throw IOException("Card edit was not fully acknowledged; original retained")
        }
        val acknowledged = receipt.toEntity()
        runCatching { writeCache(entity.id, acknowledgedJson) }
        dao.upsert(acknowledged)
        pruneMetadata(userId, listOf(entity.id))
        if (prune) pruneCache()
    }

    private fun KnowledgeCardSnapshot.toEntity() = KnowledgeCardEntity(
        id = id, createdAt = parseServerTimestamp(created_at),
        pdfDisplayName = pdf_display_name, pdfUri = pdf_uri, category = category,
        colorHex = color_hex, headerTitle = header_title, headerSubtitle = header_subtitle,
        footerQuote = footer_quote, rawJson = "", serverSynced = true, userId = user_id, serverRevision = server_revision
    )

    private fun requireSafeId(id: String) = require(id.matches(Regex("[A-Za-z0-9_-]{1,64}")))

    private suspend fun storedJson(entity: KnowledgeCardEntity): String? {
        if (entity.rawJson.isNotBlank()) return entity.rawJson
        val length = dao.bodyLength(entity.id) ?: return null
        if (length == 0L) return null
        require(length in 1..Int.MAX_VALUE.toLong()) { "Knowledge card body is too large to render; retained in SQLite" }
        val output = ByteArrayOutputStream()
        var position = 1L
        while (position <= length) {
            val chunk = dao.bodyChunk(entity.id, position, 64 * 1024) ?: throw IOException("Knowledge card body disappeared")
            if (chunk.isEmpty() || position - 1 + chunk.size > length) throw IOException("Knowledge card body changed during read")
            output.write(chunk)
            position += chunk.size
        }
        if (output.size().toLong() != length || dao.bodyLength(entity.id) != length) throw IOException("Incomplete knowledge card body; original retained")
        return output.toString(Charsets.UTF_8.name())
    }

    private fun cacheFile(id: String): File {
        requireSafeId(id)
        return File(cacheDir, "$id.json")
    }

    private suspend fun <T> withStorageLock(block: suspend () -> T): T =
        withContext(storageDispatcher) { syncMutex.withLock { block() } }

    private fun readCache(entity: KnowledgeCardEntity): String? {
        val file = cacheFile(entity.id)
        if (!file.exists()) return null
        val text = runCatching { file.readText(Charsets.UTF_8) }.getOrNull() ?: return null
        if (runCatching { Json.parseToJsonElement(text).jsonObject }.isSuccess) return text
        // Only an acknowledged recoverable cache may be discarded; unknown legacy originals stay intact.
        if (entity.serverSynced && entity.userId != null) file.delete()
        return null
    }

    private fun writeCache(id: String, json: String) {
        if (!cacheDir.exists()) cacheDir.mkdirs()
        val file = cacheFile(id)
        val temporary = File(cacheDir, "$id.pending")
        try {
            temporary.writeText(json, Charsets.UTF_8)
            Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        } finally {
            temporary.delete()
        }
    }

    private suspend fun pruneCache(maxFiles: Int = 20) {
        // These temporary files are written only after server acknowledgement and can always be restored.
        cacheDir.listFiles { file -> file.isFile && file.extension == "pending" }?.forEach { it.delete() }
        val pendingPaths = dao.getAll().filter { !it.serverSynced && it.rawJson.isBlank() && (dao.bodyLength(it.id) ?: 0) == 0L }
            .map { cacheFile(it.id).absolutePath }.toSet()
        pruneRecoverableJsonCache(cacheDir, maxFiles, 20L * 1024 * 1024, pendingPaths)
    }

    companion object {
        // ponytail: one lock serializes upload/compaction across repository instances;
        // use per-user locks if simultaneous sync throughput becomes a requirement.
        private val syncMutex = Mutex()
    }
}


