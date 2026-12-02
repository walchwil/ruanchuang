package com.example.help_stu_agent.ui.treeStructure

import android.content.Context
import com.example.help_stu_agent.data.repo.pruneRecoverableJsonCache
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.time.Instant

@Serializable
internal data class KnowledgeChatTask(
    val request: RagChatRequest, val sessionTreeId: String, val createdAt: Long,
    val hidden: Boolean = false, val version: Int = 1
)

@Serializable
internal data class CachedKnowledgeQuestion(val task: KnowledgeChatTask, val receipt: KnowledgeQuestionReceipt)

/** Unique inputs live in filesDir; only server-acknowledged answers enter the bounded cache. */
internal class KnowledgeQuestionStorage(private val pending: File, private val cache: File) {
    constructor(context: Context) : this(File(context.applicationContext.filesDir, "knowledge_questions_pending"),
        File(context.applicationContext.cacheDir, "knowledge_questions"))
    private val json = Json { encodeDefaults = true }

    private fun key(owner: Int?, id: String): String {
        require(owner == null || owner > 0)
        require(id.matches(Regex("[A-Za-z0-9_-]{1,64}")))
        return MessageDigest.getInstance("SHA-256").digest("${owner ?: "guest"}|$id".toByteArray())
            .joinToString("") { "%02x".format(it) }
    }

    private fun validate(task: KnowledgeChatTask) {
        val r = task.request
        key(r.userId, requireNotNull(r.requestId))
        require(task.version == 1 && task.createdAt > 0 && task.sessionTreeId.isNotBlank())
        require(r.query.isNotBlank() && r.query == r.query.trim() && !r.nodeId.isNullOrBlank() && !r.treeId.isNullOrBlank())
        require(r.sessionId == "tree_chat_${task.sessionTreeId}_${r.userId ?: "guest"}")
        val mapId = task.sessionTreeId.takeIf { it.matches(Regex("server_[1-9][0-9]*")) }?.removePrefix("server_")?.toIntOrNull()
        require(r.mapId == mapId && r.nLearningResults in 1..10 && r.nQaResults in 1..10)
        require(r.answerMode in listOf("fast", "callback") && (r.answerMode != "callback" || r.userId != null))
        require((r.nodeContent?.length ?: 0) <= 6000)
    }

    private fun validate(cached: CachedKnowledgeQuestion) {
        validate(cached.task)
        require(cached.receipt.version == 1 && cached.receipt.request == cached.task.request)
        require(cached.receipt.receiptId.matches(Regex("[a-f0-9]{64}")) && cached.receipt.displayText.isNotBlank())
        Instant.parse(cached.receipt.acceptedAt)
    }

    private fun taskFile(task: KnowledgeChatTask) = File(pending, "${key(task.request.userId, task.request.requestId!!)}.task")
    private fun sameInput(a: KnowledgeChatTask, b: KnowledgeChatTask) = a.copy(hidden = false) == b.copy(hidden = false)

    private fun parseTask(file: File): KnowledgeChatTask = json.decodeFromString<KnowledgeChatTask>(file.readText(Charsets.UTF_8)).also {
        validate(it)
        require(file.name.removeSuffix(".pending") == taskFile(it).name)
    }

    private fun write(file: File, body: String) {
        check(file.parentFile!!.isDirectory || file.parentFile!!.mkdirs())
        val temporary = File(file.parentFile, "${file.name}.pending")
        FileOutputStream(temporary).use { it.write(body.toByteArray(Charsets.UTF_8)); it.fd.sync() }
        Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }

    fun read(owner: Int?, id: String): KnowledgeChatTask? = synchronized(lock) {
        val file = File(pending, "${key(owner, id)}.task")
        val previous = if (file.exists()) parseTask(file) else null
        val temporary = File(pending, "${file.name}.pending")
        if (temporary.exists()) {
            val candidate = runCatching { parseTask(temporary) }.getOrNull()
            if (candidate != null && (previous == null || sameInput(candidate, previous) && (!previous.hidden || candidate.hidden))) {
                Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                return@synchronized candidate
            }
            // Damaged/interrupted unique input is evidence, never disposable cache.
            if (previous != null) Files.move(temporary.toPath(), File(pending, "${temporary.name}.damaged-${java.util.UUID.randomUUID()}").toPath(), StandardCopyOption.ATOMIC_MOVE)
            else throw java.io.IOException("Original question checkpoint needs repair")
        }
        previous
    }

    fun reserve(task: KnowledgeChatTask) = synchronized(lock) {
        validate(task)
        val previous = read(task.request.userId, task.request.requestId!!)
        if (previous == null) write(taskFile(task), json.encodeToString(task))
        else require(sameInput(previous, task)) { "Question request identity changed" }
    }

    fun tasks(owner: Int?): List<KnowledgeChatTask> = synchronized(lock) {
        pending.listFiles { f -> f.isFile && (f.name.endsWith(".task") || f.name.endsWith(".task.pending")) }
            ?.map { it.name.removeSuffix(".pending") }?.distinct()?.mapNotNull { name ->
                // Read identity from the file, then validate the filename before any promotion.
                runCatching {
                    val file = File(pending, name).takeIf { it.exists() } ?: File(pending, "$name.pending")
                    val t = parseTask(file)
                    read(t.request.userId, t.request.requestId!!)
                }.getOrNull()
            }?.filter { it.request.userId == owner }?.sortedBy { it.createdAt }.orEmpty()
    }

    fun completed(owner: Int?): List<CachedKnowledgeQuestion> = synchronized(lock) {
        prune()
        cache.listFiles { f -> f.isFile && f.extension == "json" }?.mapNotNull { f ->
            runCatching { parseCache(f) }.getOrNull()
        }?.filter { it.task.request.userId == owner && !it.task.hidden }?.sortedBy { it.task.createdAt }.orEmpty()
    }

    private fun scopeKey(scope: NodeChatScope) = MessageDigest.getInstance("SHA-256")
        .digest(json.encodeToString(scope).toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    fun saveHistory(page: NodeChatHistoryPage) = synchronized(lock) {
        val scope = NodeChatScope(page.sessionId, page.userId, page.treeId, page.mapId, page.nodeId)
        validateNodeChatPage(scope, page)
        write(File(cache, "${scopeKey(scope)}.history"), json.encodeToString(page))
        prune()
    }

    fun history(scope: NodeChatScope): NodeChatHistoryPage? = synchronized(lock) {
        prune()
        val file = File(cache, "${scopeKey(scope)}.history")
        if (!file.exists()) return@synchronized null
        runCatching { parseHistory(file).also { validateNodeChatPage(scope, it) } }.getOrNull()
    }

    private fun parseHistory(file: File) = json.decodeFromString<NodeChatHistoryPage>(file.readText(Charsets.UTF_8)).also {
        val scope = NodeChatScope(it.sessionId, it.userId, it.treeId, it.mapId, it.nodeId)
        validateNodeChatPage(scope, it)
        require(file.name.removeSuffix(".pending") == "${scopeKey(scope)}.history")
    }

    private fun parseCache(file: File) = json.decodeFromString<CachedKnowledgeQuestion>(file.readText(Charsets.UTF_8)).also {
        validate(it)
        require(file.name.removeSuffix(".pending") == "${key(it.task.request.userId, it.task.request.requestId!!)}.json")
    }

    fun complete(task: KnowledgeChatTask, receipt: KnowledgeQuestionReceipt) = synchronized(lock) {
        require(task.request.userId != null) { "Anonymous inputs cannot be retired into an account-recoverable cache" }
        val current = read(task.request.userId, task.request.requestId!!) ?: return@synchronized
        require(sameInput(current, task))
        val cached = CachedKnowledgeQuestion(current, receipt).also(::validate)
        if (!current.hidden) write(File(cache, "${key(current.request.userId, current.request.requestId!!)}.json"), json.encodeToString(cached))
        // A verified server answer exists even if this task was hidden through the existing clear button.
        check(taskFile(current).delete())
        prune()
    }

    /** Clearing this node hides local messages; it does not delete the classroom's learning trajectory. */
    fun clear(owner: Int?, sessionTreeId: String, treeId: String, nodeId: String, displayedIds: List<String> = emptyList()): NodeChatClearRequest? = synchronized(lock) {
        prune()
        fun matches(t: KnowledgeChatTask) = t.sessionTreeId == sessionTreeId && t.request.treeId == treeId && t.request.nodeId == nodeId
        val waiting = tasks(owner).filter(::matches)
        val answers = completed(owner).map { it.task }.filter(::matches)
        if (owner == null) {
            waiting.forEach { write(taskFile(it), json.encodeToString(it.copy(hidden = true))) }
            answers.forEach { check(File(cache, "${key(null, it.request.requestId!!)}.json").delete()) }
            return@synchronized null
        }
        val scope = NodeChatScope("tree_chat_${sessionTreeId}_$owner", owner, treeId,
            sessionTreeId.takeIf { it.matches(Regex("server_[1-9][0-9]*")) }?.removePrefix("server_")?.toIntOrNull(), nodeId)
        val cachedIds = history(scope)?.items?.map { it.requestId }.orEmpty()
        val ids = (displayedIds + cachedIds + (waiting + answers).map { it.request.requestId!! }).distinct().sorted()
        val body = NodeChatClearRequest(scope.sessionId, owner, treeId, scope.mapId, nodeId, java.util.UUID.randomUUID().toString(), ids)
        write(clearFile(body), json.encodeToString(body)) // Before any local display/cache deletion.
        applyLocalClear(body)
        body
    }

    private fun clearFile(body: NodeChatClearRequest) = File(pending, "${key(body.userId, body.clearId)}.clear")
    private fun parseClear(file: File) = json.decodeFromString<NodeChatClearRequest>(file.readText(Charsets.UTF_8)).also {
        require(it.userId > 0 && it.treeId.isNotBlank() && it.sessionId.isNotBlank() && it.nodeId.isNotBlank())
        key(it.userId, it.clearId)
        it.requestIds.forEach { id -> key(it.userId, id) }
        require(file.name.removeSuffix(".pending") == clearFile(it).name)
    }

    fun readClear(owner: Int, id: String): NodeChatClearRequest? = synchronized(lock) {
        val file = File(pending, "${key(owner, id)}.clear")
        val previous = if (file.exists()) parseClear(file) else null
        val temporary = File(pending, "${file.name}.pending")
        if (temporary.exists()) {
            val candidate = runCatching { parseClear(temporary) }.getOrNull()
            if (candidate != null && (previous == null || candidate == previous)) {
                Files.move(temporary.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                return@synchronized candidate
            }
            if (previous == null) throw java.io.IOException("Node clear checkpoint needs repair")
            Files.move(temporary.toPath(), File(pending, "${temporary.name}.damaged-${java.util.UUID.randomUUID()}").toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        previous
    }

    fun clears(owner: Int): List<NodeChatClearRequest> = synchronized(lock) {
        pending.listFiles { f -> f.isFile && (f.name.endsWith(".clear") || f.name.endsWith(".clear.pending")) }
            ?.map { it.name.removeSuffix(".pending") }?.distinct()?.mapNotNull { name -> runCatching {
                val file = File(pending, name).takeIf { it.exists() } ?: File(pending, "$name.pending")
                val c = parseClear(file)
                readClear(c.userId, c.clearId)
            }.getOrNull() }?.filter { it.userId == owner }?.onEach(::applyLocalClear).orEmpty()
    }

    fun applyLocalClear(body: NodeChatClearRequest) = synchronized(lock) {
        val ids = body.requestIds.toSet()
        fun matches(r: RagChatRequest) = r.sessionId == body.sessionId && r.treeId == body.treeId && r.mapId == body.mapId &&
            r.nodeId == body.nodeId && r.requestId in ids
        tasks(body.userId).filter { !it.hidden && matches(it.request) }.forEach { write(taskFile(it), json.encodeToString(it.copy(hidden = true))) }
        completed(body.userId).filter { matches(it.task.request) }.forEach { check(File(cache, "${key(body.userId, it.task.request.requestId!!)}.json").delete()) }
        val scope = NodeChatScope(body.sessionId, body.userId, body.treeId, body.mapId, body.nodeId)
        history(scope)?.let { page ->
            val kept = page.items.filter { row -> row.requestId !in ids }
            if (kept != page.items) saveHistory(page.copy(items = kept, nextCursor = null))
        }
    }

    fun finishClear(body: NodeChatClearRequest) = synchronized(lock) {
        val saved = readClear(body.userId, body.clearId) ?: return@synchronized
        require(saved == body)
        applyLocalClear(body)
        check(clearFile(body).delete())
    }

    fun prune() = synchronized(lock) {
        cache.listFiles { f -> f.isFile && (f.name.endsWith(".json.pending") || f.name.endsWith(".history.pending")) }?.forEach { f ->
            if (runCatching { if (f.name.endsWith(".history.pending")) parseHistory(f) else parseCache(f) }.isSuccess) {
                Files.move(f.toPath(), File(cache, f.name.removeSuffix(".pending")).toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            } else f.delete() // Only acknowledged, reconstructible answers are ever written here.
        }
        pruneRecoverableJsonCache(cache, maxFiles = 64, maxBytes = 2L * 1024 * 1024, extensions = setOf("json", "history"))
    }

    companion object { private val lock = Any() }
}
