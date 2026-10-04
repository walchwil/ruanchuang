package com.example.help_stu_agent

import android.graphics.Bitmap
import android.graphics.Color
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import coil.imageLoader
import coil.request.CachePolicy
import coil.request.ImageRequest
import coil.request.SuccessResult
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.net.*
import com.example.help_stu_agent.data.repo.*
import com.google.gson.Gson
import com.google.gson.JsonArray
import com.google.gson.JsonObject
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import okhttp3.HttpUrl.Companion.toHttpUrl
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.Base64
import java.util.UUID

/** Real Android Room/files/DataStore/JWT/Retrofit/Coil against the isolated real SQL API. */
@RunWith(AndroidJUnit4::class)
class AccountRecoveryRuntimeTest {
    /** Seed/restore use separate installations: uninstall/reinstall or two independent Android devices. */
    @Test fun realReinstallRestoresThroughProductionRepositories() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/")
        val phase = InstrumentationRegistry.getArguments().getString("reinstallPhase")
        require(phase in setOf("seed", "restore")) { "Use verify_android_account_recovery.ps1" }
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val session = UserManager(context)
        val marker = File(context.filesDir, "native-reinstall-marker")
        assertNull("Login survived the supposedly clean installation", session.userIdFlow.first())
        assertNull(session.tokenFlow.first())
        assertFalse("Private file survived uninstall", marker.exists())
        val db = AppDatabase.getInstance(context)
        assertTrue(db.knowledgeCardDao().getAll().isEmpty())
        assertTrue(db.knowledgeTreeDao().listAll().isEmpty())
        assertTrue(db.eliteIdeaDao().getAll().isEmpty())
        val retrofit = Retrofit.Builder().baseUrl(BackendEndpoints.learning).client(AuthenticatedHttp.client)
            .addConverterFactory(GsonConverterFactory.create()).build()
        val auth = retrofit.create(ApiService::class.java)
        suspend fun login(owner: Int) {
            val reply = auth.login(AuthRequest("native-$owner@test", "Native-acceptance-only-2026"))
            assertTrue(reply.isSuccessful)
            val body = requireNotNull(reply.body())
            assertEquals(200, body.code)
            assertEquals(owner, body.user_id)
            session.saveUserSession(owner, requireNotNull(body.token))
        }
        // These are the same Context constructors used by the real pages, including their normal paths/client.
        val cards = KnowledgeCardRepository(context)
        val trees = KnowledgeTreeRepository(context)
        val ideas = EliteIdeaRepository(context)
        val cardId = "native-reinstall-card"
        val ideaId = "native-reinstall-idea"
        val cardBody = """{"key_concepts":"reinstall lesson","user_reflect":"reinstall reflection"}"""
        val treeBody = """{"id":"root","title":"reinstall tree","children":[{"id":"node","title":"课堂节点"}]}"""
        val bitmap = Bitmap.createBitmap(2, 2, Bitmap.Config.ARGB_8888)
        val imageBytes = try {
            bitmap.eraseColor(Color.BLUE)
            ByteArrayOutputStream().also { assertTrue(bitmap.compress(Bitmap.CompressFormat.PNG, 100, it)) }.toByteArray()
        } finally { bitmap.recycle() }
        val imageData = "data:image/png;base64," + Base64.getEncoder().encodeToString(imageBytes)
        try {
            login(1)
            if (phase == "seed") {
                assertEquals(cardId, cards.saveNewCard(cardBody, clientRequestId = cardId))
                val treeId = trees.saveAndSyncNewTree(1, null, "native-reinstall-tree", "lecture.pdf", null, "reinstall tree", treeBody)
                ideas.saveFromBackendJson("""[{"user_id":1,"created_at":"2026-10-04T08:00:00Z",
                    "elite_idea_cards":[{"card_index":0,"snapshot_id":"$ideaId","origin_concept":"physics","meta_idea_name":"reinstall idea","meta_explanation":"saved explanation"}],
                    "elite_idea_cases":[{"card_index":0,"case_title":"reinstall case","case_content":"saved reinstall case","image_data_url":"$imageData"}]}]""", 1, "user1_native-reinstall_elite_ideas_db.json")
                assertTrue(db.knowledgeCardDao().getById(cardId)!!.serverSynced)
                assertTrue(db.knowledgeTreeDao().getById(treeId)!!.serverSynced)
                assertTrue(db.eliteIdeaDao().getById(ideaId)!!.serverSynced)
                marker.writeText("This must disappear during real uninstall")
                // Keep the login persisted so the next phase proves uninstall also removed DataStore.
            } else {
                assertTrue(cards.loadHistoryPage().items.any { it.id == cardId })
                assertEquals(Gson().fromJson(cardBody, JsonObject::class.java),
                    Gson().fromJson(cards.getById(cardId)!!.rawJson, JsonObject::class.java))
                val tree = trees.loadHistoryPage().items.single { it.title == "reinstall tree" }
                assertEquals(Gson().fromJson(treeBody, JsonObject::class.java),
                    Gson().fromJson(trees.loadJsonById(tree.id), JsonObject::class.java))
                assertTrue(ideas.syncRemoteSummaries().any { it.id == ideaId })
                val restored = ideas.getById(ideaId)!!
                val instance = Gson().fromJson(restored.instancesJson, JsonArray::class.java)[0].asJsonObject
                assertEquals("saved reinstall case", instance.get("description").asString)
                val imageUrl = instance.get("image_url").asString
                AuthenticatedHttp.client.newCall(okhttp3.Request.Builder().url(imageUrl).build()).execute().use { reply ->
                    assertEquals(200, reply.code)
                    assertArrayEquals(imageBytes, reply.body!!.bytes())
                }
                val imageResult = context.imageLoader.execute(ImageRequest.Builder(context).data(imageUrl)
                    .memoryCachePolicy(CachePolicy.DISABLED).diskCachePolicy(CachePolicy.DISABLED).build())
                assertTrue("Owned image did not restore through the actual application Coil loader", imageResult is SuccessResult)
                assertEquals(2, (imageResult as SuccessResult).drawable.intrinsicWidth)
                login(2)
                assertNull(cards.getById(cardId))
                assertNull(trees.loadJsonById(tree.id))
                assertNull(ideas.getById(ideaId))
                val otherAccountUrl = imageUrl.toHttpUrl().newBuilder().setQueryParameter("user_id", "2").build()
                AuthenticatedHttp.client.newCall(okhttp3.Request.Builder().url(otherAccountUrl).build()).execute().use { reply ->
                    assertEquals("Another account must not read the image bytes", 404, reply.code)
                }
                session.clearUserSession()
            }
        } catch (failure: Throwable) {
            session.clearUserSession()
            throw failure
        }
    }

    @Test fun committedLostReceiptsRecoverThenFreshPhoneRestoresOnlyItsAccountIncludingImages() = runBlocking {
        require(BackendEndpoints.learning == "http://10.0.2.2:18000/") { "Run with the isolated native acceptance endpoint" }
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val session = UserManager(context)
        session.clearUserSession()
        AuthenticatedHttp.initialize(context)
        var loseReceipt = true
        val client = AuthenticatedHttp.builder().addInterceptor { chain ->
            val request = chain.request()
            chain.proceed(if (loseReceipt && request.method == "POST" && request.url.encodedPath in
                setOf("/api/v1/knowledge-cards/create", "/api/v1/knowledge-maps", "/api/v1/elite-ideas")) {
                request.newBuilder().header("X-Native-Lose-Receipt", "1").build()
            } else request)
        }.build()
        val retrofit = Retrofit.Builder().baseUrl(BackendEndpoints.learning).client(client)
            .addConverterFactory(GsonConverterFactory.create()).build()
        val auth = retrofit.create(ApiService::class.java)
        val api = retrofit.create(LearningApi::class.java)
        suspend fun login(owner: Int) {
            val reply = auth.login(AuthRequest("native-$owner@test", "Native-acceptance-only-2026"))
            assertTrue(reply.isSuccessful)
            val body = requireNotNull(reply.body())
            assertEquals(200, body.code)
            assertEquals(owner, body.user_id)
            session.saveUserSession(owner, requireNotNull(body.token))
        }
        val firstName = "native-first-${UUID.randomUUID()}.db"
        val secondName = "native-second-${UUID.randomUUID()}.db"
        val firstRoot = File(context.filesDir, "native-first-${UUID.randomUUID()}").also { it.mkdirs() }
        val secondRoot = File(context.filesDir, "native-second-${UUID.randomUUID()}").also { it.mkdirs() }
        var first = AppDatabase.build(context, firstName)
        val second = AppDatabase.build(context, secondName)
        suspend fun owner() = session.userIdFlow.first()
        fun cards(db: AppDatabase, root: File) = KnowledgeCardRepository(db.knowledgeCardDao(), File(root, "cards"), api, currentUserId = { owner() })
        fun trees(db: AppDatabase, root: File) = KnowledgeTreeRepository(db.knowledgeTreeDao(), File(root, "trees-cache"),
            File(root, "trees-pending"), api, currentUserId = { owner() })
        fun ideas(db: AppDatabase, root: File) = EliteIdeaRepository(db.eliteIdeaDao(), File(root, "ideas-cache"),
            File(root, "image-cache"), File(root, "legacy-images"), api, BackendEndpoints.learning, currentUserId = { owner() })
        val identity = "native-${UUID.randomUUID()}"
        val cardBody = """{"key_concepts":"class original $identity","user_reflect":"saved reflection"}"""
        val treeBody = """{"id":"root","title":"native tree $identity","children":[{"id":"node","title":"课堂节点"}]}"""
        val bitmap = Bitmap.createBitmap(2, 2, Bitmap.Config.ARGB_8888).also { it.eraseColor(Color.BLUE) }
        val imageBytes = ByteArrayOutputStream().also { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }.toByteArray()
        bitmap.recycle()
        val image = "data:image/png;base64," + Base64.getEncoder().encodeToString(imageBytes)
        val generated = """[{"user_id":1,"created_at":"2026-10-04T08:00:00Z",
            "elite_idea_cards":[{"card_index":0,"snapshot_id":"${identity}_idea","origin_concept":"physics","meta_idea_name":"native idea $identity","meta_explanation":"class idea"}],
            "elite_idea_cases":[{"card_index":0,"case_title":"class case","case_content":"saved case","image_data_url":"$image"}]}]"""
        try {
            login(1)
            val cardId = cards(first, firstRoot).saveNewCard(cardBody, clientRequestId = identity + "_card")
            val treeId = trees(first, firstRoot).saveAndSyncNewTree(1, null, identity,
                "lecture.pdf", null, "native tree", treeBody)
            ideas(first, firstRoot).saveFromBackendJson(generated, 1, "user1_${identity}_elite_ideas_db.json")
            assertFalse(first.knowledgeCardDao().getById(cardId)!!.serverSynced)
            assertFalse(first.knowledgeTreeDao().getById(treeId)!!.serverSynced)
            val pending = first.eliteIdeaDao().getById(identity + "_idea")!!
            assertFalse(pending.serverSynced)
            assertTrue(File(requireNotNull(pending.pendingBodyPath)).isFile)

            // SQL already committed, but every original remains locally because HTTP returned no receipt.
            first.close()
            first = AppDatabase.build(context, firstName)
            loseReceipt = false
            cards(first, firstRoot).compactLegacyPayloads()
            trees(first, firstRoot).syncRemoteSummaries(1)
            ideas(first, firstRoot).syncRemoteSummaries()
            assertTrue(first.knowledgeCardDao().getById(cardId)!!.serverSynced)
            assertTrue(first.knowledgeTreeDao().listAll().single().serverSynced)
            assertTrue(first.eliteIdeaDao().getById(identity + "_idea")!!.serverSynced)
            assertNull(first.eliteIdeaDao().getById(identity + "_idea")!!.pendingBodyPath)
            assertEquals(1, api.getKnowledgeCardSummaries(1).size)
            assertEquals(1, api.getKnowledgeMapSummaries(1).size)
            assertEquals(1, api.getEliteIdeaSummaries(1).size)

            login(2)
            val otherCard = identity + "_other"
            cards(first, firstRoot).saveNewCard("""{"key_concepts":"other private account"}""", clientRequestId = otherCard)
            first.close()
            context.deleteDatabase(firstName)
            assertTrue(firstRoot.deleteRecursively())
            session.clearUserSession()
            assertFalse(context.getDatabasePath(firstName).exists())
            assertTrue(second.knowledgeCardDao().getAll().isEmpty())
            assertTrue(second.knowledgeTreeDao().listAll().isEmpty())
            assertTrue(second.eliteIdeaDao().getAll().isEmpty())

            // Fresh private storage and a fresh login; only server history can provide these records.
            login(1)
            val cardHistory = cards(second, secondRoot).loadHistoryPage()
            assertEquals(listOf(cardId), cardHistory.items.map { it.id })
            assertEquals(Gson().fromJson(cardBody, JsonObject::class.java),
                Gson().fromJson(cards(second, secondRoot).getById(cardId)!!.rawJson, JsonObject::class.java))
            val treeHistory = trees(second, secondRoot).loadHistoryPage()
            assertEquals(1, treeHistory.items.size)
            assertEquals(Gson().fromJson(treeBody, JsonObject::class.java),
                Gson().fromJson(trees(second, secondRoot).loadJsonById(treeHistory.items.single().id), JsonObject::class.java))
            val ideaHistory = ideas(second, secondRoot).syncRemoteSummaries()
            assertEquals(listOf(identity + "_idea"), ideaHistory.map { it.id })
            val restored = ideas(second, secondRoot).getById(identity + "_idea")!!
            val instance = Gson().fromJson(restored.instancesJson, JsonArray::class.java)[0].asJsonObject
            assertEquals("saved case", instance.get("description").asString)
            val imageUrl = instance.get("image_url").asString
            AuthenticatedHttp.client.newCall(okhttp3.Request.Builder().url(imageUrl).build()).execute().use { reply ->
                assertEquals(200, reply.code)
                assertArrayEquals(imageBytes, reply.body!!.bytes())
            }
            val imageResult = context.imageLoader.execute(ImageRequest.Builder(context).data(imageUrl)
                .memoryCachePolicy(CachePolicy.DISABLED).diskCachePolicy(CachePolicy.DISABLED).build())
            assertTrue("Actual application Coil loader did not retrieve owned image", imageResult is SuccessResult)
            assertEquals(2, (imageResult as SuccessResult).drawable.intrinsicWidth)
            assertNull(cards(second, secondRoot).getById(otherCard))
            login(2)
            assertNull(cards(second, secondRoot).getById(cardId))
            assertNull(trees(second, secondRoot).loadJsonById(treeHistory.items.single().id))
            assertNull(ideas(second, secondRoot).getById(identity + "_idea"))
        } finally {
            session.clearUserSession()
            first.close(); second.close()
            context.deleteDatabase(firstName); context.deleteDatabase(secondName)
            firstRoot.deleteRecursively(); secondRoot.deleteRecursively()
        }
    }
}
