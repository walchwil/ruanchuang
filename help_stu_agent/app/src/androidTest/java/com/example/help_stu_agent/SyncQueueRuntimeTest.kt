package com.example.help_stu_agent

import android.net.ConnectivityManager
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.NetworkType
import androidx.work.WorkInfo
import androidx.work.WorkManager
import androidx.work.Constraints
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.workDataOf
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.MeetingMinutesEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.repo.MeetingMinutesRepository
import com.example.help_stu_agent.data.sync.enqueueHistorySync
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.sync.Mutex
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.example.help_stu_agent.data.sync.MeetingMemoSyncWorker
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.TimeUnit
import java.util.concurrent.Executors
import java.util.UUID

@RunWith(AndroidJUnit4::class)
class SyncQueueRuntimeTest {
    private val context = InstrumentationRegistry.getInstrumentation().targetContext
    private val manager get() = WorkManager.getInstance(context)
    private fun works(name: String) = manager.getWorkInfosForUniqueWork(name).get(30, TimeUnit.SECONDS)
    private fun waitForEnqueues(name: String, owner: Int, learning: Boolean = false) {
        val request = if (learning) OneTimeWorkRequestBuilder<LearningHistorySyncWorker>()
            else OneTimeWorkRequestBuilder<MeetingMemoSyncWorker>()
        enqueueHistorySync(context, name, request.setInputData(workDataOf("user_id" to owner))
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()).build())
            .get(30, TimeUnit.SECONDS)
    }

    @Test fun offlineRepeatedSavesKeepOneSyncPassPerAccountAndModule() {
        assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
        val owners = listOf(777777, 777778)
        val names = owners.flatMap { listOf("learning_history_sync_$it", "meeting_memo_sync_$it") }
        val producers = Executors.newFixedThreadPool(4)
        try {
            producers.invokeAll((1..4).map {
                java.util.concurrent.Callable {
                    repeat(25) { owners.forEach { owner ->
                        LearningHistorySyncWorker.enqueue(context, owner)
                        MeetingMemoSyncWorker.enqueue(context, owner)
                    } }
                }
            }).forEach { it.get(30, TimeUnit.SECONDS) }
            owners.forEach { owner ->
                waitForEnqueues("learning_history_sync_$owner", owner, learning = true)
                waitForEnqueues("meeting_memo_sync_$owner", owner)
            }
            names.forEach { name ->
                val pending = works(name).filterNot { it.state.isFinished }
                assertEquals("Repeated save signals grew $name instead of sharing one full sync pass", 1, pending.size)
                assertEquals(WorkInfo.State.ENQUEUED, pending.single().state)
                assertEquals(NetworkType.CONNECTED, pending.single().constraints.requiredNetworkType)
                assertEquals(0, pending.single().runAttemptCount)
            }
            // A terminal/cancelled predecessor must not leave new signals blocked forever.
            val name = names.last()
            manager.cancelUniqueWork(name).result.get(30, TimeUnit.SECONDS)
            waitForEnqueues(name, owners.last())
            assertEquals(1, works(name).count { !it.state.isFinished })
            assertEquals(WorkInfo.State.ENQUEUED, works(name).last { !it.state.isFinished }.state)
        } finally {
            producers.shutdownNow()
            names.forEach { manager.cancelUniqueWork(it).result.get(30, TimeUnit.SECONDS) }
        }
    }

    @Test fun runningSyncKeepsOneSuccessorForLateWritesWithoutCancellingCurrentPass() = runBlocking {
        assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
        val owner = 777779
        val name = "meeting_memo_sync_$owner"
        val session = UserManager(context)
        val previousOwner = session.userIdFlow.first()
        val previousToken = session.tokenFlow.first()
        val dao = AppDatabase.getInstance(context).meetingMinutesDao()
        val memo = MeetingMinutesEntity(id = "queue-original-${UUID.randomUUID()}", userId = owner,
            rawText = "late durable original", summary = "pending", pointsJson = "[]", todosJson = "[]",
            audioFileName = "audio.m4a", audioFileSize = 0, audioLocalPath = null)
        // Hold the real repository lock so a real CoroutineWorker remains RUNNING, without network calls.
        val field = MeetingMinutesRepository::class.java.getDeclaredField("syncMutex").apply { isAccessible = true }
        val mutex = field.get(null) as Mutex
        mutex.lock()
        try {
            session.saveUserSession(owner, "isolated-offline-scheduler-test")
            val running = OneTimeWorkRequestBuilder<MeetingMemoSyncWorker>()
                .setInputData(workDataOf("user_id" to owner)).build() // Native fixture deliberately omits network constraints.
            enqueueHistorySync(context, name, running).get(30, TimeUnit.SECONDS)
            val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(30)
            while (manager.getWorkInfoById(running.id).get(5, TimeUnit.SECONDS)?.state != WorkInfo.State.RUNNING) {
                check(System.nanoTime() < deadline) { "Actual sync worker did not enter RUNNING" }
                delay(100)
            }
            dao.insert(memo)
            repeat(100) { MeetingMemoSyncWorker.enqueue(context, owner) }
            waitForEnqueues(name, owner)
            val pending = works(name).filterNot { it.state.isFinished }
            assertEquals(2, pending.size)
            assertEquals(WorkInfo.State.RUNNING, pending.single { it.id == running.id }.state)
            assertEquals(WorkInfo.State.BLOCKED, pending.single { it.id != running.id }.state)
            assertEquals(NetworkType.CONNECTED, pending.single { it.id != running.id }.constraints.requiredNetworkType)
            assertEquals(memo, dao.getById(memo.id))
        } finally {
            manager.cancelUniqueWork(name).result.get(30, TimeUnit.SECONDS)
            if (previousOwner == null || previousToken == null) session.clearUserSession()
            else session.saveUserSession(previousOwner, previousToken)
            mutex.unlock()
            dao.deleteById(memo.id)
        }
    }
}
