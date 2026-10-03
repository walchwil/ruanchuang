package com.example.help_stu_agent.ui.treeStructure

import android.content.Context
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.example.help_stu_agent.data.local.UserManager
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

internal data class KnowledgeQuestionUpdate(val owner: Int?, val requestId: String, val display: String)

/** Also called directly by the open page, avoiding a scheduler hop before the model request. */
internal suspend fun deliverKnowledgeQuestion(
    storage: KnowledgeQuestionStorage, owner: Int?, id: String, currentOwner: suspend () -> Int?,
    send: suspend (RagChatRequest) -> KnowledgeQuestionReply
): KnowledgeQuestionReply? {
    val task = storage.read(owner, id) ?: return KnowledgeQuestionReply("")
    if (currentOwner() != owner) return null
    val reply = send(task.request)
    // A late response belongs to its original account even when login changed during HTTP.
    reply.receipt?.let { storage.complete(task, it) }
    return reply
}

internal object KnowledgeQuestionQueue {
    private val client = RagBackendClient()
    val updates = MutableSharedFlow<KnowledgeQuestionUpdate>(extraBufferCapacity = 64)
    // ponytail: bounded stripes avoid an unbounded map of per-request locks; unrelated collisions can wait.
    private val locks = Array(32) { Mutex() }
    suspend fun deliver(context: Context, owner: Int?, id: String): KnowledgeQuestionReply? = withContext(Dispatchers.IO) {
        locks[(id.hashCode() and Int.MAX_VALUE) % locks.size].withLock {
            val reply = deliverKnowledgeQuestion(KnowledgeQuestionStorage(context), owner, id,
                { UserManager(context.applicationContext).userIdFlow.first() }, { client.chatWithRag(it) })
            if (reply != null && reply.displayText.isNotBlank()) updates.emit(KnowledgeQuestionUpdate(owner, id, reply.displayText))
            reply
        }
    }

    suspend fun recover(context: Context, owner: Int?) = withContext(Dispatchers.IO) {
        val storage = KnowledgeQuestionStorage(context)
        if (owner != null) storage.clears(owner).forEach { enqueue(context, owner, it.clearId, clear = true) }
        storage.tasks(owner).forEach { enqueue(context, owner, it.request.requestId!!) }
    }

    suspend fun deliverClear(context: Context, owner: Int, id: String): Boolean = withContext(Dispatchers.IO) {
        locks[(id.hashCode() and Int.MAX_VALUE) % locks.size].withLock {
            val storage = KnowledgeQuestionStorage(context)
            val body = storage.readClear(owner, id) ?: return@withLock true
            if (UserManager(context.applicationContext).userIdFlow.first() != owner) return@withLock false
            storage.applyLocalClear(body)
            if (!client.clearNodeChat(body)) return@withLock false
            storage.finishClear(body)
            true
        }
    }

    fun enqueue(context: Context, owner: Int?, id: String, clear: Boolean = false) {
        val request = OneTimeWorkRequestBuilder<KnowledgeQuestionWorker>()
            .setInputData(workDataOf("owner" to (owner ?: 0), "request_id" to id, "clear" to clear))
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS).build()
        WorkManager.getInstance(context.applicationContext).enqueueUniqueWork("knowledge_question_${if (clear) "clear_" else ""}${owner ?: 0}_$id", ExistingWorkPolicy.KEEP, request)
    }
}

class KnowledgeQuestionWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        val rawOwner = inputData.getInt("owner", -1)
        val id = inputData.getString("request_id") ?: return Result.failure()
        if (rawOwner < 0) return Result.failure()
        val owner = rawOwner.takeIf { it > 0 }
        return try {
            if (inputData.getBoolean("clear", false)) {
                return if (owner != null && KnowledgeQuestionQueue.deliverClear(applicationContext, owner, id)) Result.success() else Result.retry()
            }
            val reply = KnowledgeQuestionQueue.deliver(applicationContext, owner, id)
            if (reply != null && KnowledgeQuestionStorage(applicationContext).read(owner, id) == null) Result.success() else Result.retry()
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) { Result.retry() }
    }
}
