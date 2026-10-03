package com.example.help_stu_agent.data.net

import org.junit.Assert.assertEquals
import org.junit.Test
import java.time.Instant

class ServerTimestampTest {
    @Test fun serverNaiveUtcAndOffsetDatesReferToTheSameInstant() {
        val expected = Instant.parse("2026-10-02T09:00:00.123Z").toEpochMilli()
        assertEquals(expected, parseServerTimestamp("2026-10-02T09:00:00.123Z"))
        assertEquals(expected, parseServerTimestamp("2026-10-02T09:00:00.123"))
        assertEquals(expected, parseServerTimestamp("2026-10-02T17:00:00.123+08:00"))
        assertEquals(123L, parseServerTimestamp(null, 123L))
        assertEquals(123L, parseServerTimestamp("invalid", 123L))
    }
}
