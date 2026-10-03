package com.example.help_stu_agent.data.db

import androidx.room.Entity
import androidx.room.PrimaryKey
import androidx.room.Index
import androidx.room.ColumnInfo

@Entity(tableName = "photo_logs", indices = [Index(value = ["stableId"], unique = true), Index(value = ["userId", "createdAt"])])
data class PhotoLogEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val userId: Int,
    val fileName: String,
    val localUri: String,
    val createdAt: Long = System.currentTimeMillis(),
    val stableId: String? = null,
    @ColumnInfo(defaultValue = "0") val serverSynced: Boolean = false,
    // Old logs were only inserted after successful analysis. New intents explicitly start false.
    @ColumnInfo(defaultValue = "1") val analysisComplete: Boolean = true,
    @ColumnInfo(defaultValue = "0") val needsAnalysis: Boolean = false,
    val sourceUri: String? = null,
    val sha256: String? = null,
    @ColumnInfo(defaultValue = "0") val byteSize: Long = 0
)
