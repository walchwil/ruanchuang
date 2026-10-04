package com.example.help_stu_agent.data.repo

import android.content.Context
import com.example.help_stu_agent.data.db.MeetingMinutesDao
import com.example.help_stu_agent.data.db.MeetingMinutesEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.MeetingMemoRequest
import com.example.help_stu_agent.data.net.MeetingMemoResponse
import com.example.help_stu_agent.data.net.MeetingMemoSummaryResponse
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.example.help_stu_agent.data.sync.MeetingMemoSyncWorker
import com.google.gson.Gson
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.firstOrNull
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.io.File
import java.io.IOException
import androidx.work.WorkManager
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive

data class MeetingHistoryCursor(val createdAt: String, val id: String)
data class MeetingHistoryPage(val items: List<MeetingMinutesEntity>, val nextCursor: MeetingHistoryCursor?)

/**
 * 会议纪要仓库：已同步记录在 Room 中只保留摘要；待上传正文必须持久保留。
 */
class MeetingMinutesRepository internal constructor(
    private val dao: MeetingMinutesDao,
    private val cacheDir: File,
    private val api: LearningApi,
    private val currentUserId: suspend () -> Int? = { null },
    private val enqueueSync: (Int) -> Unit = {},
    private val cancelTranscription: (String) -> Unit = {},
    private val audioTaskExists: (String) -> Boolean = { true },
    private val protectedAudioTaskIds: () -> List<String> = { emptyList() }
) {
    constructor(dao: MeetingMinutesDao, context: Context) : this(
        dao,
        File(context.applicationContext.cacheDir, "meeting_minutes"),
        PdfRetrofitClient.api,
        { UserManager(context.applicationContext).userIdFlow.firstOrNull() },
        { userId -> MeetingMemoSyncWorker.enqueue(context.applicationContext, userId) },
        { id ->
            WorkManager.getInstance(context.applicationContext).cancelUniqueWork("meeting_transcribe_$id")
            MeetingAudioStorage(context.applicationContext).discardTask(id)
        },
        { id -> MeetingAudioStorage(context.applicationContext).hasTask(id) },
        { MeetingAudioStorage(context.applicationContext).tasks().map { it.id } }
    )

    fun observeAll(): Flow<List<MeetingMinutesEntity>> = dao.observeAll()

    fun observeByUserId(userId: Int): Flow<List<MeetingMinutesEntity>> = dao.observeByUserId(userId)

    fun observeDeletes(): Flow<Pair<Int, String>> = deletedMemos

    suspend fun getAll(): List<MeetingMinutesEntity> = dao.getAll()

    private suspend fun <T> withStorageLock(action: suspend () -> T): T = withContext(Dispatchers.IO) {
        syncMutex.withLock { action() }
    }

    suspend fun getById(id: String, forceRemote: Boolean = false): MeetingMinutesEntity? = withStorageLock {
        val local = dao.getById(id)
        val activeUser = currentUserId()
        if (local?.pendingDelete == true ||
            (local != null && local.userId != activeUser)) return@withStorageLock null
        // 待上传正文是本地事实记录，不能被较旧的缓存覆盖。
        val resolved = local?.let { if (hasFullPayload(it)) it else resolveCachedPayload(it) }
        if (!forceRemote && resolved != null && hasFullPayload(resolved)) return@withStorageLock resolved

        val userId = activeUser ?: local?.userId ?: return@withStorageLock resolved
        val remote = try {
            api.getMeetingMemo(id, userId)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            return@withStorageLock if (forceRemote) null else resolved
        }
        if (remote.id != id || remote.user_id != userId || currentUserId() != userId) return@withStorageLock null
        val entity = remote.toEntity(audioLocalPath = local?.audioLocalPath)
        persistSummaryAndCache(entity)
        entity
    }

    suspend fun getRecentByUserId(userId: Int, limit: Int = 10): List<MeetingMinutesEntity> =
        dao.getRecentByUserId(userId, limit)

    suspend fun save(entity: MeetingMinutesEntity, requiresAudioTask: Boolean = false): Boolean = withStorageLock {
        currentCoroutineContext().ensureActive()
        if (dao.getById(entity.id)?.pendingDelete == true || (requiresAudioTask && !audioTaskExists(entity.id))) return@withStorageLock false
        // 先持久化完整正文；网络失败或进程中断都可在下次同步时重试。
        dao.insert(entity.copy(serverSynced = false))
        // 队列先落到 WorkManager，进程在网络请求中途退出仍会恢复同步。
        enqueueSync(entity.userId)
        val activeUser = currentUserId()
        if (activeUser == entity.userId && upload(entity)) persistSummaryAndCache(entity)
        true
    }

    suspend fun saveAll(entities: List<MeetingMinutesEntity>) {
        entities.forEach { save(it) }
    }

    suspend fun syncRemote(userId: Int, limit: Int = 100) = withStorageLock {
        val activeUser = currentUserId()
        if (activeUser != userId) return@withStorageLock
        flushPendingDeletes(userId)
        migrateLegacyPayloadsUnlocked(userId)
        val remote = api.getMeetingMemos(userId, limit = limit.coerceIn(1, 100))
        if (currentUserId() != userId) throw IOException("Meeting account changed")
        cacheRemoteSummaries(remote, userId)
        // A complete response proves absence everywhere; a full first page only proves newer absences.
        val ids = remote.map { it.id }.toSet()
        val oldest = remote.minOfOrNull { parseServerTimestamp(it.created_at) }
        val protected = protectedAudioTaskIds().toSet()
        dao.getAll().filter { it.userId == userId && it.serverSynced && !hasFullPayload(it) && it.id !in ids &&
            it.id !in protected && (remote.size < limit.coerceIn(1, 100) || (oldest != null && it.createdAt > oldest)) }
            .forEach { dao.deleteById(it.id) }
        pruneMetadata(userId)
        if (dao.getPendingDeletes(userId).isNotEmpty() ||
            dao.getAll().any { it.userId == userId && hasFullPayload(it) }) {
            throw IOException("Meeting memo operations are still pending")
        }
    }

    /** Fetches only the requested page. Room keeps recent summaries; an older page can live in the UI. */
    suspend fun loadHistoryPage(cursor: MeetingHistoryCursor? = null, limit: Int = 50,
        startAt: String? = null, endAt: String? = null, keyword: String? = null): MeetingHistoryPage = withStorageLock {
        val userId = currentUserId() ?: throw IOException("Meeting account unavailable")
        val pageSize = limit.coerceIn(1, 100)
        val remote = api.getMeetingMemos(userId, limit = pageSize,
            beforeCreatedAt = cursor?.createdAt, beforeId = cursor?.id,
            startAt = startAt, endAt = endAt, keyword = keyword)
        if (currentUserId() != userId || remote.any { it.user_id != userId }) throw IOException("Meeting account changed")
        // An older server ignoring the cursor must not cause an endless repeat of page one.
        if (cursor != null && remote.any { it.id == cursor.id }) throw IOException("Meeting cursor was not applied")
        val items = cacheRemoteSummaries(remote, userId)
        pruneMetadata(userId)
        val next = remote.lastOrNull()?.takeIf { remote.size == pageSize }?.let {
            MeetingHistoryCursor(it.created_at ?: throw IOException("Meeting cursor timestamp missing"), it.id)
        }
        MeetingHistoryPage(items, next)
    }

    private suspend fun cacheRemoteSummaries(remote: List<MeetingMemoSummaryResponse>, userId: Int): List<MeetingMinutesEntity> {
        if (remote.any { it.user_id != userId }) throw IOException("Meeting owner mismatch")
        val items = mutableListOf<MeetingMinutesEntity>()
        for (item in remote) {
            val existing = dao.getById(item.id)
            if (existing?.pendingDelete == true) continue
            val summary = item.toEntity(existing)
            if (existing == null || !hasFullPayload(existing)) {
                if (existing != null && summary.updatedAt != existing.updatedAt) cacheFile(item.id).delete()
                dao.insert(summary)
            }
            items += summary
        }
        return items
    }

    private suspend fun pruneMetadata(userId: Int) {
        dao.pruneSyncedMetadata(userId, 200, protectedAudioTaskIds())
    }

    /** 首次升级时把旧版 Room 正文补传到服务器，再释放 Room 中的重复大字段。 */
    suspend fun migrateLegacyPayloads(userId: Int) = withStorageLock {
        migrateLegacyPayloadsUnlocked(userId)
    }

    private suspend fun migrateLegacyPayloadsUnlocked(userId: Int) {
        dao.getAll()
            .filter { it.userId == userId && hasFullPayload(it) }
            .forEach { entity ->
                if (upload(entity)) persistSummaryAndCache(entity)
            }
    }

    suspend fun search(keyword: String): List<MeetingMinutesEntity> {
        val userId = currentUserId() ?: return emptyList()
        val result = linkedMapOf<String, MeetingMinutesEntity>()
        var cursor: MeetingHistoryCursor? = null
        try {
            do {
                val page = loadHistoryPage(cursor, 100, keyword = keyword.takeIf(String::isNotBlank))
                page.items.forEach { result[it.id] = it }
                cursor = page.nextCursor
            } while (cursor != null)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            // Offline search still covers the retained cache and durable pending records.
        }
        if (currentUserId() != userId) return emptyList()
        val local = if (keyword.isBlank()) dao.getAll() else dao.search(keyword)
        local.filter { it.userId == userId }.forEach { result[it.id] = it }
        return result.values.sortedWith(compareByDescending<MeetingMinutesEntity> { it.createdAt }.thenByDescending { it.id })
    }

    suspend fun delete(id: String) = withStorageLock {
        val activeUser = currentUserId() ?: return@withStorageLock
        require(id.matches(Regex("[A-Za-z0-9_-]{1,64}")))
        // Older visible entries may already be evicted from Room; their offline delete intent still needs persistence.
        val local = dao.getById(id) ?: MeetingMinutesEntity(id = id, userId = activeUser,
            rawText = "", summary = "", pointsJson = "", todosJson = "", audioFileName = "",
            audioFileSize = 0, audioLocalPath = null, pendingDelete = true).also { dao.insert(it) }
        if (activeUser != local.userId) return@withStorageLock
        dao.markPendingDelete(id)
        deletedMemos.emit(activeUser to id)
        cancelTranscription(id)
        enqueueSync(local.userId)
        runCatching {
            cacheFile(id).delete()
            local.audioLocalPath?.let { path ->
                val file = File(path)
                val audioDir = File(cacheDir.parentFile, "meeting_audio")
                if (file.parentFile?.canonicalFile == audioDir.canonicalFile) file.delete()
            }
        }
        tryDeleteRemote(id, local.userId)
    }

    private suspend fun flushPendingDeletes(userId: Int) {
        dao.getPendingDeletes(userId).forEach { tryDeleteRemote(it.id, userId) }
    }

    private suspend fun tryDeleteRemote(id: String, userId: Int) {
        try {
            api.deleteMeetingMemo(id, userId)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            return // 保留持久标记，历史页和详情页都继续隐藏该记录。
        }
        dao.deleteById(id)
    }

    private suspend fun resolveCachedPayload(entity: MeetingMinutesEntity): MeetingMinutesEntity {
        val file = cacheFile(entity.id)
        if (!file.exists()) return entity
        return runCatching {
            val payload = Gson().fromJson(file.readText(Charsets.UTF_8), CachedPayload::class.java)
            entity.copy(
                rawText = payload.rawText.orEmpty(),
                pointsJson = payload.pointsJson.orEmpty(),
                todosJson = payload.todosJson.orEmpty(),
                minutesMarkdown = payload.minutesMarkdown.orEmpty()
            )
        }.getOrDefault(entity)
    }

    private suspend fun persistSummaryAndCache(entity: MeetingMinutesEntity) {
        // 服务器已经确认持久化。缓存写入失败时仍可按 ID 恢复，不能使保存流程失败。
        runCatching {
            if (!cacheDir.exists()) cacheDir.mkdirs()
            val payload = CachedPayload(entity.rawText, entity.pointsJson, entity.todosJson, entity.minutesMarkdown)
            cacheFile(entity.id).writeText(Gson().toJson(payload), Charsets.UTF_8)
        }

        dao.insert(
            entity.copy(
                rawText = "",
                pointsJson = "",
                todosJson = "",
                minutesMarkdown = "",
                serverSynced = true
            )
        )
        pruneCache()
        pruneMetadata(entity.userId)
    }

    private suspend fun upload(entity: MeetingMinutesEntity): Boolean = try {
        if (currentUserId() != entity.userId) false else {
            val saved = api.upsertMeetingMemo(entity.toRequest())
            if (saved.id != entity.id || saved.user_id != entity.userId) throw IOException("Meeting acknowledgement differs")
            currentUserId() == entity.userId
        }
    } catch (cancelled: CancellationException) {
        throw cancelled
    } catch (error: retrofit2.HttpException) {
        val receipt = runCatching { Gson().fromJson(error.response()?.errorBody()?.string(),
            com.google.gson.JsonObject::class.java).getAsJsonObject("detail") }.getOrNull()
        val expected = Gson().toJsonTree(mapOf("user_id" to entity.userId, "id" to entity.id, "deleted" to true))
        if (error.code() == 410 && receipt == expected) {
            dao.deleteById(entity.id)
            cacheFile(entity.id).delete()
            cancelTranscription(entity.id)
        }
        false
    } catch (_: Exception) {
        false
    }

    private data class CachedPayload(
        val rawText: String?, val pointsJson: String?,
        val todosJson: String?, val minutesMarkdown: String?
    )

    private fun hasFullPayload(entity: MeetingMinutesEntity): Boolean =
        entity.rawText.isNotBlank() || entity.minutesMarkdown.isNotBlank() ||
            entity.pointsJson.isNotBlank() || entity.todosJson.isNotBlank()

    private fun cacheFile(id: String): File = File(cacheDir, "$id.json")

    private fun pruneCache(maxFiles: Int = 30) {
        pruneRecoverableJsonCache(cacheDir, maxFiles, 30L * 1024 * 1024)
    }

    private fun MeetingMinutesEntity.toRequest() = MeetingMemoRequest(
        id = id,
        user_id = userId,
        raw_text = rawText,
        summary = summary,
        points_json = pointsJson,
        todos_json = todosJson,
        minutes_markdown = minutesMarkdown,
        audio_file_name = audioFileName,
        audio_file_size = audioFileSize,
        course_name = courseName,
        topic = topic,
        duration = duration,
        created_at = java.time.Instant.ofEpochMilli(createdAt).toString(),
        updated_at = java.time.Instant.ofEpochMilli(updatedAt).toString()
    )

    private fun MeetingMemoResponse.toEntity(audioLocalPath: String?) = MeetingMinutesEntity(
        id = id,
        userId = user_id,
        rawText = raw_text.orEmpty(),
        summary = summary.orEmpty(),
        pointsJson = points_json.orEmpty(),
        todosJson = todos_json.orEmpty(),
        minutesMarkdown = minutes_markdown.orEmpty(),
        audioFileName = audio_file_name.orEmpty(),
        audioFileSize = audio_file_size ?: 0L,
        audioLocalPath = audioLocalPath,
        createdAt = parseServerTimestamp(created_at),
        updatedAt = parseServerTimestamp(updated_at),
        courseName = course_name.orEmpty(),
        topic = topic.orEmpty(),
        duration = duration ?: 0L,
        serverSynced = true
    )

    private fun MeetingMemoSummaryResponse.toEntity(existing: MeetingMinutesEntity?) = MeetingMinutesEntity(
        id = id,
        userId = user_id,
        rawText = "",
        summary = summary.orEmpty(),
        pointsJson = "",
        todosJson = "",
        minutesMarkdown = "",
        audioFileName = audio_file_name.orEmpty(),
        audioFileSize = audio_file_size ?: 0L,
        audioLocalPath = existing?.audioLocalPath,
        createdAt = parseServerTimestamp(created_at, existing?.createdAt ?: System.currentTimeMillis()),
        updatedAt = parseServerTimestamp(updated_at, existing?.updatedAt ?: System.currentTimeMillis()),
        courseName = course_name.orEmpty(),
        topic = topic.orEmpty(),
        duration = duration ?: 0L,
        serverSynced = true
    )

    companion object {
        // ponytail: one lock serializes fetch/save/delete across repository instances;
        // replace with per-user locks if simultaneous sync throughput requires it.
        private val syncMutex = Mutex()
        private val deletedMemos = MutableSharedFlow<Pair<Int, String>>(extraBufferCapacity = 64)
    }

}
