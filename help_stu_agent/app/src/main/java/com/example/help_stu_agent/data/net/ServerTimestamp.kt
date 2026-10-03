package com.example.help_stu_agent.data.net

import java.time.Instant
import java.time.LocalDateTime
import java.time.ZoneOffset

/** Learning_DB uses UTC but SQL DateTime responses may omit the timezone suffix. */
fun parseServerTimestamp(value: String?, fallback: Long = System.currentTimeMillis()): Long {
    return parseServerInstant(value)?.toEpochMilli() ?: fallback
}

/** Cursor comparisons preserve sub-millisecond server timestamps. */
fun parseServerInstant(value: String?): Instant? {
    if (value.isNullOrBlank()) return null
    return runCatching { Instant.parse(value) }
        .getOrElse {
            runCatching { LocalDateTime.parse(value).toInstant(ZoneOffset.UTC) }.getOrNull()
        }
}
