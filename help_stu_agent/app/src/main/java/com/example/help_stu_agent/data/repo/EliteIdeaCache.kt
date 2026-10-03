package com.example.help_stu_agent.data.repo

import com.example.help_stu_agent.data.net.parseServerTimestamp
import java.io.File
import java.time.LocalDateTime
import java.time.ZoneId

internal fun eliteIdeaCreatedAt(
    cardTimestamp: String?, payloadTimestamp: String?, existingTimestamp: Long?, fallback: Long
): Long {
    for (timestamp in listOf(cardTimestamp, payloadTimestamp)) {
        // Legacy extractor used datetime.now().strftime with no offset; preserve its calendar date.
        // New ISO timestamps carry UTC/offset information and use the shared server parser.
        val value = timestamp?.trim()
        val parsed = if (value?.contains(' ') == true) {
            runCatching {
                LocalDateTime.parse(value.replace(' ', 'T')).atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()
            }.getOrDefault(Long.MIN_VALUE)
        } else parseServerTimestamp(value, Long.MIN_VALUE)
        if (parsed != Long.MIN_VALUE) return parsed
    }
    return existingTimestamp ?: fallback
}

internal fun resolveEliteIdeaImage(localPath: String?, remoteUrl: String?): Any? =
    localPath?.takeIf(String::isNotBlank)?.let(::File)?.takeIf { it.isFile }
        ?: remoteUrl?.takeIf(String::isNotBlank)
