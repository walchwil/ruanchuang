package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.db.MeetingMinutesDao
import com.example.help_stu_agent.data.db.MeetingMinutesEntity
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.MeetingMemoRequest
import com.example.help_stu_agent.data.net.MeetingMemoResponse
import com.example.help_stu_agent.data.net.MeetingMemoSummaryResponse
import com.google.gson.Gson
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.IOException
import java.io.File
import java.lang.reflect.Proxy
import com.example.help_stu_agent.data.net.parseServerTimestamp
import okhttp3.ResponseBody.Companion.toResponseBody

/** Exercise the actual repository with an in-memory DAO/API, without Android or a live server. */
class MeetingMinutesRepositoryTest {
    @get:Rule val temporaryFolder = TemporaryFolder()

    private val local = linkedMapOf<String, MeetingMinutesEntity>()
    private val remote = linkedMapOf<String, MeetingMemoResponse>()
    private var uploadFailure: Exception? = null
    private var deleteFailure: Exception? = null
    private var ignoreCursor = false
    private val deleteUsers = mutableListOf<Int?>()
    private val gson = Gson()

    private val dao = proxy(MeetingMinutesDao::class.java) { name, args ->
        when (name) {
            "insert" -> { val e = args[0] as MeetingMinutesEntity; local[e.id] = e; Unit }
            "getById" -> local[args[0] as String]
            "getAll" -> local.values.filterNot { it.pendingDelete }
            "getPendingDeletes" -> local.values.filter { it.userId == args[0] && it.pendingDelete }
            "pruneSyncedMetadata" -> {
                val userId = args[0] as Int
                val maxRecords = args[1] as Int
                val protected = args[2] as List<*>
                val recent = local.values.filter { it.userId == userId && it.serverSynced && !it.pendingDelete }
                    .sortedWith(compareByDescending<MeetingMinutesEntity> { it.createdAt }.thenByDescending { it.id })
                    .take(maxRecords).map { it.id }.toSet()
                local.values.filter { it.userId == userId && it.serverSynced && !it.pendingDelete && it.rawText.isEmpty() &&
                    it.minutesMarkdown.isEmpty() && it.pointsJson.isEmpty() && it.todosJson.isEmpty() &&
                    it.id !in protected && it.id !in recent }.map { it.id }.forEach { local.remove(it) }
                Unit
            }
            "search" -> local.values.filterNot { it.pendingDelete }.filter { (args[0] as String) in it.summary }
            "markPendingDelete" -> {
                val id = args[0] as String
                local[id]?.let {
                    local[id] = it.copy(pendingDelete = true, rawText = "", summary = "",
                        pointsJson = "", todosJson = "", minutesMarkdown = "")
                }
                Unit
            }
            "deleteById" -> { local.remove(args[0] as String); Unit }
            else -> error("Unexpected DAO call: $name")
        }
    }

    private val api = proxy(LearningApi::class.java) { name, args ->
        when (name) {
            "upsertMeetingMemo" -> {
                uploadFailure?.let { throw it }
                val request = args[0] as MeetingMemoRequest
                gson.fromJson(gson.toJson(request), MeetingMemoResponse::class.java).also { remote[it.id] = it }
            }
            "getMeetingMemo" -> remote[args[0] as String] ?: throw IOException("Missing memo")
            "getMeetingMemos" -> {
                val before = args[3] as String?
                val beforeId = args[4] as String?
                val start = args[5] as String?
                val end = args[6] as String?
                val keyword = args[7] as String?
                remote.values.filter { it.user_id == args[0] }
                    .filter { start == null || parseServerTimestamp(it.created_at) >= parseServerTimestamp(start) }
                    .filter { end == null || parseServerTimestamp(it.created_at) < parseServerTimestamp(end) }
                    .filter { ignoreCursor || before == null || parseServerTimestamp(it.created_at) < parseServerTimestamp(before) ||
                        (parseServerTimestamp(it.created_at) == parseServerTimestamp(before) && it.id < beforeId!!) }
                    .filter { keyword == null || it.summary.orEmpty().contains(keyword) || it.topic.orEmpty().contains(keyword) ||
                        it.course_name.orEmpty().contains(keyword) }
                    .sortedWith(compareByDescending<MeetingMemoResponse> { parseServerTimestamp(it.created_at) }.thenByDescending { it.id })
                    .drop(args[1] as Int).take(args[2] as Int).map { gson.fromJson(gson.toJson(it), MeetingMemoSummaryResponse::class.java) }
            }
            "deleteMeetingMemo" -> {
                deleteUsers += args[1] as Int?
                deleteFailure?.let { throw it }
                val id = args[0] as String
                if (remote[id]?.user_id == args[1]) remote.remove(id)
                Unit
            }
            else -> error("Unexpected API call: $name")
        }
    }

    private fun memo(id: String = "memo-1", userId: Int = 7) = MeetingMinutesEntity(
        id = id, userId = userId, rawText = "transcript-$id", summary = "summary",
        pointsJson = "[]", todosJson = "[]", minutesMarkdown = "# minutes-$id",
        audioFileName = "audio.m4a", audioFileSize = 10, audioLocalPath = null
    )

    @Test fun transcriptionRecoveryReadsCurrentServerBodyAndRejectsWrongIdentity() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 })
        val original = memo()
        repository.save(original)
        remote[original.id] = remote.getValue(original.id).copy(minutes_markdown = "later user edit")
        assertEquals(original.minutesMarkdown, repository.getById(original.id)?.minutesMarkdown)
        assertEquals("later user edit", repository.getById(original.id, forceRemote = true)?.minutesMarkdown)
        remote[original.id] = remote.getValue(original.id).copy(id = "wrong-id", minutes_markdown = "wrong body")
        assertNull(repository.getById(original.id, forceRemote = true))
        remote.remove(original.id)
        assertNull(repository.getById(original.id, forceRemote = true))
    }

    @Test fun validatedServerDeletionStopsLegacyUploadWithoutDiscardingUnrelatedInput() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val cancelled = mutableListOf<String>()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 }, cancelTranscription = { cancelled += it })
        fun gone(owner: Int) = retrofit2.HttpException(retrofit2.Response.error<Unit>(410,
            """{"detail":{"id":"memo-1","user_id":$owner,"deleted":true}}""".toResponseBody()))
        uploadFailure = gone(8)
        repository.save(memo())
        assertNotNull(local["memo-1"])
        assertTrue(cancelled.isEmpty())
        uploadFailure = gone(7)
        repository.migrateLegacyPayloads(7)
        assertNull(local["memo-1"])
        assertEquals(listOf("memo-1"), cancelled)
    }

    @Test fun failedUploadSurvivesCacheDeletionAndRetriesOnSync() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 })
        uploadFailure = IOException("offline")
        val original = memo()
        repository.save(original)
        cache.listFiles()?.forEach { it.delete() }
        assertEquals(original, local[original.id])
        assertEquals(original, repository.getById(original.id))
        assertTrue(remote.isEmpty())

        uploadFailure = null
        repository.syncRemote(7)
        assertEquals(original.minutesMarkdown, remote[original.id]?.minutes_markdown)
        assertEquals("", local[original.id]?.minutesMarkdown)
        cache.listFiles()?.forEach { it.delete() }
        assertEquals(original.minutesMarkdown, repository.getById(original.id)?.minutesMarkdown)
    }

    @Test fun moreThanThirtySyncedMemosEvictCacheButRemainRetrievable() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 })
        repeat(35) { repository.save(memo("memo-$it")) }
        assertEquals(35, remote.size)
        assertEquals(30, cache.listFiles()?.size)
        assertTrue(local.values.all { it.rawText.isEmpty() && it.minutesMarkdown.isEmpty() })
        cache.listFiles()?.forEach { it.delete() }
        assertEquals("# minutes-memo-0", repository.getById("memo-0")?.minutesMarkdown)
    }

    @Test fun pendingPayloadWinsOverStaleCacheAndOtherUsersAreNotUploaded() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 })
        repository.save(memo())
        uploadFailure = IOException("offline")
        val changed = memo().copy(rawText = "new transcript", minutesMarkdown = "new minutes")
        repository.save(changed)
        assertEquals(changed, repository.getById(changed.id))
        val otherUser = memo("other", userId = 8)
        local[otherUser.id] = otherUser
        uploadFailure = null
        repository.syncRemote(7)
        assertEquals("new minutes", remote[changed.id]?.minutes_markdown)
        assertFalse(remote.containsKey(otherUser.id))
        assertEquals(otherUser, local[otherUser.id])
    }

    @Test fun cancellationKeepsDurablePayloadAndPropagates() = runBlocking {
        val repository = MeetingMinutesRepository(dao, temporaryFolder.newFolder(), api, { 7 })
        uploadFailure = CancellationException("stopped")
        try {
            repository.save(memo())
            fail("Cancellation must propagate")
        } catch (_: CancellationException) {
            assertEquals(memo().minutesMarkdown, local["memo-1"]?.minutesMarkdown)
            assertTrue(remote.isEmpty())
        }
    }

    @Test fun offlineDeleteStaysHiddenAcrossRestartAndRetriesWithOriginalOwner() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val scheduled = mutableListOf<Int>()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 }, { scheduled += it })
        repository.save(memo())
        deleteFailure = IOException("offline")
        repository.delete("memo-1")
        assertTrue(local["memo-1"]?.pendingDelete == true)
        assertEquals("", local["memo-1"]?.minutesMarkdown)
        assertEquals(0, cache.listFiles()?.size)
        assertNull(repository.getById("memo-1"))
        assertTrue(remote.containsKey("memo-1"))
        assertTrue(scheduled.all { it == 7 })
        assertEquals(2, scheduled.size)

        // Recreate the repository and clear cache; the persisted Room flag still hides the remote copy.
        val restarted = MeetingMinutesRepository(dao, cache, api, { 7 })
        assertTrue(runCatching { restarted.syncRemote(7) }.isFailure)
        assertNull(restarted.getById("memo-1"))
        assertTrue(local["memo-1"]?.pendingDelete == true)

        deleteFailure = null
        restarted.syncRemote(7)
        assertFalse(remote.containsKey("memo-1"))
        assertFalse(local.containsKey("memo-1"))
        assertTrue(deleteUsers.all { it == 7 })
    }

    @Test fun accountSwitchDoesNotReadDeleteOrFlushAnotherUsersMemo() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val owner = MeetingMinutesRepository(dao, cache, api, { 7 })
        owner.save(memo())
        val other = MeetingMinutesRepository(dao, cache, api, { 8 })
        assertNull(other.getById("memo-1"))
        other.delete("memo-1")
        assertFalse(local.getValue("memo-1").pendingDelete)
        assertTrue(deleteUsers.isEmpty())
        deleteFailure = IOException("offline")
        owner.delete("memo-1")
        deleteUsers.clear()
        deleteFailure = null
        other.syncRemote(8)
        assertTrue(deleteUsers.isEmpty())
        assertTrue(local["memo-1"]?.pendingDelete == true)
        owner.syncRemote(7)
        assertFalse(remote.containsKey("memo-1"))
    }

    @Test fun cancelledDeleteKeepsTheHiddenMarkerAndDoesNotUploadDeletedPayload() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 })
        repository.save(memo())
        deleteFailure = CancellationException("stopped")
        try {
            repository.delete("memo-1")
            fail("Cancellation must propagate")
        } catch (_: CancellationException) {
            assertTrue(local["memo-1"]?.pendingDelete == true)
        }
        val remoteBefore = remote.getValue("memo-1")
        repository.save(memo().copy(minutesMarkdown = "stale caller"))
        assertEquals(remoteBefore, remote["memo-1"])
        deleteFailure = null
        repository.syncRemote(7)
        assertFalse(local.containsKey("memo-1"))
    }

    @Test fun lateTranscriptKeepsOriginalOwnerUntilThatAccountReturns() = runBlocking {
        val cache = temporaryFolder.newFolder()
        var activeUser: Int? = 8
        val queued = mutableListOf<Int>()
        val repository = MeetingMinutesRepository(dao, cache, api, { activeUser }, { queued += it })
        val transcript = memo("late-transcript", userId = 7)
        repository.save(transcript)
        assertEquals(transcript, local[transcript.id])
        assertEquals(listOf(7), queued)
        assertTrue(remote.isEmpty())
        assertNull(repository.getById(transcript.id))
        activeUser = null
        repository.syncRemote(7)
        assertTrue(remote.isEmpty())
        assertNull(repository.getById(transcript.id))
        activeUser = 7
        repository.syncRemote(7)
        assertEquals(7, remote.getValue(transcript.id).user_id)
        assertEquals(transcript.minutesMarkdown, repository.getById(transcript.id)?.minutesMarkdown)
    }

    @Test fun deletedAudioTaskCannotRecreateMemoAfterRemoteDeleteWasAcknowledged() = runBlocking {
        val cache = temporaryFolder.newFolder()
        var taskExists = true
        val cancelled = mutableListOf<String>()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 }, cancelTranscription = {
            cancelled += it
            taskExists = false
        }, audioTaskExists = { taskExists })
        val transcript = memo("deleted-task")
        assertTrue(repository.save(transcript, requiresAudioTask = true))
        repository.delete(transcript.id)
        assertEquals(listOf(transcript.id), cancelled)
        assertFalse(local.containsKey(transcript.id))
        assertFalse(remote.containsKey(transcript.id))
        assertFalse(repository.save(transcript, requiresAudioTask = true))
        assertFalse(local.containsKey(transcript.id))
        assertFalse(remote.containsKey(transcript.id))
    }

    @Test fun fullHistorySurvivesMetadataEvictionAndOfflineDeleteOfEvictedEntry() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val protected = mutableListOf("history-000")
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 }, protectedAudioTaskIds = { protected.toList() })
        repeat(205) { index ->
            val entity = memo("history-${index.toString().padStart(3, '0')}").copy(createdAt = 1000L + index)
            val response = MeetingMemoResponse(entity.id, 7, entity.rawText, entity.summary, entity.pointsJson, entity.todosJson,
                entity.minutesMarkdown, entity.audioFileName, entity.audioFileSize, entity.courseName, entity.topic, entity.duration,
                java.time.Instant.ofEpochMilli(entity.createdAt).toString(), java.time.Instant.ofEpochMilli(entity.updatedAt).toString())
            remote[entity.id] = response
        }
        local["pending"] = memo("pending")
        local["legacy-summary"] = memo("legacy-summary").copy(rawText = "", pointsJson = "", todosJson = "", minutesMarkdown = "")
        local["other"] = memo("other", 8).copy(serverSynced = true)
        local["history-001"] = memo("history-001").copy(pendingDelete = true)
        val fetched = mutableListOf<MeetingMinutesEntity>()
        var cursor: MeetingHistoryCursor? = null
        do {
            val page = repository.loadHistoryPage(cursor)
            fetched += page.items
            cursor = page.nextCursor
        } while (cursor != null)
        assertEquals(204, fetched.size)
        assertEquals(204, fetched.map { it.id }.toSet().size)
        assertTrue(fetched.all { it.rawText.isEmpty() && it.minutesMarkdown.isEmpty() })
        assertTrue(local.values.count { it.userId == 7 && it.serverSynced && !it.pendingDelete } <= 201)
        assertTrue(local.containsKey("history-000")) // Audio task still needs this acknowledgement.
        assertTrue(local.containsKey("pending"))
        assertTrue(local.containsKey("legacy-summary"))
        assertTrue(local.containsKey("other"))
        assertTrue(local.getValue("history-001").pendingDelete)
        protected.clear()
        repository.loadHistoryPage()
        assertFalse(local.containsKey("history-000"))
        assertEquals("# minutes-history-000", repository.getById("history-000")?.minutesMarkdown)
        assertFalse(local.containsKey("history-000")) // Detail can be returned even without keeping old metadata.
        cache.listFiles()?.forEach { it.delete() }
        deleteFailure = IOException("offline")
        repository.delete("history-000")
        assertTrue(local.getValue("history-000").pendingDelete)
        assertNull(repository.getById("history-000"))
        deleteFailure = null
        repository.syncRemote(7)
        assertFalse(local.containsKey("history-000"))
        assertFalse(remote.containsKey("history-000"))
        assertFalse(remote.containsKey("history-001"))
        assertTrue(local.containsKey("legacy-summary"))
        assertTrue(local.containsKey("other"))
    }

    @Test fun cursorDetectsOldServerAndRemoteRevisionInvalidatesStaleDetail() = runBlocking {
        val cache = temporaryFolder.newFolder()
        val repository = MeetingMinutesRepository(dao, cache, api, { 7 })
        repeat(4) { repository.save(memo("cursor-$it").copy(createdAt = 1000)) }
        val first = repository.loadHistoryPage(limit = 2)
        assertNotNull(first.nextCursor)
        ignoreCursor = true
        try { repository.loadHistoryPage(first.nextCursor, 2); fail("Expected unsupported cursor rejection") } catch (_: IOException) { }
        ignoreCursor = false
        val second = repository.loadHistoryPage(first.nextCursor, 2)
        assertEquals(4, (first.items + second.items).map { it.id }.toSet().size)
        val id = "cursor-0"
        assertEquals("# minutes-$id", repository.getById(id)?.minutesMarkdown)
        remote[id] = remote.getValue(id).copy(minutes_markdown = "new from another phone", updated_at = "2030-01-01T00:00:00Z")
        repository.syncRemote(7)
        assertFalse(File(cache, "$id.json").exists())
        assertEquals("new from another phone", repository.getById(id)?.minutesMarkdown)
        remote.remove(id)
        repository.syncRemote(7)
        assertFalse(local.containsKey(id)) // Complete summaries confirm a delete performed on another phone.
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> proxy(type: Class<T>, handler: (String, Array<out Any?>) -> Any?): T =
        Proxy.newProxyInstance(type.classLoader, arrayOf(type)) { _, method, args ->
            handler(method.name, args ?: emptyArray())
        } as T
}
