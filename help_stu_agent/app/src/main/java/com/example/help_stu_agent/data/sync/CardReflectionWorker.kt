package com.example.help_stu_agent.data.sync

import android.content.Context
import androidx.work.*
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.repo.CardReflectionStorage
import com.example.help_stu_agent.data.repo.CardReflectionTask
import com.example.help_stu_agent.data.repo.KnowledgeCardRepository
import com.example.help_stu_agent.ui.uploadPdf.PdfBackendPipeline
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

internal suspend fun deliverCardReflection(
    storage: CardReflectionStorage, owner: Int, id: String, currentOwner: suspend () -> Int?,
    send: suspend (CardReflectionTask) -> com.example.help_stu_agent.data.net.KnowledgeCardSnapshot,
    accept: suspend (com.example.help_stu_agent.data.net.KnowledgeCardSnapshot, CardReflectionTask) -> Unit
): Boolean {
    val task = storage.read(owner, id) ?: return true
    if (currentOwner() != owner) return false
    val card = send(task)
    require(card.id == task.cardId && card.user_id == task.userId)
    accept(card, task)
    storage.complete(task)
    return true
}

internal object CardReflectionQueue {
    private val locks = Array(32) { Mutex() }
    val updates = MutableSharedFlow<Pair<Int, String>>(extraBufferCapacity = 32)
    suspend fun deliver(context: Context, owner: Int, id: String): Boolean = withContext(Dispatchers.IO) {
        val storage = CardReflectionStorage(context)
        val task = storage.read(owner, id) ?: return@withContext true
        locks[(task.cardId.hashCode() and Int.MAX_VALUE) % locks.size].withLock {
            val delivered = deliverCardReflection(storage, owner, id,
                { UserManager(context.applicationContext).userIdFlow.first() },
                { PdfBackendPipeline.deliverCardReflection(it) },
                { card, accepted -> KnowledgeCardRepository(context).acceptReflection(card, accepted) })
            if (delivered) updates.emit(owner to task.cardId)
            delivered
        }
    }
    fun enqueue(context: Context, task: CardReflectionTask) {
        val request = OneTimeWorkRequestBuilder<CardReflectionWorker>()
            .setInputData(workDataOf("owner" to task.userId, "request_id" to task.requestId))
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS).build()
        WorkManager.getInstance(context.applicationContext).enqueueUniqueWork("card_reflection_${task.userId}_${task.requestId}", ExistingWorkPolicy.KEEP, request)
    }
    suspend fun recover(context: Context, owner: Int) = withContext(Dispatchers.IO) {
        CardReflectionStorage(context).tasks(owner).forEach { enqueue(context, it) }
    }
}

class CardReflectionWorker(context: Context, parameters: WorkerParameters) : CoroutineWorker(context, parameters) {
    override suspend fun doWork(): Result {
        val owner = inputData.getInt("owner", -1)
        val id = inputData.getString("request_id") ?: return Result.failure()
        if (owner <= 0) return Result.failure()
        return try { if (CardReflectionQueue.deliver(applicationContext, owner, id)) Result.success() else Result.retry() }
        catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) { Result.retry() }
    }
}
