package com.example.help_stu_agent.data.repo

import android.content.Context
import android.net.Uri
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.PhotoLogDao
import com.example.help_stu_agent.data.db.PhotoLogEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.PhotoSnapshot
import com.example.help_stu_agent.data.net.parseServerTimestamp
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.google.gson.Gson
import com.google.gson.JsonObject
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.time.Instant
import java.time.LocalDate
import java.time.YearMonth
import java.util.concurrent.TimeUnit

data class PhotoInput(val id: String, val uri: String, val name: String, val createdAt: Long = System.currentTimeMillis())

class PhotoRepository internal constructor(
    private val dao: PhotoLogDao,
    private val pendingDir: File,
    private val api: LearningApi,
    private val openInput: (String) -> InputStream?,
    private val generate: suspend (PhotoLogEntity, File) -> JsonObject,
    private val enqueue: (Int) -> Unit = {},
    private val retainInput: (String) -> Unit = {},
    private val releaseInput: (String) -> Unit = {},
    private val cacheDir: File = File(pendingDir.parentFile, "photo_completed"),
    private val dispatcher: CoroutineDispatcher = Dispatchers.IO,
    private val currentUserId: suspend () -> Int?
) {
    private val calendarVerified = mutableSetOf<Int>()
    constructor(context: Context) : this(
        AppDatabase.getInstance(context).photoLogDao(), File(context.applicationContext.filesDir, "photo_pending"),
        PdfRetrofitClient.api, openInput = { context.applicationContext.contentResolver.openInputStream(Uri.parse(it)) },
        generate = { row, file -> uploadForAnalysis(row, file) },
        enqueue = { LearningHistorySyncWorker.enqueue(context.applicationContext, it) },
        retainInput = { kotlin.runCatching { context.applicationContext.contentResolver.takePersistableUriPermission(Uri.parse(it), android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION) }; Unit },
        releaseInput = { kotlin.runCatching { context.applicationContext.contentResolver.releasePersistableUriPermission(Uri.parse(it), android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION) }; Unit },
        cacheDir = File(context.applicationContext.cacheDir, "photo_completed"),
        currentUserId = { UserManager(context.applicationContext).userIdFlow.first() }
    )

    fun observe(userId: Int) = dao.observeForUser(userId)

    /** Prepare the entire selection before HTTP; navigation cannot cancel half of a submitted batch. */
    suspend fun prepare(inputs: List<PhotoInput>, owner: Int) = withContext(NonCancellable + dispatcher) {
        require(owner > 0)
        storageMutex.withLock {
            require(inputs.map { it.id }.distinct().size == inputs.size)
            val additions = mutableListOf<PhotoLogEntity>()
            inputs.forEach { input ->
                safeId(input.id)
                require(input.name.isNotBlank() && input.name.length <= 255)
                val existing = dao.getByStableId(input.id)
                if (existing != null) {
                    require(existing.userId == owner && existing.sourceUri == input.uri && existing.fileName == input.name)
                } else {
                    retainInput(input.uri)
                    additions.add(PhotoLogEntity(userId = owner, fileName = input.name, localUri = pendingFile(input.id).toURI().toString(),
                        createdAt = input.createdAt, stableId = input.id, analysisComplete = false, needsAnalysis = true, sourceUri = input.uri))
                }
            }
            // Room inserts the whole list in one transaction before any copy or HTTP.
            if (additions.isNotEmpty()) dao.insertAll(additions)
            enqueue(owner)
            inputs.forEach { input ->
                try { ensureInput(requireNotNull(dao.getByStableId(input.id))) } catch (_: Exception) { }
            }
        }
    }

    suspend fun process(id: String): Boolean = locked {
        val row = dao.getByStableId(id) ?: throw IOException("Photo intent unavailable")
        if (row.serverSynced) return@locked true
        if (currentUserId() != row.userId) throw IOException("Photo retained for original account")
        syncOne(row)
    }

    suspend fun syncPending() = locked {
        val owner = currentUserId()?.takeIf { it > 0 } ?: return@locked
        var incomplete = false
        dao.getPending(owner).forEach { original ->
            if (currentUserId() != owner) throw IOException("Account changed during photo sync")
            try {
                var row = original
                if (row.stableId == null) {
                    // Legacy Room numbers identify device-local rows, never server assets.
                    val id = "legacy-${java.util.UUID.randomUUID()}"
                    row = persist(row.copy(stableId = id, sourceUri = row.localUri))
                }
                syncOne(row)
                // A confirmed old summary may already have been pruned by syncOne.
                if (dao.getByStableId(requireNotNull(row.stableId))?.serverSynced == false) incomplete = true
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { incomplete = true }
        }
        releaseAcknowledgedInputs()
        pruneMetadataWhenSupported(owner)
        if (incomplete) throw IOException("Photo operations are still pending")
    }

    private suspend fun ensureInput(original: PhotoLogEntity): Pair<PhotoLogEntity, File> {
        val id = requireNotNull(original.stableId)
        val file = pendingFile(id)
        var row = original
        if (!file.isFile) {
            if (row.sha256 != null) throw IOException("Durable photo input missing; retained for recovery")
            val source = row.sourceUri ?: throw IOException("Photo source unavailable")
            openInput(source)?.use { input ->
                val temporary = File(pendingDir, "$id.pending")
                FileOutputStream(temporary).use { output ->
                    val buffer = ByteArray(64 * 1024)
                    var total = 0L
                    while (true) {
                        val count = input.read(buffer)
                        if (count < 0) break
                        total += count
                        output.write(buffer, 0, count)
                    }
                    if (total == 0L) throw IOException("Empty photo")
                    output.fd.sync()
                }
                Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            } ?: throw IOException("Photo permission unavailable")
        }
        if (file.length() <= 0) throw IOException("Empty photo")
        val digest = digest(file)
        if (row.sha256 != null && (row.sha256 != digest || row.byteSize != file.length())) throw IOException("Photo input changed")
        if (row.sha256 == null) row = persist(row.copy(sha256 = digest, byteSize = file.length(), localUri = file.toURI().toString()))
        row.sourceUri?.let(releaseInput)
        return row to file
    }

    private suspend fun syncOne(original: PhotoLogEntity): Boolean {
        val (prepared, file) = ensureInput(original)
        var row = prepared
        if (currentUserId() != row.userId) throw IOException("Photo retained for original account")
        val receipt: PhotoSnapshot?
        if (row.needsAnalysis) {
            val response = generate(row, file)
            if (response.get("client_request_id")?.asString != row.stableId) throw IOException("Invalid photo generation identity")
            // Analysis is durably archived on the server, but original release also needs the DB receipt.
            row = persist(row.copy(analysisComplete = true))
            receipt = response.get("photo_receipt")?.takeUnless { it.isJsonNull }?.let { Gson().fromJson(it, PhotoSnapshot::class.java) }
        } else {
            // Preserve legacy originals without inventing ownership for old server analyses or rerunning the model.
            fun text(value: String) = value.toRequestBody("text/plain".toMediaType())
            receipt = api.savePhoto(MultipartBody.Part.createFormData("file", row.fileName, file.asRequestBody("application/octet-stream".toMediaType())),
                text(requireNotNull(row.stableId)), text(row.userId.toString()), text(Instant.ofEpochMilli(row.createdAt).toString()), text(row.fileName))
        }
        if (receipt == null) return row.analysisComplete
        validateReceipt(row, receipt)
        runCatching {
            cacheDir.mkdirs()
            val temporary = File(cacheDir, "${row.stableId}.pending")
            file.inputStream().use { input -> temporary.outputStream().use { input.copyTo(it) } }
            Files.move(temporary.toPath(), File(cacheDir, "${row.stableId}.image").toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        }
        // Persist acknowledgement before releasing our only copy. A switched account never changes attribution.
        persist(row.copy(serverSynced = true, localUri = imageUrl(requireNotNull(row.stableId), row.userId)))
        file.delete()
        File(pendingDir, "${row.stableId}.pending").delete()
        pruneCache()
        pruneMetadataWhenSupported(row.userId)
        return true
    }

    private fun validateReceipt(row: PhotoLogEntity, receipt: PhotoSnapshot) {
        if (receipt.id != row.stableId || receipt.user_id != row.userId || receipt.sha256 != row.sha256 ||
            receipt.byte_size != row.byteSize || receipt.file_name != row.fileName || parseServerTimestamp(receipt.created_at, Long.MIN_VALUE) != row.createdAt ||
            row.needsAnalysis && !receipt.analyzed) throw IOException("Photo acknowledgement mismatch")
    }

    suspend fun loadCalendarDates(month: YearMonth): Set<LocalDate> = locked {
        val owner = currentUserId()?.takeIf { it > 0 } ?: return@locked emptySet()
        val local = dao.getRecent(owner).filter { it.analysisComplete }.map { utcDate(it.createdAt) }.toSet()
        val remote = try { api.getPhotoDates(owner, month.atDay(1).toString(), month.plusMonths(1).atDay(1).toString()).map(LocalDate::parse).toSet() }
            catch (cancelled: CancellationException) { throw cancelled } catch (_: Exception) { return@locked if (currentUserId() == owner) local else emptySet() }
        if (currentUserId() != owner) return@locked emptySet()
        if (remote.any { YearMonth.from(it) != month }) return@locked local
        calendarVerified.add(owner)
        // Old server compatibility: only this successful endpoint permits metadata pruning.
        releaseAcknowledgedInputs()
        dao.pruneSyncedMetadata(owner)
        local + remote
    }

    suspend fun loadDate(date: LocalDate): List<PhotoLogEntity> = locked {
        val owner = currentUserId()?.takeIf { it > 0 } ?: return@locked emptyList()
        val result = dao.getPhotosByDate(owner, date.toString()).toMutableList()
        var cursorTime: String? = null
        var cursorId: String? = null
        try {
            while (true) {
                val page = api.getPhotos(owner, 100, date.toString(), cursorTime, cursorId)
                if (currentUserId() != owner) return@locked emptyList()
                page.forEach { remote ->
                    safeId(remote.id)
                    val whenCreated = parseServerTimestamp(remote.created_at)
                    if (remote.user_id != owner || utcDate(whenCreated) != date ||
                        cursorTime != null && (whenCreated > parseServerTimestamp(cursorTime!!) ||
                        whenCreated == parseServerTimestamp(cursorTime!!) && remote.id >= cursorId!!)) throw IOException("Invalid photo history cursor")
                    val existing = result.firstOrNull { it.stableId == remote.id }
                    if (existing == null) result.add(remote.toEntity())
                    else if (existing.serverSynced) { result.remove(existing); result.add(remote.toEntity(existing.id)) }
                }
                if (page.size < 100) break
                val tail = page.last()
                cursorTime = tail.created_at
                cursorId = tail.id
            }
        } catch (cancelled: CancellationException) { throw cancelled } catch (_: Exception) { }
        if (currentUserId() != owner) return@locked emptyList()
        // Date results stay in page memory, not an ever-growing set of protected Room rows.
        result.map { cachedPreview(it) }.sortedWith(compareByDescending<PhotoLogEntity> { it.createdAt }.thenByDescending { it.stableId })
    }

    suspend fun syncRecent() = locked {
        val owner = currentUserId()?.takeIf { it > 0 } ?: return@locked
        val page = api.getPhotos(owner)
        if (currentUserId() != owner) return@locked
        page.forEach { remote ->
            safeId(remote.id)
            if (remote.user_id != owner) throw IOException("Photo owner mismatch")
            val existing = dao.getByStableId(remote.id)
            if (existing != null && existing.userId != owner) throw IOException("Photo identity ownership conflict")
            if (existing == null || existing.serverSynced) persist(remote.toEntity(existing?.id ?: 0))
        }
        pruneMetadataWhenSupported(owner)
    }

    private fun PhotoSnapshot.toEntity(localId: Long = 0) = PhotoLogEntity(id = localId, userId = user_id, fileName = file_name,
        localUri = imageUrl(id, user_id), createdAt = parseServerTimestamp(created_at), stableId = id, serverSynced = true,
        analysisComplete = true, sha256 = sha256, byteSize = byte_size)
    private suspend fun persist(row: PhotoLogEntity): PhotoLogEntity {
        val id = dao.insert(row)
        return if (row.id == 0L) row.copy(id = id) else row
    }
    private suspend fun releaseAcknowledgedInputs() {
        pendingDir.listFiles()?.filter { it.extension == "image" }?.forEach { file ->
            if (dao.getByStableId(file.nameWithoutExtension)?.serverSynced == true) {
                file.delete()
                File(pendingDir, "${file.nameWithoutExtension}.pending").delete()
            }
        }
    }
    private suspend fun pruneMetadataWhenSupported(owner: Int) {
        if (currentUserId() != owner) return
        if (owner !in calendarVerified) {
            val month = YearMonth.now()
            try {
                val dates = api.getPhotoDates(owner, month.atDay(1).toString(), month.plusMonths(1).atDay(1).toString())
                if (dates.any { YearMonth.from(LocalDate.parse(it)) != month }) return
                calendarVerified.add(owner)
            } catch (cancelled: CancellationException) { throw cancelled } catch (_: Exception) { return }
        }
        if (currentUserId() != owner) return
        releaseAcknowledgedInputs()
        dao.pruneSyncedMetadata(owner)
    }
    private fun cachedPreview(row: PhotoLogEntity): PhotoLogEntity {
        if (!row.serverSynced || row.stableId == null) return row
        val file = File(cacheDir, "${row.stableId}.image")
        return if (runCatching { file.isFile && file.length() == row.byteSize && digest(file) == row.sha256 }.getOrDefault(false))
            row.copy(localUri = file.toURI().toString()) else row
    }
    private fun pruneCache() {
        cacheDir.listFiles { file -> file.extension == "pending" }?.forEach { it.delete() }
        pruneRecoverableJsonCache(cacheDir, 20, 80L * 1024 * 1024, extensions = setOf("image"))
    }
    private fun pendingFile(id: String): File {
        safeId(id)
        check(pendingDir.isDirectory || pendingDir.mkdirs()) { "Cannot create durable photo directory" }
        return File(pendingDir, "$id.image")
    }
    private fun safeId(id: String) = require(id.matches(Regex("[A-Za-z0-9_-]{1,64}")))
    private fun utcDate(timestamp: Long) = Instant.ofEpochMilli(timestamp).atZone(java.time.ZoneOffset.UTC).toLocalDate()
    private suspend fun <T> locked(block: suspend () -> T): T = withContext(dispatcher) { storageMutex.withLock { block() } }

    companion object {
        // ponytail: serialize this module's mutations; per-account locks if contention becomes measurable.
        private val storageMutex = Mutex()
        private val client = com.example.help_stu_agent.data.net.AuthenticatedHttp.builder().connectTimeout(30, TimeUnit.SECONDS).readTimeout(90, TimeUnit.SECONDS).build()
        internal fun digest(file: File): String {
            val hash = MessageDigest.getInstance("SHA-256")
            file.inputStream().use { input ->
                val buffer = ByteArray(64 * 1024)
                while (true) { val size = input.read(buffer); if (size < 0) break; hash.update(buffer, 0, size) }
            }
            return hash.digest().joinToString("") { "%02x".format(it) }
        }
        private fun imageUrl(id: String, owner: Int) = "${PdfRetrofitClient.BASE_URL}api/v1/photos/$id/image?user_id=$owner"
        private fun uploadForAnalysis(row: PhotoLogEntity, file: File): JsonObject {
            val body = MultipartBody.Builder().setType(MultipartBody.FORM)
                .addFormDataPart("user_id", row.userId.toString()).addFormDataPart("client_request_id", requireNotNull(row.stableId))
                .addFormDataPart("created_at", Instant.ofEpochMilli(row.createdAt).toString())
                .addFormDataPart("file", row.fileName, file.asRequestBody("application/octet-stream".toMediaType())).build()
            val request = Request.Builder().url(com.example.help_stu_agent.data.net.BackendEndpoints.gateway + "extract_screenshot_info").post(body).build()
            return client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) throw IOException("Photo upload failed: ${response.code}")
                Gson().fromJson(response.body?.string() ?: throw IOException("Empty analysis response"), JsonObject::class.java)
            }
        }
    }
}
