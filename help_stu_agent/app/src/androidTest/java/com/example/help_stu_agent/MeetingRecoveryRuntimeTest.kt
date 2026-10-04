package com.example.help_stu_agent

import android.media.MediaExtractor
import android.net.ConnectivityManager
import android.provider.Settings
import android.view.accessibility.AccessibilityNodeInfo
import androidx.activity.compose.setContent
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.WorkInfo
import androidx.work.WorkManager
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.*
import com.example.help_stu_agent.data.repo.MeetingMinutesRepository
import com.example.help_stu_agent.data.storage.sha256
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.meetingMem.*
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import okhttp3.Request
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.io.File
import java.nio.ByteBuffer
import java.util.UUID
import java.util.concurrent.TimeUnit

@RunWith(AndroidJUnit4::class)
class MeetingRecoveryRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val session = UserManager(context)
    private val dao get() = AppDatabase.getInstance(context).meetingMinutesDao()
    private val api get() = PdfRetrofitClient.api
    private val repository get() = MeetingMinutesRepository(dao, context)
    private val marker get() = File(context.filesDir, "native-meeting-marker.json")
    private fun saved() = JsonParser().parse(marker.readText()).asJsonObject
    private fun memoId() = saved().get("id").asString
    private fun original() = File(saved().get("path").asString)
    private fun work() = WorkManager.getInstance(context).getWorkInfoById(UUID.fromString(saved().get("work").asString)).get(5, TimeUnit.SECONDS)!!
    private fun bootCount() = Settings.Global.getInt(context.contentResolver, Settings.Global.BOOT_COUNT)

    private suspend fun login(owner: Int) {
        val auth = Retrofit.Builder().baseUrl(BackendEndpoints.learning).client(AuthenticatedHttp.client)
            .addConverterFactory(GsonConverterFactory.create()).build().create(ApiService::class.java)
        val response = auth.login(AuthRequest("native-$owner@test", "Native-acceptance-only-2026"))
        assertTrue(response.isSuccessful)
        val body = requireNotNull(response.body())
        assertEquals(owner, body.user_id)
        session.saveUserSession(owner, requireNotNull(body.token))
    }
    private suspend fun waitUntil(label: String, condition: suspend () -> Boolean) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(180)
        while (System.nanoTime() < deadline) {
            if (condition()) return
            delay(200)
        }
        fail("Timed out waiting for $label")
    }
    private fun audit(): JsonObject = AuthenticatedHttp.client.newCall(Request.Builder()
        .url(BackendEndpoints.gateway + "native/audit").build()).execute().use {
        assertEquals(200, it.code)
        JsonParser().parse(it.body!!.string()).asJsonObject
    }
    private fun visible(text: String): Boolean {
        fun visit(node: AccessibilityNodeInfo): Boolean {
            if (node.text?.toString()?.contains(text) == true) return true
            for (index in 0 until node.childCount) if (node.getChild(index)?.let(::visit) == true) return true
            return false
        }
        instrumentation.waitForIdleSync()
        return instrumentation.uiAutomation.rootInActiveWindow?.let(::visit) == true
    }
    private suspend fun checkInput() {
        assertTrue(original().isFile)
        assertEquals(saved().get("sha256").asString, original().sha256())
        val task = meetingAudioStorage(context).tasks().single { it.id == memoId() }
        assertEquals(1, task.userId)
        assertEquals("ready", task.state)
        assertNull(dao.getById(memoId()))
    }
    private fun verifyAudio(file: File) {
        val extractor = MediaExtractor()
        try {
            extractor.setDataSource(file.absolutePath)
            assertTrue(extractor.trackCount > 0)
            assertTrue(extractor.getTrackFormat(0).getString("mime")!!.startsWith("audio/"))
            extractor.selectTrack(0)
            assertTrue(extractor.readSampleData(ByteBuffer.allocate(64 * 1024), 0) > 0)
        } finally { extractor.release() }
    }
    private suspend fun verifyRemote(id: String) {
        val summary = api.getMeetingMemos(1).single()
        assertEquals(id, summary.id)
        assertEquals(1, summary.user_id)
        val minutes = api.getMeetingMemo(id, 1)
        val parsed = parseMeetingMinutesMarkdown(minutes.minutes_markdown!!)
        assertEquals(parsed.topic, minutes.topic)
        assertEquals(parsed.summary, minutes.summary)
        assertEquals(parsed.rawText, minutes.raw_text)
        assertEquals(parsed.points, com.google.gson.JsonParser().parse(minutes.points_json).asJsonArray.map { it.asString })
        assertEquals(parsed.todos, com.google.gson.JsonParser().parse(minutes.todos_json).asJsonArray.map { it.asString })
        assertTrue(minutes.minutes_markdown!!.contains("Native supporting detail"))
        assertEquals("Native classroom meeting", minutes.topic)
        assertTrue(minutes.points_json!!.contains("Native saved concept"))
        assertTrue(minutes.todos_json!!.contains("Native saved action"))
        val page = repository.loadHistoryPage()
        assertEquals(listOf(id), page.items.map { it.id })
        File(context.cacheDir, "meeting_minutes").deleteRecursively()
        assertEquals(minutes.minutes_markdown, repository.getById(id)!!.minutesMarkdown)
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { it.setContent { HelpStuAgentTheme { MeetingDetailPage(id, onBack = {}) } } }
            waitUntil("rendered restored meeting") { visible("Native classroom meeting") }
            login(2)
            waitUntil("meeting hidden after account switch") { !visible("Native classroom meeting") }
            assertNull(repository.getById(id))
            assertTrue(api.getMeetingMemos(2).isEmpty())
            val denied = runCatching { api.getMeetingMemo(id, 2) }.exceptionOrNull()
            assertTrue(denied is retrofit2.HttpException && denied.code() == 404)
        }
        login(1)
    }

    @Test fun realRecordingSurvivesDeviceAndServerRestartAndReinstall() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        when (val phase = InstrumentationRegistry.getArguments().getString("meetingPhase")) {
            "login" -> { assertNull(session.userIdFlow.first()); login(1) }
            "offline" -> {
                assertEquals(1, session.userIdFlow.first())
                assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                ActivityScenario.launch(MainActivity::class.java).use {
                    MeetingRecorder.start(context, 1)
                    waitUntil("actual microphone recording") { MeetingRecorder.state.value.isRecording }
                    delay(2200)
                    MeetingRecorder.pause(context)
                    waitUntil("actual recorder pause") { MeetingRecorder.state.value.isPaused }
                    val paused = MeetingRecorder.state.value.seconds
                    delay(1200)
                    assertEquals(paused, MeetingRecorder.state.value.seconds)
                    MeetingRecorder.resume(context)
                    waitUntil("actual recorder resume") { !MeetingRecorder.state.value.isPaused }
                    delay(1200)
                    MeetingRecorder.stop(context)
                    waitUntil("finalized recording queued") { MeetingRecorder.state.value.lastWorkId != null && !MeetingRecorder.state.value.isRecording }
                }
                val task = meetingAudioStorage(context).tasks().single()
                val audio = meetingAudioStorage(context).pendingFile(task.id, task.extension)
                verifyAudio(audio)
                marker.writeText(JsonObject().apply {
                    addProperty("id", task.id); addProperty("path", audio.absolutePath); addProperty("sha256", audio.sha256())
                    addProperty("work", MeetingRecorder.state.value.lastWorkId); addProperty("boot", bootCount())
                }.toString())
                checkInput()
                waitUntil("network-constrained audio task") { work().state == WorkInfo.State.ENQUEUED }
                assertEquals(0, work().runAttemptCount)
            }
            "offline_restarted" -> {
                assertTrue(bootCount() > saved().get("boot").asInt)
                assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                assertEquals(1, session.userIdFlow.first())
                checkInput()
                assertEquals(WorkInfo.State.ENQUEUED, work().state)
                assertEquals(0, work().runAttemptCount)
            }
            "interrupted" -> {
                waitUntil("lost committed transcript response") {
                    audit().get("lost_meeting_receipts").asInt == 1 && work().state == WorkInfo.State.ENQUEUED && work().runAttemptCount > 0
                }
                checkInput()
                assertTrue(api.getMeetingMemos(1).isEmpty())
                assertEquals(listOf(saved().get("sha256").asString), audit().getAsJsonArray("meeting_calls").map { it.asString })
            }
            "online" -> {
                checkInput()
                waitUntil("restarted audio task completed") { work().state == WorkInfo.State.SUCCEEDED }
                assertEquals(memoId(), work().outputData.getString(MeetingTranscribeWorker.KEY_MEMO_ID))
                assertFalse(original().exists())
                assertFalse(meetingAudioStorage(context).hasTask(memoId()))
                assertEquals(1, audit().getAsJsonArray("meeting_calls").size())
                assertEquals(2, audit().get("meeting_requests").asInt)
                assertEquals(2, audit().get("meeting_starts").asInt)
                assertTrue(dao.getById(memoId())!!.serverSynced)
                assertTrue(dao.getById(memoId())!!.minutesMarkdown.isEmpty())
                assertTrue(repository.getById(memoId(), forceRemote = true)!!.minutesMarkdown.contains("Native later edit"))
                verifyRemote(memoId())
            }
            "early_restore", "restore" -> {
                assertNull(session.userIdFlow.first()); assertNull(session.tokenFlow.first())
                assertFalse(marker.exists()); assertTrue(dao.getAll().isEmpty())
                assertTrue(meetingAudioStorage(context).tasks().isEmpty())
                login(1)
                val id = api.getMeetingMemos(1).single().id
                verifyRemote(id)
                assertEquals(1, audit().getAsJsonArray("meeting_calls").size())
                if (phase == "early_restore") {
                    assertEquals(1, audit().get("meeting_requests").asInt)
                    assertEquals(2, audit().get("meeting_starts").asInt)
                }
            }
            else -> fail("Unknown meeting phase $phase")
        }
    }
}
