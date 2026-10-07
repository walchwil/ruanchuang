package com.example.help_stu_agent.ui.uploadPdf

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.asStateFlow
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.net.Proxy
import java.util.concurrent.TimeUnit

/**
 * 统一存放：上传PDF -> 后端处理 -> 拉取知识树JSON 的所有逻辑
 */
object PdfTreeCache {
    data class Preview(val json: String, val treeId: String?, val userId: Int?)
    private val preview = kotlinx.coroutines.flow.MutableStateFlow<Preview?>(null)
    val state = preview.asStateFlow()

    fun publish(json: String, treeId: String?, userId: Int?) {
        // Body and identity change together; concurrent PDF tasks cannot pair one tree's body with another ID.
        preview.value = Preview(json, treeId, userId)
    }
}

enum class PdfStage {
    Uploading,
    Processing,
    Done,
    Error
}

data class PdfJobStatus(
    val jobId: String,
    val status: String,   // queued|extracting|llm|done|error
    val progress: Float,  // 0..1
    val error: String? = null
)

data class PdfUiUpdate(
    val stage: PdfStage,
    val progress01: Float,   // 0..1 给UI环形进度条用
    val statusText: String
)

object PdfBackendPipeline {
    /** One accepted server graph; consume each result as soon as its own stage commits. */
    internal suspend fun runWorkflow(
        task: PdfTask, input: java.io.File, publish: suspend (PdfWorkflowUpdate) -> Unit,
        onUpdate: (PdfUiUpdate) -> Unit
    ): Boolean = withContext(Dispatchers.IO) {
        if (task.workflowJobId == null) {
            http.newCall(Request.Builder().url("$BASE_URL/knowledge_tree/health").get().build()).execute().use { response ->
                if (response.code == 404) return@withContext false
                if (!response.isSuccessful) throw java.io.IOException("PDF 服务暂不可用：HTTP ${response.code}")
                val data = JSONObject(response.body?.string().orEmpty()).optJSONObject("data")
                if (data?.optInt("pdfWorkflowVersion") != 1) return@withContext false
            }
        }
        var jobId = task.workflowJobId
        if (jobId == null) {
            onUpdate(PdfUiUpdate(PdfStage.Uploading, 0f, "上传中…"))
            val body = pdfUploadBody(task.userId, task.requestId,
                PdfSourceMetadata(task.displayName, task.sourceUri, task.uploadDate)) { input.inputStream() }
            val request = Request.Builder().url("$BASE_URL/v1/pdf/workflows").post(body).build()
            http.newCall(request).execute().use { response ->
                if (!response.isSuccessful) throw java.io.IOException("上传失败：HTTP ${response.code}")
                val acknowledgement = JSONObject(response.body?.string().orEmpty())
                require(acknowledgement.getInt("version") == 1 && acknowledgement.getInt("userId") == task.userId &&
                    acknowledgement.getString("requestId") == task.requestId) { "PDF workflow acknowledgement mismatch" }
                val expected = java.security.MessageDigest.getInstance("SHA-256")
                    .digest("${task.userId}|${task.requestId}".toByteArray(Charsets.UTF_8))
                    .joinToString("") { "%02x".format(it) }
                jobId = acknowledgement.getString("jobId")
                require(jobId == expected) { "PDF workflow job identity mismatch" }
            }
            // Persist acceptance before another GET; retries skip uploading this PDF again.
            publish(PdfWorkflowUpdate(requireNotNull(jobId)))
        }
        val acceptedJob = requireNotNull(jobId)
        val delivered = mutableSetOf<String>().apply {
            if (task.treeId != null) add("tree")
            if (task.handoutFilename != null) add("handout")
            if (task.eliteSaved) add("elite")
            if (task.cardId != null) add("brief")
        }
        val deadline = android.os.SystemClock.elapsedRealtime() + TimeUnit.MINUTES.toMillis(8)
        while (true) {
            currentCoroutineContext().ensureActive()
            val status = http.newCall(Request.Builder().url("$BASE_URL/v1/pdf/workflows/$acceptedJob?user_id=${task.userId}")
                .get().build()).execute().use { response ->
                if (!response.isSuccessful) throw java.io.IOException("轮询失败：HTTP ${response.code}")
                JSONObject(response.body?.string().orEmpty())
            }
            require(status.getInt("version") == 1 && status.getString("jobId") == acceptedJob &&
                status.getInt("userId") == task.userId && status.getString("requestId") == task.requestId &&
                status.getString("pdfSha256") == task.sha256) { "PDF workflow status mismatch" }
            val stages = status.getJSONObject("stages")
            onUpdate(PdfUiUpdate(PdfStage.Processing, status.getDouble("progress").toFloat(), "解析与入库中…"))
            var failure: Exception? = null
            // Local save errors cannot prevent consuming other ready module results in this snapshot.
            for (stage in listOf("handout", "tree", "brief", "elite")) {
                if (stage in delivered || stages.getJSONObject(stage).getString("status") != "done") continue
                try {
                    currentCoroutineContext().ensureActive()
                    val json = http.newCall(Request.Builder()
                        .url("$BASE_URL/v1/pdf/workflows/$acceptedJob/results/$stage?user_id=${task.userId}")
                        .get().build()).execute().use { response ->
                        if (!response.isSuccessful) throw java.io.IOException("获取 $stage 失败：HTTP ${response.code}")
                        response.body?.string() ?: throw java.io.IOException("PDF stage body missing")
                    }
                    publish(PdfWorkflowUpdate(acceptedJob, stage, json))
                    delivered.add(stage)
                } catch (cancelled: kotlinx.coroutines.CancellationException) { throw cancelled }
                catch (error: Exception) { failure = error }
            }
            if (failure != null) throw failure
            if (delivered.size == 4) return@withContext true
            if (android.os.SystemClock.elapsedRealtime() >= deadline)
                throw java.io.IOException("后端继续处理中，已保存各模块进度，稍后自动同步")
            delay(1200)
        }
        @Suppress("UNREACHABLE_CODE") false
    }

    internal suspend fun deliverCardReflection(task: com.example.help_stu_agent.data.repo.CardReflectionTask): com.example.help_stu_agent.data.net.KnowledgeCardSnapshot = withContext(Dispatchers.IO) {
        // Probe before calling an old server that would ignore the immutable card identity.
        http.newCall(Request.Builder().url("${BASE_URL}/knowledge_tree/health").get().build()).execute().use { health ->
            val data = runCatching { com.google.gson.JsonParser().parse(health.body?.string().orEmpty()).asJsonObject.getAsJsonObject("data") }.getOrNull()
            if (!health.isSuccessful || data?.get("cardReflectionVersion")?.asInt != 1) {
                throw java.io.IOException("服务器尚未支持卡片反思恢复，原输入已保存")
            }
        }
        val payload = com.google.gson.JsonObject().apply {
            addProperty("user_id", task.userId)
            addProperty("card_id", task.cardId)
            addProperty("client_request_id", task.requestId)
            addProperty("user_reflect", task.reflection)
            addProperty("target_date", task.targetDate)
            add("original_json", com.google.gson.JsonParser().parse(task.originalJson))
        }
        val request = Request.Builder().url("${BASE_URL}/update_daily_briefing")
            .post(payload.toString().toRequestBody("application/json; charset=utf-8".toMediaType())).build()
        http.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) throw java.io.IOException("更新简报失败：HTTP ${response.code}")
            com.example.help_stu_agent.data.repo.validateReflectionReply(task, body)
        }
    }

    /**
     * Emulator 访问本机后端：10.0.2.2
     * 真机访问电脑：改成 http://<电脑局域网IP>:8000
     */
    val BASE_URL = com.example.help_stu_agent.data.net.BackendEndpoints.gateway.trimEnd('/')


    private val http = com.example.help_stu_agent.data.net.AuthenticatedHttp.builder()
        .proxy(Proxy.NO_PROXY)
        .connectTimeout(60, TimeUnit.SECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .writeTimeout(120, TimeUnit.SECONDS)
        .build()

    suspend fun runPipeline(
        context: Context,
        pdfUri: Uri,
        userId: Int,
        requestId: String,
        sourceFileName: String? = null,
        sourceFilePath: String? = null,
        sourceUploadDate: String? = null,
        onUpdate: (PdfUiUpdate) -> Unit
    ): String = withContext(Dispatchers.IO) {

        onUpdate(PdfUiUpdate(PdfStage.Uploading, 0f, "上传中…"))
        val source = if (sourceFileName != null && sourceFilePath != null && sourceUploadDate != null)
            PdfSourceMetadata(sourceFileName, sourceFilePath, sourceUploadDate) else null
        val jobId = uploadCreateJob(context, pdfUri, userId, requestId, source)

        // 轮询进度（把后端0..1 映射到 UI 0.15..0.95 ）
        onUpdate(PdfUiUpdate(PdfStage.Processing, 0.15f, "解析与入库中…"))

        val finalStatus = pollJob(jobId, userId) { st ->
            val uiP = 0.15f + 0.80f * st.progress.coerceIn(0f, 1f)
            val text = when (st.status) {
                "queued" -> "排队中…"
                "extracting" -> "提取文本中…"
                "llm" -> "大模型解析中…"
                "done" -> "即将完成…"
                "error" -> "处理失败"
                else -> "处理中…"
            }
            onUpdate(PdfUiUpdate(PdfStage.Processing, uiP, text))
        }

        if (finalStatus.status == "error") {
            val msg = finalStatus.error ?: "unknown error"
            onUpdate(PdfUiUpdate(PdfStage.Error, 0f, "处理失败：$msg"))
            throw RuntimeException(msg)
        }

        onUpdate(PdfUiUpdate(PdfStage.Processing, 0.95f, "拉取结果中…"))
        val jsonString = fetchResultJson(jobId, userId)
        
        // The server indexes its durable account history and retries independently of the phone.

        onUpdate(PdfUiUpdate(PdfStage.Done, 1f, "处理完成，可进入知识树"))


        return@withContext jsonString
    }

    internal suspend fun runCardPipeline(
        context: Context,
        pdfUri: Uri,
        userId: Int,
        requestId: String,
        source: PdfSourceMetadata? = null,
        onUpdate: (PdfUiUpdate) -> Unit
    ): String = withContext(Dispatchers.IO) {
        onUpdate(PdfUiUpdate(PdfStage.Processing, 0.3f, "生成讲义文档中…"))

        val body = pdfUploadBody(userId, requestId, source) {
            context.contentResolver.openInputStream(pdfUri) ?: throw java.io.IOException("无法读取PDF：$pdfUri")
        }

        val req = Request.Builder()
            .url("${BASE_URL}/generate_handout")
            .post(body)
            .build()

        http.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) {
                val respStr = resp.body?.string().orEmpty()
                onUpdate(PdfUiUpdate(PdfStage.Error, 0f, "讲义生成失败：HTTP ${resp.code}"))
                throw RuntimeException("讲义生成失败：HTTP ${resp.code}\n$respStr")
            }

            // 因为后端返回 204 No Content，不需要读取 body
            if (resp.header("X-PDF-Request-Version") != "1")
                throw java.io.IOException("服务器尚未确认可重试的讲义保存协议")
            onUpdate(PdfUiUpdate(PdfStage.Done, 1f, "讲义生成完成"))

            return@withContext resp.header("X-Handout-Filename")
                ?: throw RuntimeException("服务器未返回文档标识，请先更新服务器存储接口")
        }
    }

    suspend fun generateDailyBriefing(
        userId: Int,
        handoutFilename: String,
        requestId: String
    ): String = withContext(Dispatchers.IO) {
        // 使用 FormBody 构建表单数据，仅传递 FastAPI 中 Form(...) 要求的 user_id
        val body = okhttp3.FormBody.Builder()
            .add("user_id", userId.toString())
            .add("handout_filename", handoutFilename)
            .add("request_id", requestId)
            .build()

        val req = Request.Builder()
            .url("${BASE_URL}/upload_pdf_generate_daily_brief")
            .post(body)
            .build()

        http.newCall(req).execute().use { resp ->
            val respStr = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw RuntimeException("生成每日简报失败：HTTP ${resp.code}\n$respStr")
            }
            if (resp.header("X-PDF-Request-Version") != "1")
                throw java.io.IOException("服务器尚未确认可重试的简报保存协议")
            // 返回后端生成的完整 JSON 字符串
            return@withContext respStr
        }
    }

    suspend fun updateDailyBriefingCard(
        userId: Int,
        targetDate: String,
        userReflect: String
    ): String = withContext(Dispatchers.IO) {
        val jsonReq = JSONObject().apply {
            put("user_id", userId)
            put("target_date", targetDate)
            put("user_reflect", userReflect)
        }

        val body = jsonReq.toString().toRequestBody("application/json; charset=utf-8".toMediaType())

        val req = Request.Builder()
            .url("${BASE_URL}/update_daily_briefing")
            .post(body)
            .build()

        http.newCall(req).execute().use { resp ->
            val respStr = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw RuntimeException("更新简报失败：HTTP ${resp.code}\n$respStr")
            }

            return@withContext respStr
        }
    }


    suspend fun extractEliteIdeas(userId: Int, handoutFilename: String): String = withContext(Dispatchers.IO) {
        val body = okhttp3.FormBody.Builder().add("user_id", userId.toString())
            .add("handout_filename", handoutFilename).build()
        val req = Request.Builder()
            .url("${BASE_URL}/extract_elite_ideas")
            .post(body)
            .build()

        http.newCall(req).execute().use { resp ->
            if (!resp.isSuccessful) {
                val respStr = resp.body?.string().orEmpty()
                throw RuntimeException("Elite Ideas 生成失败：HTTP ${resp.code}\n$respStr")
            }
            resp.header("X-Elite-Filename") ?: throw RuntimeException("服务器未返回 Elite Ideas 文档标识")
        }
    }

    suspend fun getEliteIdeas(userId: Int, eliteFilename: String): String = withContext(Dispatchers.IO) {
        val req = Request.Builder()
            .url("${BASE_URL}/get_elite_ideas?user_id=$userId&filename=$eliteFilename")
            .get()
            .build()

        http.newCall(req).execute().use { resp ->
            val respStr = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw RuntimeException("拉取 Elite Ideas 失败：HTTP ${resp.code}\n$respStr")
            }
            return@withContext respStr
        }
    }
    private fun uploadCreateJob(context: Context, pdfUri: Uri, userId: Int, requestId: String, source: PdfSourceMetadata?): String {
        val body = pdfUploadBody(userId, requestId, source) {
            context.contentResolver.openInputStream(pdfUri) ?: throw java.io.IOException("无法读取PDF：$pdfUri")
        }

        val req = Request.Builder()
            .url("${BASE_URL}/v1/pdf/jobs")
            .post(body)
            .build()

        http.newCall(req).execute().use { resp ->
            val respStr = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw RuntimeException("上传失败：HTTP ${resp.code}\n$respStr")
            }
            val obj = JSONObject(respStr)
            return obj.getString("jobId")
        }
    }

    private suspend fun pollJob(
        jobId: String,
        userId: Int,
        onUpdate: (PdfJobStatus) -> Unit
    ): PdfJobStatus {
        while (true) {
            val req = Request.Builder()
                .url("${BASE_URL}/v1/pdf/jobs/$jobId?user_id=$userId")
                .get()
                .build()

            val st = http.newCall(req).execute().use { resp ->
                val respStr = resp.body?.string().orEmpty()
                if (!resp.isSuccessful) {
                    throw RuntimeException("轮询失败：HTTP ${resp.code}\n$respStr")
                }
                val obj = JSONObject(respStr)
                PdfJobStatus(
                    jobId = obj.getString("jobId"),
                    status = obj.getString("status"),
                    progress = obj.getDouble("progress").toFloat(),
                    error = if (obj.isNull("error")) null else obj.optString("error")
                )
            }

            onUpdate(st)

            if (st.status == "done" || st.status == "error") return st
            delay(450)
        }
    }

    private fun fetchResultJson(jobId: String, userId: Int): String {
        val req = Request.Builder()
            .url("${BASE_URL}/v1/pdf/jobs/$jobId/result?user_id=$userId")
            .get()
            .build()

        http.newCall(req).execute().use { resp ->
            val respStr = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw RuntimeException("取结果失败：HTTP ${resp.code}\n$respStr")
            }
            return respStr
        }
    }

    private fun getFileName(context: Context, uri: Uri): String? {
        return try {
            context.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
                val nameIndex = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                if (cursor.moveToFirst() && nameIndex != -1) cursor.getString(nameIndex) else null
            } ?: uri.path?.substringAfterLast('/')
        } catch (e: Exception) {
            uri.path?.substringAfterLast('/')
        }
    }
}
