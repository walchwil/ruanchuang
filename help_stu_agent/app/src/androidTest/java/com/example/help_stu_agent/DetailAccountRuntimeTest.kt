package com.example.help_stu_agent

import androidx.activity.compose.setContent
import androidx.compose.runtime.mutableStateOf
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.lifecycle.ViewModelStore
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.KnowledgeCardEntity
import com.example.help_stu_agent.data.db.MeetingMinutesEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.LearningApi
import com.example.help_stu_agent.data.repo.MeetingMinutesRepository
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.knowledgeCard.KnowledgeCardDetailPage
import com.example.help_stu_agent.ui.meetingMem.MeetingDetailPage
import com.example.help_stu_agent.ui.meetingMem.MeetingViewModel
import com.example.help_stu_agent.ui.eliteIdeas.EliteIdeaDetailPage
import com.example.help_stu_agent.ui.eliteIdeas.RealizationInstance
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.flow.first
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.util.UUID
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy

/** Real rendered Compose page, DataStore switching and private Room facts; no network/model needed. */
@RunWith(AndroidJUnit4::class)
class DetailAccountRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private fun renderedTexts(): List<String> {
        val values = mutableListOf<String>()
        fun visit(node: android.view.accessibility.AccessibilityNodeInfo) {
            node.text?.let { values.add(it.toString()) }
            node.contentDescription?.let { values.add(it.toString()) }
            for (index in 0 until node.childCount) node.getChild(index)?.let { visit(it) }
        }
        instrumentation.uiAutomation.rootInActiveWindow?.let { visit(it) }
        return values
    }
    private fun hasText(text: String): Boolean = renderedTexts().any { it.contains(text) }
    private fun awaitText(text: String) {
        val deadline = System.nanoTime() + 15_000_000_000L
        while (System.nanoTime() < deadline) {
            instrumentation.waitForIdleSync()
            if (hasText(text)) return
            Thread.sleep(100)
        }
        fail("Rendered page did not display: $text; visible nodes: ${renderedTexts()}")
    }

    @Test fun displayedMeetingFollowsAccountWithoutDeletingPendingMinutes() = runBlocking {
        val session = UserManager(context)
        val dao = AppDatabase.getInstance(context).meetingMinutesDao()
        val id = "native-ui-${UUID.randomUUID()}"
        val body = MeetingMinutesEntity(id = id, userId = 1, rawText = "native private meeting",
            summary = "native private meeting", pointsJson = "[]", todosJson = "[]",
            minutesMarkdown = "native private meeting", audioFileName = "test.wav", audioFileSize = 0, audioLocalPath = null)
        dao.insert(body)
        val offlineApi = Proxy.newProxyInstance(LearningApi::class.java.classLoader, arrayOf(LearningApi::class.java)) { _, _, _ ->
            throw IOException("Offline UI test")
        } as LearningApi
        val repository = MeetingMinutesRepository(dao, File(context.cacheDir, "native-meeting-ui"), offlineApi,
            currentUserId = { session.userIdFlow.first() })
        val model = MeetingViewModel(repository, session)
        val models = ViewModelStore().also { it.put("native-meeting-ui", model) }
        session.saveUserSession(1, "native-ui-only-not-a-server-token")
        try {
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                scenario.onActivity { activity ->
                    activity.setContent { HelpStuAgentTheme { MeetingDetailPage(id, {}, model) } }
                }
                awaitText("native private meeting")
                session.saveUserSession(2, "native-ui-only-not-a-server-token")
                awaitText("Meeting not found")
                assertFalse(hasText("native private meeting"))
                session.saveUserSession(1, "native-ui-only-not-a-server-token")
                awaitText("native private meeting")
                session.clearUserSession()
                awaitText("Meeting not found")
                assertFalse(hasText("native private meeting"))
                assertEquals(body, dao.getById(id))
            }
        } finally {
            models.clear()
            session.clearUserSession()
            dao.getById(id)?.let { dao.delete(it) }
        }
    }

    @Test fun displayedEliteInstanceIsBoundToItsOriginatingViewer() = runBlocking {
        val session = UserManager(context)
        session.saveUserSession(1, "native-ui-only-not-a-server-token")
        val instance = RealizationInstance("native private elite title", "native private elite case")
        try {
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                scenario.onActivity { activity ->
                    activity.setContent { HelpStuAgentTheme { EliteIdeaDetailPage(instance, viewerId = 1, onBack = {}) } }
                }
                awaitText("native private elite title")
                session.saveUserSession(2, "native-ui-only-not-a-server-token")
                awaitText("当前账号无法查看此实例")
                assertFalse(hasText("native private elite title"))
                session.saveUserSession(1, "native-ui-only-not-a-server-token")
                awaitText("native private elite title")
                session.clearUserSession()
                awaitText("当前账号无法查看此实例")
                assertFalse(hasText("native private elite title"))
            }
        } finally { session.clearUserSession() }
    }

    @Test fun displayedCardAndReflectionFollowAccountAndCardIdentity() = runBlocking {
        val session = UserManager(context)
        val dao = AppDatabase.getInstance(context).knowledgeCardDao()
        val firstId = "native-ui-${UUID.randomUUID()}"
        val secondId = "native-ui-${UUID.randomUUID()}"
        fun card(id: String, concept: String, reflection: String) = KnowledgeCardEntity(
            id, System.currentTimeMillis(), null, null, null, null, null, null, null,
            """{"key_concepts":"$concept","user_reflect":"$reflection"}""", userId = 1)
        dao.upsert(card(firstId, "native private first concept", "native first reflection"))
        dao.upsert(card(secondId, "native private second concept", "native second reflection"))
        session.saveUserSession(1, "native-ui-only-not-a-server-token")
        val selected = mutableStateOf(firstId)
        try {
            ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                scenario.onActivity { activity ->
                    activity.setContent { HelpStuAgentTheme { KnowledgeCardDetailPage(selected.value, {}) } }
                }
                awaitText("native private first concept")
                awaitText("native first reflection")
                session.saveUserSession(2, "native-ui-only-not-a-server-token")
                awaitText("未找到该卡片数据")
                assertFalse("Previous account concept remained visible", hasText("native private first concept"))
                assertFalse("Previous account reflection remained visible", hasText("native first reflection"))
                session.saveUserSession(1, "native-ui-only-not-a-server-token")
                awaitText("native private first concept")
                awaitText("native first reflection")
                scenario.onActivity { selected.value = secondId }
                awaitText("native private second concept")
                awaitText("native second reflection")
                assertFalse("Previous card reflection was reused", hasText("native first reflection"))
                session.clearUserSession()
                awaitText("未找到该卡片数据")
                assertFalse(hasText("native private second concept"))
                assertFalse(hasText("native second reflection"))
                // The account switch removes presentation, never the unconfirmed originals.
                assertEquals(1, dao.getById(firstId)!!.userId)
                assertTrue(dao.getById(secondId)!!.rawJson.contains("native second reflection"))
            }
        } finally {
            session.clearUserSession()
            dao.deleteById(firstId)
            dao.deleteById(secondId)
        }
    }
}
