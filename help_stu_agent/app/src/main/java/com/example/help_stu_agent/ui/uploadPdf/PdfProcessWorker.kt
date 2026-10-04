package com.example.help_stu_agent.ui.uploadPdf

import android.content.Context
import android.net.Uri
import androidx.core.net.toUri
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.storage.ImportUriPermissions
import com.example.help_stu_agent.data.net.PdfRetrofitClient
import com.example.help_stu_agent.data.net.SourceDocumentCreateRequest
import com.example.help_stu_agent.data.net.SourceDocumentUpdateRequest
import com.example.help_stu_agent.data.repo.EliteIdeaRepository
import com.example.help_stu_agent.data.repo.KnowledgeCardRepository
import com.example.help_stu_agent.data.repo.KnowledgeTreeRepository
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.time.LocalDate
import kotlin.math.max

internal data class PdfTaskActions(
    val currentUser: suspend () -> Int?,
    val openSource: (String) -> InputStream?,
    val createSource: suspend (PdfTask) -> Int,
    val generateTree: suspend (PdfTask, File) -> String,
    val saveTree: suspend (PdfTask, String) -> String,
    val generateHandout: suspend (PdfTask, File) -> String,
    val generateElite: suspend (PdfTask, String) -> String,
    val generateBrief: suspend (PdfTask, String) -> String,
    val saveElite: suspend (PdfTask, String) -> Unit,
    val saveCard: suspend (PdfTask, String) -> String,
    val finishSource: suspend (PdfTask) -> Unit,
    val inputReady: suspend (PdfTask) -> Unit = {}
)

/** Every completed step is committed before the next external call. */
internal suspend fun resumePdfTask(storage: PdfTaskStorage, requestId: String, owner: Int, actions: PdfTaskActions): PdfTask {
    var task = storage.requireTask(requestId, owner)
    suspend fun checkAccount() {
        if (actions.currentUser() != owner) throw IOException("等待原账号登录后继续处理")
        if (storage.requireTask(requestId, owner).state == "cancelled") throw CancellationException("PDF task cancelled")
    }
    checkAccount()
    if (task.state == "completed") { storage.releaseTerminalInput(task); actions.inputReady(task); return task }
    val prepared = storage.ensureInput(requestId, owner, actions.openSource)
    task = prepared.first
    val input = prepared.second
    actions.inputReady(task)
    if (task.sourceDocId == null) {
        checkAccount()
        val sourceId = actions.createSource(task)
        task = storage.update(requestId, owner) { it.copy(sourceDocId = sourceId) }
    }
    if (task.treeId == null) {
        checkAccount()
        val tree = actions.generateTree(task, input)
        // Save a late response to the original account even if login changed during generation.
        val treeId = actions.saveTree(task, tree)
        task = storage.update(requestId, owner) { it.copy(treeId = treeId) }
    }
    if (task.handoutFilename == null) {
        checkAccount()
        val filename = actions.generateHandout(task, input)
        task = storage.update(requestId, owner) { it.copy(handoutFilename = filename) }
    }
    if (task.eliteFilename == null) {
        checkAccount()
        val filename = actions.generateElite(task, requireNotNull(task.handoutFilename))
        task = storage.update(requestId, owner) { it.copy(eliteFilename = filename) }
    }
    val brief = if (task.cardId == null) {
        checkAccount()
        storage.readBrief(requestId, owner) ?: storage.saveBrief(requestId, owner,
            actions.generateBrief(task, requireNotNull(task.handoutFilename)))
    } else null
    if (!task.eliteSaved) {
        checkAccount()
        actions.saveElite(task, requireNotNull(task.eliteFilename))
        task = storage.update(requestId, owner) { it.copy(eliteSaved = true) }
    }
    if (task.cardId == null) {
        checkAccount()
        val cardId = actions.saveCard(task, requireNotNull(brief))
        task = storage.update(requestId, owner) { it.copy(cardId = cardId) }
    }
    checkAccount()
    actions.finishSource(task)
    return storage.complete(requestId, owner)
}

class PdfProcessWorker(appContext: Context, params: WorkerParameters) : CoroutineWorker(appContext, params) {
    override suspend fun doWork(): Result = withPdfAttempt { runAttempt() }

    private suspend fun runAttempt(): Result = withContext(Dispatchers.IO) {
        val uriStr = inputData.getString(KEY_URI) ?: return@withContext Result.failure()
        val displayName = inputData.getString(KEY_NAME) ?: "PDF"
        val requestId = inputData.getString(KEY_REQUEST_ID) ?: id.toString()
        val owner = inputData.getInt(KEY_USER_ID, 0)
        var progress = 0f
        fun push(stage: String, p: Float, text: String) {
            progress = max(progress, p.coerceIn(0f, 1f))
            setProgressAsync(workDataOf(KEY_STAGE to stage, KEY_PROGRESS to progress, KEY_STATUS to text,
                KEY_NAME to displayName, KEY_URI to uriStr))
        }
        if (owner <= 0) {
            push("Error", 0f, "原任务缺少账号归属，保留任务等待核实")
            return@withContext Result.retry()
        }
        val userManager = UserManager(applicationContext)
        if (userManager.userIdFlow.first() != owner) {
            push("Waiting", 0f, "等待原账号登录后继续处理")
            return@withContext Result.retry()
        }
        val storage = PdfTaskStorage(applicationContext)
        try {
            if (!inputData.getBoolean(KEY_DURABLE_TASK, false)) {
                // Older owned WorkManager requests can be migrated using their recorded original account.
                ImportUriPermissions.reserve(applicationContext, listOf(uriStr)) {
                    val existing = storage.read(requestId)
                    if (existing == null) storage.reserve(listOf(PdfTask(requestId, owner, uriStr, displayName, LocalDate.now().toString())))
                    else require(existing.userId == owner && existing.sourceUri == uriStr && existing.displayName == displayName)
                }
            }
            val treeRepo = KnowledgeTreeRepository(applicationContext)
            val cardRepo = KnowledgeCardRepository(applicationContext)
            val result = resumePdfTask(storage, requestId, owner, PdfTaskActions(
                currentUser = { userManager.userIdFlow.first() },
                inputReady = { ImportUriPermissions.releaseUnused(applicationContext, listOf(it.sourceUri)) },
                openSource = { applicationContext.contentResolver.openInputStream(it.toUri()) },
                createSource = { task ->
                    push("Init", 0.05f, "正在同步文档信息至云端...")
                    val response = PdfRetrofitClient.api.createSourceDocument(SourceDocumentCreateRequest(
                        task.userId, task.displayName, task.sourceUri, task.uploadDate, "Pending", task.requestId))
                    if (response.user_id != task.userId || response.id <= 0) throw IOException("服务器未确认原文档归属")
                    response.id
                },
                generateTree = { task, file -> PdfBackendPipeline.runPipeline(applicationContext, Uri.fromFile(file),
                    task.userId, task.requestId, task.displayName, task.sourceUri, task.uploadDate) {
                    push(it.stage.name, 0.05f + it.progress01 * 0.4f, "[树] ${it.statusText}")
                } },
                saveTree = { task, json ->
                    if (json.isBlank()) throw IOException("知识树结果为空")
                    val treeId = treeRepo.saveAndSyncNewTree(task.userId, task.sourceDocId, task.requestId,
                        task.displayName, task.sourceUri, null, json)
                    if (userManager.userIdFlow.first() == task.userId) PdfTreeCache.publish(json, treeId, task.userId)
                    treeId
                },
                generateHandout = { task, file -> PdfBackendPipeline.runCardPipeline(applicationContext,
                    Uri.fromFile(file), task.userId, task.requestId,
                    PdfSourceMetadata(task.displayName, task.sourceUri, task.uploadDate)) {
                    push(it.stage.name, 0.45f + it.progress01 * 0.2f, "[卡] ${it.statusText}")
                } },
                generateElite = { task, filename ->
                    push("Elite", 0.7f, "正在提取高价值核心思想...")
                    PdfBackendPipeline.extractEliteIdeas(task.userId, filename)
                },
                generateBrief = { task, filename ->
                    push("Briefing", 0.75f, "正在生成今日专属简报...")
                    PdfBackendPipeline.generateDailyBriefing(task.userId, filename, task.requestId)
                },
                saveElite = { task, filename ->
                    push("EliteFetch", 0.90f, "同步核心思想库...")
                    val json = PdfBackendPipeline.getEliteIdeas(task.userId, filename)
                    if (json.isBlank() || json.trim() == "[]") throw IOException("Elite Ideas 结果尚未就绪")
                    EliteIdeaRepository(applicationContext).saveFromBackendJson(json, task.userId, filename, PdfBackendPipeline.BASE_URL)
                },
                saveCard = { task, json -> cardRepo.saveNewCard(json, task.displayName, task.sourceUri,
                    task.userId, "${task.requestId}_card") },
                finishSource = { task -> PdfRetrofitClient.api.updateSourceDocumentStatus(requireNotNull(task.sourceDocId),
                    SourceDocumentUpdateRequest("Done"), task.userId); Unit }
            ))
            var visibleTreeId = result.treeId
            if (userManager.userIdFlow.first() == owner) {
                try {
                    if (visibleTreeId != null && !visibleTreeId.startsWith("server_"))
                        visibleTreeId = treeRepo.resolveRequestTreeId(requestId, owner)
                    val json = visibleTreeId?.let { treeRepo.loadJsonById(it) }
                    if (!json.isNullOrBlank() && userManager.userIdFlow.first() == owner) PdfTreeCache.publish(json, visibleTreeId, owner)
                } catch (cancelled: CancellationException) { throw cancelled }
                catch (error: Exception) { android.util.Log.w("PdfProcessWorker", "Tree preview restoration deferred", error) }
            }
            push("Done", 1f, "完成：已保存到本地与云端")
            Result.success(workDataOf(KEY_TREE_ID to visibleTreeId, KEY_CARD_ID to result.cardId,
                OUT_NAME to result.displayName, OUT_URI to result.sourceUri))
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (error: Exception) {
            android.util.Log.w("PdfProcessWorker", "PDF task retained for retry", error)
            push("Error", 0f, "失败：${error.message ?: "未知错误"}")
            // Only this independent task backs off; the attempt lock releases so other tasks can continue.
            Result.retry()
        }
    }
    companion object {
        const val KEY_URI = "uri"
        const val KEY_NAME = "name"
        const val KEY_USER_ID = "userId"
        const val KEY_REQUEST_ID = "requestId"
        const val KEY_DURABLE_TASK = "durableTask"
        const val KEY_STAGE = "stage"
        const val KEY_PROGRESS = "progress"
        const val KEY_STATUS = "status"
        const val KEY_TREE_ID = "treeId"
        const val KEY_CARD_ID = "cardId"
        const val OUT_NAME = "out_name"
        const val OUT_URI = "out_uri"
    }
}

// WorkManager retries are independent, while each attempt remains serial in this app process.
// ponytail: a single process lock; use per-account locks if concurrent account execution becomes necessary.
private val pdfAttemptMutex = Mutex()
internal suspend fun <T> withPdfAttempt(block: suspend () -> T): T = pdfAttemptMutex.withLock { block() }
