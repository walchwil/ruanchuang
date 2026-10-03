package com.example.help_stu_agent.data.repo

import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class RecoverableCacheTest {
    @get:Rule val temporaryFolder = TemporaryFolder()

    @Test fun enforcesBytesAndCountWithoutEvictingPendingOrUnrelatedFiles() {
        val directory = temporaryFolder.newFolder()
        fun cache(name: String, bytes: Int, timestamp: Long): File = File(directory, name).apply {
            writeBytes(ByteArray(bytes))
            assertTrue(setLastModified(timestamp))
        }
        val pending = cache("pending.json", 100, 6000)
        val oversized = cache("oversized.json", 11, 5000)
        val newest = cache("newest.json", 6, 4000)
        val next = cache("next.json", 4, 3000)
        val excess = cache("excess.json", 1, 2000)
        val unrelated = cache("keep.txt", 20, 1000)
        pruneRecoverableJsonCache(directory, 2, 10, setOf(pending.absolutePath))
        assertTrue(pending.exists())
        assertTrue(unrelated.exists())
        assertTrue(newest.exists())
        assertTrue(next.exists())
        assertFalse(oversized.exists())
        assertFalse(excess.exists())
        assertEquals(10L, newest.length() + next.length())
        pruneRecoverableJsonCache(directory, 1, 10, setOf(pending.absolutePath))
        assertTrue(newest.exists())
        assertFalse(next.exists())
        assertTrue(pending.exists())
    }
}
