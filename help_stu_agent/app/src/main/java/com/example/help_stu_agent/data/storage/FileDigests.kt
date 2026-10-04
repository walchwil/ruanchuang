package com.example.help_stu_agent.data.storage

import java.io.File
import java.security.MessageDigest

internal fun File.sha256(): String {
    val hash = MessageDigest.getInstance("SHA-256")
    inputStream().use { input ->
        val buffer = ByteArray(64 * 1024)
        while (true) {
            val size = input.read(buffer)
            if (size < 0) break
            hash.update(buffer, 0, size)
        }
    }
    return hash.digest().joinToString("") { "%02x".format(it) }
}
