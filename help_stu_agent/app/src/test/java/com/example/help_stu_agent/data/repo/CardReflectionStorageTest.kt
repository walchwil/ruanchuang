package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.net.KnowledgeCardSnapshot
import com.example.help_stu_agent.data.sync.deliverCardReflection
import com.google.gson.JsonParser
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException

class CardReflectionStorageTest {
    @get:Rule val temporary = TemporaryFolder()
    private val original = """{"data":{"key_concepts":"first lesson"},"meta":{"title":"kept"}}"""
    private fun reserve(storage: CardReflectionStorage, owner: Int = 7, card: String = "selected") =
        storage.reserve(owner, card, original, "模糊的问题", "2026-10-01")

    @Test fun restartAndChangedCachedContentReuseImmutableInputAndAccountScope() {
        val directory = temporary.newFolder()
        val storage = CardReflectionStorage(directory)
        val task = reserve(storage)
        val restarted = CardReflectionStorage(directory)
        assertEquals(task, restarted.reserve(7, "selected", """{"key_concepts":"remote changed"}""", task.reflection, task.targetDate))
        assertEquals(original, restarted.read(7, task.requestId)!!.originalJson)
        assertTrue(restarted.tasks(8).isEmpty())
        assertNotEquals(task.requestId, reserve(restarted, card = "same-day-other").requestId)
        assertEquals(2, restarted.tasks(7).size)
    }

    @Test fun completeTemporaryInputPromotesWhileDamagedUniqueInputRemains() {
        val directory = temporary.newFolder()
        val storage = CardReflectionStorage(directory)
        val task = reserve(storage)
        val source = directory.listFiles()!!.single()
        val pending = File(directory, source.name + ".pending")
        assertTrue(source.renameTo(pending))
        assertEquals(task, CardReflectionStorage(directory).read(7, task.requestId))
        assertTrue(source.renameTo(pending))
        pending.writeText("broken original")
        assertThrows(IOException::class.java) { storage.read(7, task.requestId) }
        assertTrue(pending.exists())
    }

    private fun reply(task: CardReflectionTask): String = """{
      "reflection_receipt":{"version":1,"user_id":${task.userId},"card_id":"${task.cardId}",
        "client_request_id":"${task.requestId}","user_reflect":"${task.reflection}","original_json":${task.originalJson},
        "original_sha256":"${"a".repeat(64)}","input_sha256":"${"b".repeat(64)}","result_sha256":"${"c".repeat(64)}",
        "superseded":false,"applied_revision":"${"d".repeat(32)}",
        "card":{"id":"${task.cardId}","user_id":${task.userId},"created_at":"2026-10-01T00:00:00Z",
            "raw_json":{"key_concepts":"reflected"},"server_revision":"${"d".repeat(32)}"}}}
    """.trimIndent()

    @Test fun oldProtocolWrongAccountRequestAndRevisionCannotRetireInput() {
        val task = reserve(CardReflectionStorage(temporary.newFolder()))
        assertEquals(task.cardId, validateReflectionReply(task, reply(task)).id)
        for (body in listOf("""{"key_concepts":"old response"}""", reply(task).replace("\"version\":1", "\"version\":0"),
            reply(task).replace("\"user_id\":7", "\"user_id\":8"), reply(task).replace(task.requestId, "another-request"),
            reply(task).replace("\"server_revision\":\"${"d".repeat(32)}\"", "\"server_revision\":\"changed\""),
            reply(task).replace(task.originalJson, "{}"))) {
            assertThrows(Exception::class.java) { validateReflectionReply(task, body) }
        }
    }

    @Test fun offlineAccountSwitchLostResponseAndLocalCommitFailureKeepOriginal() = runBlocking {
        val directory = temporary.newFolder()
        val storage = CardReflectionStorage(directory)
        val task = reserve(storage)
        val card = validateReflectionReply(task, reply(task))
        var owner = 8
        var sends = 0
        val sentIds = mutableListOf<String>()
        val send: suspend (CardReflectionTask) -> KnowledgeCardSnapshot = { input -> sends++; sentIds += input.requestId; card }
        assertFalse(deliverCardReflection(storage, 7, task.requestId, { owner }, send, { _, _ -> fail("wrong account") }))
        assertEquals(0, sends)
        owner = 7
        try {
            deliverCardReflection(storage, 7, task.requestId, { owner }, { input -> sentIds += input.requestId; throw IOException("lost response") }, { _, _ -> })
            fail("should remain pending")
        } catch (_: IOException) { }
        try {
            deliverCardReflection(storage, 7, task.requestId, { owner }, send, { _, _ -> throw IOException("Room unavailable") })
            fail("should remain pending")
        } catch (_: IOException) { }
        assertEquals(task, CardReflectionStorage(directory).read(7, task.requestId))
        assertTrue(deliverCardReflection(storage, 7, task.requestId, { owner }, { input -> owner = 8; send(input) }, { result, accepted ->
            assertEquals(7, result.user_id); assertEquals(task, accepted)
        }))
        assertNull(storage.read(7, task.requestId))
        assertEquals(setOf(task.requestId), sentIds.toSet())
    }
}
