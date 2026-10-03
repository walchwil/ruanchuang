package com.example.help_stu_agent.ui.uploadPdf

import androidx.work.NetworkType
import androidx.work.WorkInfo
import org.junit.Assert.*
import org.junit.Test
import org.junit.Rule
import org.junit.rules.TemporaryFolder

class PdfWorkQueueTest {
    @get:Rule val folder = TemporaryFolder()
    @Test fun everyQueuedFileKeepsTheSubmittingAccountAndItsOwnInput() {
        val inputs = listOf("content://pdf/one" to "one.pdf", "content://pdf/two" to "two.pdf")
        val storage = PdfTaskStorage(folder.newFolder("accepted"))
        val tasks = storage.reserveBatch("batch", 7, inputs, "2026-10-03")
        val queued = tasks.map { PdfWorkQueue.request(it) }
        assertEquals(2, queued.size)
        assertNotEquals(queued[0].id, queued[1].id)
        queued.zip(inputs).forEachIndexed { index, (request, input) ->
            assertEquals(7, request.workSpec.input.getInt(PdfProcessWorker.KEY_USER_ID, 0))
            assertEquals(input.first, request.workSpec.input.getString(PdfProcessWorker.KEY_URI))
            assertEquals(input.second, request.workSpec.input.getString(PdfProcessWorker.KEY_NAME))
            assertEquals(tasks[index].requestId, request.workSpec.input.getString(PdfProcessWorker.KEY_REQUEST_ID))
            assertTrue(request.workSpec.input.getBoolean(PdfProcessWorker.KEY_DURABLE_TASK, false))
            assertTrue(PdfWorkQueue.accountTag(7) in request.tags)
            assertTrue(PdfWorkQueue.INDEPENDENT_TAG in request.tags)
            assertFalse(PdfWorkQueue.accountTag(8) in request.tags)
            assertEquals(NetworkType.CONNECTED, request.workSpec.constraints.requiredNetworkType)
        }
        val otherAccount = PdfWorkQueue.request(storage.reserveBatch("batch", 8, inputs.take(1), "2026-10-03").single())
        assertEquals(8, otherAccount.workSpec.input.getInt(PdfProcessWorker.KEY_USER_ID, 0))
        assertEquals(7, queued[0].workSpec.input.getInt(PdfProcessWorker.KEY_USER_ID, 0))
    }

    @Test fun replacementWorkKeepsOriginalServerIdentityAndAccountTags() {
        val original = PdfTask("original-request", 7, "content://old/uri", "original.pdf", "2026-10-03")
        val replacement = PdfWorkQueue.request(original)
        assertNotEquals(original.requestId, replacement.id.toString())
        assertEquals(original.requestId, replacement.workSpec.input.getString(PdfProcessWorker.KEY_REQUEST_ID))
        assertTrue(PdfWorkQueue.taskTag(original.requestId) in replacement.tags)
        assertTrue(PdfWorkQueue.accountTag(7) in replacement.tags)
        assertEquals(NetworkType.CONNECTED, replacement.workSpec.constraints.requiredNetworkType)
    }

    @Test fun unknownAccountCannotCreateNewWork() {
        assertThrows(IllegalArgumentException::class.java) {
            PdfWorkQueue.request(PdfTask("unowned", 0, "content://pdf/one", "one.pdf", "2026-10-03"))
        }
    }

    @Test fun legacyDependentWorkCanBeReplacedWithoutDuplicatingTheVisibleTask() {
        fun info(state: WorkInfo.State, independent: Boolean, id: String = "original") = WorkInfo(
            java.util.UUID.randomUUID(), state, setOf(PdfWorkQueue.TAG, PdfWorkQueue.taskTag(id), PdfWorkQueue.accountTag(7)) +
                if (independent) setOf(PdfWorkQueue.INDEPENDENT_TAG) else emptySet())
        val old = info(WorkInfo.State.BLOCKED, false)
        assertFalse(PdfWorkQueue.hasIndependentActiveWork(listOf(old)))
        val replacement = info(WorkInfo.State.ENQUEUED, true)
        assertTrue(PdfWorkQueue.hasIndependentActiveWork(listOf(old, replacement)))
        assertEquals(listOf(replacement), PdfWorkQueue.visibleWork(listOf(old, replacement)))
        val success = info(WorkInfo.State.SUCCEEDED, true)
        assertFalse(PdfWorkQueue.hasIndependentActiveWork(listOf(old, success)))
        assertEquals(listOf(success), PdfWorkQueue.visibleWork(listOf(old, success)))
        val unrelated = info(WorkInfo.State.ENQUEUED, true, "other")
        assertEquals(2, PdfWorkQueue.visibleWork(listOf(old, success, unrelated)).size)
        assertNotEquals(PdfWorkQueue.workName(7, "original"), PdfWorkQueue.workName(8, "original"))
        assertNotEquals(PdfWorkQueue.workName(7, "original"), PdfWorkQueue.workName(7, "other"))
    }

    @Test fun concurrentPreviewsKeepBodyIdentityAndAccountTogether() {
        val expected = (1..4).map { PdfTreeCache.Preview("body-$it", "tree-$it", it) }.toSet()
        val threads = expected.map { value ->
            Thread {
                repeat(1000) { PdfTreeCache.publish(value.json, value.treeId, value.userId) }
            }
        }
        PdfTreeCache.publish("body-1", "tree-1", 1)
        threads.forEach(Thread::start)
        repeat(4000) { assertTrue(PdfTreeCache.state.value in expected) }
        threads.forEach(Thread::join)
        assertTrue(PdfTreeCache.state.value in expected)
    }
}
