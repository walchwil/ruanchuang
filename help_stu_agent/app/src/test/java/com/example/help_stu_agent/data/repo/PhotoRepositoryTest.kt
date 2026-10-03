package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.db.PhotoLogDao
import com.example.help_stu_agent.data.db.PhotoLogEntity
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.PhotoSnapshot
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.google.gson.Gson
import com.google.gson.JsonNull
import com.google.gson.JsonObject
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy
import java.time.Instant
import java.time.LocalDate
import java.time.YearMonth

class PhotoRepositoryTest {
    @get:Rule val temporary = TemporaryFolder()
    private val local = linkedMapOf<Long, PhotoLogEntity>()
    private val remote = linkedMapOf<String, PhotoSnapshot>()
    private val images = mutableMapOf<String, ByteArray>()
    private val generationIds = mutableListOf<String>()
    private val scheduled = mutableListOf<Int>()
    private var owner = 7
    private var offline = false
    private var withReceipt = true
    private var wrongReceipt = false
    private var switchDuringGeneration = false
    private var sourceAccessible = true
    private var failDigestCommit = false
    private var calendarSupported = true
    private var nextId = 1L
    private val observed = MutableStateFlow<List<PhotoLogEntity>>(emptyList())
    private val dao = proxy(PhotoLogDao::class.java) { name, args ->
        when (name) {
            "insertAll" -> {
                @Suppress("UNCHECKED_CAST") val rows = args[0] as List<PhotoLogEntity>
                rows.map { row -> val id = nextId++; local[id] = row.copy(id = id); id }.also { observed.value = local.values.toList() }
            }
            "insert" -> {
                val row = args[0] as PhotoLogEntity
                if (failDigestCommit && row.sha256 != null) { failDigestCommit = false; throw IOException("commit interrupted") }
                val id = if (row.id == 0L) nextId++ else row.id
                local[id] = row.copy(id = id)
                observed.value = local.values.toList()
                id
            }
            "getByStableId" -> local.values.firstOrNull { it.stableId == args[0] }
            "observeForUser" -> observed
            "getPending" -> local.values.filter { it.userId == args[0] && !it.serverSynced }
            "getRecent" -> local.values.filter { it.userId == args[0] }.sortedByDescending { it.createdAt }.take(args[1] as Int)
            "getPhotosByDate" -> local.values.filter { it.userId == args[0] && it.analysisComplete && date(it.createdAt).toString() == args[1] }
            "pruneSyncedMetadata" -> {
                val candidates = local.values.filter { it.userId == args[0] && it.serverSynced && it.stableId != null }.sortedByDescending { it.createdAt }
                candidates.drop(args[1] as Int).forEach { local.remove(it.id) }
                Unit
            }
            else -> error("Unexpected DAO $name")
        }
    }
    private val api = proxy(LearningApi::class.java) { name, args ->
        if (offline) throw IOException("offline")
        when (name) {
            "savePhoto" -> {
                // Legacy upload must use the already-persisted original owner/id/time, without generation.
                val row = local.values.single { !it.serverSynced && it.userId == owner && !it.needsAnalysis }
                val snapshot = receipt(row)
                remote[snapshot.id] = snapshot.copy(analyzed = false)
                snapshot.copy(analyzed = false)
            }
            "getPhotoDates" -> {
                if (!calendarSupported) throw IOException("old server")
                remote.values.filter { it.user_id == args[0] && date(parseServerTimestamp(it.created_at)) >= LocalDate.parse(args[1] as String) &&
                    date(parseServerTimestamp(it.created_at)) < LocalDate.parse(args[2] as String) }.map { date(parseServerTimestamp(it.created_at)).toString() }.distinct()
            }
            "getPhotos" -> {
                val boundary = (args[3] as String?)?.let { parseServerTimestamp(it) }
                remote.values.filter { it.user_id == args[0] && (args[2] == null || date(parseServerTimestamp(it.created_at)).toString() == args[2]) }
                    .sortedWith(compareByDescending<PhotoSnapshot> { parseServerTimestamp(it.created_at) }.thenByDescending { it.id })
                    .filter { boundary == null || parseServerTimestamp(it.created_at) < boundary ||
                        parseServerTimestamp(it.created_at) == boundary && it.id < args[4] as String }.take(args[1] as Int)
            }
            else -> error("Unexpected API $name")
        }
    }

    private fun repo(pending: File) = PhotoRepository(dao, pending, api, openInput = {
        if (!sourceAccessible) throw IOException("picker permission lost")
        images.getValue(it).inputStream()
    }, generate = { row, file ->
        assertNotNull(row.sha256)
        assertTrue(file.isFile)
        generationIds += requireNotNull(row.stableId)
        if (offline) throw IOException("offline")
        if (switchDuringGeneration) owner = 8
        JsonObject().apply {
            addProperty("client_request_id", row.stableId)
            val receipt = receipt(row).let { if (wrongReceipt) it.copy(user_id = 8) else it }
            if (withReceipt) { remote[receipt.id] = receipt; add("photo_receipt", Gson().toJsonTree(receipt)) }
            else add("photo_receipt", JsonNull.INSTANCE)
        }
    }, enqueue = { scheduled += it }, dispatcher = Dispatchers.Unconfined, currentUserId = { owner })

    private fun receipt(row: PhotoLogEntity) = PhotoSnapshot(row.stableId!!, row.userId, Instant.ofEpochMilli(row.createdAt).toString(), row.fileName,
        "image/png", row.sha256!!, row.byteSize, true, "/api/v1/photos/${row.stableId}/image?user_id=${row.userId}")
    private fun date(value: Long) = Instant.ofEpochMilli(value).atZone(java.time.ZoneOffset.UTC).toLocalDate()
    private fun input(id: String, whenCreated: Long = 1788278400456L): PhotoInput {
        images["picker:$id"] = "original-$id".toByteArray()
        return PhotoInput(id, "picker:$id", "$id.png", whenCreated)
    }

    @Test fun offlineBatchIsDurableAndRestartDoesNotNeedPickerPermission() = runBlocking {
        val pending = temporary.newFolder()
        val repository = repo(pending)
        repository.prepare(listOf(input("a"), input("b")), owner)
        assertEquals(2, local.size)
        assertTrue(listOf("a", "b").all { File(pending, "$it.image").exists() })
        assertEquals(listOf(7), scheduled)
        sourceAccessible = false
        offline = true
        try { repository.process("a"); fail("offline swallowed") } catch (_: IOException) { }
        assertTrue(local.values.none { it.serverSynced })
        offline = false
        repo(pending).syncPending()
        assertTrue(local.values.all { it.serverSynced && it.userId == 7 })
        assertTrue(pending.listFiles()!!.none { it.extension == "image" })
        assertEquals(setOf("a", "b"), remote.keys)
    }

    @Test fun analysisWithoutDatabaseReceiptKeepsInputAndBackgroundRetryPending() = runBlocking {
        val pending = temporary.newFolder()
        val repository = repo(pending)
        repository.prepare(listOf(input("receipt")), owner)
        withReceipt = false
        assertTrue(repository.process("receipt"))
        assertTrue(local.values.single().analysisComplete)
        assertFalse(local.values.single().serverSynced)
        assertTrue(File(pending, "receipt.image").isFile)
        try { repository.syncPending(); fail("pending delivery treated as success") } catch (_: IOException) { }
        withReceipt = true
        repo(pending).syncPending()
        assertTrue(local.values.single().serverSynced)
        assertEquals(listOf("receipt", "receipt", "receipt"), generationIds)
    }

    @Test fun wrongReceiptCannotReleaseOriginalAndAccountSwitchKeepsOriginalOwner() = runBlocking {
        val pending = temporary.newFolder()
        val repository = repo(pending)
        repository.prepare(listOf(input("wrong")), owner)
        wrongReceipt = true
        try { repository.process("wrong"); fail("wrong receipt accepted") } catch (_: IOException) { }
        assertFalse(local.values.single().serverSynced)
        assertTrue(File(pending, "wrong.image").isFile)
        wrongReceipt = false
        switchDuringGeneration = true
        assertTrue(repo(pending).process("wrong"))
        assertEquals(7, local.values.single().userId)
        assertTrue(local.values.single().serverSynced)
        assertEquals(8, owner)
        assertTrue(repository.loadDate(LocalDate.parse("2026-09-01")).isEmpty())
    }

    @Test fun interruptedDigestCommitRecoversAtomicInputAndLegacyDoesNotRerunAnalysis() = runBlocking {
        val pending = temporary.newFolder()
        val repository = repo(pending)
        failDigestCommit = true
        repository.prepare(listOf(input("interrupted")), owner)
        assertNull(local.values.single().sha256)
        assertTrue(File(pending, "interrupted.image").isFile)
        sourceAccessible = false
        repository.syncPending()
        assertTrue(local.values.single().serverSynced)
        local.clear()
        images["legacy-uri"] = "legacy-original".toByteArray()
        local[100] = PhotoLogEntity(id = 100, userId = 7, fileName = "old.png", localUri = "legacy-uri", createdAt = 1)
        local[101] = PhotoLogEntity(id = 101, userId = 0, fileName = "unknown.png", localUri = "unknown-uri", createdAt = 1)
        sourceAccessible = true
        val generationsBefore = generationIds.size
        repository.syncPending()
        assertEquals(generationsBefore, generationIds.size)
        assertTrue(local.getValue(100).stableId!!.startsWith("legacy-"))
        assertTrue(local.getValue(100).serverSynced)
        assertNull(local.getValue(101).stableId)
        assertEquals("unknown-uri", local.getValue(101).localUri)
    }

    @Test fun metadataEvictionKeepsPendingAndAllDatePagesRecoverOnAnotherPhone() = runBlocking {
        val pending = temporary.newFolder()
        val repository = repo(pending)
        val timestamp = 1788278400456L
        repeat(205) { index ->
            val id = "history-${index.toString().padStart(3, '0')}"
            val row = PhotoLogEntity(userId = 7, fileName = "$id.png", localUri = "remote", createdAt = timestamp,
                stableId = id, serverSynced = true, sha256 = "s", byteSize = 1)
            local[nextId] = row.copy(id = nextId++)
            remote[id] = receipt(row)
        }
        repository.prepare(listOf(input("pending")), owner)
        calendarSupported = false
        repository.loadCalendarDates(YearMonth.of(2026, 9))
        assertEquals(206, local.size)
        calendarSupported = true
        repository.loadCalendarDates(YearMonth.of(2026, 9))
        assertEquals(201, local.size)
        assertNotNull(local.values.singleOrNull { it.stableId == "pending" })
        assertEquals(205, repository.loadDate(LocalDate.parse("2026-09-01")).size)
        local.clear()
        assertEquals(205, repo(pending).loadDate(LocalDate.parse("2026-09-01")).size)
        assertTrue(local.isEmpty()) // A large day's page results do not refill Room with unlimited metadata.
    }

    @Test fun acknowledgedPhotoCacheIsBoundedAndMissingCacheUsesRemoteImageUrl() = runBlocking {
        val pending = temporary.newFolder()
        val repository = repo(pending)
        repository.prepare((0..204).map { input("cache-$it", 1788278400456L + it) }, owner)
        repository.syncPending()
        assertEquals(205, remote.size)
        assertEquals(200, local.size) // Upload-only use is bounded even if the calendar is never opened.
        val completed = File(pending.parentFile, "photo_completed")
        assertEquals(20, completed.listFiles()!!.count { it.extension == "image" })
        val day = LocalDate.parse("2026-09-01")
        assertEquals(205, repository.loadDate(day).size)
        assertEquals(20, repository.loadDate(day).count { it.localUri.startsWith("file:") })
        completed.listFiles()!!.forEach { it.delete() }
        assertTrue(repo(pending).loadDate(day).all { it.localUri.contains("/api/v1/photos/") && it.localUri.contains("user_id=7") })
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> proxy(type: Class<T>, handler: (String, Array<out Any?>) -> Any?): T =
        Proxy.newProxyInstance(type.classLoader, arrayOf(type)) { _, method, args -> handler(method.name, args ?: emptyArray()) } as T
}
