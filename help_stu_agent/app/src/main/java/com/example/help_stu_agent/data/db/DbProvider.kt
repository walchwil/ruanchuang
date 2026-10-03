package com.example.help_stu_agent.data.db

import android.content.Context
object DbProvider {
    fun get(context: Context): AppDatabase {
        // 全局只保留 AppDatabase 的单例，避免同一个文件被两个 Room 实例打开。
        return AppDatabase.getInstance(context)
    }
}
