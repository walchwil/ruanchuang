package com.example.help_stu_agent.data.repo

import java.io.File
import java.io.InputStream
import java.io.IOException
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class MeetingAudioStorageTest {
    @get:Rule val temporaryFolder = TemporaryFolder()

    @Test fun pendingJobsSurviveRestartAndCachePruningWithoutChangingOwner() {
        val pending = temporaryFolder.newFolder("pending")
        val completed = temporaryFolder.newFolder("completed")
        val legacy = temporaryFolder.newFolder("legacy")
        val storage = MeetingAudioStorage(pending, completed, legacy)
        val task = MeetingAudioTask("stable-audio", 7, "mp3", 2700, "copying")
        storage.reserve(task)
        val audio = storage.copyPending(byteArrayOf(1, 2, 3).inputStream(), task.id, task.extension)
        // Simulate interruption after the copy but before ready/enqueue.
        val restarted = MeetingAudioStorage(pending, completed, legacy)
        assertEquals(task, restarted.tasks().single())
        restarted.markReady(task)
        File(legacy, "unknown-old.m4a").writeText("unproven transcription")
        repeat(8) { index -> File(completed, "done-$index.m4a").writeBytes(ByteArray(10)) }
        restarted.pruneCompleted(maxFiles = 5, maxBytes = 35)
        assertTrue(audio.exists())
        assertEquals(7, restarted.tasks().single().userId)
        assertEquals("ready", restarted.tasks().single().state)
        assertEquals(1, legacy.listFiles()?.size)
        assertEquals(3, completed.listFiles()?.size)
        assertTrue(completed.listFiles()!!.sumOf { it.length() } <= 35)
        val staged = restarted.stageCompleted(audio)!!
        assertTrue(audio.exists()) // Caller has not yet committed its Room update.
        assertArrayEquals(byteArrayOf(1, 2, 3), staged.readBytes())
        assertTrue(restarted.releaseCompletedInput(audio))
        restarted.acknowledgeTask(task.id)
        assertTrue(restarted.tasks().isEmpty())
        assertFalse(audio.exists())
    }

    @Test fun interruptedImportPreservesPreviousCompleteCopyAndNeverPublishesPartialAudio() {
        val pending = temporaryFolder.newFolder("pending")
        val storage = MeetingAudioStorage(pending, temporaryFolder.newFolder("completed"), temporaryFolder.newFolder("legacy"))
        val task = MeetingAudioTask("interrupted", 7, state = "copying")
        storage.reserve(task)
        val original = storage.copyPending("original".byteInputStream(), task.id)
        val failing = object : InputStream() {
            var reads = 0
            override fun read(): Int { if (reads++ > 2) throw IOException("input disconnected"); return 1 }
        }
        try { storage.copyPending(failing, task.id); fail("Expected input failure") } catch (_: IOException) { }
        assertEquals("original", original.readText())
        assertTrue(File(pending, "interrupted.m4a.pending").exists())
        assertEquals("copying", storage.tasks().single().state)
        storage.pruneCompleted(0, 0)
        assertTrue(original.exists())
    }

    @Test fun cleanupNeverDeletesExternalInputsAndRejectsUnsafeTaskNames() {
        val storage = MeetingAudioStorage(temporaryFolder.newFolder("pending"), temporaryFolder.newFolder("completed"), temporaryFolder.newFolder("legacy"))
        val external = temporaryFolder.newFile("external.m4a").apply { writeText("user original") }
        assertNull(storage.stageCompleted(external))
        assertFalse(storage.releaseCompletedInput(external))
        assertTrue(external.exists())
        val task = MeetingAudioTask("discarded", 7)
        storage.reserve(task)
        val pending = storage.copyPending("user deleted".byteInputStream(), task.id)
        assertTrue(storage.hasTask(task.id))
        storage.discardTask(task.id)
        assertFalse(storage.hasTask(task.id))
        assertFalse(pending.exists())
        assertTrue(external.exists())
        try { storage.reserve(MeetingAudioTask("../escape", 7)); fail("Expected invalid ID") } catch (_: IllegalArgumentException) { }
    }
}
