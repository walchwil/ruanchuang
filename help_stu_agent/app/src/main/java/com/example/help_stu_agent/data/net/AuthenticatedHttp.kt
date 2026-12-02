package com.example.help_stu_agent.data.net

import android.content.Context
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.local.dataStore
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.MultipartBody
import okio.Buffer
import com.google.gson.JsonParser
import java.io.IOException

internal fun requestOwners(request: okhttp3.Request): List<String> {
    val owners = mutableListOf<String>()
    for (key in listOf("user_id", "userId")) owners.addAll(request.url.queryParameterValues(key).map { it ?: "null" })
    val body = request.body
    if (body is MultipartBody) {
        body.parts.filter { part -> listOf("user_id", "userId").any { key ->
            part.headers?.get("Content-Disposition")?.contains("name=\"$key\"") == true
        } }.forEach { part ->
            val buffer = Buffer()
            part.body.writeTo(buffer)
            owners.add(buffer.readUtf8())
        }
    } else if (body?.contentType()?.subtype == "json" && !body.isOneShot() && !body.isDuplex()) {
        val buffer = Buffer()
        body.writeTo(buffer)
        val payload = JsonParser().parse(buffer.readUtf8())
        if (payload.isJsonObject) for (key in listOf("user_id", "userId")) {
            payload.asJsonObject.get(key)?.let { owners.add(if (it.isJsonNull) "null" else it.asString) }
        }
    }
    return owners
}

/** Credentials are read together from DataStore, including after an account switch. */
object AuthenticatedHttp {
    @Volatile private var context: Context? = null
    fun initialize(context: Context) { this.context = context.applicationContext }

    private val interceptor = Interceptor { chain ->
        val request = chain.request()
        val trusted = BackendEndpoints.trusts(request.url)
        if (!trusted) {
            chain.proceed(request.newBuilder().removeHeader("Authorization").build())
        } else {
            val appContext = context ?: throw IOException("Session storage unavailable")
            val preferences = runBlocking { appContext.dataStore.data.first() }
            val owner = preferences[UserManager.USER_ID_KEY]
            val token = preferences[UserManager.TOKEN_KEY]
            if (requestOwners(request).any { it != owner?.toString() }) {
                throw IOException("Pending request belongs to another account")
            }
            val authenticated = request.newBuilder().removeHeader("Authorization")
            // Free ngrok endpoints otherwise may return a browser confirmation page.
            if (request.url.host.endsWith(".ngrok-free.app") || request.url.host.endsWith(".ngrok-free.dev")) {
                authenticated.header("ngrok-skip-browser-warning", "1")
            }
            if (!token.isNullOrBlank()) authenticated.header("Authorization", "Bearer $token")
            chain.proceed(authenticated.build())
        }
    }

    fun builder(): OkHttpClient.Builder = OkHttpClient.Builder().addInterceptor(interceptor)
    val client: OkHttpClient by lazy { builder().build() }
}
