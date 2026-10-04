package com.example.help_stu_agent

import android.graphics.Bitmap
import android.graphics.Color
import android.net.ConnectivityManager
import android.net.Uri
import android.provider.Settings
import android.view.accessibility.AccessibilityNodeInfo
import androidx.activity.compose.setContent
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.WorkInfo
import androidx.work.WorkManager
import coil.imageLoader
import coil.request.CachePolicy
import coil.request.ImageRequest
import coil.request.SuccessResult
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.*
import com.example.help_stu_agent.data.repo.PhotoInput
import com.example.help_stu_agent.data.repo.PhotoRepository
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.sparkyLink.SparkyLinkPage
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
import java.io.IOException
import java.time.Instant
import java.time.YearMonth
import java.time.ZoneOffset
import java.util.UUID
import java.util.concurrent.TimeUnit

/** Actual Room, private PNG, constrained WorkManager, device/server restarts and APK reinstall. */
@RunWith(AndroidJUnit4::class)
class PhotoRecoveryRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val session = UserManager(context)
    private val dao get() = AppDatabase.getInstance(context).photoLogDao()
    private val photos get() = PhotoRepository(context)
    private val api get() = PdfRetrofitClient.api
    private val marker get() = File(context.filesDir, "native-photo-marker.json")
    private val id = "native-offline-photo"
    private val original get() = File(context.filesDir, "photo_pending/$id.image")
    private fun saved() = JsonParser().parse(marker.readText()).asJsonObject
    private fun bootCount() = Settings.Global.getInt(context.contentResolver, Settings.Global.BOOT_COUNT)
    private fun work() = WorkManager.getInstance(context).getWorkInfoById(UUID.fromString(saved().get("work").asString)).get(5, TimeUnit.SECONDS)!!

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
        assertTrue("Photo audit HTTP ${it.code}", it.isSuccessful)
        JsonParser().parse(it.body!!.string()).asJsonObject
    }

    private fun checkInput() = runBlocking {
        val row = requireNotNull(dao.getByStableId(id))
        assertEquals(1, row.userId)
        assertFalse(row.serverSynced)
        assertTrue(original.isFile)
        assertEquals(saved().get("sha256").asString, PhotoRepository.digest(original))
        assertEquals(row.sha256, PhotoRepository.digest(original))
        assertEquals(row.byteSize, original.length())
        assertFalse(File(context.cacheDir, "native-selected.png").exists())
    }

    private fun onText(text: String, action: Int? = null): Boolean {
        fun visit(node: AccessibilityNodeInfo): Boolean {
            if (node.text?.toString()?.contains(text) == true) {
                if (action == null) return true
                var target: AccessibilityNodeInfo? = node
                while (target != null) {
                    if (target.performAction(action)) return true
                    target = target.parent
                }
            }
            for (index in 0 until node.childCount) if (node.getChild(index)?.let(::visit) == true) return true
            return false
        }
        instrumentation.waitForIdleSync()
        return instrumentation.uiAutomation.rootInActiveWindow?.let(::visit) == true
    }

    private suspend fun verifyRemote(render: Boolean) {
        val remote = api.getPhotos(1).single()
        assertEquals(id, remote.id)
        assertEquals("native-selected.png", remote.file_name)
        assertTrue(remote.analyzed)
        assertEquals(listOf(remote.sha256), audit().getAsJsonArray("photo_calls").map { it.asString })
        val date = Instant.ofEpochMilli(parseServerTimestamp(remote.created_at)).atZone(ZoneOffset.UTC).toLocalDate()
        assertEquals(setOf(date), photos.loadCalendarDates(YearMonth.from(date)))
        val row = photos.loadDate(date).single()
        assertEquals(remote.sha256, row.sha256)
        // Use the authenticated SQL API, bypassing both repository and Coil caches.
        AuthenticatedHttp.client.newCall(Request.Builder().url(BackendEndpoints.learning + remote.image_url.trimStart('/')).build()).execute().use {
            assertEquals(200, it.code)
            val file = File(context.cacheDir, "native-decoded-original")
            try {
                file.writeBytes(it.body!!.bytes())
                assertEquals(remote.sha256, PhotoRepository.digest(file))
            } finally { file.delete() }
        }
        val decoded = context.imageLoader.execute(ImageRequest.Builder(context).data(BackendEndpoints.learning + remote.image_url.trimStart('/'))
            .memoryCachePolicy(CachePolicy.DISABLED).diskCachePolicy(CachePolicy.DISABLED).build())
        assertTrue("Actual SQL photo failed to decode", decoded is SuccessResult)
        assertEquals(4, (decoded as SuccessResult).drawable.intrinsicWidth)
        AuthenticatedHttp.client.newCall(Request.Builder().url(BackendEndpoints.learning + "api/v1/photos/$id/analysis?user_id=1").build()).execute().use {
            assertEquals(200, it.code)
            val result = JsonParser().parse(it.body!!.string()).asJsonObject
            assertEquals("Native stored photo insight", result.getAsJsonObject("analysis").getAsJsonObject("data").get("knowledge").asString)
        }
        if (render) ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { it.setContent { HelpStuAgentTheme { SparkyLinkPage(onBack = {}) } } }
            waitUntil("actual Sparky photo calendar entry") { onText("Image Context", AccessibilityNodeInfo.ACTION_CLICK) }
            waitUntil("actual photo date selector") { onText("选择照片日期") }
            waitUntil("restored date with actual long-press action") { onText(date.dayOfMonth.toString(), AccessibilityNodeInfo.ACTION_LONG_CLICK) }
            waitUntil("actual restored photo preview") { onText("记忆碎片") && onText("点击图片可查看大图") && !onText("当天未上传照片") }
            login(2)
            waitUntil("preview hidden on account change") { !onText("记忆碎片") && !onText("选择照片日期") }
            assertTrue(photos.loadDate(date).isEmpty())
            assertTrue(photos.loadCalendarDates(YearMonth.from(date)).isEmpty())
            AuthenticatedHttp.client.newCall(Request.Builder().url(BackendEndpoints.learning + "api/v1/photos/$id/image?user_id=2").build()).execute().use { assertEquals(404, it.code) }
            AuthenticatedHttp.client.newCall(Request.Builder().url(BackendEndpoints.learning + "api/v1/photos/$id/analysis?user_id=2").build()).execute().use { assertEquals(404, it.code) }
            login(1)
        }
    }

    @Test fun offlinePhotoSurvivesDeviceAndServerRestartAndReinstall() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        val phase = InstrumentationRegistry.getArguments().getString("photoPhase")
        println("Native photo acceptance phase: $phase")
        when (phase) {
            "login" -> {
                assertNull(session.userIdFlow.first())
                assertTrue(dao.getRecent(1).isEmpty())
                login(1)
                assertEquals(1, audit().get("photo_starts").asInt)
            }
            "offline" -> {
                assertEquals(1, session.userIdFlow.first())
                assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                val source = File(context.cacheDir, "native-selected.png")
                val bitmap = Bitmap.createBitmap(4, 4, Bitmap.Config.ARGB_8888)
                try {
                    bitmap.eraseColor(Color.BLUE)
                    source.outputStream().use { assertTrue(bitmap.compress(Bitmap.CompressFormat.PNG, 100, it)) }
                } finally { bitmap.recycle() }
                val digest = PhotoRepository.digest(source)
                photos.prepare(listOf(PhotoInput(id, Uri.fromFile(source).toString(), source.name)), 1)
                waitUntil("real constrained photo WorkManager intent") {
                    WorkManager.getInstance(context).getWorkInfosForUniqueWork("learning_history_sync_1").get(5, TimeUnit.SECONDS).isNotEmpty()
                }
                val request = WorkManager.getInstance(context).getWorkInfosForUniqueWork("learning_history_sync_1").get(5, TimeUnit.SECONDS).single()
                marker.writeText(JsonObject().apply { addProperty("work", request.id.toString()); addProperty("sha256", digest); addProperty("boot", bootCount()) }.toString())
                assertTrue(source.delete())
                checkInput()
                assertEquals(WorkInfo.State.ENQUEUED, work().state)
                assertEquals(0, work().runAttemptCount)
                assertFalse(dao.getByStableId(id)!!.analysisComplete)
            }
            "offline_restarted" -> {
                assertTrue("A real Android reboot was not observed", bootCount() > saved().get("boot").asInt)
                assertEquals(1, session.userIdFlow.first())
                assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                checkInput()
                assertEquals(WorkInfo.State.ENQUEUED, work().state)
                assertEquals(0, work().runAttemptCount)
            }
            "interrupted" -> {
                waitUntil("committed photo receipt lost and real worker retry") {
                    // Android may still be restoring connectivity after a real reboot. Invalid HTTP/data still fails.
                    val receipt = try { audit() } catch (_: IOException) { return@waitUntil false }
                    receipt.get("lost_photo_receipts").asInt == 1 && work().state == WorkInfo.State.ENQUEUED && work().runAttemptCount >= 1
                }
                checkInput()
                assertFalse(dao.getByStableId(id)!!.analysisComplete)
                assertEquals(1, api.getPhotos(1).size)
                assertEquals(listOf(saved().get("sha256").asString), audit().getAsJsonArray("photo_calls").map { it.asString })
            }
            "online" -> {
                assertEquals(1, session.userIdFlow.first())
                waitUntil("photo WorkManager restart acknowledgement") { work().state == WorkInfo.State.SUCCEEDED && dao.getByStableId(id)?.serverSynced == true }
                assertFalse(original.exists())
                assertEquals(2, audit().get("photo_starts").asInt)
                assertTrue(audit().get("photo_requests").asInt >= 2)
                verifyRemote(true)
            }
            "restore" -> {
                assertNull(session.userIdFlow.first())
                assertNull(session.tokenFlow.first())
                assertFalse(marker.exists())
                assertFalse(original.exists())
                assertTrue(dao.getRecent(1).isEmpty())
                login(1)
                verifyRemote(true)
                assertEquals(1, audit().getAsJsonArray("photo_calls").size())
                assertEquals(1, audit().get("lost_photo_receipts").asInt)
            }
            else -> fail("Unknown photo phase $phase")
        }
    }
}
