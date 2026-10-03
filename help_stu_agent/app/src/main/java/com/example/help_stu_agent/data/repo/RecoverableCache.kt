package com.example.help_stu_agent.data.repo

import java.io.File

/** Only call for files whose complete body can be recovered from the server. */
internal fun pruneRecoverableJsonCache(
    directory: File, maxFiles: Int, maxBytes: Long, protectedPaths: Set<String> = emptySet(), extensions: Set<String> = setOf("json")
) {
    var count = 0
    var bytes = 0L
    directory.listFiles { file -> file.isFile && file.extension.lowercase() in extensions }
        ?.sortedByDescending { it.lastModified() }
        ?.forEach { file ->
            // Legacy pending uploads may still be in cacheDir: never evict their only copy.
            if (file.absolutePath in protectedPaths) return@forEach
            val size = file.length()
            if (count >= maxFiles || size > maxBytes - bytes) {
                if (file.delete()) return@forEach
            }
            count++
            bytes += size
        }
}
