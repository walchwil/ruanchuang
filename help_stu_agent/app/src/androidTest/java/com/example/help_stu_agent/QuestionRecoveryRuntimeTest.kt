package com.example.help_stu_agent

import android.app.Application
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import androidx.activity.compose.setContent
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.lifecycle.ViewModelStore
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.WorkInfo
import androidx.work.WorkManager
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.*
import com.example.help_stu_agent.data.repo.KnowledgeTreeRepository
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.treeStructure.*
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import okhttp3.Request
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.io.File
import java.util.concurrent.TimeUnit

/** Real disconnected Android / WorkManager / JWT HTTP / SQL / rendered node chat / APK reinstallation. */
@RunWith(AndroidJUnit4::class)
class QuestionRecoveryRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val session = UserManager(context)
    private val storage get() = KnowledgeQuestionStorage(context)
    private val trees get() = KnowledgeTreeRepository(context)
    private val client = RagBackendClient()
    private val firstQuery = "native question submitted offline"
    private val nextQuery = "native question at another node"
    private val marker get() = File(context.filesDir, "native-question-reinstall-marker")
    private val localMarker get() = File(context.filesDir, "native-question-local-tree")

    private suspend fun login(owner: Int) {
        AuthenticatedHttp.initialize(context)
        val auth = Retrofit.Builder().baseUrl(BackendEndpoints.learning).client(AuthenticatedHttp.client)
            .addConverterFactory(GsonConverterFactory.create()).build().create(ApiService::class.java)
        val response = auth.login(AuthRequest("native-$owner@test", "Native-acceptance-only-2026"))
        assertTrue(response.isSuccessful)
        val body = requireNotNull(response.body())
        assertEquals(owner, body.user_id)
        session.saveUserSession(owner, requireNotNull(body.token))
    }

    private suspend fun waitUntil(label: String, condition: suspend () -> Boolean) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(100)
        while (System.nanoTime() < deadline) {
            if (condition()) return
            delay(200)
        }
        fail("Timed out waiting for $label")
    }

    private fun audit(): JsonObject = AuthenticatedHttp.client.newCall(Request.Builder()
        .url(BackendEndpoints.gateway + "native/audit").build()).execute().use {
        assertTrue("Fixture audit HTTP ${it.code}", it.isSuccessful)
        JsonParser().parse(it.body!!.string()).asJsonObject
    }

    private fun work(id: String, clear: Boolean = false): WorkInfo = WorkManager.getInstance(context)
        .getWorkInfosForUniqueWork("knowledge_question_${if (clear) "clear_" else ""}1_$id").get(5, TimeUnit.SECONDS).single()

    private fun pageScope(treeId: String, node: String) = NodeChatScope("tree_chat_${treeId}_1", 1, "root",
        treeId.removePrefix("server_").toInt(), node)

    private fun texts(): List<String> {
        val result = mutableListOf<String>()
        fun visit(node: android.view.accessibility.AccessibilityNodeInfo) {
            node.text?.let { result.add(it.toString()) }
            for (index in 0 until node.childCount) node.getChild(index)?.let(::visit)
        }
        instrumentation.uiAutomation.rootInActiveWindow?.let(::visit)
        return result
    }

    private suspend fun awaitText(text: String) = waitUntil("rendered node text $text") {
        instrumentation.waitForIdleSync()
        texts().any { it.contains(text) }
    }

    private fun showPanel(scenario: ActivityScenario<MainActivity>, model: NodeChatViewModel, tree: String, node: String) {
        scenario.onActivity { activity -> activity.setContent {
            val owner by session.userIdFlow.collectAsState(initial = null)
            HelpStuAgentTheme { ChatInlinePanel(node, "Classroom node", "", tree, "root", owner, listOf("Classroom", node), {}, model) }
        } }
    }

    @Test fun offlineQueueLinkedHistoryClearAndRealReinstall() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        val phase = InstrumentationRegistry.getArguments().getString("questionPhase")
        println("Native question acceptance phase: $phase")
        when (phase) {
            "login" -> {
                assertNull(session.userIdFlow.first())
                assertTrue(AppDatabase.getInstance(context).knowledgeTreeDao().listAll().isEmpty())
                assertTrue(storage.tasks(1).isEmpty())
                login(1)
                assertEquals(0, audit().getAsJsonArray("calls").size())
            }
            "offline" -> {
                assertEquals(1, session.userIdFlow.first())
                assertNull("The emulator still has an active network", context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                val body = """{"id":"root","title":"Native linked classroom","children":[{"id":"node-one","title":"One"},{"id":"node-two","title":"Two"}]}"""
                val local = trees.saveNewTree("lecture.pdf", null, "Native linked classroom", body)
                localMarker.writeText(local)
                val task = KnowledgeChatTask(RagChatRequest("tree_chat_${local}_1", firstQuery, "native-offline-original", 1,
                    "root", null, "node-one", listOf("Classroom", "One"), "One", saveAnalysis = false), local, System.currentTimeMillis())
                storage.reserve(task)
                KnowledgeQuestionQueue.enqueue(context, 1, task.request.requestId!!)
                delay(1000)
                assertEquals(task, KnowledgeQuestionStorage(context).read(1, task.request.requestId!!))
                assertEquals(WorkInfo.State.ENQUEUED, work(task.request.requestId!!).state)
                assertEquals(0, work(task.request.requestId!!).runAttemptCount)
                assertFalse(AppDatabase.getInstance(context).knowledgeTreeDao().getById(local)!!.serverSynced)
                assertEquals(body, trees.loadJsonById(local))
            }
            "online" -> {
                assertEquals(1, session.userIdFlow.first())
                waitUntil("Android validated network") {
                    val connectivity = context.getSystemService(ConnectivityManager::class.java)
                    connectivity.getNetworkCapabilities(connectivity.activeNetwork)?.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED) == true
                }
                val original = requireNotNull(storage.read(1, "native-offline-original"))
                assertEquals(localMarker.readText(), original.sessionTreeId)
                KnowledgeQuestionQueue.recover(context, 1)
                waitUntil("lost committed answer receipt") { audit().get("lost_receipts").asInt == 1 }
                assertNotNull("A lost answer receipt retired the unique input", storage.read(1, "native-offline-original"))
                waitUntil("actual WorkManager question retry") { storage.read(1, "native-offline-original") == null }
                waitUntil("successful question work") { work("native-offline-original").state == WorkInfo.State.SUCCEEDED }
                val history = trees.loadHistoryPage().items.single { it.title == "Native linked classroom" }
                assertTrue(history.id.startsWith("server_"))
                val first = client.nodeHistory(pageScope(history.id, "node-one"))
                assertEquals(listOf("native-offline-original"), first.items.map { it.requestId })
                assertEquals(firstQuery, first.items.single().query)
                storage.saveHistory(first)
                val next = KnowledgeChatTask(RagChatRequest("tree_chat_${history.id}_1", nextQuery, "native-online-followup", 1,
                    "root", history.id.removePrefix("server_").toInt(), "node-two", saveAnalysis = false), history.id, System.currentTimeMillis())
                storage.reserve(next)
                KnowledgeQuestionQueue.enqueue(context, 1, next.request.requestId!!)
                waitUntil("next node question") { storage.read(1, next.request.requestId!!) == null }
                val calls = audit().getAsJsonArray("calls")
                assertEquals(1, calls.count { it.asJsonObject.get("query").asString == firstQuery })
                val followup = calls.single { it.asJsonObject.get("query").asString == nextQuery }.asJsonObject
                assertEquals(history.id.removePrefix("server_").toInt(), followup.getAsJsonObject("context").get("map_id").asInt)
                assertTrue(followup.getAsJsonArray("trajectory").any { it.asJsonObject.get("query").asString == firstQuery })
                val model = NodeChatViewModel(context.applicationContext as Application)
                val models = ViewModelStore().also { it.put("native-question", model) }
                try {
                    ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                        showPanel(scenario, model, history.id, "node-one")
                        awaitText(firstQuery)
                        awaitText("Verified classroom answer")
                        login(2)
                        awaitText("AI 知识助手")
                        waitUntil("account change hiding original question") { texts().none { it.contains(firstQuery) } }
                        login(1)
                        awaitText(firstQuery)
                    }
                } finally { withContext(Dispatchers.Main) { models.clear() } }
            }
            "offline_clear" -> {
                assertNull(context.getSystemService(ConnectivityManager::class.java).activeNetwork)
                val history = AppDatabase.getInstance(context).knowledgeTreeDao().listAll().single { it.userId == 1 && it.serverSynced }
                val model = NodeChatViewModel(context.applicationContext as Application)
                val models = ViewModelStore().also { it.put("native-question-clear", model) }
                try {
                    ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                        showPanel(scenario, model, history.id, "node-one")
                        awaitText(firstQuery)
                        withContext(Dispatchers.Main) { model.clear(nodeChatKey(1, history.id, "root", "node-one"), 1, history.id, "root", "node-one") }
                        val clear = storage.clears(1).single()
                        assertTrue(clear.requestIds.contains("native-offline-original"))
                        waitUntil("offline clear work enqueued") { runCatching { work(clear.clearId, true).state == WorkInfo.State.ENQUEUED }.getOrDefault(false) }
                        assertEquals(0, work(clear.clearId, true).runAttemptCount)
                        assertTrue(texts().none { it.contains(firstQuery) })
                    }
                } finally { withContext(Dispatchers.Main) { models.clear() } }
            }
            "clear_online" -> {
                KnowledgeQuestionQueue.recover(context, 1)
                waitUntil("real node clear delivery") { storage.clears(1).isEmpty() }
                val history = trees.loadHistoryPage().items.single { it.title == "Native linked classroom" }
                assertTrue(client.nodeHistory(pageScope(history.id, "node-one")).items.isEmpty())
                assertEquals(listOf("native-online-followup"), client.nodeHistory(pageScope(history.id, "node-two")).items.map { it.requestId })
                assertEquals(1, audit().getAsJsonArray("calls").count { it.asJsonObject.get("query").asString == firstQuery })
                marker.writeText("Uninstall must remove this and the login")
            }
            "restore" -> {
                assertNull(session.userIdFlow.first())
                assertNull(session.tokenFlow.first())
                assertFalse(marker.exists())
                assertFalse(localMarker.exists())
                assertTrue(AppDatabase.getInstance(context).knowledgeTreeDao().listAll().isEmpty())
                assertTrue(storage.tasks(1).isEmpty())
                assertTrue(storage.completed(1).isEmpty())
                login(1)
                val history = trees.loadHistoryPage().items.single { it.title == "Native linked classroom" }
                assertTrue(trees.loadJsonById(history.id)!!.contains("node-two"))
                assertTrue(client.nodeHistory(pageScope(history.id, "node-one")).items.isEmpty())
                val page = client.nodeHistory(pageScope(history.id, "node-two"))
                assertEquals(listOf("native-online-followup"), page.items.map { it.requestId })
                val model = NodeChatViewModel(context.applicationContext as Application)
                val models = ViewModelStore().also { it.put("native-question-restored", model) }
                try {
                    ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                        showPanel(scenario, model, history.id, "node-two")
                        awaitText(nextQuery)
                        awaitText("Verified classroom answer")
                        login(2)
                        waitUntil("restored node hiding after account switch") { texts().none { it.contains(nextQuery) } }
                        assertNull(trees.loadJsonById(history.id))
                    }
                } finally { withContext(Dispatchers.Main) { models.clear() }; session.clearUserSession() }
            }
            else -> error("Use verify_android_question_recovery.ps1")
        }
    }
}
