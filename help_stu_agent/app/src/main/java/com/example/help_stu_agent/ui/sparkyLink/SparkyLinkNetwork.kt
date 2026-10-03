package com.example.help_stu_agent.ui.sparkyLink

import okhttp3.OkHttpClient
import okhttp3.logging.HttpLoggingInterceptor
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.util.concurrent.TimeUnit

object SparkyLinkNetwork {

    private val logging = HttpLoggingInterceptor().apply {
        redactHeader("Authorization")
        level = HttpLoggingInterceptor.Level.BASIC
    }

    private val client = com.example.help_stu_agent.data.net.AuthenticatedHttp.builder()
        .addInterceptor(logging)
        .connectTimeout(60, TimeUnit.SECONDS)
        .readTimeout(180, TimeUnit.SECONDS) // AI 生成任务耗时较长，增加读取超时时间
        .writeTimeout(60, TimeUnit.SECONDS)
        .build()

    private val BASE_URL = com.example.help_stu_agent.data.net.BackendEndpoints.gateway

    val api: SparkyLinkApi by lazy {
        Retrofit.Builder()
            .baseUrl(BASE_URL)
            .client(client)
            .addConverterFactory(GsonConverterFactory.create())
            .build()
            .create(SparkyLinkApi::class.java)
    }
}