package com.example.help_stu_agent.ui.uploadPdf

import android.content.Context
import com.google.gson.Gson
import com.google.gson.JsonObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.time.LocalDate
import java.util.UUID

internal data class PdfBatch(
    val submissionId: String, val userId: Int, val tasks: List<PdfTask>,
    val version: Int = 1, val terminalIds: List<String> = emptyList()
)

internal data class PdfTask(
    val requestId: String, val userId: Int, val sourceUri: String, val displayName: String,
    val uploadDate: String, val version: Int = 1, val state: String = "copying",
    val sha256: String? = null, val byteSize: Long? = null,
    val sourceDocId: Int? = null, val treeId: String? = null, val handoutFilename: String? = null,
    val eliteFilename: String? = null, val eliteSaved: Boolean = false, val cardId: String? = null,
    val workflowJobId: String? = null
)

/** Durable inputs and checkpoints are never part of the disposable cache budget. */
internal class PdfTaskStorage(private val directory: File) {
    constructor(context: Context) : this(File(context.applicationContext.filesDir, "pdf_pending"))
    private val gson = Gson()

    /** The whole selection is committed before any per-task write or scheduler call. */
    fun reserveBatch(submissionId: String, owner: Int, items: List<Pair<String, String>>, date: String): List<PdfTask> = synchronized(lock) {
        safeId(submissionId)
        require(owner > 0 && items.isNotEmpty())
        val file = batchFile(owner, submissionId)
        val previous = readBatch(file)
        val batch = previous ?: PdfBatch(submissionId, owner, items.mapIndexed { index, (uri, name) ->
            PdfTask(UUID.nameUUIDFromBytes("$owner|$submissionId|$index".toByteArray(Charsets.UTF_8)).toString(), owner, uri, name, date)
        }).also { validateBatch(it); writeBatch(it) }
        require(batch.userId == owner && batch.submissionId == submissionId &&
            batch.tasks.map { it.sourceUri to it.displayName } == items) { "PDF submission reused for another selection" }
        reserve(batch.tasks.filter { it.requestId !in batch.terminalIds })
        batch.tasks.filter { it.requestId !in batch.terminalIds }
    }

    private fun batchFile(owner: Int, id: String) = File(directory, "batch-$owner-$id.json")
    private fun validateBatch(batch: PdfBatch) {
        safeId(batch.submissionId)
        require(batch.version == 1 && batch.userId > 0 && batch.tasks.isNotEmpty())
        batch.tasks.forEachIndexed { index, task ->
            validate(task)
            require(task.userId == batch.userId && task.state == "copying" && task.sha256 == null &&
                task.sourceDocId == null && task.treeId == null && task.handoutFilename == null &&
                task.eliteFilename == null && !task.eliteSaved && task.cardId == null)
            require(task.requestId == UUID.nameUUIDFromBytes("${batch.userId}|${batch.submissionId}|$index".toByteArray(Charsets.UTF_8)).toString())
        }
        require(batch.terminalIds.distinct().size == batch.terminalIds.size &&
            batch.terminalIds.all { id -> batch.tasks.any { it.requestId == id } })
    }
    private fun parseBatch(file: File): PdfBatch {
        val json = gson.fromJson(file.readText(Charsets.UTF_8), JsonObject::class.java)
        require(listOf("version", "submissionId", "userId", "tasks", "terminalIds").all { json.has(it) && !json[it].isJsonNull })
        return gson.fromJson(json, PdfBatch::class.java).also {
            validateBatch(it)
            require(file.name.removeSuffix(".pending") == batchFile(it.userId, it.submissionId).name)
        }
    }
    private fun readBatch(file: File): PdfBatch? {
        val previous = if (file.exists()) parseBatch(file) else null
        val interrupted = File(directory, "${file.name}.pending")
        if (interrupted.exists()) {
            val candidate = runCatching { parseBatch(interrupted) }.getOrNull()
            if (candidate != null && (previous == null || candidate.copy(terminalIds = previous.terminalIds) == previous &&
                    candidate.terminalIds.containsAll(previous.terminalIds))) {
                Files.move(interrupted.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                return candidate
            }
            if (previous != null) Files.move(interrupted.toPath(), File(directory, "${interrupted.name}.damaged-${UUID.randomUUID()}").toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        return previous
    }
    private fun writeBatch(batch: PdfBatch) = atomicWrite(batchFile(batch.userId, batch.submissionId)) { it.write(gson.toJson(batch).toByteArray(Charsets.UTF_8)) }
    private fun batches(): List<PdfBatch> = directory.listFiles { it.isFile && it.name.startsWith("batch-") &&
        (it.name.endsWith(".json") || it.name.endsWith(".json.pending")) }?.map { it.name.removeSuffix(".pending") }?.distinct()
        ?.mapNotNull { runCatching { readBatch(File(directory, it)) }.getOrNull() }.orEmpty()

    private fun recoverBatches() {
        // ponytail: scan only outstanding manifests; move to Room if submission volume makes this costly.
        batches().forEach { batch ->
            batch.tasks.filter { it.requestId !in batch.terminalIds }.forEach { task ->
                runCatching { reserve(listOf(task)) } // Damaged evidence stays; other accepted tasks still recover.
            }
            if (batch.terminalIds.size == batch.tasks.size) batchFile(batch.userId, batch.submissionId).delete()
        }
    }

    fun reserve(tasks: List<PdfTask>) = synchronized(lock) {
        tasks.forEach(::validate)
        require(tasks.map { it.requestId }.distinct().size == tasks.size)
        tasks.forEach { task ->
            val previous = read(task.requestId)
            if (previous == null) write(task) else require(identity(previous) == identity(task)) { "PDF task identity changed" }
        }
    }

    fun read(id: String): PdfTask? = synchronized(lock) {
        safeId(id)
        val file = File(directory, "$id.task")
        val interrupted = File(directory, "$id.task.pending")
        val previous = if (file.exists()) parse(file, id) else null
        if (interrupted.exists()) {
            // A fully written checkpoint can be promoted; a partial checkpoint stays for repair.
            val candidate = runCatching { parse(interrupted, id) }.getOrNull()
            if (candidate != null && (previous == null || identity(candidate) == identity(previous))) {
                Files.move(interrupted.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                return@synchronized candidate
            }
            if (candidate == null && previous != null) {
                // Retain the broken newer checkpoint, then resume using the last valid committed state.
                Files.move(interrupted.toPath(), File(directory, "$id.task.damaged-${java.util.UUID.randomUUID()}").toPath(), StandardCopyOption.ATOMIC_MOVE)
            }
        }
        previous
    }

    fun tasks(): List<PdfTask> = synchronized(lock) {
        recoverBatches()
        directory.listFiles { it.isFile && (it.name.endsWith(".task") || it.name.endsWith(".task.pending")) }
            ?.map { it.name.removeSuffix(".pending").removeSuffix(".task") }?.distinct()
            ?.mapNotNull { runCatching { read(it) }.getOrNull() }.orEmpty()
    }

    /** Cleanup must not interpret skipped damaged evidence as proof that no consumer needs its source. */
    fun requiredSourceUris(candidates: Set<String>? = null): Set<String> = synchronized(lock) {
        tasks() // Recover interrupted manifests/checkpoints first.
        val files = if (directory.exists()) directory.listFiles() ?: throw IOException("PDF inventory unavailable") else emptyArray()
        if (files.any { ".damaged" in it.name }) throw IOException("Damaged PDF evidence retained")
        files.filter { it.name.endsWith(".pdf") || it.name.endsWith(".pdf.pending") }.forEach {
            requireNotNull(read(it.name.removeSuffix(".pending").removeSuffix(".pdf"))) { "Unattributed PDF input retained" }
        }
        files.filter { it.name.startsWith("batch-") && (it.name.endsWith(".json") || it.name.endsWith(".json.pending")) }
            .forEach { requireNotNull(readBatch(File(directory, it.name.removeSuffix(".pending")))) }
        files.filter { it.name.endsWith(".task") || it.name.endsWith(".task.pending") }
            .map { it.name.removeSuffix(".pending").removeSuffix(".task") }.distinct()
            .map { requireNotNull(read(it)) }.filter { candidates == null || it.sourceUri in candidates }.filter { task ->
                task.state !in setOf("completed", "cancelled") && !runCatching {
                    val file = inputFile(task.requestId)
                    task.sha256 != null && file.isFile && file.length() == task.byteSize && hash(file) == task.sha256
                }.getOrDefault(false)
            }
            .map { it.sourceUri }.toSet()
    }

    fun update(id: String, owner: Int, change: (PdfTask) -> PdfTask): PdfTask = synchronized(lock) {
        val original = requireTask(id, owner)
        if (original.state in setOf("completed", "cancelled")) throw IOException("PDF task is already terminal")
        val changed = change(original)
        require(identity(original) == identity(changed)) { "PDF task identity cannot change" }
        if (original.sha256 != null) require(original.sha256 == changed.sha256 && original.byteSize == changed.byteSize)
        if (original.state == "ready") require(changed.state != "copying")
        validate(changed)
        write(changed)
        changed
    }

    fun requireTask(id: String, owner: Int): PdfTask = read(id)?.takeIf { it.userId == owner }
        ?: throw IOException("Original PDF task unavailable; retained for repair")

    fun ensureInput(id: String, owner: Int, openSource: (String) -> InputStream?): Pair<PdfTask, File> = synchronized(lock) {
        var task = requireTask(id, owner)
        if (task.state in setOf("completed", "cancelled")) throw IOException("PDF task no longer needs input")
        val destination = inputFile(id)
        if (!destination.exists()) {
            if (task.sha256 != null) throw IOException("Durable PDF original missing; do not substitute a changed URI")
            openSource(task.sourceUri)?.use { input -> atomicWrite(destination) { output ->
                input.copyTo(output, 64 * 1024)
                if (output.channel.size() == 0L) throw IOException("Empty PDF original")
            } } ?: throw IOException("PDF source permission unavailable")
        }
        val size = destination.length()
        if (!destination.isFile || size <= 0L) throw IOException("Invalid PDF original")
        val digest = hash(destination)
        if (task.sha256 != null && (task.sha256 != digest || task.byteSize != size)) throw IOException("PDF original changed; retained")
        if (task.sha256 == null) task = update(id, owner) { it.copy(state = "ready", sha256 = digest, byteSize = size) }
        task to destination
    }

    fun readBrief(id: String, owner: Int): String? = synchronized(lock) {
        val task = requireTask(id, owner)
        val path = File(directory, "$id.brief.json")
        val pending = File(directory, "${path.name}.pending")
        if (!path.exists() && pending.exists()) {
            parseBrief(pending, task) // Never promote or erase an incomplete/foreign result.
            Files.move(pending.toPath(), path.toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        if (path.exists()) parseBrief(path, task) else null
    }

    fun saveBrief(id: String, owner: Int, body: String): String = synchronized(lock) {
        readBrief(id, owner)?.let { return@synchronized it }
        val task = requireTask(id, owner)
        require(task.state == "ready" && task.sha256 != null)
        require(gson.fromJson(body, JsonObject::class.java) != null)
        atomicWrite(File(directory, "$id.brief.json")) { it.write(gson.toJson(mapOf(
            "version" to 1, "requestId" to id, "userId" to owner, "pdfSha256" to task.sha256,
            "bodySha256" to MessageDigest.getInstance("SHA-256").digest(body.toByteArray(Charsets.UTF_8)).joinToString("") { byte -> "%02x".format(byte) }, "body" to body
        )).toByteArray(Charsets.UTF_8)) }
        body
    }

    fun complete(id: String, owner: Int): PdfTask = synchronized(lock) {
        val task = update(id, owner) {
            require(it.treeId != null && it.cardId != null && it.eliteSaved && it.sourceDocId != null)
            it.copy(state = "completed")
        }
        releaseTerminalInput(task)
        task // Keep the small output receipt until WorkManager confirms success.
    }

    fun cancel(id: String, owner: Int): PdfTask = synchronized(lock) {
        val task = requireTask(id, owner)
        if (task.state == "completed") return@synchronized task
        if (task.state == "cancelled") return@synchronized task
        update(id, owner) { it.copy(state = "cancelled") }
    }

    fun releaseTerminalInput(task: PdfTask) = synchronized(lock) {
        val current = requireTask(task.requestId, task.userId)
        require(current.state in setOf("completed", "cancelled"))
        listOf(".pdf", ".pdf.pending", ".brief.json", ".brief.json.pending").forEach { suffix ->
            val file = File(directory, "${task.requestId}$suffix")
            if (file.exists() && !file.delete()) throw IOException("PDF input release deferred")
        }
    }

    fun forgetTerminal(task: PdfTask) = synchronized(lock) {
        releaseTerminalInput(task)
        val interrupted = File(directory, "${task.requestId}.task.pending")
        if (interrupted.exists()) throw IOException("Damaged PDF checkpoint retained")
        // Record retirement first; a process exit must not recreate finished tasks from a batch manifest.
        batches().filter { batch -> batch.tasks.any { it.requestId == task.requestId } }.forEach { batch ->
            require(batch.userId == task.userId)
            if (task.requestId !in batch.terminalIds) writeBatch(batch.copy(terminalIds = batch.terminalIds + task.requestId))
        }
        File(directory, "${task.requestId}.task").delete()
        recoverBatches()
        Unit
    }

    private fun inputFile(id: String): File { safeId(id); return File(directory, "$id.pdf") }
    private fun identity(task: PdfTask) = listOf(task.version, task.requestId, task.userId, task.sourceUri, task.displayName, task.uploadDate)
    private fun safeId(id: String) = require(id.matches(Regex("[A-Za-z0-9_-]{1,64}")))
    private fun validate(task: PdfTask) {
        safeId(task.requestId)
        require(task.version == 1 && task.userId > 0 && task.sourceUri.isNotBlank() && task.displayName.isNotBlank())
        require(LocalDate.parse(task.uploadDate).toString() == task.uploadDate)
        require(task.state in setOf("copying", "ready", "completed", "cancelled"))
        require((task.sha256 == null) == (task.byteSize == null))
        task.sha256?.let { require(it.matches(Regex("[a-f0-9]{64}")) && task.byteSize!! > 0) }
        if (task.state in setOf("ready", "completed")) require(task.sha256 != null)
        task.sourceDocId?.let { require(it > 0) }
        task.workflowJobId?.let { require(it.matches(Regex("[a-f0-9]{64}"))) }
        task.treeId?.let { require(it.matches(Regex("[A-Za-z0-9_-]{1,160}"))) }
        task.cardId?.let { require(it == "${task.requestId}_card") }
        task.handoutFilename?.let { require(it.startsWith("user${task.userId}_") && it.endsWith("_handout.json") && it.matches(Regex("[A-Za-z0-9_.-]+"))) }
        task.eliteFilename?.let { require(it.startsWith("user${task.userId}_") && it.endsWith("_elite_ideas_db.json") && it.matches(Regex("[A-Za-z0-9_.-]+"))) }
        if (task.state == "completed") require(task.treeId != null && task.cardId != null && task.eliteSaved && task.sourceDocId != null)
    }
    private fun parse(file: File, id: String): PdfTask {
        val json = gson.fromJson(file.readText(Charsets.UTF_8), JsonObject::class.java)
        require(listOf("version", "requestId", "userId", "sourceUri", "displayName", "uploadDate", "state", "eliteSaved").all { json.has(it) && !json[it].isJsonNull })
        return gson.fromJson(json, PdfTask::class.java).also { validate(it); require(it.requestId == id) }
    }
    private fun parseBrief(file: File, task: PdfTask): String {
        val json = gson.fromJson(file.readText(Charsets.UTF_8), JsonObject::class.java)
        require(json["version"].asInt == 1 && json["requestId"].asString == task.requestId &&
            json["userId"].asInt == task.userId && json["pdfSha256"].asString == task.sha256)
        return json["body"].asString.also {
            require(gson.fromJson(it, JsonObject::class.java) != null)
            require(json["bodySha256"].asString == MessageDigest.getInstance("SHA-256").digest(it.toByteArray(Charsets.UTF_8)).joinToString("") { byte -> "%02x".format(byte) })
        }
    }
    private fun write(task: PdfTask) = atomicWrite(File(directory, "${task.requestId}.task")) { it.write(gson.toJson(task).toByteArray(Charsets.UTF_8)) }
    private fun atomicWrite(destination: File, action: (FileOutputStream) -> Unit) {
        check(directory.isDirectory || directory.mkdirs()) { "Cannot create PDF pending directory" }
        val pending = File(directory, "${destination.name}.pending")
        if (pending.exists() && destination.extension != "pdf") throw IOException("Interrupted PDF checkpoint retained for repair")
        FileOutputStream(pending).use { output -> action(output); output.fd.sync() }
        Files.move(pending.toPath(), destination.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }
    private fun hash(file: File): String {
        val digest = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buffer = ByteArray(64 * 1024)
            while (true) { val size = input.read(buffer); if (size < 0) break; digest.update(buffer, 0, size) }
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }
    companion object {
        // ponytail: serialize short file operations and input copies in this app process; per-task locks if contention matters.
        private val lock = Any()
    }
}
