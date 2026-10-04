package com.example.help_stu_agent.ui.uploadPdf

import android.content.Context
import com.example.help_stu_agent.data.storage.ImportUriPermissions
import androidx.work.ExistingWorkPolicy
import androidx.work.Constraints
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequest
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkInfo
import androidx.work.workDataOf
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.time.LocalDate
import java.util.UUID

object PdfWorkQueue {
    const val TAG = "pdf_queue"
    fun accountTag(userId: Int) = "${TAG}_user_$userId"
    internal fun taskTag(requestId: String) = "${TAG}_task_$requestId"
    internal const val INDEPENDENT_TAG = "pdf_independent_task"
    internal fun workName(owner: Int, identity: String) = "pdf_pipeline_task_user_${owner}_$identity"
    internal fun hasIndependentActiveWork(infos: List<WorkInfo>) = infos.any { !it.state.isFinished && INDEPENDENT_TAG in it.tags }
    internal fun visibleWork(infos: List<WorkInfo>): List<WorkInfo> = infos.groupBy { work ->
        work.tags.firstOrNull { it.startsWith("${TAG}_task_") } ?: work.id.toString()
    }.values.map { versions ->
        val independent = versions.filter { INDEPENDENT_TAG in it.tags }
        independent.firstOrNull { !it.state.isFinished } ?: independent.firstOrNull { it.state == WorkInfo.State.SUCCEEDED }
            ?: independent.firstOrNull() ?: versions.first()
    }
    private val schedulingMutex = Mutex()

    internal fun request(task: PdfTask, workId: UUID = UUID.randomUUID()): OneTimeWorkRequest {
        require(task.userId > 0)
        return OneTimeWorkRequestBuilder<PdfProcessWorker>().setId(workId)
            .setInputData(workDataOf(PdfProcessWorker.KEY_URI to task.sourceUri,
                PdfProcessWorker.KEY_NAME to task.displayName, PdfProcessWorker.KEY_USER_ID to task.userId,
                PdfProcessWorker.KEY_REQUEST_ID to task.requestId, PdfProcessWorker.KEY_DURABLE_TASK to true))
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
            .addTag(TAG).addTag(accountTag(task.userId)).addTag(taskTag(task.requestId)).addTag(INDEPENDENT_TAG).build()
    }

    /** Persist the entire submitted selection before copying inputs or enqueueing any network work. */
    suspend fun enqueueBatch(context: Context, items: List<Pair<String, String>>, userId: Int,
        submissionId: String = UUID.randomUUID().toString()): List<UUID> =
        withContext(NonCancellable + Dispatchers.IO) { schedulingMutex.withLock {
            if (items.isEmpty()) return@withLock emptyList()
            require(userId > 0)
            recoverLocked(context, userId) // Retire prior completed receipts even during a long-lived app session.
            val storage = PdfTaskStorage(context)
            val date = LocalDate.now().toString()
            val tasks = ImportUriPermissions.reserve(context, items.map { it.first }) {
                storage.reserveBatch(submissionId, userId, items, date)
            }
            tasks.forEach { task ->
                try { storage.ensureInput(task.requestId, userId) { context.contentResolver.openInputStream(android.net.Uri.parse(it)) } }
                catch (error: Exception) { android.util.Log.w("PdfWorkQueue", "PDF intent retained; copy will retry", error) }
            }
            ImportUriPermissions.releaseUnused(context, tasks.map { it.sourceUri })
            enqueue(context, tasks.map { request(it) })
            tasks.map { UUID.fromString(it.requestId) } // Accepted task IDs remain stable across scheduler retries.
        } }

    /** Re-arm interrupted submissions and retries using the original request identity, never the new Work UUID. */
    internal suspend fun recover(context: Context, userId: Int) = withContext(Dispatchers.IO) { schedulingMutex.withLock {
        recoverLocked(context, userId)
    } }

    private suspend fun recoverLocked(context: Context, userId: Int) {
        val storage = PdfTaskStorage(context)
        val manager = WorkManager.getInstance(context)
        val additions = mutableListOf<OneTimeWorkRequest>()
        val tasks = storage.tasks().filter { it.userId == userId }
        ImportUriPermissions.releaseUnused(context, tasks.map { it.sourceUri })
        tasks.forEach { task ->
            try {
                val originalWorkId = runCatching { UUID.fromString(task.requestId) }.getOrNull()
                val originalWork = originalWorkId?.let { manager.getWorkInfoById(it).get() }
                val infos = (manager.getWorkInfosByTag(taskTag(task.requestId)).get() + listOfNotNull(originalWork)).distinctBy { it.id }
                val active = infos.any { !it.state.isFinished }
                val independentActive = hasIndependentActiveWork(infos)
                when {
                    task.state == "cancelled" -> {
                        manager.cancelAllWorkByTag(taskTag(task.requestId)).result.get()
                        storage.forgetTerminal(task)
                    }
                    task.state == "completed" -> {
                        storage.releaseTerminalInput(task)
                        if (!active && infos.any { it.state.isFinished }) storage.forgetTerminal(task)
                        else if (!independentActive && infos.none { it.state == WorkInfo.State.SUCCEEDED }) additions.add(request(task))
                    }
                    independentActive -> Unit
                    // Legacy dependent work may stay blocked. Its independent replacement resumes the same checkpoint.
                    // Scheduler cancellation alone cannot authorize deletion of accepted input; Clear All persists that intent.
                    else -> additions.add(request(task))
                }
            } catch (error: Exception) { android.util.Log.w("PdfWorkQueue", "PDF recovery deferred; original retained", error) }
        }
        if (additions.isNotEmpty()) enqueue(context, additions)
        ImportUriPermissions.releaseUnused(context)
    }

    /** Clear All retains generated history, cancels this account's queue and releases only its copied pending inputs. */
    suspend fun cancelForAccount(context: Context, userId: Int) = withContext(NonCancellable + Dispatchers.IO) { schedulingMutex.withLock {
        val storage = PdfTaskStorage(context)
        val tasks = storage.tasks().filter { it.userId == userId }
        tasks.forEach { if (it.state != "completed") storage.cancel(it.requestId, userId) }
        val manager = WorkManager.getInstance(context)
        manager.cancelAllWorkByTag(accountTag(userId)).result.get()
        tasks.forEach { task ->
            runCatching { UUID.fromString(task.requestId) }.getOrNull()?.let { manager.cancelWorkById(it).result.get() }
        }
        tasks.forEach { task ->
            try { storage.forgetTerminal(storage.requireTask(task.requestId, userId)) }
            catch (error: Exception) { android.util.Log.w("PdfWorkQueue", "PDF cancelled input cleanup deferred", error) }
        }
        manager.pruneWork().result.get()
        ImportUriPermissions.releaseUnused(context, tasks.map { it.sourceUri })
    } }

    private fun enqueue(context: Context, requests: List<OneTimeWorkRequest>) {
        val manager = WorkManager.getInstance(context)
        requests.forEach { work ->
            val owner = work.workSpec.input.getInt(PdfProcessWorker.KEY_USER_ID, 0)
            val identity = requireNotNull(work.workSpec.input.getString(PdfProcessWorker.KEY_REQUEST_ID))
            manager.enqueueUniqueWork(workName(owner, identity), ExistingWorkPolicy.KEEP, work).result.get()
        }
    }
}
