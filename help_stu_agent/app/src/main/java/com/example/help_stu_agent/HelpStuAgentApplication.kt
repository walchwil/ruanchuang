package com.example.help_stu_agent

import android.app.Application
import coil.ImageLoader
import coil.ImageLoaderFactory
import coil.disk.DiskCache

class HelpStuAgentApplication : Application(), ImageLoaderFactory {
    override fun onCreate() {
        super.onCreate()
        com.example.help_stu_agent.data.net.AuthenticatedHttp.initialize(this)
    }

    override fun newImageLoader(): ImageLoader = ImageLoader.Builder(this)
        .okHttpClient(com.example.help_stu_agent.data.net.AuthenticatedHttp.client)
        .diskCache {
            DiskCache.Builder()
                .directory(cacheDir.resolve("image_cache"))
                .maxSizeBytes(80L * 1024 * 1024)
                .build()
        }
        .build()
}
