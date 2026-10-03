package com.example.help_stu_agent.data.repo

import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.time.Instant
import java.time.LocalDateTime
import java.time.ZoneId

class EliteIdeaCacheTest {
    @get:Rule val temporaryFolder = TemporaryFolder()

    @Test fun retainsHistoricalDateAndUsesRemoteImageAfterCacheEviction() {
        val historical = Instant.parse("2026-09-01T09:00:00Z").toEpochMilli()
        val legacyLocal = LocalDateTime.parse("2026-09-01T09:00:00").atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()
        assertEquals(legacyLocal, eliteIdeaCreatedAt(null, "2026-09-01 09:00:00", null, 9999))
        assertEquals(historical, eliteIdeaCreatedAt("2026-09-01T09:00:00Z", null, null, 9999))
        assertEquals(historical, eliteIdeaCreatedAt("bad", "", historical, 9999))
        assertEquals(9999L, eliteIdeaCreatedAt(null, null, null, 9999))
        val local = temporaryFolder.newFile("image.png")
        val remote = "https://example.com/image.png"
        assertEquals(local, resolveEliteIdeaImage(local.absolutePath, remote))
        assertTrue(local.delete())
        assertEquals(remote, resolveEliteIdeaImage(local.absolutePath, remote))
        assertNull(resolveEliteIdeaImage(local.absolutePath, ""))
    }
}
