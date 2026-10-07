package com.example.help_stu_agent.ui.uploadPdf

import com.google.gson.Gson
import java.io.File
import java.io.IOException
import java.io.InputStream
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.async
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.yield
import kotlinx.coroutines.withTimeout
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class PdfTaskStorageTest {
    @get:Rule val folder = TemporaryFolder()
    private fun task(id: String = "original-work") = PdfTask(id, 7, "content://original/pdf", "课堂😀.pdf", "2026-10-03")

    @Test fun sourcePermissionReferencesSurviveSharedInputsRestartAndFailedCopies() {
        val directory = folder.newFolder("permission-references")
        val storage = PdfTaskStorage(directory)
        val shared = task("one")
        storage.reserve(listOf(shared, shared.copy(requestId = "two", userId = 8)))
        storage.ensureInput("one", 7) { "original".byteInputStream() }
        assertEquals(setOf(shared.sourceUri), PdfTaskStorage(directory).requiredSourceUris())
        assertThrows(IOException::class.java) { storage.ensureInput("two", 8) { throw IOException("provider unavailable") } }
        assertEquals(setOf(shared.sourceUri), storage.requiredSourceUris())
        storage.ensureInput("two", 8) { "original".byteInputStream() }
        assertTrue(storage.requiredSourceUris().isEmpty())
        File(directory, "two.pdf").writeText("different")
        assertEquals(setOf(shared.sourceUri), storage.requiredSourceUris())
        storage.forgetTerminal(storage.cancel("two", 8))
        assertTrue(storage.requiredSourceUris().isEmpty())
        File(directory, "one.pdf").delete()
        assertEquals(setOf(shared.sourceUri), storage.requiredSourceUris())
    }

    @Test fun unreadableManifestsOrTasksCannotAuthorizeGrantRelease() {
        val directory = folder.newFolder("permission-damage")
        val storage = PdfTaskStorage(directory)
        storage.reserve(listOf(task()))
        storage.ensureInput("original-work", 7) { "original".byteInputStream() }
        val manifest = File(directory, "batch-7-corrupt.json")
        manifest.writeText("{")
        assertThrows(Exception::class.java) { storage.requiredSourceUris() }
        manifest.delete()
        File(directory, "unknown.task.pending").writeText("{")
        assertThrows(Exception::class.java) { storage.requiredSourceUris() }
    }
    private class Backend(private val original: ByteArray) {
        val calls = linkedMapOf<String, Int>()
        var owner: Int? = 7
        var failAt: String? = null
        var switchAfterTree = false
        fun call(step: String) {
            calls[step] = (calls[step] ?: 0) + 1
            if (failAt == step) throw IOException("$step unavailable")
        }
        fun actions() = PdfTaskActions(
            currentUser = { owner }, openSource = { call("sourceInput"); original.inputStream() },
            createSource = { t -> call("source"); assertEquals(7, t.userId); 21 },
            generateTree = { t, f -> call("tree"); assertArrayEquals(original, f.readBytes()); if (switchAfterTree) owner = 8; "{\"title\":\"tree\"}" },
            saveTree = { t, _ -> call("saveTree"); assertEquals(7, t.userId); "server_22" },
            generateHandout = { t, f -> call("handout"); assertArrayEquals(original, f.readBytes()); "user7_${t.requestId}_handout.json" },
            generateElite = { t, _ -> call("elite"); "user7_${t.requestId}_elite_ideas_db.json" },
            generateBrief = { _, _ -> call("brief"); "{\"key_concepts\":\"lesson\"}" },
            saveElite = { t, _ -> call("saveElite"); assertEquals(7, t.userId) },
            saveCard = { t, body -> call("saveCard"); assertTrue(body.contains("lesson")); "${t.requestId}_card" },
            finishSource = { t -> call("finish"); assertEquals(21, t.sourceDocId) }
        )
    }

    @Test fun batchIdentitySurvivesRetryMidnightAndDoesNotReplaceLaterCheckpoints() {
        val directory = folder.newFolder("batch-identities")
        val items = listOf("content://one" to "one.pdf", "content://two" to "two.pdf")
        val storage = PdfTaskStorage(directory)
        val first = storage.reserveBatch("selection", 7, items, "2026-10-03")
        storage.ensureInput(first[0].requestId, 7) { "pdf".byteInputStream() }
        storage.update(first[0].requestId, 7) { it.copy(sourceDocId = 23) }
        val restarted = PdfTaskStorage(directory)
        val second = restarted.reserveBatch("selection", 7, items, "2026-10-04")
        assertEquals(first, second)
        assertEquals(23, restarted.read(first[0].requestId)!!.sourceDocId)
        assertEquals("2026-10-03", second[0].uploadDate)
        assertThrows(IllegalArgumentException::class.java) {
            restarted.reserveBatch("selection", 7, items.reversed(), "2026-10-04")
        }
        assertEquals(first.map { it.requestId }.toSet(), restarted.tasks().map { it.requestId }.toSet())
        val other = restarted.reserveBatch("selection", 8, items, "2026-10-04")
        assertTrue(other.none { candidate -> first.any { it.requestId == candidate.requestId } })
    }

    @Test fun wholeBatchRecoversAfterPartialTaskWritesAndRetirementCannotResurrectTasks() {
        val directory = folder.newFolder("batch-partial")
        val items = listOf("content://one" to "one.pdf", "content://two" to "two.pdf", "content://three" to "three.pdf")
        val secondId = java.util.UUID.nameUUIDFromBytes("7|partial|1".toByteArray(Charsets.UTF_8)).toString()
        val blocker = File(directory, "$secondId.task.pending")
        assertTrue(blocker.mkdir())
        val storage = PdfTaskStorage(directory)
        assertThrows(IOException::class.java) { storage.reserveBatch("partial", 7, items, "2026-10-03") }
        val manifest = File(directory, "batch-7-partial.json")
        assertTrue(manifest.exists())
        val saved = Gson().fromJson(manifest.readText(), PdfBatch::class.java)
        assertEquals(3, saved.tasks.size)
        // Recovery can proceed past damaged evidence to the third accepted task.
        val recovered = PdfTaskStorage(directory)
        assertEquals(2, recovered.tasks().size)
        assertTrue(blocker.exists())
        assertTrue(blocker.renameTo(File(directory, "$secondId.task.damaged")))
        assertEquals(3, PdfTaskStorage(directory).tasks().size)
        recovered.forgetTerminal(recovered.cancel(saved.tasks[0].requestId, 7))
        val retired = Gson().fromJson(manifest.readText(), PdfBatch::class.java)
        assertEquals(listOf(saved.tasks[0].requestId), retired.terminalIds)
        assertEquals(saved.tasks.drop(1).map { it.requestId }.toSet(), PdfTaskStorage(directory).tasks().map { it.requestId }.toSet())
        assertEquals(2, recovered.reserveBatch("partial", 7, items, "2026-10-04").size)
        saved.tasks.drop(1).forEach { recovered.forgetTerminal(recovered.cancel(it.requestId, 7)) }
        assertFalse(manifest.exists())
        assertTrue(PdfTaskStorage(directory).tasks().isEmpty())
        assertTrue(File(directory, "$secondId.task.damaged").exists())
    }

    @Test fun interruptedBatchCommitPromotesValidIntentAndRetainsBrokenNewerEvidence() {
        val directory = folder.newFolder("batch-checkpoint")
        val storage = PdfTaskStorage(directory)
        val original = storage.reserveBatch("pending", 7, listOf("content://one" to "one.pdf"), "2026-10-03").single()
        val manifest = File(directory, "batch-7-pending.json")
        val interrupted = File(directory, "${manifest.name}.pending")
        assertTrue(manifest.renameTo(interrupted))
        assertTrue(File(directory, "${original.requestId}.task").delete())
        assertEquals(original, PdfTaskStorage(directory).tasks().single())
        assertTrue(manifest.exists())
        interrupted.writeText("partial newer checkpoint")
        assertEquals(original, PdfTaskStorage(directory).tasks().single())
        assertEquals("partial newer checkpoint", directory.listFiles()!!.single { it.name.startsWith("${interrupted.name}.damaged-") }.readText())
        storage.forgetTerminal(storage.cancel(original.requestId, 7))
        assertTrue(PdfTaskStorage(directory).tasks().isEmpty())
        assertFalse(manifest.exists())
    }

    @Test fun failedAttemptReleasesExecutionForNextTaskAndRetainsOriginalForLaterRetry() = runBlocking {
        withTimeout(5000) {
            val directory = folder.newFolder("independent-attempts")
            val storage = PdfTaskStorage(directory)
            val tasks = storage.reserveBatch("attempts", 7, listOf("content://bad" to "bad.pdf", "content://good" to "good.pdf"), "2026-10-03")
            val bad = Backend("bad pdf".toByteArray()).apply { failAt = "handout" }
            val good = Backend("good pdf".toByteArray())
            val entered = CompletableDeferred<Unit>()
            val release = CompletableDeferred<Unit>()
            val first = async {
                try {
                    withPdfAttempt {
                        entered.complete(Unit)
                        release.await()
                        resumePdfTask(storage, tasks[0].requestId, 7, bad.actions())
                    }
                    false
                } catch (_: IOException) { true }
            }
            entered.await()
            val next = async { withPdfAttempt { resumePdfTask(storage, tasks[1].requestId, 7, good.actions()) } }
            yield()
            assertTrue(good.calls.isEmpty()) // Attempts do not concurrently run model pipelines.
            release.complete(Unit)
            assertTrue(first.await())
            val completed = next.await()
            assertEquals("completed", completed.state)
            storage.forgetTerminal(completed)
            assertTrue(File(directory, "${tasks[0].requestId}.pdf").exists())
            bad.failAt = null
            val resumed = withPdfAttempt { resumePdfTask(PdfTaskStorage(directory), tasks[0].requestId, 7, bad.actions()) }
            assertEquals(1, bad.calls["tree"])
            assertEquals(2, bad.calls["handout"])
            storage.forgetTerminal(resumed)
            assertTrue(PdfTaskStorage(directory).tasks().isEmpty())
            assertTrue(directory.listFiles()!!.isEmpty())
        }
    }

    @Test fun copiedOriginalAndCompletedStagesSurviveLostUriAndRepositoryRestart() = runBlocking {
        val directory = folder.newFolder("pending")
        val storage = PdfTaskStorage(directory)
        val source = ByteArray(3 * 1024 * 1024) { (it % 251).toByte() }
        val task = task()
        storage.reserve(listOf(task))
        var closed = false
        var largestRead = 0
        storage.ensureInput(task.requestId, 7) { object : java.io.ByteArrayInputStream(source) {
            override fun read(b: ByteArray, offset: Int, length: Int): Int {
                largestRead = maxOf(largestRead, length); return super.read(b, offset, length)
            }
            override fun close() { closed = true; super.close() }
        } }
        assertTrue(closed)
        assertEquals(64 * 1024, largestRead)
        val backend = Backend(source).apply { failAt = "handout" }
        try { resumePdfTask(storage, task.requestId, 7, backend.actions()); fail("expected outage") } catch (_: IOException) { }
        assertEquals("server_22", storage.read(task.requestId)!!.treeId)
        assertTrue(File(directory, "${task.requestId}.pdf").exists())
        backend.failAt = null
        val restarted = PdfTaskStorage(directory)
        val result = resumePdfTask(restarted, task.requestId, 7, backend.actions().copy(openSource = { throw IOException("URI revoked") }))
        assertEquals("completed", result.state)
        assertEquals(1, backend.calls["source"])
        assertEquals(1, backend.calls["tree"])
        assertEquals(2, backend.calls["handout"])
        assertFalse(backend.calls.containsKey("sourceInput"))
        assertFalse(File(directory, "${task.requestId}.pdf").exists())
        assertFalse(File(directory, "${task.requestId}.brief.json").exists())
        val previous = backend.calls.toMap()
        // Process exits after the completion receipt but before WorkManager records success.
        assertEquals(result, resumePdfTask(PdfTaskStorage(directory), task.requestId, 7, backend.actions()))
        assertEquals(previous, backend.calls)
        restarted.forgetTerminal(result)
        assertTrue(restarted.tasks().isEmpty())
    }

    @Test fun briefAndCardCheckpointsPreventRegenerationWhenLaterSaveOrStatusFails() = runBlocking {
        val directory = folder.newFolder()
        val storage = PdfTaskStorage(directory)
        val task = task("late-failure")
        storage.reserve(listOf(task))
        val backend = Backend(byteArrayOf(1, 2, 3)).apply { failAt = "saveCard" }
        try { resumePdfTask(storage, task.requestId, 7, backend.actions()); fail("expected save failure") } catch (_: IOException) { }
        assertTrue(File(directory, "${task.requestId}.brief.json").isFile)
        assertNull(storage.read(task.requestId)!!.cardId)
        backend.failAt = "finish"
        try { resumePdfTask(PdfTaskStorage(directory), task.requestId, 7, backend.actions()); fail("expected status failure") } catch (_: IOException) { }
        assertEquals("${task.requestId}_card", storage.read(task.requestId)!!.cardId)
        assertTrue(storage.read(task.requestId)!!.eliteSaved)
        assertTrue(File(directory, "${task.requestId}.pdf").exists())
        backend.failAt = null
        resumePdfTask(PdfTaskStorage(directory), task.requestId, 7, backend.actions())
        assertEquals(1, backend.calls["brief"])
        assertEquals(2, backend.calls["saveCard"])
        assertEquals(1, backend.calls["tree"])
        assertEquals(1, backend.calls["saveElite"])
        assertEquals(2, backend.calls["finish"])
    }

    @Test fun workflowPublishesEliteBeforeTreeAndBriefAndResumesWithoutLegacyGeneration() = runBlocking {
        withTimeout(5000) {
            val directory = folder.newFolder("workflow-partial")
            val storage = PdfTaskStorage(directory)
            val request = task("workflow")
            storage.reserve(listOf(request))
            val backend = Backend(byteArrayOf(1, 2, 3))
            val published = CompletableDeferred<Unit>()
            val release = CompletableDeferred<Unit>()
            val job = "a".repeat(64)
            val actions = backend.actions().copy(workflow = { _, _, emit ->
                emit(PdfWorkflowUpdate(job))
                emit(PdfWorkflowUpdate(job, "handout", "{\"filename\":\"user7_workflow_handout.json\"}"))
                emit(PdfWorkflowUpdate(job, "elite", "{\"filename\":\"user7_workflow_elite_ideas_db.json\"}"))
                published.complete(Unit)
                release.await()
                throw IOException("phone disconnected before other modules finished")
            })
            val attempt = async {
                try { resumePdfTask(storage, request.requestId, 7, actions); false }
                catch (_: IOException) { true }
            }
            published.await()
            val partial = storage.requireTask(request.requestId, 7)
            assertTrue(partial.eliteSaved)
            assertNull(partial.cardId)
            assertNull(partial.treeId)
            assertEquals(job, partial.workflowJobId)
            assertEquals(1, backend.calls["saveElite"])
            assertTrue(File(directory, "workflow.pdf").exists())
            release.complete(Unit)
            assertTrue(attempt.await())
            val resumed = actions.copy(workflow = { accepted, _, emit ->
                assertEquals(job, accepted.workflowJobId)
                emit(PdfWorkflowUpdate(job, "tree", "{\"title\":\"tree\"}"))
                emit(PdfWorkflowUpdate(job, "brief", "{\"key_concepts\":\"lesson\"}"))
                true
            })
            val done = resumePdfTask(PdfTaskStorage(directory), request.requestId, 7, resumed)
            assertEquals("completed", done.state)
            assertEquals(1, backend.calls["saveElite"])
            assertEquals(1, backend.calls["saveCard"])
            assertFalse(listOf("tree", "handout", "elite", "brief").any { backend.calls.containsKey(it) })
            assertFalse(File(directory, "workflow.pdf").exists())
        }
    }

    @Test fun acceptedWorkflowCannotFallbackOrWriteResultsToAnotherLogin() = runBlocking {
        val directory = folder.newFolder("workflow-account")
        val storage = PdfTaskStorage(directory)
        val request = task("workflow-account")
        storage.reserve(listOf(request))
        val backend = Backend(byteArrayOf(1))
        val job = "b".repeat(64)
        val actions = backend.actions().copy(workflow = { _, _, emit ->
            emit(PdfWorkflowUpdate(job))
            backend.owner = 8
            emit(PdfWorkflowUpdate(job, "tree", "{\"title\":\"original owner\"}"))
            true
        })
        try { resumePdfTask(storage, request.requestId, 7, actions); fail("account switch accepted") }
        catch (_: IOException) { }
        assertEquals(job, storage.requireTask(request.requestId, 7).workflowJobId)
        assertFalse(backend.calls.containsKey("saveTree"))
        backend.owner = 7
        try { resumePdfTask(storage, request.requestId, 7, actions.copy(workflow = { _, _, _ -> false })); fail("workflow fell back") }
        catch (_: IllegalArgumentException) { }
        assertFalse(backend.calls.containsKey("tree"))
    }

    @Test fun differentPdfAttemptsProceedWhileSameIdentityWaits() = runBlocking {
        withTimeout(5000) {
            val entered = CompletableDeferred<Unit>()
            val release = CompletableDeferred<Unit>()
            val first = async { withPdfAttempt("7|one") { entered.complete(Unit); release.await() } }
            entered.await()
            val duplicate = async { withPdfAttempt("7|one") { "duplicate" } }
            assertEquals("second", withPdfAttempt("7|two") { "second" })
            assertFalse(duplicate.isCompleted)
            release.complete(Unit)
            first.await()
            assertEquals("duplicate", duplicate.await())
        }
    }

    @Test fun accountSwitchRetainsLateTreeForOriginalOwnerAndCancellationNeverResurrectsWork() = runBlocking {
        val directory = folder.newFolder()
        val storage = PdfTaskStorage(directory)
        val task = task("account-switch")
        storage.reserve(listOf(task))
        val backend = Backend(byteArrayOf(3, 2, 1)).apply { switchAfterTree = true }
        try { resumePdfTask(storage, task.requestId, 7, backend.actions()); fail("account switch accepted") } catch (_: IOException) { }
        assertEquals("server_22", storage.read(task.requestId)!!.treeId)
        assertEquals(1, backend.calls["saveTree"])
        assertFalse(backend.calls.containsKey("handout"))
        val taskBytes = File(directory, "${task.requestId}.task").readBytes()
        try { resumePdfTask(storage, task.requestId, 8, backend.actions()); fail("wrong owner accepted") } catch (_: IOException) { }
        assertArrayEquals(taskBytes, File(directory, "${task.requestId}.task").readBytes())
        backend.owner = 7
        val cancelled = storage.cancel(task.requestId, 7)
        val calls = backend.calls.toMap()
        try { resumePdfTask(storage, task.requestId, 7, backend.actions()); fail("cancelled task ran") } catch (_: CancellationException) { }
        assertEquals(calls, backend.calls)
        assertTrue(File(directory, "${task.requestId}.pdf").exists())
        storage.forgetTerminal(cancelled)
        assertFalse(File(directory, "${task.requestId}.pdf").exists())
        assertNull(storage.read(task.requestId))
    }

    @Test fun fullyWrittenInputsAndCheckpointsRecoverButMalformedEvidenceIsPreserved() {
        val directory = folder.newFolder()
        val storage = PdfTaskStorage(directory)
        val task = task("commit-gap")
        storage.reserve(listOf(task))
        // Atomic PDF move succeeded; ready checkpoint/WorkManager enqueue had not happened yet.
        File(directory, "${task.requestId}.pdf").writeText("complete original")
        val prepared = PdfTaskStorage(directory).ensureInput(task.requestId, 7) { throw IOException("URI absent") }.first
        assertEquals("ready", prepared.state)
        val pendingCheckpoint = File(directory, "${task.requestId}.task.pending")
        pendingCheckpoint.writeText(Gson().toJson(prepared.copy(sourceDocId = 44)))
        assertEquals(44, PdfTaskStorage(directory).read(task.requestId)!!.sourceDocId)
        assertFalse(pendingCheckpoint.exists())
        storage.saveBrief(task.requestId, 7, "{\"key_concepts\":\"durable\"}")
        val brief = File(directory, "${task.requestId}.brief.json")
        assertTrue(brief.renameTo(File(directory, "${brief.name}.pending")))
        assertTrue(PdfTaskStorage(directory).readBrief(task.requestId, 7)!!.contains("durable"))
        brief.writeText(brief.readText().replace("durable", "changed"))
        val damaged = brief.readBytes()
        assertThrows(IllegalArgumentException::class.java) { storage.readBrief(task.requestId, 7) }
        assertArrayEquals(damaged, brief.readBytes())
        pendingCheckpoint.writeText("{interrupted")
        val original = File(directory, "${task.requestId}.pdf").readBytes()
        assertEquals(45, storage.update(task.requestId, 7) { it.copy(sourceDocId = 45) }.sourceDocId)
        assertEquals("{interrupted", directory.listFiles()!!.single { it.name.startsWith("${task.requestId}.task.damaged-") }.readText())
        assertArrayEquals(original, File(directory, "${task.requestId}.pdf").readBytes())
        File(directory, "unknown.task").writeText("{legacy")
        File(directory, "unknown.pdf").writeText("unknown owner")
        assertEquals(1, storage.tasks().size)
        assertEquals("unknown owner", File(directory, "unknown.pdf").readText())
    }

    @Test fun changedOrMissingCommittedOriginalCannotBeSubstitutedAndPartialCopyStaysUnpublished() {
        val directory = folder.newFolder()
        val storage = PdfTaskStorage(directory)
        val task = task("immutable-input")
        storage.reserve(listOf(task))
        val file = storage.ensureInput(task.requestId, 7) { "original".byteInputStream() }.second
        file.writeText("changed!")
        assertThrows(IOException::class.java) { storage.ensureInput(task.requestId, 7) { fail("changed source was read"); null } }
        assertEquals("changed!", file.readText())
        file.delete()
        assertThrows(IOException::class.java) { storage.ensureInput(task.requestId, 7) { fail("missing durable source was replaced"); null } }
        assertThrows(IllegalArgumentException::class.java) { storage.reserve(listOf(task.copy(userId = 8))) }
        assertThrows(IllegalArgumentException::class.java) { storage.reserve(listOf(task("../escape"))) }
        val copying = task("partial")
        storage.reserve(listOf(copying))
        var closed = false
        val input = object : InputStream() {
            var read = 0
            override fun read(): Int { if (read++ >= 10) throw IOException("source disconnected"); return 1 }
            override fun close() { closed = true }
        }
        assertThrows(IOException::class.java) { storage.ensureInput(copying.requestId, 7) { input } }
        assertTrue(closed)
        assertEquals("copying", storage.read(copying.requestId)!!.state)
        assertTrue(File(directory, "${copying.requestId}.pdf.pending").exists())
        assertFalse(File(directory, "${copying.requestId}.pdf").exists())
    }
}
