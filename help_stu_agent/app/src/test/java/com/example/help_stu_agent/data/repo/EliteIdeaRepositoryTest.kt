package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.db.EliteIdeaDao
import com.example.help_stu_agent.data.db.EliteIdeaEntity
import com.example.help_stu_agent.data.net.EliteIdeaSnapshot
import com.example.help_stu_agent.data.net.LearningApi
import com.google.gson.Gson
import com.google.gson.JsonArray
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.first
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.util.Base64
import java.security.MessageDigest

class EliteIdeaRepositoryTest {
    @get:Rule val temporaryFolder = TemporaryFolder()
    private val rows = linkedMapOf<String, EliteIdeaEntity>()
    private val remote = linkedMapOf<String, EliteIdeaSnapshot>()
    private var activeUser = 7
    private var offline = false
    private var detailReads = 0
    private var failRoomWrite = false
    private var loseReceipt = false
    private var wrongImageReceipt = false
    private var legacyChunkReads = 0
    private var failAfterServerCommit = false
    private var uploads = 0
    private var oldServer = false
    private var ignoreCursor = false
    private var ignoreDate = false
    private var switchDuringHistory = false
    private var summaryReads = 0
    private val queuedUsers = mutableListOf<Int>()
    private lateinit var cache: File
    private lateinit var images: File
    private lateinit var legacy: File
    private lateinit var pending: File
    private lateinit var preserved: File
    private val imageData = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0ikAAAAASUVORK5CYII="

    private val dao = proxy(EliteIdeaDao::class.java) { name, args ->
        when (name) {
            "insertAll" -> {
                if (failRoomWrite) throw IllegalStateException("Room write interrupted")
                @Suppress("UNCHECKED_CAST") val items = args[0] as List<EliteIdeaEntity>
                items.forEach { rows[it.id] = it }; Unit
            }
            "upsert" -> {
                if (failRoomWrite) throw IllegalStateException("Room write interrupted")
                val e = args[0] as EliteIdeaEntity; rows[e.id] = e; Unit
            }
            "getById" -> rows[args[0] as String]?.let(::project)
            "getAll" -> rows.values.map(::project)
            "observeDateForUser" -> flowOf(rows.values.filter {
                (it.userId == null || it.userId == args[0]) && it.createdAt >= args[1] as Long && it.createdAt < args[2] as Long
            }.map(::project))
            "legacyBodyLength" -> rows[args[0] as String]?.instancesJson?.toByteArray(Charsets.UTF_8)?.size?.toLong()
            "legacyBodyChunk" -> {
                legacyChunkReads++
                val bytes = rows[args[0] as String]?.instancesJson?.toByteArray(Charsets.UTF_8)
                val start = (args[1] as Long).toInt() - 1
                val size = args[2] as Int
                assertTrue(size <= 64 * 1024)
                bytes?.copyOfRange(start.coerceAtMost(bytes.size), (start + size).coerceAtMost(bytes.size))
            }
            "pruneSyncedMetadata" -> {
                @Suppress("UNCHECKED_CAST") val protected = args[2] as List<String>
                val candidates = rows.values.filter { it.userId == args[0] && it.serverSynced && it.instancesJson == "" && it.pendingBodyPath == null }
                    .sortedWith(compareByDescending<EliteIdeaEntity> { it.cachedAt }.thenByDescending { it.id })
                candidates.drop(args[1] as Int).filter { it.id !in protected }.forEach { rows.remove(it.id) }; Unit
            }
            else -> error("Unexpected DAO: $name")
        }
    }
    private val api = proxy(LearningApi::class.java) { name, args ->
        if (offline) throw IOException("offline")
        when (name) {
            "saveEliteIdea" -> {
                uploads++
                val snapshot = args[0] as EliteIdeaSnapshot
                assertEquals("", rows.getValue(snapshot.id).instancesJson)
                assertTrue(File(rows.getValue(snapshot.id).pendingBodyPath!!).isFile)
                assertTrue(snapshot.user_id in queuedUsers)
                val received = remote.getOrPut(snapshot.id) {
                    val instances = Gson().fromJson(snapshot.instances.toString(), JsonArray::class.java)
                    instances.forEachIndexed { index, element ->
                        val dataUrl = element.asJsonObject.get("image_data_url")?.asString.orEmpty()
                        if (dataUrl.isNotBlank()) element.asJsonObject.addProperty("image_sha256",
                            MessageDigest.getInstance("SHA-256").digest(Base64.getDecoder().decode(dataUrl.substringAfter(','))).joinToString("") { "%02x".format(it) })
                        element.asJsonObject.remove("image_data_url")
                        element.asJsonObject.remove("local_image_path")
                        element.asJsonObject.addProperty("image_url", "/api/v1/elite-ideas/${snapshot.id}/images/$index?user_id=${snapshot.user_id}")
                    }
                    snapshot.copy(instances = instances, updated_at = "revision-1", history_version = if (oldServer) null else 1)
                }
                if (loseReceipt) throw IOException("response lost after durable server commit")
                if (failAfterServerCommit) failRoomWrite = true
                if (wrongImageReceipt) received.copy(instances = JsonArray()) else received
            }
            "getEliteIdea" -> {
                detailReads++
                remote[args[0] as String]?.takeIf { it.user_id == args[1] } ?: throw IOException("not found")
            }
            "getEliteIdeaSummaries" -> {
                summaryReads++
                val start = (args[3] as String?)?.let(Instant::parse)
                val end = (args[4] as String?)?.let(Instant::parse)
                val boundary = (args[5] as String?)?.let(Instant::parse)
                val boundaryId = args[6] as String?
                val result = remote.values.filter {
                    val time = Instant.parse(it.created_at)
                    it.user_id == args[0] && (ignoreDate || (start == null || time >= start) && (end == null || time < end)) &&
                        (ignoreCursor || boundary == null || time < boundary || time == boundary && it.id < boundaryId!!)
                }.sortedWith(compareByDescending<EliteIdeaSnapshot> { Instant.parse(it.created_at) }.thenByDescending { it.id })
                    .drop(if (ignoreCursor) 0 else args[1] as Int).take(args[2] as Int)
                    .map { it.copy(instances = null, history_version = if (oldServer) null else 1) }
                if (switchDuringHistory) activeUser = 8
                result
            }
            else -> error("Unexpected API: $name")
        }
    }

    private fun project(row: EliteIdeaEntity) = row.copy(instancesJson = "",
        serverSynced = row.serverSynced && row.instancesJson == "" && row.pendingBodyPath == null)

    private fun repository(): EliteIdeaRepository {
        if (!::cache.isInitialized) {
            cache = temporaryFolder.newFolder("cache")
            images = temporaryFolder.newFolder("images")
            legacy = temporaryFolder.newFolder("legacy")
            pending = temporaryFolder.newFolder("pending")
            preserved = temporaryFolder.newFolder("preserved")
        }
        return EliteIdeaRepository(dao, cache, images, legacy, api, "https://history.example/",
            enqueueSync = { queuedUsers += it }, pendingDir = pending, preservedImageDir = preserved, currentUserId = { activeUser })
    }

    private fun generated(date: String = "2026-09-01", owner: Int = 7) = """[{
        "user_id":$owner,"created_at":"${date}T09:00:00Z",
        "elite_idea_cards":[{"card_index":0,"origin_concept":"physics","meta_idea_name":"momentum","meta_explanation":"idea"}],
        "elite_idea_cases":[{"card_index":0,"case_title":"case","case_content":"explanation","image_data_url":"$imageData","search_and_generate":{"concept":"physics"}}]
    }]"""

    @Test fun offlineBodyAndImageSurviveCacheLossAndRestoreOnAnEmptyPhone() = runBlocking {
        val repository = repository()
        offline = true
        repository.saveFromBackendJson(generated(), 7, "user7_first_elite_ideas_db.json")
        val id = rows.keys.single()
        assertFalse(rows.getValue(id).serverSynced)
        assertEquals("", rows.getValue(id).instancesJson)
        assertTrue(File(rows.getValue(id).pendingBodyPath!!).readText().contains("image_data_url"))
        val rendered = repository.getById(id)!!
        val pendingInstances = Gson().fromJson(rendered.instancesJson, JsonArray::class.java)
        assertTrue(File(pendingInstances[0].asJsonObject.get("local_image_path").asString).exists())
        images.listFiles()?.forEach { it.delete() }
        cache.listFiles()?.forEach { it.delete() }
        assertTrue(File(rows.getValue(id).pendingBodyPath!!).readText().contains("image_data_url"))
        offline = false
        repository().syncRemoteSummaries()
        assertTrue(rows.getValue(id).serverSynced)
        assertEquals("", rows.getValue(id).instancesJson)
        rows.clear() // Simulate a new installation with no Room/cache state.
        cache.listFiles()?.forEach { it.delete() }
        images.listFiles()?.forEach { it.delete() }
        val newPhone = repository()
        newPhone.syncRemoteSummaries(LocalDate.of(2026, 9, 1))
        val restored = newPhone.getById(id)!!
        val instances = Gson().fromJson(restored.instancesJson, JsonArray::class.java)
        assertEquals("explanation", instances[0].asJsonObject.get("description").asString)
        assertTrue(instances[0].asJsonObject.get("image_url").asString.startsWith("https://history.example/api/v1/"))
        assertEquals(1, remote.size)
    }

    @Test fun emptyOwnedGenerationCannotAcknowledgeThePdfEliteStage() = runBlocking {
        val repo = repository()
        try { repo.saveFromBackendJson("[]", 7, "user7_empty_elite_ideas_db.json"); fail("empty cards accepted") }
        catch (_: IOException) { }
        assertTrue(rows.isEmpty())
        assertTrue(queuedUsers.isEmpty())
    }

    @Test fun repeatSyncDoesNotDuplicateButDistinctDocumentsKeepTheirDates() = runBlocking {
        val repository = repository()
        repeat(2) { repository.saveFromBackendJson(generated(), 7, "user7_first_elite_ideas_db.json") }
        repository.saveFromBackendJson(generated("2026-09-02"), 7, "user7_second_elite_ideas_db.json")
        assertEquals(2, rows.size)
        assertEquals(2, remote.size)
        assertEquals(2, rows.values.map { it.createdAt }.distinct().size)
    }

    @Test fun accountSwitchRetainsPendingAndUnknownLegacyImagesWithoutUploadingThem() = runBlocking {
        val repository = repository()
        offline = true
        repository.saveFromBackendJson(generated(), 7, "user7_first_elite_ideas_db.json")
        val ownedId = rows.keys.single()
        val oldImage = File(images, "legacy.png").apply { writeBytes(Base64.getDecoder().decode(imageData.substringAfter(','))) }
        val instances = """[{"title":"legacy","local_image_path":"${oldImage.absolutePath.replace("\\", "\\\\")}"}]"""
        rows["legacy"] = EliteIdeaEntity("legacy", "category", "title", "description", instances, 1)
        activeUser = 8
        assertNull(repository.getById(ownedId))
        offline = false
        repository.syncRemoteSummaries()
        assertTrue(remote.isEmpty())
        assertEquals("", rows.getValue("legacy").instancesJson)
        assertTrue(File(rows.getValue("legacy").pendingBodyPath!!).readText().contains("image_data_url"))
        oldImage.delete()
        assertTrue(repository.getById("legacy")!!.instancesJson.contains("local_image_path"))
        activeUser = 7
        repository.syncRemoteSummaries()
        assertEquals(1, remote.size)
        assertTrue(rows.containsKey("legacy"))
    }

    @Test fun lateImageRevisionInvalidatesAnOlderDetailCache() = runBlocking {
        val repository = repository()
        repository.saveFromBackendJson(generated(), 7, "user7_first_elite_ideas_db.json")
        val id = rows.keys.single()
        assertEquals(0, detailReads)
        val old = remote.getValue(id)
        val instances = Gson().fromJson(old.instances.toString(), JsonArray::class.java)
        instances[0].asJsonObject.addProperty("image_url", "/api/v1/elite-ideas/$id/images/1?user_id=7")
        remote[id] = old.copy(instances = instances, updated_at = "revision-2")
        repository.syncRemoteSummaries(LocalDate.of(2026, 9, 1))
        assertTrue(repository.getById(id)!!.instancesJson.contains("images/1"))
        assertEquals(1, detailReads)
    }

    @Test fun metadataEvictionDoesNotRemoveAccessToHistoricalDates() = runBlocking {
        val repository = repository()
        val oldestDate = LocalDate.of(2026, 9, 1).minusDays(204)
        repeat(205) { index ->
            repository.saveFromBackendJson(generated(LocalDate.of(2026, 9, 1).minusDays(index.toLong()).toString()), 7, "user7_doc${index}_elite_ideas_db.json")
        }
        repository.syncRemoteSummaries()
        assertEquals(200, rows.size)
        assertTrue(cache.listFiles()!!.size <= 25)
        rows.clear()
        repository.syncRemoteSummaries(oldestDate)
        assertEquals(1, rows.size)
        assertTrue(repository.getById(rows.keys.single())!!.instancesJson.contains("explanation"))
        assertEquals(205, remote.size)
    }

    @Test fun largePendingImagesKeepRoomSmallAndSurviveInterruptedBatchPersistence() = runBlocking {
        val repo = repository()
        val bytes = Base64.getDecoder().decode(imageData.substringAfter(',')).copyOf(3 * 1024 * 1024)
        val largeImage = "data:image/png;base64," + Base64.getEncoder().encodeToString(bytes)
        failRoomWrite = true
        try {
            repo.saveFromBackendJson(generated().replace(imageData, largeImage), 7, "user7_large_elite_ideas_db.json")
            fail("Expected interrupted Room batch")
        } catch (_: IllegalStateException) { }
        assertTrue(rows.isEmpty())
        assertTrue(pending.listFiles()!!.single().length() > 2 * 1024 * 1024)
        cache.listFiles()?.forEach { it.delete() }
        images.listFiles()?.forEach { it.delete() }
        failRoomWrite = false
        offline = true
        val failure = runCatching { repository().syncRemoteSummaries() }.exceptionOrNull()
        assertNotNull(failure)
        assertEquals("offline", generateSequence(failure) { it.cause }.last().message)
        val row = rows.values.single()
        assertEquals("", row.instancesJson)
        assertFalse(row.serverSynced)
        assertTrue(File(row.pendingBodyPath!!).isFile)
        offline = false
        repository().syncRemoteSummaries()
        assertTrue(rows.values.single().serverSynced)
        assertNull(rows.values.single().pendingBodyPath)
        assertTrue(pending.listFiles()!!.isEmpty())
        assertEquals(1, remote.size)
    }

    @Test fun oversizedUnicodeLegacyBodyMigratesByByteChunksWithoutGuessingOwnership() = runBlocking {
        val repo = repository()
        val original = """[{"title":"旧数据","description":"${"汉😀".repeat(400000)}"}]"""
        rows["unknown-large"] = EliteIdeaEntity("unknown-large", "c", "old", "d", original, 1)
        activeUser = 8
        repo.syncRemoteSummaries()
        assertTrue(legacyChunkReads > 32)
        val metadata = rows.getValue("unknown-large")
        assertNull(metadata.userId)
        assertFalse(metadata.serverSynced)
        assertEquals("", metadata.instancesJson)
        assertEquals(original, Gson().fromJson(File(metadata.pendingBodyPath!!).readText(), com.google.gson.JsonObject::class.java)
            .getAsJsonObject("entity").get("instancesJson").asString)
        assertEquals(original, repo.getById("unknown-large")!!.instancesJson)
        assertEquals(0, uploads)
    }

    @Test fun durableReceiptRecoversRoomCompactionWithoutUploadingOrLosingTheImageAgain() = runBlocking {
        val repo = repository()
        failAfterServerCommit = true
        try {
            repo.saveFromBackendJson(generated(), 7, "user7_receipt_elite_ideas_db.json")
            fail("Expected interrupted acknowledgement")
        } catch (_: IllegalStateException) { }
        assertEquals(1, uploads)
        assertFalse(rows.values.single().serverSynced)
        assertTrue(pending.listFiles()!!.single().readText().contains("receipt"))
        failRoomWrite = false
        failAfterServerCommit = false
        repository().syncRemoteSummaries()
        assertEquals(1, uploads)
        assertTrue(rows.values.single().serverSynced)
        assertTrue(pending.listFiles()!!.isEmpty())
    }

    @Test fun missingImageReceiptRetainsTheOnlyPendingOriginalUntilAValidReplay() = runBlocking {
        val repo = repository()
        wrongImageReceipt = true
        try {
            repo.saveFromBackendJson(generated(), 7, "user7_invalid_receipt_elite_ideas_db.json")
            fail("Expected missing image receipt")
        } catch (_: IOException) { }
        assertFalse(rows.values.single().serverSynced)
        assertTrue(File(rows.values.single().pendingBodyPath!!).readText().contains("image_data_url"))
        wrongImageReceipt = false
        repository().syncRemoteSummaries()
        assertTrue(rows.values.single().serverSynced)
        assertTrue(pending.listFiles()!!.isEmpty())
        assertEquals(1, remote.size)
    }

    @Test fun responseLossReplaysTheStableIdentityAndDetailRestoresWithoutMetadata() = runBlocking {
        val repo = repository()
        loseReceipt = true
        repo.saveFromBackendJson(generated(), 7, "user7_lost_elite_ideas_db.json")
        val identity = rows.keys.single()
        assertFalse(rows.getValue(identity).serverSynced)
        loseReceipt = false
        repository().syncRemoteSummaries()
        rows.clear()
        cache.listFiles()?.forEach { it.delete() }
        assertTrue(repository().getById(identity)!!.instancesJson.contains("explanation"))
        assertEquals(1, remote.size)
    }

    @Test fun malformedUnknownHistoryCannotBlockOwnedPendingUploadsOrEraseItsOriginal() = runBlocking {
        val repo = repository()
        offline = true
        repo.saveFromBackendJson(generated(), 7, "user7_valid_elite_ideas_db.json")
        val ownedId = rows.keys.single()
        val malformed = "{incomplete original"
        rows["legacy-broken"] = EliteIdeaEntity("legacy-broken", "c", "t", "d", malformed, 1)
        val incompleteWrite = File(pending, "unrecognized.json.pending").apply { writeText(malformed) }
        offline = false
        repository().syncRemoteSummaries()
        assertTrue(rows.getValue(ownedId).serverSynced)
        assertEquals(malformed, rows.getValue("legacy-broken").instancesJson)
        assertEquals(malformed, incompleteWrite.readText())
        assertEquals("", repo.getById("legacy-broken")!!.instancesJson)
        assertEquals(1, remote.size)
    }

    @Test fun failedLegacyMigrationStillDisplaysReadableContentAndKeepsTheSqlOriginal() = runBlocking {
        val repo = repository()
        val original = """[{"title":"original","description":"still readable"}]"""
        rows["legacy-write-failure"] = EliteIdeaEntity("legacy-write-failure", "c", "t", "d", original, 1)
        failRoomWrite = true
        assertTrue(repo.getById("legacy-write-failure")!!.instancesJson.contains("still readable"))
        assertEquals(original, rows.getValue("legacy-write-failure").instancesJson)
        assertNull(rows.getValue("legacy-write-failure").pendingBodyPath)
        assertTrue(pending.listFiles()!!.any { it.extension == "json" })
        failRoomWrite = false
        repo.syncRemoteSummaries()
        assertEquals("", rows.getValue("legacy-write-failure").instancesJson)
        assertNull(rows.getValue("legacy-write-failure").userId)
        assertEquals(0, uploads)
    }

    @Test fun ambiguousOldImagesLeaveTheCacheOnlyAfterDurableCopyAndRepairedReferencesStillWork() = runBlocking {
        val repo = repository()
        val broken = "{incomplete original"
        rows["broken"] = EliteIdeaEntity("broken", "c", "t", "d", broken, 1)
        val interrupted = File(pending, "unknown.json.pending").apply { writeText(broken) }
        val originals = (0..104).map { index ->
            File(images, "old-$index.jpg").apply { writeBytes(byteArrayOf(index.toByte(), 2, 3)); setLastModified(1000L + index) }
        }
        val oldPath = originals.first().absolutePath
        repo.syncRemoteSummaries()
        assertEquals(100, images.listFiles { it.isFile }!!.size)
        assertEquals(5, preserved.listFiles { it.isFile }!!.size)
        assertFalse(originals.first().exists())
        assertEquals(broken, rows.getValue("broken").instancesJson)
        assertEquals(broken, interrupted.readText())
        // Repair the original fact without guessing ownership; its original path still resolves.
        val instances = JsonArray().apply { add(com.google.gson.JsonObject().apply { addProperty("local_image_path", oldPath); addProperty("title", "old") }) }
        rows["broken"] = rows.getValue("broken").copy(instancesJson = instances.toString())
        val rendered = repository().getById("broken")!!
        val recovered = File(Gson().fromJson(rendered.instancesJson, JsonArray::class.java)[0].asJsonObject.get("local_image_path").asString)
        assertEquals(preserved.canonicalFile, recovered.parentFile!!.canonicalFile)
        assertArrayEquals(byteArrayOf(0, 2, 3), recovered.readBytes())
        repository().syncRemoteSummaries()
        val envelope = File(rows.getValue("broken").pendingBodyPath!!).readText()
        assertTrue(envelope.contains("data:image/jpeg;base64,"))
        assertNull(rows.getValue("broken").userId)
        assertEquals(0, uploads)
        assertEquals(5, preserved.listFiles { it.isFile }!!.size)
    }

    @Test fun malformedOldHistoryDoesNotGrowNewPendingOrConfirmedImageCachesAfterDetailEviction() = runBlocking {
        val repo = repository()
        rows["broken"] = EliteIdeaEntity("broken", "c", "t", "d", "{broken", 1)
        repeat(110) { index ->
            val bytes = Base64.getDecoder().decode(imageData.substringAfter(',')) + byteArrayOf(index.toByte())
            val data = "data:image/png;base64," + Base64.getEncoder().encodeToString(bytes)
            offline = true
            repo.saveFromBackendJson(generated().replace(imageData, data), 7, "user7_bounded_$index")
            val id = rows.values.single { it.userId == 7 && !it.serverSynced }.id
            assertNotNull(repo.getById(id))
            offline = false
            repo.syncRemoteSummaries()
        }
        assertEquals(110, remote.size)
        assertEquals(100, images.listFiles { it.isFile }!!.size)
        assertEquals(100, File(images, "receipts").listFiles { it.isFile }!!.size)
        assertTrue(cache.listFiles { it.isFile }!!.size <= 25)
        assertTrue(preserved.listFiles()!!.isEmpty())
        assertEquals("{broken", rows.getValue("broken").instancesJson)
        assertTrue(pending.listFiles()!!.isEmpty())
        offline = true
        repeat(105) { index ->
            val bytes = Base64.getDecoder().decode(imageData.substringAfter(',')) + byteArrayOf(index.toByte(), 1)
            val data = "data:image/png;base64," + Base64.getEncoder().encodeToString(bytes)
            repo.saveFromBackendJson(generated().replace(imageData, data), 7, "user7_offline_bounded_$index")
            val latest = rows.values.filter { it.userId == 7 && !it.serverSynced }.last()
            assertNotNull(repo.getById(latest.id))
        }
        assertEquals(100, images.listFiles { it.isFile }!!.size)
        assertEquals(105, pending.listFiles()!!.size)
        assertTrue(preserved.listFiles()!!.isEmpty())
        offline = false
        repository().syncRemoteSummaries()
        assertEquals(215, remote.size)
        assertTrue(pending.listFiles()!!.isEmpty())
        assertEquals(100, images.listFiles { it.isFile }!!.size)
        assertEquals(100, File(images, "receipts").listFiles { it.isFile }!!.size)
        assertTrue(preserved.listFiles()!!.isEmpty())
    }

    @Test fun failedOriginalPreservationDoesNotDeleteItOrBlockConfirmedEvictionAndRetriesSafely() = runBlocking {
        val repo = repository()
        rows["broken"] = EliteIdeaEntity("broken", "c", "t", "d", "{broken", 1)
        assertTrue(preserved.delete())
        preserved.writeText("simulate unavailable destination directory")
        val originals = (0..100).map { index ->
            File(images, "unproven-$index.png").apply { writeBytes(byteArrayOf(index.toByte())); setLastModified(1000L + index) }
        }
        offline = true
        repo.saveFromBackendJson(generated(), 7, "user7_receipted")
        val id = rows.values.single { it.userId == 7 }.id
        val rendered = repo.getById(id)!!
        val confirmedImage = File(Gson().fromJson(rendered.instancesJson, JsonArray::class.java)[0].asJsonObject.get("local_image_path").asString)
        offline = false
        repo.syncRemoteSummaries()
        assertTrue(rows.getValue(id).serverSynced)
        assertTrue(confirmedImage.setLastModified(1))
        // A damaged receipt is never accepted as proof for an unrelated old original.
        File(images, "receipts/${originals.first().name}.json").writeText("{broken receipt")
        repo.syncRemoteSummaries()
        assertFalse(confirmedImage.exists())
        originals.forEachIndexed { index, file -> assertArrayEquals(byteArrayOf(index.toByte()), file.readBytes()) }
        assertEquals(101, images.listFiles { it.isFile }!!.size)
        assertTrue(preserved.delete())
        assertTrue(preserved.mkdir())
        repository().syncRemoteSummaries()
        assertEquals(100, images.listFiles { it.isFile }!!.size)
        assertEquals(1, preserved.listFiles { it.isFile }!!.size)
        assertEquals("{broken", rows.getValue("broken").instancesJson)
    }

    @Test fun aLargeDayKeepsAllCardsInMemoryWithoutPrefetchingBodiesOrGrowingRoom() = runBlocking {
        val repo = repository()
        val date = LocalDate.of(2026, 9, 1)
        val time = date.atStartOfDay(ZoneId.systemDefault()).plusHours(9).toInstant()
        repeat(505) { index ->
            val identity = "day-${index.toString().padStart(4, '0')}"
            remote[identity] = EliteIdeaSnapshot(identity, 7, time.toString(), "c", "t", "d",
                Gson().fromJson("""[{"title":"case","description":"restored body"}]""", JsonArray::class.java), "revision-1", 1)
        }
        offline = true
        repo.saveFromBackendJson(generated(), 7, "user7_pending_in_day_elite_ideas_db.json")
        val pendingId = rows.keys.single()
        rows["unknown"] = EliteIdeaEntity("unknown", "c", "t", "d", "[]", time.toEpochMilli(), null)
        rows["other"] = EliteIdeaEntity("other", "c", "t", "d", "", 1, 8, true)
        offline = false
        val all = repo.loadDayHistory(date)
        assertEquals(505, all.size)
        assertEquals(505, all.map { it.id }.distinct().size)
        assertEquals(6, summaryReads)
        assertEquals(0, detailReads)
        assertTrue(all.all { it.instancesJson == "" })
        assertTrue(rows.values.count { it.userId == 7 && it.serverSynced } <= 200)
        assertFalse(rows.getValue(pendingId).serverSynced)
        assertTrue(File(rows.getValue(pendingId).pendingBodyPath!!).isFile)
        assertTrue(rows.containsKey("unknown"))
        assertTrue(rows.containsKey("other"))
        val local = repo.observeByDate(date).first()
        assertTrue(local.all { it.instancesJson == "" })
        assertEquals(0, detailReads)
        val visible = mergeEliteDaySummaries(all, local, 7, System.currentTimeMillis() + 1)
        assertEquals(507, visible.size)
        val evicted = all.first { !rows.containsKey(it.id) }
        assertFalse(rows.containsKey(evicted.id))
        assertTrue(repo.getById(evicted.id, evicted.serverRevision)!!.instancesJson.contains("restored body"))
        assertEquals(1, detailReads)
        assertTrue(rows.values.count { it.userId == 7 && it.serverSynced } <= 201)
        offline = true
        assertNotNull(repo.getById(evicted.id, evicted.serverRevision))
        assertEquals(1, detailReads)
    }

    @Test fun oldServerUsesFullOffsetPagingAndIgnoredDateOrPagingFailsWithoutLooping() = runBlocking {
        val repo = repository()
        val date = LocalDate.of(2026, 9, 1)
        val time = date.atStartOfDay(ZoneId.systemDefault()).plusHours(9).toInstant()
        oldServer = true
        repeat(205) { index ->
            val id = "legacy-${index.toString().padStart(4, '0')}"
            remote[id] = EliteIdeaSnapshot(id, 7, time.toString(), "c", "t", "d", JsonArray(), "r", null)
        }
        assertEquals(205, repo.loadDayHistory(date).size)
        assertEquals(205, rows.size) // Old-server metadata must not be evicted on a guessed capability.
        ignoreCursor = true
        val readsBefore = summaryReads
        try { repo.loadDayHistory(date); fail("Repeated first page accepted") } catch (_: IOException) { }
        assertEquals(2, summaryReads - readsBefore)
        ignoreCursor = false
        ignoreDate = true
        remote["outside"] = EliteIdeaSnapshot("outside", 7, time.plusSeconds(86400).toString(), "c", "t", "d", JsonArray(), "r", null)
        try { repo.loadDayHistory(date); fail("Ignored date accepted") } catch (_: IOException) { }
        assertFalse(rows.containsKey("outside"))
    }

    @Test fun cursorsKeepSubMillisecondOrderingAndRejectLateResponsesAfterAccountSwitch() = runBlocking {
        val repo = repository()
        val time = LocalDate.of(2026, 9, 1).atStartOfDay(ZoneId.systemDefault()).plusHours(9).toInstant()
        remote["A"] = EliteIdeaSnapshot("A", 7, time.plusNanos(900000).toString(), "c", "t", "d", JsonArray(), "r", 1)
        remote["z"] = EliteIdeaSnapshot("z", 7, time.plusNanos(100000).toString(), "c", "t", "d", JsonArray(), "r", 1)
        val first = repo.loadHistoryPage(limit = 1)
        assertEquals("A", first.items.single().id)
        assertEquals("z", repo.loadHistoryPage(cursor = first.next, limit = 1).items.single().id)
        rows.clear()
        switchDuringHistory = true
        try { repo.loadHistoryPage(); fail("Account switch ignored") } catch (_: IOException) { }
        assertTrue(rows.isEmpty())
    }

    @Test fun successfulRemoteReadPreservesNewlyAcknowledgedWorkAndUnknownHistoryButHidesStaleSummaries() {
        fun item(id: String, owner: Int?, synced: Boolean, cachedAt: Long = 0) = EliteIdeaEntity(id, "c", "t", "d", "", 1, owner, synced, cachedAt)
        val pending = item("pending", 7, false).copy(pendingBodyPath = "private.json")
        val local = listOf(pending, item("unknown", null, false), item("newly-acknowledged", 7, true, 101),
            item("stale", 7, true, 1), item("other", 8, true, 200))
        val remoteItems = listOf(item("remote", 7, true))
        assertEquals(setOf("pending", "unknown", "newly-acknowledged", "remote"),
            mergeEliteDaySummaries(remoteItems, local, 7, 100).map { it.id }.toSet())
        assertTrue("stale" in mergeEliteDaySummaries(null, local, 7, 100).map { it.id })
        assertFalse("other" in mergeEliteDaySummaries(null, local, 7, 100).map { it.id })
    }

    @Suppress("UNCHECKED_CAST")
    private fun <T> proxy(type: Class<T>, handler: (String, Array<out Any?>) -> Any?): T =
        Proxy.newProxyInstance(type.classLoader, arrayOf(type)) { _, method, args -> handler(method.name, args ?: emptyArray()) } as T
}
