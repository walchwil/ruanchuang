package com.example.help_stu_agent.data.sync

import android.content.Context
import android.util.Log
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequest
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.WorkQuery
import java.util.concurrent.Executors
import java.util.concurrent.Future

private val syncEnqueues = Executors.newSingleThreadExecutor()

/** Full history scans share a queued pass. A running pass still needs one successor for late writes. */
internal fun enqueueHistorySync(context: Context, name: String, request: OneTimeWorkRequest): Future<*> {
    val manager = WorkManager.getInstance(context.applicationContext)
    // Serialize check/append across repository instances; never wait for WorkManager on the UI thread.
    return syncEnqueues.submit {
        try {
            val waiting = WorkQuery.Builder.fromUniqueWorkNames(listOf(name))
                .addStates(listOf(WorkInfo.State.ENQUEUED, WorkInfo.State.BLOCKED)).build()
            if (manager.getWorkInfos(waiting).get().isEmpty()) {
                manager.enqueueUniqueWork(name, ExistingWorkPolicy.APPEND_OR_REPLACE, request).result.get()
            }
        } catch (error: Exception) {
            // Business records already exist in Room/files; startup/login schedules their recovery again.
            Log.w("HistorySyncQueue", "Sync scheduling deferred for $name", error)
            throw error
        }
    }
}
