package com.example.help_stu_agent.data.db

import androidx.room.Entity
import androidx.room.PrimaryKey
import androidx.room.ColumnInfo
import androidx.room.Index

@Entity(tableName = "knowledge_tree", indices = [Index(value = ["userId", "createdAt"])])
data class KnowledgeTreeEntity(
    @PrimaryKey val id: String,
    val title: String,
    val createdAt: Long,
    val pdfDisplayName: String?,
    val pdfUri: String?,      // 可选：content://...
    val jsonPath: String,
    val nodeCount: Int? = null,
    val summary: String? = null,
    val userId: Int? = null,
    val sourceDocId: Int? = null,
    @ColumnInfo(defaultValue = "0") val serverSynced: Boolean = false,
    val serverRevision: String? = null
)
