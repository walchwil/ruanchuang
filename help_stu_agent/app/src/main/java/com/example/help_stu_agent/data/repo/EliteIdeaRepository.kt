package com.example.help_stu_agent.data.repo

import android.content.Context
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.EliteIdeaDao
import com.example.help_stu_agent.data.db.EliteIdeaEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.EliteIdeaSnapshot
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.example.help_stu_agent.data.net.parseServerInstant
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.google.gson.Gson
import com.google.gson.JsonArray
import com.google.gson.JsonObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.flowOn
import kotlinx.coroutines.withContext
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.io.File
import java.io.FileOutputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.net.URI
import java.security.MessageDigest
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.util.Base64
import java.util.UUID

data class EliteHistoryCursor(val createdAt: String, val id: String, val offset: Int, val useCursor: Boolean)
data class EliteHistoryPage(val items: List<EliteIdeaEntity>, val next: EliteHistoryCursor?)

/** Keep newly acknowledged/pending local work visible while a full remote date read is in flight. */
internal fun mergeEliteDaySummaries(
    remote: List<EliteIdeaEntity>?, local: List<EliteIdeaEntity>, owner: Int?, readStartedAt: Long
): List<EliteIdeaEntity> {
    val ownedLocal = local.filter { it.userId == null || it.userId == owner }
    val visible = if (remote == null) ownedLocal else ownedLocal.filter {
        it.userId == null || !it.serverSynced || it.pendingBodyPath != null || it.cachedAt >= readStartedAt
    } + remote.filter { it.userId == owner }
    return visible.distinctBy { it.id }.sortedWith(compareByDescending<EliteIdeaEntity> { it.createdAt }.thenByDescending { it.id })
}

class EliteIdeaRepository internal constructor(
    private val dao: EliteIdeaDao,
    private val cacheDir: File,
    private val imageCacheDir: File,
    private val legacyImageDir: File,
    private val api: LearningApi,
    private val apiBaseUrl: String = PdfRetrofitClient.BASE_URL,
    private val enqueueSync: (Int) -> Unit = {},
    private val userIdFlow: Flow<Int?>? = null,
    private val pendingDir: File = File(legacyImageDir.parentFile, "elite_ideas_pending"),
    private val preservedImageDir: File = File(legacyImageDir.parentFile, "elite_idea_images_preserved"),
    private val currentUserId: suspend () -> Int?
) {
    constructor(context: Context) : this(
        AppDatabase.getInstance(context).eliteIdeaDao(),
        File(context.applicationContext.cacheDir, "elite_ideas"),
        File(context.applicationContext.cacheDir, "elite_idea_images"),
        File(context.applicationContext.filesDir, "elite_idea_images"),
        PdfRetrofitClient.api,
        enqueueSync = { LearningHistorySyncWorker.enqueue(context.applicationContext, it) },
        userIdFlow = UserManager(context.applicationContext).userIdFlow,
        currentUserId = { UserManager(context.applicationContext).userIdFlow.first() }
    )

    private fun users(): Flow<Int?> = userIdFlow ?: flow { emit(currentUserId()) }

    @OptIn(ExperimentalCoroutinesApi::class)
    fun observeAll(): Flow<List<EliteIdeaEntity>> = users().flatMapLatest { dao.observeForUser(it) }
        .flowOn(Dispatchers.IO)

    @OptIn(ExperimentalCoroutinesApi::class)
    fun observeByDate(date: LocalDate): Flow<List<EliteIdeaEntity>> {
        val start = date.atStartOfDay(ZoneId.systemDefault()).toInstant().toEpochMilli()
        val end = date.plusDays(1).atStartOfDay(ZoneId.systemDefault()).toInstant().toEpochMilli()
        return users().flatMapLatest { dao.observeDateForUser(it, start, end) }
            .flowOn(Dispatchers.IO)
    }

    @OptIn(ExperimentalCoroutinesApi::class)
    fun getReportDates(): Flow<List<String>> = users().flatMapLatest { dao.reportDatesForUser(it) }

    /** Only an explicitly scoped generation response establishes ownership for a new card. */
    suspend fun saveFromBackendJson(
        jsonArrayString: String, ownerId: Int? = null, sourceKey: String? = null,
        generationBaseUrl: String? = null
    ) = withStorageLock {
        recoverPendingFiles()
        val payloads = Gson().fromJson(jsonArrayString, JsonArray::class.java)
        val entities = mutableListOf<EliteIdeaEntity>()
        for (element in payloads) {
            if (!element.isJsonObject) continue
            val payload = element.asJsonObject
            val payloadOwner = payload.get("user_id")?.takeIf { !it.isJsonNull }?.asInt
            if (ownerId != null && (payloadOwner != ownerId || sourceKey.isNullOrBlank())) {
                throw IOException("Elite Ideas generation response is not scoped to the source account/document")
            }
            val owned = ownerId?.takeIf { it == payloadOwner && !sourceKey.isNullOrBlank() }
            val cards = payload.getAsJsonArray("elite_idea_cards") ?: JsonArray()
            val cases = payload.getAsJsonArray("elite_idea_cases") ?: JsonArray()
            for ((index, cardElement) in cards.withIndex()) {
                if (!cardElement.isJsonObject) continue
                val card = cardElement.asJsonObject
                val category = card.text("origin_concept", "WISDOM")
                val title = card.text("meta_idea_name", card.text("title", "Unknown Title"))
                val description = card.text("meta_explanation", card.text("description"))
                val id = if (owned != null) card.text("snapshot_id").ifBlank {
                    digest("$owned|$sourceKey|$index|$category|$title|$description", "SHA-256")
                } else digest("$category|$title|$description", "MD5")
                require(id.length in 1..64 && id.matches(Regex("[A-Za-z0-9_-]+"))) { "Invalid Elite idea identity" }
                val existing = dao.getById(id)
                require(existing == null || existing.userId == owned) { "Elite Ideas identity belongs to another or unknown account" }
                val cardIndex = card.index()
                val instances = JsonArray()
                for (caseElement in cases) {
                    if (!caseElement.isJsonObject) continue
                    val case = caseElement.asJsonObject
                    if (cardIndex != -1 && case.index() != cardIndex) continue
                    instances.add(JsonObject().apply {
                        addProperty("title", case.text("case_title", case.text("title")))
                        addProperty("description", case.text("case_content", case.text("description")))
                        val imageUrl = case.text("image_url")
                        addProperty("image_url", if (generationBaseUrl != null && imageUrl.isNotBlank()) URI(generationBaseUrl).resolve(imageUrl).toString() else imageUrl)
                        addProperty("image_data_url", case.text("image_data_url"))
                        add("search_and_generate", case.get("search_and_generate") ?: JsonObject())
                    })
                }
                val created = eliteIdeaCreatedAt(
                    card.text("created_at").ifBlank { card.text("create_at") },
                    payload.text("created_at"), existing?.createdAt,
                    System.currentTimeMillis() - entities.size
                )
                entities += EliteIdeaEntity(id, category, title, description, instances.toString(), created, owned)
            }
        }
        // Stage every complete body before the Room batch; interrupted batches recover from these files.
        if (ownerId != null && entities.isEmpty()) throw IOException("Elite Ideas response has no owned cards yet")
        val staged = entities.map { stagePending(it) }
        dao.insertAll(staged)
        entities.mapNotNull { it.userId }.distinct().forEach(enqueueSync)
        protectLegacyImagesUnlocked()
        val active = currentUserId()
        staged.filter { it.userId != null && it.userId == active }.forEach { uploadAndCompact(it) }
        pruneCaches()
    }

    suspend fun getById(id: String, expectedRevision: String? = null): EliteIdeaEntity? = withStorageLock {
        var local = dao.getById(id)
        if (local == null) { recoverPendingFiles(); local = dao.getById(id) }
        val userId = currentUserId()
        if (local != null && local.userId != null && local.userId != userId) return@withStorageLock null
        if (local != null && (local.pendingBodyPath != null || (dao.legacyBodyLength(id) ?: 0) > 0)) {
            val body = try { pendingBody(local) } catch (cancelled: CancellationException) { throw cancelled }
                catch (_: Exception) {
                    // A full disk or failed Room update must not hide an otherwise readable legacy body.
                    val original = try { legacyBody(local) } catch (cancelled: CancellationException) { throw cancelled }
                        catch (_: Exception) { null }
                    original?.takeIf { runCatching { Gson().fromJson(it, JsonArray::class.java) }.getOrNull() != null }
                        ?.let { local.copy(instancesJson = it) }
                }
                ?: return@withStorageLock local
            val rendered = render(body)
            pruneCaches()
            return@withStorageLock rendered
        }
        if (!safeServerId(id)) return@withStorageLock local
        val file = File(cacheDir, "$id.json")
        val cached = runCatching { Gson().fromJson(file.readText(Charsets.UTF_8), EliteIdeaSnapshot::class.java) }.getOrNull()
        val revision = expectedRevision ?: local?.serverRevision
        if (cached != null && cached.id == id && cached.user_id == userId && cached.instances != null &&
            (revision == null || cached.updated_at == revision)) {
            val rendered = render(cached.toEntity())
            pruneCaches()
            return@withStorageLock rendered
        }
        if (userId == null || local?.userId == null && local != null) return@withStorageLock local
        val remote = try {
            api.getEliteIdea(id, userId)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            return@withStorageLock local
        }
        validateSnapshot(remote, id, userId)
        if (currentUserId() != userId) return@withStorageLock null
        cacheSnapshot(remote)
        dao.upsert(remote.toEntity().copy(instancesJson = "", serverSynced = true, cachedAt = System.currentTimeMillis()))
        pruneMetadata(userId, listOf(id))
        val rendered = render(remote.toEntity())
        pruneCaches()
        rendered
    }

    /** Date bounds use the phone's timezone, sent as UTC instants, preserving the existing calendar. */
    suspend fun syncRemoteSummaries(date: LocalDate? = null): List<EliteIdeaEntity> = withStorageLock {
        recoverPendingFiles()
        protectLegacyImagesUnlocked()
        val userId = currentUserId() ?: return@withStorageLock emptyList()
        dao.getAll().filter { it.userId == userId && !it.serverSynced }.forEach {
            try { uploadAndCompact(it) } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { /* Retain this original; a bad receipt must not starve other records. */ }
        }
        val result = mutableListOf<EliteIdeaEntity>()
        var cursor: EliteHistoryCursor? = null
        do {
            val page = historyPage(userId, date, cursor, 100)
            result += page.items
            cursor = page.next
        } while (date != null && cursor != null)
        pruneCaches()
        if (dao.getAll().any { it.userId == userId && !it.serverSynced }) throw IOException("Elite Ideas uploads are still pending")
        result
    }

    /** Entire selected-day summaries live in page memory; no instance bodies are prefetched. */
    suspend fun loadDayHistory(date: LocalDate): List<EliteIdeaEntity> = withStorageLock {
        val owner = currentUserId() ?: return@withStorageLock emptyList()
        val result = mutableListOf<EliteIdeaEntity>()
        var cursor: EliteHistoryCursor? = null
        do {
            val page = historyPage(owner, date, cursor, 100)
            result += page.items
            cursor = page.next
        } while (cursor != null)
        result
    }

    suspend fun loadHistoryPage(date: LocalDate? = null, cursor: EliteHistoryCursor? = null, limit: Int = 100): EliteHistoryPage = withStorageLock {
        val owner = currentUserId() ?: return@withStorageLock EliteHistoryPage(emptyList(), null)
        historyPage(owner, date, cursor, limit)
    }

    private suspend fun historyPage(owner: Int, date: LocalDate?, cursor: EliteHistoryCursor?, limit: Int): EliteHistoryPage {
        require(limit in 1..100)
        val start = date?.atStartOfDay(ZoneId.systemDefault())?.toInstant()
        val end = date?.plusDays(1)?.atStartOfDay(ZoneId.systemDefault())?.toInstant()
        val page = api.getEliteIdeaSummaries(owner, if (cursor?.useCursor == false) cursor.offset else 0, limit,
            start?.toString(), end?.toString(), cursor?.takeIf { it.useCursor }?.createdAt, cursor?.takeIf { it.useCursor }?.id)
        if (currentUserId() != owner) throw IOException("Elite Ideas account changed")
        if (page.size > limit) throw IOException("Elite Ideas server ignored the page limit")
        var previous = cursor?.let { (parseServerInstant(it.createdAt) ?: throw IOException("Invalid Elite cursor timestamp")) to it.id }
        val now = System.currentTimeMillis()
        val summaries = mutableListOf<EliteIdeaEntity>()
        val toCache = mutableListOf<EliteIdeaEntity>()
        for (item in page) {
            val time = parseServerInstant(item.created_at)
            if (item.user_id != owner || !safeServerId(item.id) || time == null ||
                start != null && time < start || end != null && time >= end)
                throw IOException("Elite Ideas server ignored account/date filtering")
            previous?.let { boundary ->
                if (time > boundary.first || time == boundary.first && item.id >= boundary.second)
                    throw IOException("Elite Ideas server ignored cursor/order")
            }
            previous = time to item.id
        }
        for (item in page) {
            val metadata = item.toEntity().copy(instancesJson = "", serverSynced = true, cachedAt = now)
            summaries += metadata
            val existing = dao.getById(item.id)
            if (existing != null && (existing.userId != owner || !existing.serverSynced || existing.pendingBodyPath != null ||
                    (dao.legacyBodyLength(item.id) ?: 0) > 0)) continue
            if (existing?.serverRevision != item.updated_at) File(cacheDir, "${item.id}.json").delete()
            toCache += metadata
        }
        if (page.isNotEmpty()) {
            if (page.all { it.history_version == 1 }) cursorVerifiedUsers.add(owner)
            else cursorVerifiedUsers.remove(owner)
        }
        dao.insertAll(toCache)
        pruneMetadata(owner)
        val next = page.lastOrNull()?.takeIf { page.size == limit }?.let {
            EliteHistoryCursor(it.created_at, it.id, (cursor?.offset ?: 0) + page.size, it.history_version == 1)
        }
        return EliteHistoryPage(summaries, next)
    }

    private suspend fun pruneMetadata(owner: Int, protectedIds: List<String> = emptyList()) {
        if (owner in cursorVerifiedUsers) dao.pruneSyncedMetadata(owner, 200, protectedIds)
    }

    private suspend fun uploadAndCompact(entity: EliteIdeaEntity) {
        val userId = entity.userId ?: return
        if (currentUserId() != userId) return
        val body = pendingBody(entity) ?: return
        val response = try {
            api.saveEliteIdea(EliteIdeaSnapshot(
                entity.id, userId, Instant.ofEpochMilli(entity.createdAt).toString(), entity.category,
                body.title, body.description, Gson().fromJson(body.instancesJson, JsonArray::class.java)
            ))
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            return // The private pending file survives loss of all recyclable caches.
        }
        validateReceipt(body, response)
        val file = pendingFile(body)
        // Acknowledgement is durable before Room compaction; recover either side of a process interruption.
        writeAtomically(file, Gson().toJson(PendingEnvelope(1, body, response)))
        completeAcknowledgement(file, response)
    }

    private fun cacheSnapshot(snapshot: EliteIdeaSnapshot) {
        runCatching {
            cacheDir.mkdirs()
            require(safeServerId(snapshot.id))
            writeAtomically(File(cacheDir, "${snapshot.id}.json"), Gson().toJson(snapshot))
        }
    }

    private fun render(entity: EliteIdeaEntity): EliteIdeaEntity {
        val instances = runCatching { Gson().fromJson(entity.instancesJson, JsonArray::class.java) }.getOrNull() ?: return entity
        for (element in instances) {
            if (!element.isJsonObject) continue
            val instance = element.asJsonObject
            originalImage(instance.text("local_image_path"))?.let {
                instance.addProperty("local_image_path", it.absolutePath)
            }
            val dataUrl = instance.text("image_data_url")
            if (dataUrl.startsWith("data:image")) runCatching {
                val bytes = Base64.getDecoder().decode(dataUrl.substringAfter(','))
                val ext = when (dataUrl.substringBefore(',')) {
                    "data:image/jpeg;base64" -> "jpg"
                    "data:image/webp;base64" -> "webp"
                    else -> "png"
                }
                imageCacheDir.mkdirs()
                val name = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
                val file = File(imageCacheDir, "$name.$ext")
                if (!file.exists()) file.writeBytes(bytes)
                instance.addProperty("local_image_path", file.absolutePath)
            }
            val url = instance.text("image_url")
            if (url.startsWith("/api/v1/")) instance.addProperty("image_url", URI(apiBaseUrl).resolve(url).toString())
            instance.remove("image_data_url")
        }
        return entity.copy(instancesJson = instances.toString())
    }

    private suspend fun protectLegacyImagesUnlocked() {
        for (metadata in dao.getAll()) {
            if (metadata.serverSynced && metadata.pendingBodyPath == null && (dao.legacyBodyLength(metadata.id) ?: 0) == 0L) continue
            val entity = try { pendingBody(metadata) } catch (cancelled: CancellationException) { throw cancelled }
                catch (_: Exception) { null }
                ?: continue
            val instances = runCatching { Gson().fromJson(entity.instancesJson, JsonArray::class.java) }.getOrNull() ?: continue
            var changed = false
            for (element in instances) {
                if (!element.isJsonObject) continue
                val instance = element.asJsonObject
                if (instance.text("image_data_url").isNotBlank()) continue
                val file = originalImage(instance.text("local_image_path")) ?: continue
                val mime = when (file.extension.lowercase()) { "jpg", "jpeg" -> "image/jpeg"; "webp" -> "image/webp"; else -> "image/png" }
                instance.addProperty("image_data_url", "data:$mime;base64," + Base64.getEncoder().encodeToString(file.readBytes()))
                changed = true
            }
            if (changed) dao.upsert(stagePending(entity.copy(instancesJson = instances.toString()), allowImageBackfill = true))
        }
    }

    private suspend fun pruneCaches() {
        pruneRecoverableJsonCache(cacheDir, 25, 40L * 1024 * 1024)
        val pending = dao.getAll().filter { !it.serverSynced || it.pendingBodyPath != null || (dao.legacyBodyLength(it.id) ?: 0) > 0 }
        var unresolved = false
        val bodies = pending.map {
            try { pendingBody(it) } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { null }
        }.mapNotNull { if (it == null) unresolved = true; it }.toMutableList()
        // Orphan/interrupted files may also refer to unique old images, without a Room row yet.
        val referenced = pending.mapNotNull { it.pendingBodyPath }.toSet()
        pendingDir.listFiles { it.isFile }?.filter { it.absolutePath !in referenced }?.forEach {
            val envelope = readEnvelope(it)
            if (envelope == null) unresolved = true else bodies += envelope.entity
        }
        val rebuildableHashes = mutableSetOf<String>()
        val protected = bodies.flatMap { entity ->
            val array = runCatching { Gson().fromJson(entity.instancesJson, JsonArray::class.java) }.getOrNull()
            if (array == null) unresolved = true
            array?.mapNotNull { element ->
                if (!element.isJsonObject) null else element.asJsonObject.let { instance ->
                    val data = instance.text("image_data_url")
                    val hash = runCatching {
                        require(data.startsWith("data:image") && data.contains(','))
                        MessageDigest.getInstance("SHA-256").digest(Base64.getDecoder().decode(data.substringAfter(',')))
                            .joinToString("") { "%02x".format(it) }
                    }.getOrNull()
                    if (hash != null) rebuildableHashes += hash else if (data.isNotBlank()) unresolved = true
                    instance.text("local_image_path").takeIf { it.isNotBlank() && hash == null }
                        ?.let { runCatching { File(it).canonicalPath }.getOrNull() }
                }
            }.orEmpty()
        }.toSet()
        var bytes = 0L
        var count = 0
        imageCacheDir.listFiles { it.isFile }?.sortedByDescending { it.lastModified() }?.forEach { file ->
            val size = file.length()
            if (count >= 100 || size > 80L * 1024 * 1024 - bytes) {
                // Ambiguous originals leave the recyclable cache only after a durable, verified copy.
                val mayBeOriginal = file.canonicalPath in protected || unresolved &&
                    file.nameWithoutExtension !in rebuildableHashes && !hasImageReceipt(file)
                if ((!mayBeOriginal || preserveImage(file)) && file.delete()) return@forEach
            }
            count++
            bytes += size
        }
        val receipts = File(imageCacheDir, "receipts")
        receipts.listFiles { it.isFile }?.filter { !File(imageCacheDir, it.name.removeSuffix(".pending").removeSuffix(".json")).isFile }
            ?.forEach { it.delete() }
    }

    private fun preservedImage(file: File) = File(preservedImageDir, digest(file.canonicalPath, "SHA-256") + "." + file.extension.ifBlank { "image" })

    private fun originalImage(path: String): File? = runCatching {
        if (path.isBlank()) return@runCatching null
        val file = File(path).canonicalFile
        val parent = file.parentFile ?: return@runCatching null
        if (parent !in setOf(imageCacheDir.canonicalFile, legacyImageDir.canonicalFile, preservedImageDir.canonicalFile))
            return@runCatching null
        file.takeIf { it.isFile } ?: preservedImage(file).takeIf { it.isFile }
    }.getOrNull()

    private fun fileHash(file: File): ByteArray = file.inputStream().use { input ->
        val hash = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(64 * 1024)
        while (true) { val count = input.read(buffer); if (count < 0) break; hash.update(buffer, 0, count) }
        hash.digest()
    }

    private fun preserveImage(source: File): Boolean = runCatching {
        val destination = preservedImage(source)
        if (!destination.exists()) {
            preservedImageDir.mkdirs()
            val temporary = File(preservedImageDir, "${destination.name}.pending")
            FileOutputStream(temporary).use { output -> source.inputStream().use { it.copyTo(output) }; output.fd.sync() }
            require(source.length() == temporary.length() && fileHash(source).contentEquals(fileHash(temporary)))
            Files.move(temporary.toPath(), destination.toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        // A conflicting/corrupt destination never permits removal of the source.
        source.length() == destination.length() && fileHash(source).contentEquals(fileHash(destination))
    }.getOrDefault(false)

    private data class ImageReceipt(val id: String, val userId: Int, val index: Int, val hash: String)

    private fun hasImageReceipt(file: File): Boolean = runCatching {
        val receipt = Gson().fromJson(File(imageCacheDir, "receipts/${file.name}.json").readText(), ImageReceipt::class.java)
        safeServerId(receipt.id) && receipt.userId > 0 && receipt.index >= 0 &&
            receipt.hash.matches(Regex("[a-f0-9]{64}")) && file.nameWithoutExtension == receipt.hash
    }.getOrDefault(false)

    private fun acknowledgeImageCache(response: EliteIdeaSnapshot) {
        response.instances?.forEachIndexed { index, element ->
            if (!element.isJsonObject) return@forEachIndexed
            val instance = element.asJsonObject
            val hash = instance.text("image_sha256")
            if (!hash.matches(Regex("[a-f0-9]{64}"))) return@forEachIndexed
            val url = URI(instance.text("image_url"))
            if (url.path != "/api/v1/elite-ideas/${response.id}/images/$index" || url.query != "user_id=${response.user_id}") return@forEachIndexed
            imageCacheDir.listFiles { it.isFile && it.nameWithoutExtension == hash }?.forEach { file ->
                // Retain a small server reference even after the bounded detail cache is evicted.
                writeAtomically(File(imageCacheDir, "receipts/${file.name}.json"), Gson().toJson(ImageReceipt(response.id, response.user_id, index, hash)))
            }
        }
    }

    private fun EliteIdeaSnapshot.toEntity() = EliteIdeaEntity(
        id, category, title, description, instances?.toString().orEmpty(), parseServerTimestamp(created_at), user_id,
        serverRevision = updated_at
    )

    private fun JsonObject.text(name: String, fallback: String = ""): String =
        get(name)?.takeIf { it.isJsonPrimitive && !it.isJsonNull }?.asString ?: fallback

    private fun JsonObject.index(): Int = runCatching { get("card_index")?.asInt }.getOrNull() ?: -1

    private fun digest(value: String, algorithm: String): String = MessageDigest.getInstance(algorithm)
        .digest(value.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    private suspend fun <T> withStorageLock(block: suspend () -> T): T = withContext(Dispatchers.IO) {
        syncMutex.withLock { block() }
    }

    private data class PendingEnvelope(val version: Int, val entity: EliteIdeaEntity, val receipt: EliteIdeaSnapshot? = null)

    private fun pendingFile(entity: EliteIdeaEntity) = File(pendingDir, digest("${entity.userId}|${entity.id}", "SHA-256") + ".json")

    private fun readEnvelope(file: File): PendingEnvelope? = runCatching {
        val envelope = Gson().fromJson(file.readText(Charsets.UTF_8), PendingEnvelope::class.java)
        require(envelope.version == 1 && envelope.entity.id.isNotBlank())
        require(Gson().fromJson(envelope.entity.instancesJson, JsonArray::class.java) != null)
        require(file.name.removeSuffix(".pending") == pendingFile(envelope.entity).name)
        envelope
    }.getOrNull()

    private fun writeAtomically(file: File, json: String) {
        file.parentFile?.mkdirs()
        val temporary = File(file.parentFile, "${file.name}.pending")
        if (temporary.isFile && file.parentFile?.canonicalFile == pendingDir.canonicalFile) {
            // Preserve an interrupted or malformed private write before attempting a replacement.
            Files.move(temporary.toPath(), File(temporary.parentFile, "${temporary.name}.${UUID.randomUUID()}.preserved").toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        FileOutputStream(temporary).use { stream ->
            stream.write(json.toByteArray(Charsets.UTF_8))
            stream.fd.sync()
        }
        Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }

    private fun stagePending(entity: EliteIdeaEntity, allowImageBackfill: Boolean = false): EliteIdeaEntity {
        require(Gson().fromJson(entity.instancesJson, JsonArray::class.java) != null) { "Invalid Elite Ideas body" }
        val body = entity.copy(serverSynced = false, cachedAt = 0, serverRevision = null, pendingBodyPath = null)
        val file = pendingFile(body)
        if (file.exists()) {
            val previous = readEnvelope(file) ?: throw IOException("Existing Elite Ideas pending file needs recovery")
            require(allowImageBackfill || previous.entity == body) { "Conflicting pending Elite Ideas identity" }
        }
        writeAtomically(file, Gson().toJson(PendingEnvelope(1, body)))
        return body.copy(instancesJson = "", pendingBodyPath = file.absolutePath)
    }

    private suspend fun legacyBody(entity: EliteIdeaEntity): String? {
        val length = dao.legacyBodyLength(entity.id) ?: return null
        if (length == 0L) return null
        val output = ByteArrayOutputStream()
        var position = 1L
        while (position <= length) {
            val chunk = dao.legacyBodyChunk(entity.id, position, 64 * 1024) ?: throw IOException("Elite Ideas legacy body disappeared")
            if (chunk.isEmpty()) throw IOException("Incomplete Elite Ideas legacy body")
            output.write(chunk)
            position += chunk.size
        }
        require(output.size().toLong() == length) { "Elite Ideas legacy body changed during migration" }
        return output.toString(Charsets.UTF_8.name())
    }

    private suspend fun pendingBody(metadata: EliteIdeaEntity): EliteIdeaEntity? {
        val path = metadata.pendingBodyPath
        if (path != null) {
            val file = pendingFile(metadata)
            if (File(path).canonicalFile != file.canonicalFile) throw IOException("Elite Ideas pending file is outside its private directory")
            val envelope = readEnvelope(file) ?: return null
            require(envelope.entity.id == metadata.id && envelope.entity.userId == metadata.userId)
            return envelope.entity
        }
        val body = legacyBody(metadata) ?: return null
        val original = metadata.copy(instancesJson = body)
        // The original SQL body remains intact if durable staging or the Room update fails.
        dao.upsert(stagePending(original))
        return original
    }

    private suspend fun recoverPendingFiles() {
        pendingDir.listFiles()?.filter { it.isFile && (it.name.endsWith(".json") || it.name.endsWith(".json.pending")) }
            ?.sortedBy { it.lastModified() }?.forEach { candidate ->
                if (!candidate.isFile) return@forEach
                val envelope = readEnvelope(candidate) ?: return@forEach // Keep malformed originals for repair.
                val existing = dao.getById(envelope.entity.id)
                if (existing != null && existing.userId != envelope.entity.userId) return@forEach
                val oldBody = existing?.let { legacyBody(it) }
                if (oldBody != null && oldBody != envelope.entity.instancesJson) return@forEach
                val destination = pendingFile(envelope.entity)
                if (candidate != destination) Files.move(candidate.toPath(), destination.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                if (envelope.receipt != null) {
                    // Invalid receipts never release a pending body or infer ownership.
                    if (runCatching { validateReceipt(envelope.entity, envelope.receipt) }.isFailure) {
                        dao.upsert(envelope.entity.copy(instancesJson = "", serverSynced = false, pendingBodyPath = destination.absolutePath))
                        envelope.entity.userId?.let(enqueueSync)
                        return@forEach
                    }
                    completeAcknowledgement(destination, envelope.receipt)
                } else {
                    dao.upsert(envelope.entity.copy(instancesJson = "", serverSynced = false, pendingBodyPath = destination.absolutePath))
                    envelope.entity.userId?.let(enqueueSync)
                }
            }
    }

    private suspend fun completeAcknowledgement(file: File, response: EliteIdeaSnapshot) {
        acknowledgeImageCache(response)
        cacheSnapshot(response)
        dao.upsert(response.toEntity().copy(instancesJson = "", serverSynced = true, cachedAt = System.currentTimeMillis()))
        file.delete() // Failure leaves a verifiable receipt for the next recovery pass.
        if (response.history_version == 1) cursorVerifiedUsers.add(response.user_id)
        else cursorVerifiedUsers.remove(response.user_id)
        pruneMetadata(response.user_id)
    }

    private fun safeServerId(id: String) = id.length in 1..64 && id.matches(Regex("[A-Za-z0-9_-]+"))

    private fun validateSnapshot(response: EliteIdeaSnapshot, id: String, owner: Int) {
        if (response.id != id || response.user_id != owner || response.instances == null || !safeServerId(id))
            throw IOException("Elite Ideas receipt identity mismatch")
    }

    private fun validateReceipt(body: EliteIdeaEntity, response: EliteIdeaSnapshot) {
        val owner = body.userId ?: throw IOException("Elite Ideas pending body has unknown ownership")
        validateSnapshot(response, body.id, owner)
        val instances = Gson().fromJson(body.instancesJson, JsonArray::class.java)
        if (response.instances!!.size() != instances.size() || response.category != body.category ||
            response.title != body.title || response.description != body.description)
            throw IOException("Elite Ideas receipt did not preserve the pending content")
        instances.forEachIndexed { index, element ->
            if (element.isJsonObject) {
                val saved = response.instances[index].takeIf { it.isJsonObject }?.asJsonObject
                    ?: throw IOException("Invalid Elite Ideas receipt instance")
                for (key in listOf("title", "description", "search_and_generate"))
                    if (element.asJsonObject.get(key) != saved.get(key)) throw IOException("Elite Ideas receipt omitted pending text")
            }
            val data = element.takeIf { it.isJsonObject }?.asJsonObject?.text("image_data_url").orEmpty()
            if (data.isBlank()) return@forEachIndexed
            val actual = response.instances[index].takeIf { it.isJsonObject }?.asJsonObject
                ?: throw IOException("Elite Ideas receipt omitted a pending image")
            val expectedHash = MessageDigest.getInstance("SHA-256").digest(Base64.getDecoder().decode(data.substringAfter(',')))
                .joinToString("") { "%02x".format(it) }
            val url = URI(actual.text("image_url"))
            if (actual.text("image_sha256") != expectedHash || url.path != "/api/v1/elite-ideas/${body.id}/images/$index" || url.query != "user_id=$owner")
                throw IOException("Elite Ideas pending image is not durably acknowledged")
        }
    }

    companion object {
        // ponytail: serialize save/recovery/sync across instances; per-account locks if throughput requires it.
        private val syncMutex = Mutex()
        private val cursorVerifiedUsers = mutableSetOf<Int>()
    }
}
