package com.example.help_stu_agent.ui.openSource

import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory

object OpenSourceNetwork {

    // 模拟器访问本机后端
    // 如果你是真机，把 10.0.2.2 改成你电脑的局域网 IP，比如 192.168.1.20
    private val BASE_URL = com.example.help_stu_agent.data.net.BackendEndpoints.openSource

    val api: OpenSourceApiService by lazy {
        Retrofit.Builder()
            .client(com.example.help_stu_agent.data.net.AuthenticatedHttp.client)
            .baseUrl(BASE_URL)
            .addConverterFactory(GsonConverterFactory.create())
            .build()
            .create(OpenSourceApiService::class.java)
    }
}