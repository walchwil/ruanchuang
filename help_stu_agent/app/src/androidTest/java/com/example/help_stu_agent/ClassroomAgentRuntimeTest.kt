package com.example.help_stu_agent

import android.app.Application
import androidx.activity.compose.setContent
import androidx.lifecycle.ViewModelStore
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.*
import com.example.help_stu_agent.data.repo.KnowledgeCardRepository
import com.example.help_stu_agent.data.repo.KnowledgeTreeRepository
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.knowledgeCard.KnowledgeCardDetailPage
import com.example.help_stu_agent.ui.treeStructure.*
import com.google.gson.JsonParser
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.util.concurrent.TimeUnit

/** Real Android UI, JWT/HTTP/SQL, node chat and original card page; cloud results are substituted. */
@RunWith(AndroidJUnit4::class)
class ClassroomAgentRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val session = UserManager(context)
    private val cards get() = KnowledgeCardRepository(context)
    private val connection = "Native classroom knowledge connection: prior to posterior"

    private suspend fun login(owner: Int) {
        AuthenticatedHttp.initialize(context)
        val auth = Retrofit.Builder().baseUrl(BackendEndpoints.learning).client(AuthenticatedHttp.client)
            .addConverterFactory(GsonConverterFactory.create()).build().create(ApiService::class.java)
        val response = auth.login(AuthRequest("native-$owner@test", "Native-acceptance-only-2026"))
        assertTrue(response.isSuccessful)
        session.saveUserSession(owner, requireNotNull(response.body()!!.token))
    }

    private suspend fun waitUntil(label: String, condition: suspend () -> Boolean) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(90)
        while (System.nanoTime() < deadline) {
            if (condition()) return
            delay(200)
        }
        fail("Timed out waiting for $label")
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

    private suspend fun awaitText(text: String) = waitUntil("rendered $text") {
        instrumentation.waitForIdleSync()
        texts().any { it.contains(text) }
    }

    private fun chooseCallback(): Boolean {
        fun visit(node: android.view.accessibility.AccessibilityNodeInfo): Boolean {
            if (node.text?.toString() == "callback") {
                var candidate: android.view.accessibility.AccessibilityNodeInfo? = node
                while (candidate != null) {
                    if (candidate.isClickable) return candidate.performAction(android.view.accessibility.AccessibilityNodeInfo.ACTION_CLICK)
                    candidate = candidate.parent
                }
            }
            for (index in 0 until node.childCount) if (node.getChild(index)?.let(::visit) == true) return true
            return false
        }
        return instrumentation.uiAutomation.rootInActiveWindow?.let(::visit) == true
    }

    @Test fun callbackUsesOwnedLongTermMemoryAndVisibleDailyRecap() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        val phase = InstrumentationRegistry.getArguments().getString("questionPhase")
        login(1)
        if (phase == "restore") {
            cards.syncRemoteSummaries()
            val history = cards.loadHistoryPage(ascending = false).items.single { it.headerTitle == "课堂问答回顾" }
            assertTrue(cards.getById(history.id)!!.rawJson.contains(connection))
            val trees = KnowledgeTreeRepository(context).loadHistoryPage().items
            val tree = trees.single { it.title == "Native agent classroom" }
            val scope = NodeChatScope("tree_chat_${tree.id}_1", 1, "root", tree.id.removePrefix("server_").toInt(), "bayes")
            val restored = RagBackendClient().nodeHistory(scope)
            assertTrue(restored.items.single().answer.contains("elite:native-memory-1"))
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                scenario.onActivity { it.setContent { HelpStuAgentTheme { KnowledgeCardDetailPage(history.id, {}) } } }
                awaitText(connection)
            }
            return@runBlocking
        }
        require(phase == "login")
        val request = Request.Builder().url(BackendEndpoints.learning + "api/v1/knowledge-maps")
            .post("""{"user_id":1,"client_request_id":"native-agent-tree","map_json":{"id":"root","title":"Native agent classroom","children":[{"id":"bayes","title":"贝叶斯后验","content":"先验乘似然"}]}}"""
                .toRequestBody("application/json".toMediaType())).build()
        val mapId = AuthenticatedHttp.client.newCall(request).execute().use {
            assertTrue(it.isSuccessful)
            JsonParser().parse(it.body!!.string()).asJsonObject.get("id").asInt
        }
        val tree = "server_$mapId"
        val model = NodeChatViewModel(context.applicationContext as Application)
        val models = ViewModelStore().also { it.put("classroom-agent", model) }
        try {
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                scenario.onActivity { it.setContent { HelpStuAgentTheme {
                    ChatInlinePanel("bayes", "贝叶斯后验", "先验乘似然", tree, "root", 1, listOf("概率", "贝叶斯"), {}, model)
                } } }
                awaitText("AI 知识助手")
                awaitText("快速回答")
                awaitText("callback")
                assertTrue(chooseCallback())
                awaitText("关联以前学过的内容")
                assertTrue(model.send(nodeChatKey(1, tree, "root", "bayes"), "那这个和前面那个有什么关系？",
                    "bayes", tree, "root", 1, listOf("概率", "贝叶斯"), "贝叶斯后验", "callback", "先验乘似然"))
                awaitText("Verified callback answer")
                awaitText("elite:native-memory-1")
                assertTrue(texts().none { it.contains("native-memory-2") })
                waitUntil("durable callback receipt") { KnowledgeQuestionStorage(context).tasks(1).isEmpty() }
                waitUntil("program-delivered classroom recap") {
                    cards.syncRemoteSummaries()
                    cards.loadHistoryPage(ascending = false).items.any { it.headerTitle == "课堂问答回顾" }
                }
                val card = cards.loadHistoryPage(ascending = false).items.single { it.headerTitle == "课堂问答回顾" }
                val raw = cards.getById(card.id)!!.rawJson
                assertTrue(raw.contains(connection))
                assertTrue(raw.contains("贝叶斯与知识更新"))
                scenario.onActivity { it.setContent { HelpStuAgentTheme { KnowledgeCardDetailPage(card.id, {}) } } }
                awaitText(connection)
                login(2)
                assertTrue(cards.loadHistoryPage().items.isEmpty())
                assertNull(cards.getById(card.id))
            }
        } finally { withContext(Dispatchers.Main) { models.clear() }; session.clearUserSession() }
    }
}
