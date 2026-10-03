package com.example.help_stu_agent.data.db

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query
import kotlinx.coroutines.flow.Flow

@Dao
interface KnowledgeCardDao {

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsert(entity: KnowledgeCardEntity)

    @Query("SELECT id,createdAt,pdfDisplayName,pdfUri,category,colorHex,headerTitle,headerSubtitle,footerQuote,CASE WHEN length(CAST(rawJson AS BLOB)) <= 65536 THEN rawJson ELSE '' END AS rawJson,CASE WHEN rawJson != '' THEN 0 ELSE serverSynced END AS serverSynced,userId,serverRevision FROM knowledge_cards ORDER BY createdAt DESC")
    fun observeAll(): Flow<List<KnowledgeCardEntity>>

    @Query("SELECT id,createdAt,pdfDisplayName,pdfUri,category,colorHex,headerTitle,headerSubtitle,footerQuote,CASE WHEN length(CAST(rawJson AS BLOB)) <= 65536 THEN rawJson ELSE '' END AS rawJson,CASE WHEN rawJson != '' THEN 0 ELSE serverSynced END AS serverSynced,userId,serverRevision FROM knowledge_cards WHERE userId = :userId OR userId IS NULL ORDER BY createdAt DESC")
    fun observeForUser(userId: Int?): Flow<List<KnowledgeCardEntity>>

    @Query("SELECT id,createdAt,pdfDisplayName,pdfUri,category,colorHex,headerTitle,headerSubtitle,footerQuote,CASE WHEN length(CAST(rawJson AS BLOB)) <= 65536 THEN rawJson ELSE '' END AS rawJson,CASE WHEN rawJson != '' THEN 0 ELSE serverSynced END AS serverSynced,userId,serverRevision FROM knowledge_cards ORDER BY createdAt DESC")
    suspend fun getAll(): List<KnowledgeCardEntity>

    // Only acknowledged, empty-body summaries can be recovered from the server.
    @Query("""
        DELETE FROM knowledge_cards WHERE userId = :userId AND serverSynced = 1 AND rawJson = ''
        AND id NOT IN (:protectedIds) AND id NOT IN (
            SELECT id FROM knowledge_cards WHERE userId = :userId AND serverSynced = 1 AND rawJson = ''
            ORDER BY createdAt DESC, id DESC LIMIT :maxRecords
        )
    """)
    suspend fun pruneSyncedMetadata(userId: Int, maxRecords: Int, protectedIds: List<String>)

    @Query("SELECT id,createdAt,pdfDisplayName,pdfUri,category,colorHex,headerTitle,headerSubtitle,footerQuote,CASE WHEN length(CAST(rawJson AS BLOB)) <= 65536 THEN rawJson ELSE '' END AS rawJson,CASE WHEN rawJson != '' THEN 0 ELSE serverSynced END AS serverSynced,userId,serverRevision FROM knowledge_cards WHERE id = :id LIMIT 1")
    suspend fun getById(id: String): KnowledgeCardEntity?

    // Large pending facts stay in SQLite until acknowledged; never place them in a CursorWindow row.
    @Query("SELECT length(CAST(rawJson AS BLOB)) FROM knowledge_cards WHERE id = :id")
    suspend fun bodyLength(id: String): Long?

    @Query("SELECT substr(CAST(rawJson AS BLOB), :start, :size) FROM knowledge_cards WHERE id = :id")
    suspend fun bodyChunk(id: String, start: Long, size: Int): ByteArray?

    @Query("DELETE FROM knowledge_cards WHERE id = :id")
    suspend fun deleteById(id: String)

    @Query("DELETE FROM knowledge_cards")
    suspend fun clearAll()
}
