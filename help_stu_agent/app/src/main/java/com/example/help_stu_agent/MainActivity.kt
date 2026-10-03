package com.example.help_stu_agent

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface

import androidx.compose.ui.Modifier
import androidx.navigation.compose.rememberNavController
import androidx.lifecycle.lifecycleScope
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.sync.LearningHistorySyncWorker
import com.example.help_stu_agent.data.sync.MeetingMemoSyncWorker
import com.example.help_stu_agent.data.sync.RoomMaintenanceWorker
import com.example.help_stu_agent.ui.meetingMem.recoverMeetingAudioJobs
import com.example.help_stu_agent.ui.uploadPdf.PdfWorkQueue
import com.example.help_stu_agent.ui.treeStructure.KnowledgeQuestionQueue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.launch
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        runCatching { RoomMaintenanceWorker.enqueue(applicationContext) }
            .onFailure { android.util.Log.w("RoomMaintenance", "Unable to schedule space reclamation", it) }
        lifecycleScope.launch {
            UserManager(applicationContext).userIdFlow.distinctUntilChanged().collect { userId ->
                try {
                    KnowledgeQuestionQueue.recover(applicationContext, userId)
                } catch (cancelled: CancellationException) { throw cancelled }
                catch (error: Exception) { android.util.Log.w("QuestionSync", "Question recovery deferred", error) }
                if (userId != null) {
                    try {
                        com.example.help_stu_agent.data.sync.CardReflectionQueue.recover(applicationContext, userId)
                    } catch (cancelled: CancellationException) { throw cancelled }
                    catch (error: Exception) { android.util.Log.w("ReflectionSync", "Reflection recovery deferred", error) }
                    // Re-arm durable work after login/restart, including interruption between Room save and enqueue.
                    runCatching {
                        LearningHistorySyncWorker.enqueue(applicationContext, userId)
                        MeetingMemoSyncWorker.enqueue(applicationContext, userId)
                    }.onFailure { android.util.Log.w("HistorySync", "Unable to schedule pending history sync", it) }
                    try {
                        PdfWorkQueue.recover(applicationContext, userId)
                    } catch (cancelled: CancellationException) { throw cancelled }
                    catch (error: Exception) { android.util.Log.w("HistorySync", "PDF recovery deferred", error) }
                    try {
                        recoverMeetingAudioJobs(applicationContext, userId)
                    } catch (cancelled: CancellationException) {
                        throw cancelled
                    } catch (e: Exception) {
                        android.util.Log.w("HistorySync", "Audio recovery deferred", e)
                    }
                }
            }
        }
        setContent {
            HelpStuAgentTheme {
                Surface(
                    modifier = Modifier.fillMaxSize(),
                    color = MaterialTheme.colorScheme.background
                ) {
                    val navController = rememberNavController()
                    AppNavGraph(navController = navController)
                }
            }
        }
    }
}
