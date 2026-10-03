package com.example.help_stu_agent.data.db

import androidx.room.Entity
import androidx.room.ColumnInfo
import androidx.room.Index
import androidx.room.PrimaryKey

@Entity(tableName = "elite_ideas", indices = [Index(value = ["userId", "createdAt"])])
data class EliteIdeaEntity(
    @PrimaryKey val id: String,
    val category: String,
    val title: String,
    val description: String,
    val instancesJson: String,
    val createdAt: Long,
    val userId: Int? = null,
    @ColumnInfo(defaultValue = "0") val serverSynced: Boolean = false,
    @ColumnInfo(defaultValue = "0") val cachedAt: Long = 0,
    val serverRevision: String? = null,
    val pendingBodyPath: String? = null
)
