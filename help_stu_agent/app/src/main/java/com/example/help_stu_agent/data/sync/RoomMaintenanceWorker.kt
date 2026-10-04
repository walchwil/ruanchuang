package com.example.help_stu_agent.data.sync

import android.content.Context
import android.os.StatFs
import android.util.Log
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.storage.ImportUriPermissions
import com.example.help_stu_agent.ui.treeStructure.KnowledgeQuestionStorage
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.util.concurrent.TimeUnit

/** Reclaim free SQLite pages during device idle; never delete user records to free disk space. */
class RoomMaintenanceWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        try {
            ImportUriPermissions.releaseUnused(applicationContext)
            KnowledgeQuestionStorage(applicationContext).prune()
            val db = AppDatabase.getInstance(applicationContext).openHelper.writableDatabase
            if (db.inTransaction()) return@withContext Result.success()
            fun pragma(name: String): Long = db.query("PRAGMA $name").use { cursor ->
                check(cursor.moveToFirst())
                cursor.getLong(0)
            }
            val pageSize = pragma("page_size")
            val pages = pragma("page_count")
            val freePages = pragma("freelist_count")
            val incremental = pragma("auto_vacuum") == 2L
            val directory = applicationContext.getDatabasePath("help_stu_agent.db").parentFile
                ?: return@withContext Result.success()
            if (!shouldReclaimRoomPages(pageSize, pages, freePages, StatFs(directory.absolutePath).availableBytes, incremental)) {
                return@withContext Result.success()
            }
            // Old databases need one native rebuild before incremental reclamation is possible.
            if (incremental) db.execSQL("PRAGMA incremental_vacuum") else {
                db.execSQL("PRAGMA auto_vacuum=INCREMENTAL")
                db.execSQL("VACUUM")
            }
            db.query("PRAGMA wal_checkpoint(TRUNCATE)").use { it.moveToFirst() }
            Result.success()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (e: Exception) {
            // Busy/low-space/native failures leave SQLite facts intact; try at the next idle maintenance window.
            Log.w("RoomMaintenance", "Space reclamation deferred", e)
            Result.success()
        }
    }

    companion object {
        fun enqueue(context: Context) {
            val request = PeriodicWorkRequestBuilder<RoomMaintenanceWorker>(1, TimeUnit.DAYS)
                .setConstraints(Constraints.Builder().setRequiresDeviceIdle(true)
                    .setRequiresBatteryNotLow(true).setRequiresStorageNotLow(true).build())
                .build()
            WorkManager.getInstance(context).enqueueUniquePeriodicWork("room_space_reclamation", ExistingPeriodicWorkPolicy.KEEP, request)
        }
    }
}

internal fun shouldReclaimRoomPages(pageSize: Long, pages: Long, freePages: Long, availableBytes: Long, incremental: Boolean): Boolean {
    if (pageSize <= 0 || pages <= 0 || freePages !in 0..pages || availableBytes < 0) return false
    val reserve = 8L * 1024 * 1024
    return runCatching {
        val freeBytes = Math.multiplyExact(pageSize, freePages)
        val required = if (incremental) reserve else Math.addExact(Math.multiplyExact(Math.multiplyExact(pageSize, pages), 2), reserve)
        freeBytes >= reserve && freePages >= pages / 4 + (if (pages % 4 == 0L) 0 else 1) && availableBytes >= required
    }.getOrDefault(false)
}
