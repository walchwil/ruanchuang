package com.example.help_stu_agent.data.repo

import android.content.Context
import com.example.help_stu_agent.data.db.DbProvider
import com.example.help_stu_agent.data.db.KnowledgeTreeEntity
import com.example.help_stu_agent.data.db.KnowledgeTreeDao
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.KnowledgeMapCreateRequest
import com.example.help_stu_agent.data.net.KnowledgeMapSummaryResponse
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.google.gson.Gson
import com.google.gson.JsonObject
import java.time.Instant
import java.io.File
import java.io.IOException
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.UUID
import java.security.MessageDigest
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.flow.first

data class TreeHistoryCursor(val createdAt: String?, val id: Int, val offset: Int, val useCursor: Boolean)
data class TreeHistoryPage(val items: List<KnowledgeTreeEntity>, val nextCursor: TreeHistoryCursor?)

class KnowledgeTreeRepository internal constructor(
    private val dao: KnowledgeTreeDao,
    private val localCacheDir: File,
    private val legacyFilesDir: File,
    private val api: LearningApi,
    private val currentUserId: suspend () -> Int? = { null },
    private val enqueueSync: (Int) -> Unit = {}
) {
    private val cursorVerifiedUsers = mutableSetOf<Int>()
    constructor(context: Context) : this(
        DbProvider.get(context).knowledgeTreeDao(),
        File(context.cacheDir, "knowledge_trees"),
        File(context.filesDir, "knowledge_trees"),
        PdfRetrofitClient.api,
        { UserManager(context.applicationContext).userIdFlow.first() },
        { LearningHistorySyncWorker.enqueue(context.applicationContext, it) }
    )

    suspend fun saveNewTree(
        pdfDisplayName: String?,
        pdfUri: String?,
        title: String?,
        jsonString: String,
        persistedId: String? = null
    ): String = withStorageLock {
        val userId = currentUserId()
        val saved = saveNewTreeUnlocked(pdfDisplayName, pdfUri, title, jsonString, persistedId, userId = userId)
        if (persistedId == null && userId != null) enqueueSync(userId)
        saved
    }

    /** Persist first; the same durable local ID is used for every upload attempt. */
    suspend fun saveAndSyncNewTree(
        userId: Int, sourceDocId: Int?, clientRequestId: String,
        pdfDisplayName: String?, pdfUri: String?, title: String?, jsonString: String
    ): String = withStorageLock {
        val localId = saveNewTreeUnlocked(
            pdfDisplayName, pdfUri, title, jsonString, null, clientRequestId, userId, sourceDocId
        )
        enqueueSync(userId)
        // The running PDF task owns this result even if login changed while generation was in flight.
        if (currentUserId() != userId) return@withStorageLock localId
        val entity = dao.getById(localId) ?: return@withStorageLock localId
        try {
            uploadSavedTree(entity, userId, sourceDocId) ?: localId
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            localId // Full body remains in filesDir until the server acknowledges it.
        }
    }

    private suspend fun saveNewTreeUnlocked(
        pdfDisplayName: String?, pdfUri: String?, title: String?, jsonString: String,
        persistedId: String?, localId: String = UUID.randomUUID().toString(),
        userId: Int? = null, sourceDocId: Int? = null
    ): String {
        val id = persistedId ?: localId
        require(isSafeFileId(id)) { "Invalid knowledge tree identity" }
        require(persistedId != null || !id.startsWith("server_")) { "Server identities are reserved for acknowledged records" }
        val createdAt = System.currentTimeMillis()
        val parsedRoot = runCatching { Gson().fromJson(jsonString, JsonObject::class.java) }.getOrNull()

        // 完整知识树是服务器的长期数据；手机只保留少量缓存，避免随上传次数永久增长。
        // 待同步文件属于上传队列，不能放入会被系统回收的 cacheDir。
        val dir = if (persistedId == null) legacyFilesDir else localCacheDir
        if (!dir.exists()) dir.mkdirs()

        val jsonFile = File(dir, "$id.json")
        val entity = KnowledgeTreeEntity(
            id = id,
            title = title?.takeIf { it.isNotBlank() } ?: (pdfDisplayName ?: "Knowledge Tree"),
            createdAt = createdAt,
            pdfDisplayName = pdfDisplayName,
            pdfUri = pdfUri,
            jsonPath = jsonFile.absolutePath,
            nodeCount = parsedRoot?.let(::countNodes),
            userId = userId,
            sourceDocId = sourceDocId
        )
        if (persistedId == null) {
            // Journal ownership BEFORE the body: a process exit between file/Room writes is recoverable.
            writeAtomically(intentFile(id), Gson().toJson(TreeWriteIntent(1, entity)))
            writeAtomically(jsonFile, jsonString)
        } else {
            writeAtomically(jsonFile, jsonString)
        }
        dao.upsert(entity)
        if (persistedId == null) intentFile(id).delete()
        pruneLocalFiles()
        return id
    }

    suspend fun listAll(): List<KnowledgeTreeEntity> = withStorageLock {
        recoverInterruptedWrites()
        dao.listAll().filter { it.userId == currentUserId() || it.userId == null }
    }

    fun observe(userId: Int?) = dao.observeForUser(userId)

    private suspend fun <T> withStorageLock(action: suspend () -> T): T = withContext(Dispatchers.IO) {
        syncMutex.withLock { action() }
    }

    private data class TreeWriteIntent(val version: Int, val entity: KnowledgeTreeEntity, val replacedUnknown: KnowledgeTreeEntity? = null)

    private fun intentFile(id: String) = File(legacyFilesDir, "$id.intent")

    private fun isSafeFileId(id: String) = id.length in 1..160 && id.matches(Regex("[A-Za-z0-9_-]+"))

    private fun writeAtomically(file: File, body: String) {
        val temporary = File(file.parentFile, "${file.name}.pending")
        FileOutputStream(temporary).use { stream ->
            stream.write(body.toByteArray(Charsets.UTF_8))
            stream.fd.sync()
        }
        Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }

    /** Recover complete durable files only; never guess the account of an older unjournaled file. */
    private suspend fun recoverInterruptedWrites() {
        val files = legacyFilesDir.listFiles()?.filter { it.isFile } ?: return
        val knownFiles = dao.listAll().filter { it.jsonPath.isNotBlank() }
            .associateBy { File(it.jsonPath).absolutePath }.toMutableMap()
        val ids = files.mapNotNull { file ->
            when {
                file.name.endsWith(".json.pending") -> file.name.removeSuffix(".json.pending")
                file.name.endsWith(".json") -> file.name.removeSuffix(".json")
                file.name.endsWith(".intent") -> file.name.removeSuffix(".intent")
                else -> null
            }?.takeIf(::isSafeFileId)
        }.toSet()
        for (id in ids) {
            val journal = intentFile(id)
            val finalFile = File(legacyFilesDir, "$id.json")
            val temporary = File(legacyFilesDir, "$id.json.pending")
            // A corrupt journal may still contain ownership evidence; retain it rather than downgrading to NULL.
            val intent = if (journal.exists()) {
                runCatching { Gson().fromJson(journal.readText(Charsets.UTF_8), TreeWriteIntent::class.java) }
                    .getOrNull()?.takeIf { it.version == 1 && it.entity?.id == id } ?: continue
            } else null
            val known = knownFiles[finalFile.absolutePath]
            if (intent == null && known != null && finalFile.isFile) continue
            val source = if (temporary.exists() && readTreeObject(temporary) != null) temporary else finalFile
            val root = readTreeObject(source) ?: continue // Interrupted/invalid files remain untouched.
            if (source == temporary) {
                Files.move(temporary.toPath(), finalFile.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            }
            val restored = (intent?.entity ?: known)?.copy(jsonPath = finalFile.absolutePath) ?: KnowledgeTreeEntity(
                // An unjournaled server_* filename is not proof of acknowledgement or ownership.
                id = if (id.startsWith("server_")) "recovered_${fileIdentity(id)}" else id,
                title = runCatching { root.get("title")?.asString }.getOrNull()?.takeIf(String::isNotBlank) ?: "Knowledge Tree",
                createdAt = finalFile.lastModified(), pdfDisplayName = null, pdfUri = null,
                jsonPath = finalFile.absolutePath, userId = null
            )
            // An old journal must not overwrite a newer Room record from a successful retry.
            val replaced = intent?.replacedUnknown
            val previous = replaced?.let { dao.getById(it.id) }
            if (replaced != null && (previous == null || previous.userId == null && !previous.serverSynced)) {
                dao.acknowledgeUpload(replaced.id, restored)
                deleteOwnedOriginal(replaced.jsonPath, finalFile)
            } else if (dao.getById(restored.id) == null) dao.upsert(restored)
            knownFiles[finalFile.absolutePath] = restored
            if (!restored.id.startsWith("server_")) restored.userId?.let(enqueueSync)
            journal.delete() // Both the Room record and its retry request have been persisted.
        }
    }

    private fun readTreeObject(file: File): JsonObject? = if (!file.isFile) null else runCatching {
        Gson().fromJson(file.readText(Charsets.UTF_8), JsonObject::class.java)
    }.getOrNull()

    private fun fileIdentity(id: String) = MessageDigest.getInstance("SHA-256")
        .digest(id.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    /**
     * 从服务器同步历史列表，只把摘要元数据写入 Room，不把完整 map_json 下载到列表页。
     * 请求失败会抛出异常，由页面继续使用现有本地缓存。
     */
    suspend fun syncRemoteSummaries(userId: Int, limit: Int = 100) = withStorageLock {
        if (currentUserId() != userId) throw IOException("Knowledge tree account changed")
        recoverInterruptedWrites()
        // 只有远端请求成功后才更新列表。先迁移旧版本本地数据，避免清空 Room 导致历史消失。
        migrateLegacyTrees(userId)

        val requestedLimit = limit.coerceIn(1, 100)

        val remote = api.getKnowledgeMapSummaries(
            userId = userId,
            skip = 0,
            limit = requestedLimit
        )

        if (currentUserId() != userId) throw IOException("Knowledge tree account changed")
        validatePage(remote, userId, null)
        remote.forEach { storeSummary(it, userId) }
        if (remote.isNotEmpty() && remote.all { it.server_revision != null }) cursorVerifiedUsers.add(userId)
        pruneMetadata(userId)
        pruneLocalFiles()
        if (dao.listAll().any { it.userId == userId && !it.id.startsWith("server_") }) {
            throw IOException("Knowledge tree uploads are still pending")
        }
    }

    /** Full server history stays in page memory; Room only retains a bounded recent working set. */
    suspend fun loadHistoryPage(cursor: TreeHistoryCursor? = null, limit: Int = 20): TreeHistoryPage = withStorageLock {
        val owner = currentUserId() ?: return@withStorageLock TreeHistoryPage(emptyList(), null)
        require(limit in 1..100)
        val remote = api.getKnowledgeMapSummaries(owner, if (cursor?.useCursor == false) cursor.offset else 0, limit,
            if (cursor?.useCursor == true) cursor.createdAt else null, if (cursor?.useCursor == true) cursor.id else null)
        if (currentUserId() != owner) return@withStorageLock TreeHistoryPage(emptyList(), null)
        validatePage(remote, owner, cursor)
        val result = remote.map { storeSummary(it, owner) }
        if (remote.isNotEmpty() && remote.all { it.server_revision != null }) cursorVerifiedUsers.add(owner)
        pruneMetadata(owner)
        pruneLocalFiles()
        val next = remote.lastOrNull()?.takeIf { remote.size == limit }?.let {
            TreeHistoryCursor(it.created_at, it.id, (cursor?.offset ?: 0) + remote.size, it.server_revision != null)
        }
        TreeHistoryPage(result, next)
    }

    private fun validatePage(items: List<KnowledgeMapSummaryResponse>, owner: Int, cursor: TreeHistoryCursor?) {
        var previous = cursor?.let { it.createdAt to it.id }
        items.forEach { item ->
            if (item.user_id != owner || item.id <= 0) throw IOException("Invalid knowledge tree summary owner")
            item.created_at?.let { if (parseServerTimestamp(it, Long.MIN_VALUE) == Long.MIN_VALUE) throw IOException("Invalid tree timestamp") }
            previous?.let { boundary ->
                val time = item.created_at?.let { parseServerTimestamp(it, Long.MIN_VALUE) }
                val before = boundary.first?.let { parseServerTimestamp(it, Long.MIN_VALUE) }
                if (before == null && time != null || time != null && before != null && time > before ||
                    time == before && item.id >= boundary.second) throw IOException("Server ignored knowledge tree history cursor/order")
            }
            previous = item.created_at to item.id
        }
    }

    private suspend fun storeSummary(item: KnowledgeMapSummaryResponse, owner: Int): KnowledgeTreeEntity {
        val id = "server_${item.id}"
        var existing = dao.getById(id)
        if (existing != null && existing.userId != null && existing.userId != owner) throw IOException("Tree identity ownership conflict")
        if (existing != null && existing.userId == null && !existing.serverSynced) {
            // The owned server record is distinct from an unowned old local snapshot. Preserve that snapshot.
            preserveUnknownCollision(existing)
            existing = null
        }
        var path = existing?.jsonPath.orEmpty()
        if (item.server_revision != null && existing?.serverRevision != item.server_revision) {
            deleteRecoverableCache(id)
            if (existing?.serverSynced == true) deleteOwnedOriginal(existing.jsonPath, File(localCacheDir, "$id.json"))
            path = ""
        }
        val result = KnowledgeTreeEntity(id, item.title?.takeIf { it.isNotBlank() } ?: "Knowledge Tree",
            parseServerTimestamp(item.created_at, Long.MIN_VALUE), item.file_name, null, path, item.node_count.takeIf { it > 0 }, item.summary,
            owner, item.source_doc_id, serverSynced = true, serverRevision = item.server_revision ?: existing?.serverRevision)
        dao.upsert(result)
        return result
    }

    private suspend fun preserveUnknownCollision(original: KnowledgeTreeEntity) {
        val id = "legacy-${UUID.randomUUID()}"
        legacyFilesDir.mkdirs()
        val source = original.jsonPath.takeIf { it.isNotBlank() }?.let(::File)
        val destination = File(legacyFilesDir, "$id.json")
        val saved = original.copy(id = id, jsonPath = if (source?.isFile == true) destination.absolutePath else original.jsonPath,
            serverSynced = false, serverRevision = null)
        writeAtomically(intentFile(id), Gson().toJson(TreeWriteIntent(1, saved, original)))
        if (source?.isFile == true) writeAtomically(destination, source.readText(Charsets.UTF_8))
        dao.acknowledgeUpload(original.id, saved)
        deleteOwnedOriginal(original.jsonPath, destination)
        intentFile(id).delete()
    }

    private fun deleteOwnedOriginal(path: String, saved: File) {
        if (path.isBlank()) return
        val source = File(path).canonicalFile
        val parent = source.parentFile ?: return
        if (source != saved.canonicalFile && parent in setOf(localCacheDir.canonicalFile, legacyFilesDir.canonicalFile)) source.delete()
    }

    private fun deleteRecoverableCache(id: String) { File(localCacheDir, "$id.json").delete() }
    private suspend fun pruneMetadata(owner: Int, protectedIds: List<String> = emptyList()) {
        if (owner !in cursorVerifiedUsers || currentUserId() != owner) return
        val retained = mutableListOf<String>()
        dao.listAll().filter { it.userId == owner && it.serverSynced && it.jsonPath.isNotBlank() }.forEach { row ->
            val source = File(row.jsonPath)
            if (source.canonicalFile.parentFile == legacyFilesDir.canonicalFile && source.isFile) {
                try {
                    localCacheDir.mkdirs()
                    val destination = File(localCacheDir, "${row.id}.json")
                    writeAtomically(destination, source.readText(Charsets.UTF_8))
                    dao.upsert(row.copy(jsonPath = destination.absolutePath))
                    source.delete()
                } catch (cancelled: CancellationException) { throw cancelled }
                catch (_: Exception) { retained.add(row.id) } // Keep the proof linking this durable copy to its server record.
            }
        }
        dao.pruneSyncedMetadata(owner, 200, (protectedIds + retained).distinct())
    }

    /**
     * 将早期版本只存在 filesDir/Room 的完整知识树补传到服务器。
     * 单条失败不会影响其它记录，也不会删除失败记录或其文件。
     */
    private suspend fun migrateLegacyTrees(userId: Int) {
        val legacy = dao.listAll().filter { it.userId == userId && !it.id.startsWith("server_") }
        legacy.forEach { entity ->
            if (currentUserId() != userId) throw IOException("Knowledge tree account changed")
            try {
                uploadSavedTree(entity, userId)
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                // Retain this record and file; failures do not stop other pending uploads.
            }
        }
    }

    private suspend fun uploadSavedTree(entity: KnowledgeTreeEntity, userId: Int, sourceDocId: Int? = null): String? {
        val file = entity.jsonPath.takeIf(String::isNotBlank)?.let(::File) ?: return null
        if (!file.exists()) return null
        val mapJson = Gson().fromJson(file.readText(Charsets.UTF_8), JsonObject::class.java) ?: return null
        val requestId = fileIdentity(entity.id)
        val response = api.createKnowledgeMap(KnowledgeMapCreateRequest(
            user_id = userId, source_doc_id = sourceDocId ?: entity.sourceDocId, map_json = mapJson,
            created_at = Instant.ofEpochMilli(entity.createdAt).toString(), client_request_id = requestId
        ))
        if (response.id <= 0 || response.user_id != userId || response.map_json == null) throw IOException("Invalid tree upload receipt")
        val serverId = "server_${response.id}"
        val collision = dao.getById(serverId)
        if (collision?.userId == null && collision != null && !collision.serverSynced) preserveUnknownCollision(collision)
        else if (collision != null && collision.userId != userId) throw IOException("Tree identity ownership conflict")
        val cachedFile = File(localCacheDir, "$serverId.json")
        val copied = runCatching {
            localCacheDir.mkdirs()
            // A retry receipt may include a later server edit. Cache that current result, not the old upload.
            writeAtomically(cachedFile, response.map_json.toString())
        }.isSuccess
        val keptOriginal = !copied && response.map_json == mapJson
        dao.acknowledgeUpload(entity.id, entity.copy(id = serverId,
            createdAt = response.created_at?.let { parseServerTimestamp(it, entity.createdAt) } ?: entity.createdAt,
            jsonPath = if (copied) cachedFile.absolutePath else if (keptOriginal) file.absolutePath else "",
            serverSynced = true, serverRevision = response.server_revision,
            nodeCount = countNodes(response.map_json)))
        if (!keptOriginal) file.delete()
        if (response.server_revision != null) cursorVerifiedUsers.add(userId)
        pruneMetadata(userId, listOf(serverId))
        pruneLocalFiles()
        return serverId
    }

    /** Pending PDF checkpoints keep their original request identity while Room replaces local IDs. */
    suspend fun resolveRequestTreeId(requestId: String, userId: Int): String = withStorageLock {
        if (currentUserId() != userId) throw IOException("Knowledge tree account changed")
        val receipt = api.getKnowledgeMapRequest(fileIdentity(requestId), userId)
        if (receipt.user_id != userId || receipt.id <= 0 || currentUserId() != userId) throw IOException("Invalid tree request receipt")
        "server_${receipt.id}"
    }

    suspend fun loadJsonById(id: String): String? = withStorageLock {
        require(isSafeFileId(id))
        recoverInterruptedWrites()
        val e = dao.getById(id)
        val activeUserId = currentUserId()
        if (e?.userId != null && e.userId != activeUserId) return@withStorageLock null
        if (id.matches(Regex("server_[1-9][0-9]*")) && !(e != null && e.userId == null && !e.serverSynced)) {
            if (activeUserId == null) return@withStorageLock null
            // 先读有限缓存，缓存失效时再请求服务器，保证弱网下仍能打开最近内容。
            if (e != null && e.jsonPath.isNotBlank()) {
                val cached = File(e.jsonPath)
                if (readTreeObject(cached) != null) {
                    val text = cached.readText(Charsets.UTF_8)
                    return@withStorageLock if (currentUserId() == activeUserId) text else null
                }
                if (e.serverSynced) deleteRecoverableCache(id)
            }
            val serverId = id.removePrefix("server_").toIntOrNull() ?: return@withStorageLock null
            val remote = api.getKnowledgeMap(serverId, activeUserId)
            if (remote.id != serverId || remote.user_id != activeUserId || currentUserId() != activeUserId) return@withStorageLock null
            val json = remote.map_json?.toString() ?: return@withStorageLock null
            val metadata = KnowledgeTreeEntity(id,
                treeTitle(remote.map_json) ?: e?.title ?: "Knowledge Tree",
                remote.created_at?.let { parseServerTimestamp(it, e?.createdAt ?: Long.MIN_VALUE) } ?: e?.createdAt ?: Long.MIN_VALUE,
                e?.pdfDisplayName, null, "", countNodes(remote.map_json), e?.summary, activeUserId, remote.source_doc_id,
                serverSynced = true, serverRevision = remote.server_revision)
            var path = ""
            runCatching {
                localCacheDir.mkdirs()
                val file = File(localCacheDir, "$id.json")
                writeAtomically(file, json)
                path = file.absolutePath
            }
            dao.upsert(metadata.copy(jsonPath = path))
            if (remote.server_revision != null) cursorVerifiedUsers.add(activeUserId)
            pruneMetadata(activeUserId, listOf(id))
            pruneLocalFiles()
            return@withStorageLock json
        }

        if (e == null || e.jsonPath.isBlank()) return@withStorageLock null
        val f = File(e.jsonPath)
        if (readTreeObject(f) != null) f.readText(Charsets.UTF_8) else null
    }

    private suspend fun pruneLocalFiles(maxFiles: Int = 3) {
        if (!localCacheDir.exists()) return
        val pendingUploadPaths = dao.listAll()
            .filterNot { it.serverSynced }
            .mapNotNull { it.jsonPath.takeIf(String::isNotBlank) }
            .map { File(it).absolutePath }
            .toSet()
        pruneRecoverableJsonCache(localCacheDir, maxFiles, 24L * 1024 * 1024, pendingUploadPaths)
        localCacheDir.listFiles { file -> file.isFile && file.name.endsWith(".pending") }?.forEach { it.delete() }
    }

    private fun treeTitle(root: JsonObject): String? = listOf("title", "name").mapNotNull { key ->
        root.get(key)?.takeIf { it.isJsonPrimitive && it.asJsonPrimitive.isString }?.asString?.takeIf { it.isNotBlank() }
    }.firstOrNull()

    private fun countNodes(root: JsonObject): Int {
        val pending = java.util.ArrayDeque<JsonObject>()
        pending.add(root)
        var count = 0
        while (!pending.isEmpty()) {
            val node = pending.removeLast()
            count++
            node.get("children")?.takeIf { it.isJsonArray }?.asJsonArray?.forEach { child -> if (child.isJsonObject) pending.add(child.asJsonObject) }
        }
        return count
    }

    companion object {
        // ponytail: serialize migration/save across instances; per-account locks if concurrency requires it.
        private val syncMutex = Mutex()
    }
}
