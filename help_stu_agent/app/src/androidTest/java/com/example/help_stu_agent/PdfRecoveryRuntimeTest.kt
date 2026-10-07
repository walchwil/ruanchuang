package com.example.help_stu_agent

import android.graphics.Paint
import android.graphics.pdf.PdfDocument
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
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
import com.example.help_stu_agent.data.repo.*
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.treeStructure.KnowledgeTreePageFromId
import com.example.help_stu_agent.ui.eliteIdeas.EliteIdeasPage
import com.example.help_stu_agent.ui.uploadPdf.*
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
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/** Actual PDF creation/private copy/HTTP/SQL/WorkManager, process/server restart and APK reinstall. */
@RunWith(AndroidJUnit4::class)
class PdfRecoveryRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val session = UserManager(context)
    private val marker get() = File(context.filesDir, "native-pdf-marker")
    private val storage get() = PdfTaskStorage(context)
    private val trees get() = KnowledgeTreeRepository(context)
    private val cards get() = KnowledgeCardRepository(context)
    private val ideas get() = EliteIdeaRepository(context)
    private val api get() = PdfRetrofitClient.api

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
        assertTrue("Native PDF audit HTTP ${it.code}", it.isSuccessful)
        JsonParser().parse(it.body!!.string()).asJsonObject
    }
    private fun work(id: String) = WorkManager.getInstance(context)
        .getWorkInfosForUniqueWork(PdfWorkQueue.workName(1, id)).get(5, TimeUnit.SECONDS).single()
    private fun original(id: String) = File(context.filesDir, "pdf_pending/$id.pdf")
    private fun digest(file: File) = MessageDigest.getInstance("SHA-256").digest(file.readBytes()).joinToString("") { "%02x".format(it) }
    private fun savedId() = marker.readText().substringBefore('|')
    private fun savedHash() = marker.readText().substringAfter('|')
    private fun checkCalls(complete: Boolean) {
        val calls = audit().getAsJsonObject("pdf_calls")
        for (kind in listOf("tree", "handout")) assertEquals(listOf(savedHash()), calls.getAsJsonArray(kind).map { it.asString })
        assertEquals(if (complete) 1 else 0, calls.get("brief").asInt)
        assertEquals(if (complete) 1 else 0, calls.get("elite").asInt)
    }

    private fun texts(): List<String> {
        val result = mutableListOf<String>()
        fun visit(node: android.view.accessibility.AccessibilityNodeInfo) {
            node.text?.let { result.add(it.toString()) }
            for (index in 0 until node.childCount) node.getChild(index)?.let(::visit)
        }
        instrumentation.uiAutomation.rootInActiveWindow?.let(::visit)
        return result
    }

    private suspend fun verifyRemoteContent(render: Boolean): String {
        val treePage = trees.loadHistoryPage()
        assertEquals(1, treePage.items.size)
        val treeId = treePage.items.single().id
        assertTrue(treeId.startsWith("server_"))
        assertTrue(trees.loadJsonById(treeId)!!.contains("Native PDF concept"))
        val cardPage = cards.loadHistoryPage()
        assertEquals(1, cardPage.items.size)
        assertTrue(cards.getById(cardPage.items.single().id)!!.rawJson.contains("Native PDF card body"))
        val snapshots = ideas.syncRemoteSummaries()
        assertEquals(2, snapshots.size)
        for (summary in snapshots) {
            val restored = ideas.getById(summary.id)!!
            val instances = JsonParser().parse(restored.instancesJson).asJsonArray
            assertEquals(2, instances.size())
            val instance = instances[0].asJsonObject
            assertEquals("Native generated case body", instance.get("description").asString)
            val decoded = context.imageLoader.execute(ImageRequest.Builder(context).data(instance.get("image_url").asString)
                .memoryCachePolicy(CachePolicy.DISABLED).diskCachePolicy(CachePolicy.DISABLED).build())
            assertTrue("Actual generated SQL image did not decode", decoded is SuccessResult)
            assertEquals(2, (decoded as SuccessResult).drawable.intrinsicWidth)
        }
        if (render) ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { activity -> activity.setContent { HelpStuAgentTheme { KnowledgeTreePageFromId(treeId) } } }
            waitUntil("actual generated tree page") {
                instrumentation.waitForIdleSync()
                texts().any { it.contains("Native generated lecture") }
            }
            login(2)
            waitUntil("tree page hiding across accounts") {
                instrumentation.waitForIdleSync()
                texts().none { it.contains("Native generated lecture") }
            }
            assertNull(trees.loadJsonById(treeId))
            assertNull(cards.getById(cardPage.items.single().id))
            assertNull(ideas.getById(snapshots.first().id))
            login(1)
        }
        return treeId
    }

    @Test fun offlinePdfSurvivesProcessAndServerRestartAndReinstall() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        val phase = InstrumentationRegistry.getArguments().getString("pdfPhase")
        println("Native PDF acceptance phase: $phase")
        when (phase) {
            "login" -> {
                assertNull(session.userIdFlow.first())
                assertTrue(storage.tasks().isEmpty())
                login(1)
                assertEquals(1, audit().get("pdf_starts").asInt)
            }
            "offline" -> {
                assertEquals(1, session.userIdFlow.first())
                assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                val source = File(context.cacheDir, "native-original.pdf")
                val document = PdfDocument()
                try {
                    val page = document.startPage(PdfDocument.PageInfo.Builder(300, 300, 1).create())
                    page.canvas.drawText("Native PDF lecture", 20f, 60f, Paint().apply { textSize = 18f })
                    document.finishPage(page)
                    source.outputStream().use { document.writeTo(it) }
                } finally { document.close() }
                val hash = digest(source)
                val id = PdfWorkQueue.enqueueBatch(context, listOf(Uri.fromFile(source).toString() to "native-lecture.pdf"), 1,
                    submissionId = "native-pdf-submission").single().toString()
                marker.writeText("$id|$hash")
                assertEquals(hash, storage.requireTask(id, 1).sha256)
                assertEquals(hash, digest(original(id)))
                assertTrue(source.delete()) // The worker must use its private original after restart, not the selector URI.
                assertEquals(WorkInfo.State.ENQUEUED, work(id).state)
                assertEquals(0, work(id).runAttemptCount)
            }
            "interrupted" -> {
                val connectivity = context.getSystemService(ConnectivityManager::class.java)
                waitUntil("Android validated PDF network") { connectivity.getNetworkCapabilities(connectivity.activeNetwork)?.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED) == true }
                val id = savedId()
                PdfWorkQueue.recover(context, 1)
                waitUntil("lost committed handout and real worker retry") {
                    audit().get("lost_handout").asInt == 1 && work(id).state == WorkInfo.State.ENQUEUED && work(id).runAttemptCount > 0
                }
                val task = storage.requireTask(id, 1)
                assertNotNull(task.treeId)
                assertNull(task.handoutFilename)
                assertNotEquals("completed", task.state)
                assertEquals(savedHash(), digest(original(id)))
                checkCalls(false)
            }
            "elite_interrupted" -> {
                assertEquals(1, session.userIdFlow.first())
                val id = savedId()
                assertEquals(2, audit().get("pdf_starts").asInt)
                PdfWorkQueue.recover(context, 1)
                waitUntil("Elite model checkpoint before gateway process kill") {
                    audit().get("elite_interrupts").asInt == 1 && work(id).state == WorkInfo.State.RUNNING
                }
                val task = storage.requireTask(id, 1)
                assertNotNull(task.treeId)
                assertNotNull(task.handoutFilename)
                assertNull(task.eliteFilename)
                assertNull(task.cardId)
                assertEquals(savedHash(), digest(original(id)))
                assertEquals(0, api.getEliteIdeaSummaries(1).size)
                val calls = audit().getAsJsonObject("pdf_calls")
                assertEquals(1, calls.get("elite").asInt)
                assertEquals(0, calls.get("brief").asInt)
                assertEquals(1, audit().get("elite_structure_calls").asInt)
                assertEquals(3, audit().getAsJsonArray("elite_image_calls").size())
            }
            "online" -> {
                assertEquals(1, session.userIdFlow.first())
                val id = savedId()
                assertEquals(3, audit().get("pdf_starts").asInt)
                assertEquals(savedHash(), digest(original(id)))
                PdfWorkQueue.recover(context, 1)
                waitUntil("actual resumed PDF WorkManager success") { work(id).state == WorkInfo.State.SUCCEEDED }
                assertFalse(original(id).exists())
                assertEquals(id + "_card", work(id).outputData.getString(PdfProcessWorker.KEY_CARD_ID))
                waitUntil("all generated SQL history") { api.getKnowledgeMapSummaries(1).size == 1 && api.getKnowledgeCardSummaries(1).size == 1 && api.getEliteIdeaSummaries(1).size == 2 }
                verifyRemoteContent(render = true)
                checkCalls(true)
                assertEquals(1, audit().get("elite_structure_calls").asInt)
                assertEquals(1, audit().get("elite_interrupts").asInt)
                val imageCalls = audit().getAsJsonArray("elite_image_calls")
                assertEquals(6, imageCalls.size())
                assertEquals(6, imageCalls.map { it.asJsonObject.get("prompt_sha256").asString }.toSet().size)
                assertEquals(1, audit().get("lost_handout").asInt)
            }
            "restore" -> {
                assertNull(session.userIdFlow.first())
                assertNull(session.tokenFlow.first())
                assertFalse(marker.exists())
                assertTrue(storage.tasks().isEmpty())
                val db = AppDatabase.getInstance(context)
                assertTrue(db.knowledgeTreeDao().listAll().isEmpty())
                assertTrue(db.knowledgeCardDao().getAll().isEmpty())
                assertTrue(db.eliteIdeaDao().getAll().isEmpty())
                login(1)
                verifyRemoteContent(render = true)
                val calls = audit().getAsJsonObject("pdf_calls")
                assertEquals(1, calls.getAsJsonArray("tree").size())
                assertEquals(1, calls.getAsJsonArray("handout").size())
                assertEquals(1, calls.get("brief").asInt)
                assertEquals(1, calls.get("elite").asInt)
                session.clearUserSession()
            }
            else -> error("Use verify_android_workflow_recovery.ps1 -Workflow pdf")
        }
    }

    @Test fun independentModulesPublishBeforeBriefAndRecoverWithoutPhone() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        val phase = InstrumentationRegistry.getArguments().getString("pdfPhase")
        println("Native PDF DAG acceptance phase: $phase")
        fun verifyCalls(briefCount: Int) {
            val data = audit()
            val calls = data.getAsJsonObject("pdf_calls")
            for (kind in listOf("tree", "handout")) assertEquals(listOf(savedHash()), calls.getAsJsonArray(kind).map { it.asString })
            assertEquals(1, calls.get("elite").asInt)
            assertEquals(briefCount, calls.get("brief").asInt)
            assertEquals(1, data.get("elite_structure_calls").asInt)
            assertEquals(6, data.getAsJsonArray("elite_image_calls").size())
            assertEquals(2, data.get("workflow_uploads").asInt)
            assertEquals(1, data.get("lost_workflow_receipts").asInt)
        }
        when (phase) {
            "login", "offline" -> offlinePdfSurvivesProcessAndServerRestartAndReinstall()
            "partial" -> {
                val id = savedId()
                PdfWorkQueue.recover(context, 1)
                waitUntil("Elite publication while brief generation remains blocked") {
                    val task = storage.requireTask(id, 1)
                    task.workflowJobId != null && task.treeId != null && task.handoutFilename != null && task.eliteSaved
                }
                val partial = storage.requireTask(id, 1)
                assertNull(partial.cardId)
                assertNotEquals("completed", partial.state)
                assertTrue(work(id).runAttemptCount > 0) // Accepted upload response was lost, stable retry reused the graph.
                assertEquals(savedHash(), digest(original(id)))
                assertEquals(1, api.getKnowledgeMapSummaries(1).size)
                assertEquals(0, api.getKnowledgeCardSummaries(1).size)
                val ready = ideas.syncRemoteSummaries()
                assertEquals(2, ready.size)
                for (idea in ready) assertTrue(ideas.getById(idea.id)!!.instancesJson.contains("Native generated case body"))
                assertTrue(trees.loadJsonById(requireNotNull(partial.treeId))!!.contains("Native PDF concept"))
                ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                    scenario.onActivity { activity -> activity.setContent {
                        HelpStuAgentTheme { EliteIdeasPage(onBack = {}, onOpenIdeaDetail = { _, _ -> }) }
                    } }
                    waitUntil("actual Elite page before brief completion") {
                        instrumentation.waitForIdleSync()
                        texts().any { it.contains("Native generated idea") }
                    }
                    assertNull(storage.requireTask(id, 1).cardId)
                }
                assertEquals(1, audit().get("brief_blocks").asInt)
                verifyCalls(1)
            }
            "online" -> {
                val id = savedId()
                PdfWorkQueue.recover(context, 1)
                waitUntil("DAG checkpoint resumes to actual WorkManager success") { work(id).state == WorkInfo.State.SUCCEEDED }
                assertFalse(original(id).exists())
                waitUntil("independently committed module SQL histories") {
                    api.getKnowledgeMapSummaries(1).size == 1 && api.getKnowledgeCardSummaries(1).size == 1 && api.getEliteIdeaSummaries(1).size == 2
                }
                verifyRemoteContent(render = true)
                verifyCalls(2) // Only the interrupted, uncommitted brief model call repeats.
            }
            "restore" -> {
                assertNull(session.userIdFlow.first())
                assertFalse(marker.exists())
                assertTrue(storage.tasks().isEmpty())
                login(1)
                verifyRemoteContent(render = true)
                val calls = audit().getAsJsonObject("pdf_calls")
                assertEquals(1, calls.getAsJsonArray("tree").size())
                assertEquals(1, calls.getAsJsonArray("handout").size())
                assertEquals(1, calls.get("elite").asInt)
                assertEquals(2, calls.get("brief").asInt)
                session.clearUserSession()
            }
            else -> error("Use verify_android_workflow_recovery.ps1 -Workflow pdf_dag")
        }
    }
}
