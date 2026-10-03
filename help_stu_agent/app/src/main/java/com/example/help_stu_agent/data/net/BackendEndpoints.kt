package com.example.help_stu_agent.data.net

import com.example.help_stu_agent.BuildConfig
import okhttp3.HttpUrl.Companion.toHttpUrl

/** Override these Gradle properties for deployment; defaults preserve the current LAN servers. */
object BackendEndpoints {
    val learning = BuildConfig.LEARNING_API_BASE_URL.trimEnd('/') + "/"
    val gateway = BuildConfig.MAIN_API_BASE_URL.trimEnd('/') + "/"
    val openSource = BuildConfig.OPEN_SOURCE_API_BASE_URL.trimEnd('/') + "/"

    fun trusts(url: okhttp3.HttpUrl): Boolean = listOf(learning, gateway, openSource).any { configured ->
        val backend = configured.toHttpUrl()
        url.scheme == backend.scheme && url.host == backend.host && url.port == backend.port
    }
}
