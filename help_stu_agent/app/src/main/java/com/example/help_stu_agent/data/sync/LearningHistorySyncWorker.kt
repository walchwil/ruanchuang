package com.example.help_stu_agent.data.sync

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
import com.example.help_stu_agent.data.repo.KnowledgeCardRepository
import com.example.help_stu_agent.data.repo.KnowledgeTreeRepository
import com.example.help_stu_agent.data.repo.EliteIdeaRepository
import com.example.help_stu_agent.data.repo.SparkyLinkRepository
import com.example.help_stu_agent.data.repo.PhotoRepository
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

/** Retry only known-owner learning records. Never infer ownership from the active login. */
class LearningHistorySyncWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val userId = inputData.getInt(USER_ID, -1)
        if (userId < 0) return@withContext Result.failure()
        if (UserManager(applicationContext).userIdFlow.first() != userId) return@withContext Result.retry()
        var pending = false
        try {
            KnowledgeTreeRepository(applicationContext).syncRemoteSummaries(userId)
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            pending = true
        }
        if (UserManager(applicationContext).userIdFlow.first() != userId) return@withContext Result.retry()
        try {
            KnowledgeCardRepository(applicationContext).syncRemoteSummaries()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            pending = true
        }
        if (UserManager(applicationContext).userIdFlow.first() != userId) return@withContext Result.retry()
        try {
            EliteIdeaRepository(applicationContext).syncRemoteSummaries()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            pending = true
        }
        if (UserManager(applicationContext).userIdFlow.first() != userId) return@withContext Result.retry()
        try {
            SparkyLinkRepository(applicationContext).syncPending()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            pending = true
        }
        if (UserManager(applicationContext).userIdFlow.first() != userId) return@withContext Result.retry()
        try {
            PhotoRepository(applicationContext).syncPending()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            pending = true
        }
        if (pending) Result.retry() else Result.success()
    }

    companion object {
        private const val USER_ID = "user_id"

        fun enqueue(context: Context, userId: Int) {
            val request = OneTimeWorkRequestBuilder<LearningHistorySyncWorker>()
                .setInputData(workDataOf(USER_ID to userId))
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(
                "learning_history_sync_$userId", ExistingWorkPolicy.APPEND_OR_REPLACE, request
            )
        }
    }
}
