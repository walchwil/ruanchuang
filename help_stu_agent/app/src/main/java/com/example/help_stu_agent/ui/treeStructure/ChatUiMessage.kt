package com.example.help_stu_agent.ui.treeStructure

import android.app.Application
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.snapshots.SnapshotStateList
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.example.help_stu_agent.data.local.UserManager
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import java.util.UUID

data class ChatUiMessage(val role: String, val text: String, val requestId: String? = null, val eventTime: String? = null)

internal fun mergeNodeChatHistory(existing: List<ChatUiMessage>, items: List<NodeChatHistoryItem>): List<ChatUiMessage> {
    val records = existing.filter { it.requestId != null }.groupBy { it.requestId!! }.toMutableMap()
    for (item in items) {
        records[item.requestId]?.firstOrNull { it.role == "user" }?.let { require(it.text == item.query) }
        val display = item.learningAnalysis?.takeIf { it.isNotBlank() }?.let { "${item.answer}\n\n---\n💡 学习分析\n$it" } ?: item.answer
        records[item.requestId] = listOf(ChatUiMessage("user", item.query, item.requestId, item.acceptedAt),
            ChatUiMessage("assistant", display, item.requestId, item.acceptedAt))
    }
    return existing.filter { it.requestId == null } + records.values.sortedWith(compareBy<List<ChatUiMessage>> {
        it.first().eventTime?.let(java.time.Instant::parse) ?: java.time.Instant.EPOCH
    }.thenBy { it.first().requestId }).flatten()
}

internal fun nodeChatKey(owner: Int?, sessionTreeId: String, treeId: String, nodeId: String) =
    Json.encodeToString(listOf(owner?.toString() ?: "guest", sessionTreeId, treeId, nodeId))

class NodeChatViewModel(application: Application) : AndroidViewModel(application) {
    private val context = application.applicationContext
    private val storage = KnowledgeQuestionStorage(context)
    private val client = RagBackendClient()
    private val _threads = mutableStateMapOf<String, SnapshotStateList<ChatUiMessage>>()
    val threads: Map<String, SnapshotStateList<ChatUiMessage>> get() = _threads
    private val threadOwners = mutableMapOf<String, Int?>()
    private val opened = LinkedHashSet<String>()
    private val historyMutex = Mutex()

    init {
        viewModelScope.launch {
            KnowledgeQuestionQueue.updates.collect { update ->
                _threads.forEach { (key, list) ->
                    if (threadOwners[key] == update.owner) {
                        val index = list.indexOfFirst { it.role == "assistant" && it.requestId == update.requestId }
                        if (index >= 0) list[index] = list[index].copy(text = update.display)
                    }
                }
            }
        }
    }

    suspend fun ensureThread(threadKey: String, owner: Int?, sessionTreeId: String, treeId: String, nodeId: String) {
        opened.remove(threadKey)
        opened.add(threadKey)
        while (opened.size > 16) {
            val oldest = opened.first()
            opened.remove(oldest)
            _threads.remove(oldest)
            threadOwners.remove(oldest)
        }
        val list = _threads[threadKey] ?: greeting()
        _threads[threadKey] = list
        threadOwners[threadKey] = owner
        val mapId = sessionTreeId.takeIf { it.matches(Regex("server_[1-9][0-9]*")) }?.removePrefix("server_")?.toIntOrNull()
        val scope = owner?.let { NodeChatScope("tree_chat_${sessionTreeId}_$it", it, treeId, mapId, nodeId) }
        try {
            val recovered = withContext(Dispatchers.IO) {
                if (owner != null) storage.clears(owner) // Finish local hiding before any cache display.
                val completed = storage.completed(owner).associate { it.task.request.requestId!! to Triple(it.task, it.receipt.displayText, it.receipt.acceptedAt) }
                val pending = storage.tasks(owner).associate { it.request.requestId!! to Triple(it, "知识库检索并思考中…", java.time.Instant.ofEpochMilli(it.createdAt).toString()) }
                // Prefer the answer after a cache commit / pending-retirement interruption.
                (pending + completed).values.filter { (task, _, _) -> !task.hidden && task.sessionTreeId == sessionTreeId &&
                    task.request.treeId == treeId && task.request.nodeId == nodeId }.sortedBy { it.first.createdAt }
            }
            if (_threads[threadKey] === list) {
                val currentIds = list.mapNotNull { it.requestId }.toSet()
                recovered.filter { it.first.request.requestId !in currentIds }.flatMap { (task, answer, time) ->
                    listOf(ChatUiMessage("user", task.request.query, task.request.requestId, time),
                        ChatUiMessage("assistant", answer, task.request.requestId, time))
                }.let { list.addAll(1, it) }
            }
            if (scope != null && _threads[threadKey] === list) {
                withContext(Dispatchers.IO) { storage.history(scope) }?.let { mergeHistory(list, it.items) }
                val clears = withContext(Dispatchers.IO) { storage.clears(scope.userId).filter {
                    it.sessionId == scope.sessionId && it.treeId == scope.treeId && it.mapId == scope.mapId && it.nodeId == scope.nodeId
                } }
                for (clear in clears) if (!KnowledgeQuestionQueue.deliverClear(context, scope.userId, clear.clearId)) return
                var cursor: String? = null
                val seenCursors = mutableSetOf<String>()
                val seenIds = mutableSetOf<String>()
                var previousOldest: java.time.Instant? = null
                do {
                    if (UserManager(context).userIdFlow.first() != owner || _threads[threadKey] !== list) return
                    val page = client.nodeHistory(scope, cursor)
                    if (UserManager(context).userIdFlow.first() != owner || _threads[threadKey] !== list) return
                    require(page.items.none { it.requestId in seenIds })
                    if (previousOldest != null && page.items.isNotEmpty()) require(java.time.Instant.parse(page.items.last().acceptedAt) <= previousOldest)
                    seenIds.addAll(page.items.map { it.requestId })
                    if (cursor == null) historyMutex.withLock {
                        if (_threads[threadKey] === list) withContext(Dispatchers.IO) { storage.saveHistory(page) }
                    }
                    if (_threads[threadKey] !== list) return
                    mergeHistory(list, page.items)
                    previousOldest = page.items.firstOrNull()?.let { java.time.Instant.parse(it.acceptedAt) } ?: previousOldest
                    cursor = page.nextCursor
                    if (cursor != null) require(seenCursors.add(cursor))
                } while (cursor != null)
            }
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (error: Exception) { android.util.Log.w("QuestionSync", "Question restoration deferred", error) }
    }

    /** Returns after durable save, so the editor can safely discard its input. */
    suspend fun send(threadKey: String, userText: String, nodeId: String, sessionTreeId: String,
                     treeId: String, userId: Int?, nodePath: List<String>, nodeTitle: String,
                      answerMode: String = "callback", nodeContent: String? = null): Boolean {
        // The conversation branch is known locally; the backend still verifies its owned evidence.
        val parent = _threads[threadKey]?.lastOrNull { it.role == "assistant" && it.requestId != null }?.requestId
        val task = KnowledgeChatTask(RagChatRequest(
            sessionId = "tree_chat_${sessionTreeId}_${userId ?: "guest"}", query = userText.trim(),
            requestId = UUID.randomUUID().toString(), userId = userId, treeId = treeId,
            mapId = sessionTreeId.takeIf { it.matches(Regex("server_[1-9][0-9]*")) }?.removePrefix("server_")?.toIntOrNull(),
            nodeId = nodeId, nodePath = nodePath, nodeTitle = nodeTitle,
            answerMode = answerMode, nodeContent = nodeContent?.take(6000), parentTurnId = parent
        ), sessionTreeId, System.currentTimeMillis())
        try {
            val accepted = withContext(NonCancellable + Dispatchers.IO) {
                if (UserManager(context).userIdFlow.first() != userId) false else {
                    storage.reserve(task)
                    true
                }
            }
            if (!accepted) return false
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (error: Exception) {
            android.util.Log.w("QuestionSync", "Unable to save question; editor retained", error)
            return false
        }
        val list = _threads[threadKey] ?: greeting().also { _threads[threadKey] = it; threadOwners[threadKey] = userId }
        val time = java.time.Instant.ofEpochMilli(task.createdAt).toString()
        list.add(ChatUiMessage("user", task.request.query, task.request.requestId, time))
        list.add(ChatUiMessage("assistant", "知识库检索并思考中…", task.request.requestId, time))
        viewModelScope.launch {
            try {
                withContext(NonCancellable + Dispatchers.IO) {
                    runCatching { KnowledgeQuestionQueue.enqueue(context, userId, task.request.requestId!!) }
                        .onFailure { android.util.Log.w("QuestionSync", "Question scheduling deferred", it) }
                }
                KnowledgeQuestionQueue.deliver(context, userId, task.request.requestId!!)
            }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (error: Exception) { android.util.Log.w("QuestionSync", "Question retry retained", error) }
        }
        return true
    }

    suspend fun clear(threadKey: String, owner: Int?, sessionTreeId: String, treeId: String, nodeId: String) {
        val previous = _threads[threadKey]
        val replacement = greeting()
        val ids = previous?.mapNotNull { it.requestId }?.distinct().orEmpty()
        _threads[threadKey] = replacement // Invalidate in-flight restoration before its next cache write.
        try {
            val body = withContext(NonCancellable) { historyMutex.withLock {
                withContext(Dispatchers.IO) { storage.clear(owner, sessionTreeId, treeId, nodeId, ids) }
            } }
            if (body != null) viewModelScope.launch {
                try {
                    withContext(NonCancellable + Dispatchers.IO) { KnowledgeQuestionQueue.enqueue(context, body.userId, body.clearId, clear = true) }
                    KnowledgeQuestionQueue.deliverClear(context, body.userId, body.clearId)
                } catch (cancelled: CancellationException) { throw cancelled }
                catch (error: Exception) { android.util.Log.w("QuestionSync", "Node clear retry retained", error) }
            }
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (error: Exception) {
            if (_threads[threadKey] === replacement && previous != null) _threads[threadKey] = previous
            android.util.Log.w("QuestionSync", "Node clear deferred", error)
        }
    }

    private fun mergeHistory(list: SnapshotStateList<ChatUiMessage>, items: List<NodeChatHistoryItem>) {
        val merged = mergeNodeChatHistory(list.toList(), items)
        list.clear()
        list.addAll(merged)
    }

    private fun greeting() = mutableStateListOf(ChatUiMessage("system", "你可以向我提问关于此节点的任何问题，我会结合整份文档为你解答。"))
}
