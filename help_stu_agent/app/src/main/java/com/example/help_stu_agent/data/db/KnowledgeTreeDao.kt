package com.example.help_stu_agent.data.db

import androidx.room.*

@Dao
interface KnowledgeTreeDao {

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsert(entity: KnowledgeTreeEntity)

    @Query("SELECT * FROM knowledge_tree ORDER BY createdAt DESC LIMIT :limit")
    suspend fun listRecent(limit: Int): List<KnowledgeTreeEntity>

    @Query("SELECT * FROM knowledge_tree WHERE userId = :userId OR userId IS NULL ORDER BY createdAt DESC, id DESC LIMIT :limit")
    suspend fun listRecentForUser(userId: Int?, limit: Int): List<KnowledgeTreeEntity>

    @Query("SELECT * FROM knowledge_tree WHERE userId = :userId OR userId IS NULL ORDER BY createdAt DESC, id DESC")
    fun observeForUser(userId: Int?): kotlinx.coroutines.flow.Flow<List<KnowledgeTreeEntity>>

    @Query("DELETE FROM knowledge_tree WHERE userId = :userId AND serverSynced = 1 AND id NOT IN (:protectedIds) AND id NOT IN (SELECT id FROM knowledge_tree WHERE userId = :userId AND serverSynced = 1 ORDER BY createdAt DESC, id DESC LIMIT :maxRecords)")
    suspend fun pruneSyncedMetadata(userId: Int, maxRecords: Int, protectedIds: List<String> = emptyList())

    @Query("SELECT * FROM knowledge_tree WHERE id = :id LIMIT 1")
    suspend fun getById(id: String): KnowledgeTreeEntity?

    @Query("DELETE FROM knowledge_tree WHERE id = :id")
    suspend fun deleteById(id: String)

    @Transaction
    suspend fun acknowledgeUpload(localId: String, serverEntity: KnowledgeTreeEntity) {
        upsert(serverEntity)
        deleteById(localId)
    }

    @Query("SELECT * FROM knowledge_tree ORDER BY createdAt DESC")
    suspend fun listAll(): List<KnowledgeTreeEntity>

    @Query("DELETE FROM knowledge_tree")
    suspend fun clearAll()
}
