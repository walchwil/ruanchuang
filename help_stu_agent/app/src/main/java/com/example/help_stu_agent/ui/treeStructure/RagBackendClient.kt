package com.example.help_stu_agent.ui.treeStructure

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.withContext
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.intOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.net.SocketTimeoutException
import java.util.concurrent.TimeUnit
import java.time.Instant


@Serializable
data class ApiResponse<T>(
    val code: Int,
    val message: String,
    val timestamp: String? = null,
    val data: T? = null,
    val error: String? = null
)

@Serializable
data class RagChatRequest(
    val sessionId: String,
    val query: String,
    val requestId: String? = null,
    val userId: Int? = null,
    val treeId: String? = null,
    val mapId: Int? = null,
    val nodeId: String? = null,
    val nodePath: List<String>? = null,
    val nodeTitle: String? = null,
    val nLearningResults: Int = 3,
    val nQaResults: Int = 5,
    val saveAnalysis: Boolean = true,
    val deferAnalysis: Boolean = true,
    val answerMode: String = "fast",
    val nodeContent: String? = null,
    val parentTurnId: String? = null
)

@Serializable
data class RagChatResponse(
    val sessionId: String? = null,
    val query: String,
    val answer: String,
    val learningAnalysis: String? = null,
    val analysisId: String? = null,
    val learningContext: List<String>? = null,
    val qaContext: List<String>? = null,
    val retrievedNodeIds: List<String> = emptyList(),
    val rewrittenQuery: String? = null,
    val retrievalLatencyMs: Long? = null,
    val analysisDeferred: Boolean = false,
    val nodeId: String? = null,
    val requestId: String? = null,
    val receiptId: String? = null,
    val acceptedAt: String? = null,
    val acknowledgedRequest: RagChatRequest? = null,
    val answerMode: String = "fast",
    val briefSaved: Boolean = false
)

@Serializable
internal data class KnowledgeQuestionReceipt(
    val request: RagChatRequest, val receiptId: String, val acceptedAt: String, val displayText: String,
    val version: Int = 1
)

internal data class KnowledgeQuestionReply(val displayText: String, val receipt: KnowledgeQuestionReceipt? = null)

@Serializable
internal data class NodeChatScope(val sessionId: String, val userId: Int, val treeId: String, val mapId: Int?, val nodeId: String)

@Serializable
internal data class NodeChatHistoryRequest(val sessionId: String, val userId: Int, val treeId: String, val mapId: Int?,
    val nodeId: String, val limit: Int = 50, val before: String? = null)

@Serializable
internal data class NodeChatHistoryItem(val requestId: String, val receiptId: String, val acceptedAt: String,
    val query: String, val answer: String, val nodeId: String, val learningAnalysis: String? = null)

@Serializable
internal data class NodeChatHistoryPage(val version: Int, val sessionId: String, val userId: Int,
    val treeId: String, val mapId: Int? = null, val nodeId: String, val items: List<NodeChatHistoryItem>, val nextCursor: String? = null)

@Serializable
internal data class NodeChatClearRequest(val sessionId: String, val userId: Int, val treeId: String,
    val mapId: Int?, val nodeId: String, val clearId: String, val requestIds: List<String>)

internal fun validateNodeChatPage(scope: NodeChatScope, page: NodeChatHistoryPage) {
    require(page.version == 1 && page.sessionId == scope.sessionId && page.userId == scope.userId &&
        page.treeId == scope.treeId && page.mapId == scope.mapId && page.nodeId == scope.nodeId)
    require(page.items.size <= 50 && page.items.map { it.requestId }.distinct().size == page.items.size)
    page.items.forEach {
        require(it.requestId.matches(Regex("[A-Za-z0-9_-]{1,64}")) && it.receiptId.matches(Regex("[a-f0-9]{64}")) &&
            it.query.isNotBlank() && it.answer.isNotBlank() && it.nodeId == scope.nodeId)
        Instant.parse(it.acceptedAt)
    }
    require(page.items.zipWithNext().all { (a, b) -> Instant.parse(a.acceptedAt) <= Instant.parse(b.acceptedAt) })
    require(page.nextCursor == null || page.items.isNotEmpty())
}

/** A successful HTTP response alone is insufficient to release the phone's unique input. */
internal fun questionReceipt(request: RagChatRequest, data: RagChatResponse, version: String?, completed: String?, display: String): KnowledgeQuestionReceipt? {
    if (version != "1" || completed != "1" || request.requestId == null || request.userId == null ||
        data.acknowledgedRequest != request || data.requestId != request.requestId ||
        data.sessionId != request.sessionId || data.nodeId != request.nodeId || data.query != request.query ||
        data.answer.isBlank() || data.receiptId?.matches(Regex("[a-f0-9]{64}")) != true ||
        runCatching { Instant.parse(data.acceptedAt) }.isFailure) return null
    return KnowledgeQuestionReceipt(request, data.receiptId!!, data.acceptedAt!!, display)
}

class RagBackendClient(
    // 8001 是统一的 PDF + RAG 网关，问答轨迹会在该入口异步写入 Learning_DB。
    private val baseUrl: String = com.example.help_stu_agent.data.net.BackendEndpoints.gateway.trimEnd('/')
) {
    private val http = com.example.help_stu_agent.data.net.AuthenticatedHttp.builder()
        .connectTimeout(60, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .build()

    private val json = Json {
        ignoreUnknownKeys = true
        explicitNulls = false
    }

    private val mediaType = "application/json; charset=utf-8".toMediaType()

    internal suspend fun nodeHistory(scope: NodeChatScope, before: String? = null): NodeChatHistoryPage = withContext(Dispatchers.IO) {
        val body = NodeChatHistoryRequest(scope.sessionId, scope.userId, scope.treeId, scope.mapId, scope.nodeId, before = before)
        val request = Request.Builder().url("$baseUrl/knowledge_tree/chat/history")
            .post(json.encodeToString(body).toRequestBody(mediaType)).build()
        http.newCall(request).execute().use { response ->
            check(response.isSuccessful && response.header("X-Knowledge-Chat-History-Version") == "1")
            val parsed = json.decodeFromString<ApiResponse<NodeChatHistoryPage>>(response.body!!.string())
            check(parsed.code == 200)
            requireNotNull(parsed.data).also { validateNodeChatPage(scope, it) }
        }
    }

    internal suspend fun clearNodeChat(body: NodeChatClearRequest): Boolean = withContext(Dispatchers.IO) {
        val request = Request.Builder().url("$baseUrl/knowledge_tree/chat/clear")
            .post(json.encodeToString(body).toRequestBody(mediaType)).build()
        http.newCall(request).execute().use { response ->
            if (!response.isSuccessful || response.header("X-Knowledge-Chat-Clear-Version") != "1") return@withContext false
            val parsed = json.decodeFromString<ApiResponse<NodeChatClearRequest>>(response.body!!.string())
            parsed.code == 200 && parsed.data == body
        }
    }

    /**
     * 面向节点聊天的 RAG 问答
     *
     * session_id 按“用户 + 知识树”划分，让同一课堂里跨节点的问题共享轨迹。
     */
    internal suspend fun chatWithRag(reqBody: RagChatRequest): KnowledgeQuestionReply = withContext(Dispatchers.IO) {
        try {
            if (reqBody.answerMode == "callback") {
                val health = Request.Builder().url("$baseUrl/knowledge_tree/health").get().build()
                val supported = http.newCall(health).execute().use { response ->
                    response.isSuccessful && json.decodeFromString<ApiResponse<JsonObject>>(response.body!!.string())
                        .data?.get("classroomAgentVersion")?.jsonPrimitive?.intOrNull == 1
                }
                if (!supported) return@withContext KnowledgeQuestionReply("服务器暂不支持 callback，本次问题已保留，升级后将继续处理。")
            }
            val bodyStr = json.encodeToString(reqBody)

            val request = Request.Builder()
                .url("$baseUrl/api/v1/qa/ask")
                .post(bodyStr.toRequestBody(mediaType))
                .build()

            http.newCall(request).execute().use { resp ->
                val respBody = resp.body?.string().orEmpty()

                if (!resp.isSuccessful) {
                    return@withContext KnowledgeQuestionReply(buildString {
                        append("请求后端 RAG 失败：HTTP ${resp.code}")
                        if (respBody.isNotBlank()) {
                            append("\n")
                            append(respBody)
                        }
                    })
                }

                val parsed = json.decodeFromString<ApiResponse<RagChatResponse>>(respBody)

                if (parsed.code != 200) {
                    return@withContext KnowledgeQuestionReply("请求失败：${parsed.message}")
                }

                val data = parsed.data
                    ?: return@withContext KnowledgeQuestionReply("后端返回成功，但 data 为空。")

                if (data.answerMode != reqBody.answerMode) return@withContext KnowledgeQuestionReply("回答模式未被服务器确认，本次问题已保留。")
                val display = buildDisplayText(data)
                return@withContext KnowledgeQuestionReply(display, questionReceipt(reqBody, data,
                    resp.header("X-Knowledge-Question-Version"), resp.header("X-Knowledge-Question-Completed"), display))
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: SocketTimeoutException) {
            KnowledgeQuestionReply("连接超时：后端响应太慢，请稍后再试。")
        } catch (e: Exception) {
            KnowledgeQuestionReply("网络异常：${e.localizedMessage ?: e.toString()}")
        }
    }

    private fun buildDisplayText(resp: RagChatResponse): String {
        val answer = resp.answer.trim().ifBlank { "后端未返回有效回答。" }
        val learning = resp.learningAnalysis?.trim().orEmpty()

        return if (learning.isNotBlank()) {
            "$answer\n\n---\n💡 学习分析\n$learning"
        } else {
            answer
        }
    }
}
