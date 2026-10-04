package com.example.help_stu_agent

import androidx.activity.compose.setContent
import androidx.test.core.app.ActivityScenario
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.*
import com.example.help_stu_agent.designsystem.theme.HelpStuAgentTheme
import com.example.help_stu_agent.ui.past.PastContentPage
import com.example.help_stu_agent.ui.past.fetchRecommendation
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.util.concurrent.TimeUnit

/** Actual recommendation algorithm/files/HTTP, Compose, DataStore and account switching. */
@RunWith(AndroidJUnit4::class)
class RecommendationRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val session = UserManager(context)
    private suspend fun login(owner: Int) {
        val auth = Retrofit.Builder().baseUrl(BackendEndpoints.learning).client(AuthenticatedHttp.client)
            .addConverterFactory(GsonConverterFactory.create()).build().create(ApiService::class.java)
        val response = auth.login(AuthRequest("native-$owner@test", "Native-acceptance-only-2026"))
        assertTrue(response.isSuccessful)
        val body = requireNotNull(response.body())
        assertEquals(owner, body.user_id)
        session.saveUserSession(owner, requireNotNull(body.token))
    }
    private fun visible(text: String): Boolean {
        fun visit(node: android.view.accessibility.AccessibilityNodeInfo): Boolean {
            if (node.text?.toString()?.contains(text) == true) return true
            for (index in 0 until node.childCount) if (node.getChild(index)?.let(::visit) == true) return true
            return false
        }
        instrumentation.waitForIdleSync()
        return instrumentation.uiAutomation.rootInActiveWindow?.let(::visit) == true
    }
    private suspend fun waitUntil(label: String, condition: () -> Boolean) {
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(30)
        while (System.nanoTime() < deadline) {
            if (condition()) return
            delay(100)
        }
        fail("Timed out waiting for $label")
    }
    private fun audit(): JsonObject = AuthenticatedHttp.client.newCall(Request.Builder().url(BackendEndpoints.gateway + "native/audit").build()).execute().use {
        assertEquals(200, it.code)
        JsonParser().parse(it.body!!.string()).asJsonObject
    }
    private fun control(owner: Int, mode: String) {
        // This fixture-only service route controls delayed/error responses across account changes.
        OkHttpClient().newCall(Request.Builder().url(BackendEndpoints.gateway + "native/recommendation-control?user_id=$owner&mode=$mode")
            .header("X-Internal-Token", "native-acceptance-only-service-key").post(ByteArray(0).toRequestBody()).build()).execute().use { assertEquals(200, it.code) }
    }
    private suspend fun show(owner: Int) {
        login(owner)
        val sparky = audit().get("recommendation_sparky_only").asBoolean
        val title = if (sparky) "Native Sparky recommendation" else "Native private recommendation"
        waitUntil("account $owner recommendation") { visible("$title $owner") }
        assertFalse(visible("$title ${3 - owner}"))
    }

    @Test fun renderedRecommendationFollowsAccountAndRejectsFailedOrLateResponses() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/" && BackendEndpoints.gateway == "http://10.0.2.2:18001/")
        val phase = InstrumentationRegistry.getArguments().getString("recommendationPhase")
        when (phase) {
            "login" -> { assertNull(session.userIdFlow.first()); login(1) }
            "online", "restore" -> {
                if (phase == "restore") {
                    assertNull(session.userIdFlow.first()); assertNull(session.tokenFlow.first()); login(1)
                    assertTrue(audit().get("recommendation_files_removed").asBoolean)
                    assertTrue(audit().get("recommendation_sparky_only").asBoolean)
                }
                val initialTitle = if (phase == "restore") "Native Sparky recommendation" else "Native private recommendation"
                val initialConcept = if (phase == "restore") "Native Sparky concept 1" else "Native concept 1"
                assertEquals(initialConcept, fetchRecommendation(1)!!.key_concepts)
                ActivityScenario.launch(MainActivity::class.java).use { scenario ->
                    scenario.onActivity { it.setContent { HelpStuAgentTheme { PastContentPage(onBack = {}) } } }
                    waitUntil("original account recommendation") { visible("$initialTitle 1") }
                    session.clearUserSession()
                    waitUntil("private content hidden on logout") { !visible("$initialTitle 1") }
                    show(2)
                    if (phase == "online") {
                        show(1)
                        control(2, "hold")
                        login(2)
                        waitUntil("old-account HTTP response held") { audit().getAsJsonArray("recommendation_holds").any { it.asInt == 2 } }
                        // Keep the response blocked until the rendered accessibility tree has updated.
                        waitUntil("previous content hidden while next account response is held") {
                            !visible("Native private recommendation 1") && !visible("Native private recommendation 2")
                        }
                        show(1)
                        control(2, "normal")
                        waitUntil("late response actually released") { audit().getAsJsonArray("recommendation_releases").any { it.asInt == 2 } }
                        delay(500)
                        assertTrue(visible("Native private recommendation 1"))
                        assertFalse(visible("Native private recommendation 2"))
                        for (mode in listOf("error", "malformed")) {
                            control(1, mode)
                            show(2)
                            login(1)
                            waitUntil("$mode response shown as existing failure state") { visible("加载失败，请重试。") }
                            assertFalse(visible("Native private recommendation 1"))
                            assertFalse(visible("Native private recommendation 2"))
                            assertFalse(visible("Native failed-response content"))
                            assertNull(fetchRecommendation(1))
                        }
                        control(1, "normal")
                        // Restoring the server alone does not reload the existing error page.
                        show(2)
                        control(1, "remove_files")
                        assertTrue(audit().get("recommendation_files_removed").asBoolean)
                    }
                    show(1)
                    if (phase == "online") {
                        control(1, "sparky_only")
                        show(2)
                        show(1)
                        assertEquals("Native Sparky concept 1", fetchRecommendation(1)!!.key_concepts)
                        assertTrue(visible("Native Sparky concept 1"))
                    }
                    session.clearUserSession()
                    waitUntil("final logout hides private recommendation") {
                        !visible("Native private recommendation 1") && !visible("Native private recommendation 2") &&
                            !visible("Native Sparky recommendation 1") && !visible("Native Sparky recommendation 2")
                    }
                }
            }
            else -> fail("Unknown recommendation phase $phase")
        }
    }
}
