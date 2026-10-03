package com.example.help_stu_agent.data.db

import androidx.room.Entity
import androidx.room.ColumnInfo
import androidx.room.Index
import androidx.room.PrimaryKey

@Entity(tableName = "sparky_link_logs", indices = [Index(value = ["stableId"], unique = true)])
data class SparkyLinkLogEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val userId: Int,
    val dateA: String,
    val dateB: String,
    val insight: String,
    val concepts: String,
    val createdAt: Long = System.currentTimeMillis(),
    val stableId: String? = null,
    @ColumnInfo(defaultValue = "0") val serverSynced: Boolean = false,
    val requestJson: String? = null
)
