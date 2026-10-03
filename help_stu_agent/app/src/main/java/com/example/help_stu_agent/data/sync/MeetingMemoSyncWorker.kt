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
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.repo.MeetingMinutesRepository
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

/** Durable retry of memo uploads/deletes; runs only when the device has a network. */
class MeetingMemoSyncWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val userId = inputData.getInt(USER_ID, -1)
        if (userId < 0) return@withContext Result.failure()
        try {
            // 不把前一账号的待同步操作当成当前账号发出。
            if (UserManager(applicationContext).userIdFlow.first() != userId) return@withContext Result.retry()
            val dao = AppDatabase.getInstance(applicationContext).meetingMinutesDao()
            MeetingMinutesRepository(dao, applicationContext).syncRemote(userId)
            Result.success()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            Result.retry()
        }
    }

    companion object {
        private const val USER_ID = "user_id"

        fun enqueue(context: Context, userId: Int) {
            val request = OneTimeWorkRequestBuilder<MeetingMemoSyncWorker>()
                .setInputData(workDataOf(USER_ID to userId))
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context).enqueueUniqueWork(
                "meeting_memo_sync_$userId", ExistingWorkPolicy.APPEND_OR_REPLACE, request
            )
        }
    }
}
