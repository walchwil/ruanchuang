package com.example.help_stu_agent.ui.treeStructure

import java.io.File
import java.io.IOException
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class KnowledgeQuestionStorageTest {
    @get:Rule val folder = TemporaryFolder()
    private fun task(id: String = "original", owner: Int? = 7, node: String = "current") = KnowledgeChatTask(
        RagChatRequest("tree_chat_server_22_${owner ?: "guest"}", "模糊的问题😀", id, owner, "root", 22,
            node, listOf("课堂", node), "节点标题"), "server_22", 1000)
    private fun receipt(t: KnowledgeChatTask, text: String = "回答") = KnowledgeQuestionReceipt(t.request,
        "a".repeat(64), "2026-10-03T10:11:12.123456Z", text)
    private fun storage() = KnowledgeQuestionStorage(folder.newFolder("pending"), folder.newFolder("cache"))
    private fun historyItem(id: String, second: Int) = NodeChatHistoryItem(id, "a".repeat(64),
        "2026-10-03T10:11:${second.toString().padStart(2, '0')}Z", "question-$id", "answer-$id", "current")

    @Test fun callbackModeAndNodeContextSurviveRestartAndCannotChangeOnRetry() {
        val pending = folder.newFolder("callback-pending")
        val cache = folder.newFolder("callback-cache")
        val original = task("callback").let { it.copy(request = it.request.copy(
            answerMode = "callback", nodeContent = "先验与后验的节点解释")) }
        KnowledgeQuestionStorage(pending, cache).reserve(original)
        val restored = KnowledgeQuestionStorage(pending, cache).read(7, "callback")!!
        assertEquals(original, restored)
        assertEquals("callback", restored.request.answerMode)
        assertEquals("先验与后验的节点解释", restored.request.nodeContent)
        try {
            KnowledgeQuestionStorage(pending, cache).reserve(original.copy(request = original.request.copy(answerMode = "fast")))
            fail("Mode changes must not reuse a durable request identity")
        } catch (_: IllegalArgumentException) {}
    }

    @Test fun originalRequestSurvivesRestartOfflineLostAcknowledgementAndAccountSwitch(): Unit = runBlocking {
        val pending = folder.newFolder("original-pending")
        val cache = folder.newFolder("original-cache")
        var store = KnowledgeQuestionStorage(pending, cache)
        val t = task()
        store.reserve(t)
        store = KnowledgeQuestionStorage(pending, cache)
        assertEquals(t, store.read(7, "original"))
        assertEquals(null, store.read(8, "original"))
        var calls = 0
        assertNull(deliverKnowledgeQuestion(store, 7, "original", { 8 }) { calls++; error("foreign owner") })
        assertEquals(0, calls)
        assertThrows(IOException::class.java) { runBlocking {
            deliverKnowledgeQuestion(store, 7, "original", { 7 }) { calls++; throw IOException("response lost") }
        } }
        assertEquals(t, store.read(7, "original"))
        var currentOwner: Int? = 7
        val result = deliverKnowledgeQuestion(store, 7, "original", { currentOwner }) { request ->
            assertEquals(t.request, request)
            currentOwner = 8
            KnowledgeQuestionReply("回答", receipt(t))
        }
        assertEquals("回答", result!!.displayText)
        assertNull(store.read(7, "original"))
        assertEquals(1, store.completed(7).size)
        assertTrue(store.completed(8).isEmpty())
        assertThrows(IllegalArgumentException::class.java) { store.reserve(t.copy(request = t.request.copy(userId = -1))) }
    }

    @Test fun pendingAndWrongOrIncompleteProofNeverReleaseUniqueInput() = runBlocking {
        val store = storage()
        val t = task()
        store.reserve(t)
        deliverKnowledgeQuestion(store, 7, "original", { 7 }) { KnowledgeQuestionReply("生成回答失败") }
        assertEquals(t, store.read(7, "original"))
        assertThrows(IllegalArgumentException::class.java) { store.complete(t, receipt(t.copy(request = t.request.copy(query = "different")))) }
        assertThrows(IllegalArgumentException::class.java) { store.reserve(t.copy(request = t.request.copy(nodeId = "different"))) }
        assertEquals(t, store.read(7, "original"))
        val response = RagChatResponse(sessionId = t.request.sessionId, query = t.request.query, answer = "回答",
            nodeId = t.request.nodeId, requestId = t.request.requestId, receiptId = "a".repeat(64),
            acceptedAt = receipt(t).acceptedAt, acknowledgedRequest = t.request)
        assertNotNull(questionReceipt(t.request, response, "1", "1", "回答"))
        for (r in listOf(response.copy(requestId = "other"), response.copy(nodeId = "other"),
            response.copy(acknowledgedRequest = t.request.copy(userId = 8)), response.copy(acceptedAt = "invalid"),
            response.copy(acknowledgedRequest = t.request.copy(nodePath = listOf("other"))), response.copy(answer = ""))) {
            assertNull(questionReceipt(t.request, r, "1", "1", "回答"))
        }
        assertNull(questionReceipt(t.request, response, null, "1", "回答"))
        assertNull(questionReceipt(t.request, response, "1", "0", "生成回答失败"))
        val encoded = Json { encodeDefaults = true }.encodeToString(response)
            .replace("\"analysisDeferred\":false", "\"analysisDeferred\":false,\"futureField\":true")
        val decoded = Json { ignoreUnknownKeys = true }.decodeFromString<RagChatResponse>(encoded)
        assertNotNull(questionReceipt(t.request, decoded, "1", "1", "回答"))
    }

    @Test fun completeAndPartialTemporaryInputsRecoverOrRemainForRepair() {
        val pending = folder.newFolder("temporary-pending")
        val cache = folder.newFolder("temporary-cache")
        val store = KnowledgeQuestionStorage(pending, cache)
        val t = task()
        store.reserve(t)
        val f = pending.listFiles()!!.single()
        val body = f.readText()
        assertTrue(f.renameTo(File(pending, "${f.name}.pending")))
        assertEquals(listOf(t), KnowledgeQuestionStorage(pending, cache).tasks(7))
        File(pending, "${f.name}.pending").writeText("{broken")
        assertEquals(t, store.read(7, "original"))
        assertTrue(pending.listFiles()!!.any { ".damaged-" in it.name })
        assertEquals(body, f.readText())
        assertTrue(f.delete())
        File(pending, "${f.name}.pending").writeText("{broken")
        assertThrows(IOException::class.java) { store.reserve(t) }
        assertTrue(File(pending, "${f.name}.pending").exists())
    }

    @Test fun boundedCacheCanBeDiscardedWithoutEvictingPendingInputs() {
        val pending = folder.newFolder("bounded-pending")
        val cache = folder.newFolder("bounded-cache")
        val store = KnowledgeQuestionStorage(pending, cache)
        val waiting = task("waiting")
        store.reserve(waiting)
        repeat(90) { n ->
            val t = task("completed$n")
            store.reserve(t)
            store.complete(t, receipt(t, "回答" + "x".repeat(40000)))
        }
        assertTrue(cache.listFiles()!!.size <= 64)
        assertTrue(cache.listFiles()!!.sumOf { it.length() } <= 2L * 1024 * 1024)
        assertEquals(listOf(waiting), store.tasks(7))
        cache.listFiles()!!.forEach { assertTrue(it.delete()) }
        assertEquals(listOf(waiting), KnowledgeQuestionStorage(pending, cache).tasks(7))
    }

    @Test fun nodeClearDoesNotCancelPendingInputsOrAffectAnotherNodeOrAccount() = runBlocking {
        val store = storage()
        val original = task()
        val other = task("other", node = "other-node")
        val foreign = task(owner = 8)
        for (t in listOf(original, other, foreign)) store.reserve(t)
        store.clear(7, "server_22", "root", "current")
        assertTrue(store.read(7, "original")!!.hidden)
        assertFalse(store.read(7, "other")!!.hidden)
        assertFalse(store.read(8, "original")!!.hidden)
        store.reserve(original) // Retry must never undo a clear checkpoint.
        assertTrue(store.read(7, "original")!!.hidden)
        deliverKnowledgeQuestion(store, 7, "original", { 7 }) { KnowledgeQuestionReply("回答", receipt(original)) }
        assertNull(store.read(7, "original"))
        assertTrue(store.completed(7).isEmpty())
        store.complete(other, receipt(other))
        assertEquals(listOf(other), store.completed(7).map { it.task })
    }

    @Test fun committedAnswerAndCacheWriteFailureLeaveRetrySafe() {
        val pending = folder.newFolder("commit-pending")
        val cache = folder.newFolder("commit-cache")
        val store = KnowledgeQuestionStorage(pending, cache)
        val t = task()
        store.reserve(t)
        val name = pending.listFiles()!!.single().name.removeSuffix(".task")
        val block = File(cache, "$name.json.pending")
        assertTrue(block.mkdir())
        assertThrows(IOException::class.java) { store.complete(t, receipt(t)) }
        assertEquals(t, store.read(7, "original"))
        assertTrue(block.delete())
        block.writeText(Json { encodeDefaults = true }.encodeToString(CachedKnowledgeQuestion(t, receipt(t))))
        assertEquals("回答", store.completed(7).single().receipt.displayText)
        assertEquals(t, store.read(7, "original"))
        store.complete(t, receipt(t))
        assertNull(store.read(7, "original"))
    }

    @Test fun cancellationAndGuestInputsStayWithOriginalIdentity() = runBlocking {
        val store = storage()
        val guest = task(owner = null)
        store.reserve(guest)
        assertNull(deliverKnowledgeQuestion(store, null, "original", { 7 }) { error("must not claim guest input") })
        assertThrows(CancellationException::class.java) { runBlocking {
            deliverKnowledgeQuestion(store, null, "original", { null }) { throw CancellationException("process interrupted") }
        } }
        assertEquals(guest, store.tasks(null).single())
        assertThrows(IllegalArgumentException::class.java) { store.complete(guest, receipt(guest)) }
        assertTrue(store.tasks(7).isEmpty())
        assertNotEquals(nodeChatKey(7, "server_22", "root", "current"), nodeChatKey(8, "server_22", "root", "current"))
    }

    @Test fun historyCacheAndDurableClearSurviveRestartAndDelayedRetriesPreserveNewQuestions() {
        val pending = folder.newFolder("clear-pending")
        val cache = folder.newFolder("history-cache")
        val store = KnowledgeQuestionStorage(pending, cache)
        val scope = NodeChatScope("tree_chat_server_22_7", 7, "root", 22, "current")
        val original = task()
        val page = NodeChatHistoryPage(1, scope.sessionId, 7, "root", 22, "current", listOf(historyItem("restored", 10)))
        store.reserve(original)
        store.saveHistory(page)
        assertNull(store.history(scope.copy(userId = 8)))
        val clear = store.clear(7, "server_22", "root", "current", listOf("restored"))!!
        assertEquals(setOf("original", "restored"), clear.requestIds.toSet())
        val restarted = KnowledgeQuestionStorage(pending, cache)
        assertEquals(listOf(clear), restarted.clears(7))
        assertTrue(restarted.clears(8).isEmpty())
        assertTrue(restarted.read(7, "original")!!.hidden)
        assertTrue(restarted.history(scope)!!.items.isEmpty())
        val later = task("later")
        restarted.reserve(later)
        restarted.saveHistory(page.copy(items = listOf(historyItem("later", 20))))
        restarted.applyLocalClear(clear)
        assertFalse(restarted.read(7, "later")!!.hidden)
        assertEquals("later", restarted.history(scope)!!.items.single().requestId)
        assertThrows(IllegalArgumentException::class.java) { restarted.finishClear(clear.copy(nodeId = "other")) }
        assertEquals(listOf(clear), restarted.clears(7))
        // A checkpoint committed before rename is still accepted on the next start.
        val f = pending.listFiles()!!.single { it.extension == "clear" }
        assertTrue(f.renameTo(File(pending, "${f.name}.pending")))
        assertEquals(clear, restarted.readClear(7, clear.clearId))
        restarted.finishClear(clear)
        assertTrue(restarted.clears(7).isEmpty())
        assertFalse(restarted.read(7, "later")!!.hidden)
    }

    @Test fun paginatedHistoryMergesChronologicallyByRequestWithoutOverwritingOtherPlaceholders() {
        val latest = historyItem("latest", 30)
        val middle = historyItem("middle", 20)
        val older = historyItem("older", 10)
        val existing = listOf(ChatUiMessage("system", "greeting"),
            ChatUiMessage("user", middle.query, "middle", middle.acceptedAt),
            ChatUiMessage("assistant", "思考中", "middle", middle.acceptedAt),
            ChatUiMessage("user", "still waiting", "waiting", "2026-10-03T10:11:40Z"),
            ChatUiMessage("assistant", "思考中", "waiting", "2026-10-03T10:11:40Z"))
        val first = mergeNodeChatHistory(existing, listOf(older, latest))
        val merged = mergeNodeChatHistory(first, listOf(middle))
        assertEquals(listOf("older", "middle", "latest", "waiting"), merged.filter { it.role == "user" }.map { it.requestId })
        assertEquals("answer-middle", merged.single { it.role == "assistant" && it.requestId == "middle" }.text)
        assertEquals("思考中", merged.single { it.role == "assistant" && it.requestId == "waiting" }.text)
        assertEquals(merged, mergeNodeChatHistory(merged, listOf(middle)))
        assertThrows(IllegalArgumentException::class.java) { mergeNodeChatHistory(merged, listOf(middle.copy(query = "changed input"))) }
        val scope = NodeChatScope("session", 7, "root", 22, "current")
        val page = NodeChatHistoryPage(1, "session", 7, "root", 22, "current", listOf(older, latest))
        validateNodeChatPage(scope, page)
        for (bad in listOf(page.copy(userId = 8), page.copy(mapId = 23), page.copy(items = listOf(latest, older)),
            page.copy(items = listOf(older, older)), page.copy(items = listOf(older.copy(nodeId = "other"))),
            page.copy(items = emptyList(), nextCursor = "more"))) {
            assertThrows(IllegalArgumentException::class.java) { validateNodeChatPage(scope, bad) }
        }
    }
}
