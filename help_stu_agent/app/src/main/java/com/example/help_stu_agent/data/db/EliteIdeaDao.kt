package com.example.help_stu_agent.data.db

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query
import kotlinx.coroutines.flow.Flow

@Dao
interface EliteIdeaDao {

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insertAll(items: List<EliteIdeaEntity>)

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsert(item: EliteIdeaEntity)

    @Query("SELECT id,category,title,description,'' AS instancesJson,createdAt,userId,CASE WHEN instancesJson != '' OR pendingBodyPath IS NOT NULL THEN 0 ELSE serverSynced END AS serverSynced,cachedAt,serverRevision,pendingBodyPath FROM elite_ideas ORDER BY createdAt DESC")
    fun observeAll(): Flow<List<EliteIdeaEntity>>

    @Query("SELECT id,category,title,description,'' AS instancesJson,createdAt,userId,CASE WHEN instancesJson != '' OR pendingBodyPath IS NOT NULL THEN 0 ELSE serverSynced END AS serverSynced,cachedAt,serverRevision,pendingBodyPath FROM elite_ideas ORDER BY createdAt DESC")
    suspend fun getAll(): List<EliteIdeaEntity>

    @Query("SELECT id,category,title,description,'' AS instancesJson,createdAt,userId,CASE WHEN instancesJson != '' OR pendingBodyPath IS NOT NULL THEN 0 ELSE serverSynced END AS serverSynced,cachedAt,serverRevision,pendingBodyPath FROM elite_ideas WHERE userId = :userId OR userId IS NULL ORDER BY createdAt DESC")
    fun observeForUser(userId: Int?): Flow<List<EliteIdeaEntity>>

    @Query("SELECT id,category,title,description,'' AS instancesJson,createdAt,userId,CASE WHEN instancesJson != '' OR pendingBodyPath IS NOT NULL THEN 0 ELSE serverSynced END AS serverSynced,cachedAt,serverRevision,pendingBodyPath FROM elite_ideas WHERE (userId = :userId OR userId IS NULL) AND createdAt >= :startMillis AND createdAt < :endMillis ORDER BY createdAt DESC")
    fun observeDateForUser(userId: Int?, startMillis: Long, endMillis: Long): Flow<List<EliteIdeaEntity>>

    @Query("SELECT DISTINCT strftime('%Y-%m-%d', createdAt / 1000, 'unixepoch', 'localtime') FROM elite_ideas WHERE userId = :userId OR userId IS NULL ORDER BY createdAt DESC")
    fun reportDatesForUser(userId: Int?): Flow<List<String>>

    @Query("DELETE FROM elite_ideas WHERE userId = :userId AND serverSynced = 1 AND instancesJson = '' AND pendingBodyPath IS NULL AND id NOT IN (:protectedIds) AND id NOT IN (SELECT id FROM elite_ideas WHERE userId = :userId AND serverSynced = 1 AND instancesJson = '' AND pendingBodyPath IS NULL ORDER BY cachedAt DESC, id DESC LIMIT :maxRecords)")
    suspend fun pruneSyncedMetadata(userId: Int, maxRecords: Int, protectedIds: List<String>)

    @Query("SELECT id,category,title,description,'' AS instancesJson,createdAt,userId,CASE WHEN instancesJson != '' OR pendingBodyPath IS NOT NULL THEN 0 ELSE serverSynced END AS serverSynced,cachedAt,serverRevision,pendingBodyPath FROM elite_ideas WHERE id = :id LIMIT 1")
    suspend fun getById(id: String): EliteIdeaEntity?

    @Query("SELECT length(CAST(instancesJson AS BLOB)) FROM elite_ideas WHERE id = :id")
    suspend fun legacyBodyLength(id: String): Long?

    @Query("SELECT substr(CAST(instancesJson AS BLOB), :start, :size) FROM elite_ideas WHERE id = :id")
    suspend fun legacyBodyChunk(id: String, start: Long, size: Int): ByteArray?

    @Query("""
        SELECT id,category,title,description,'' AS instancesJson,createdAt,userId,CASE WHEN instancesJson != '' OR pendingBodyPath IS NOT NULL THEN 0 ELSE serverSynced END AS serverSynced,cachedAt,serverRevision,pendingBodyPath FROM elite_ideas
        WHERE createdAt >= :startMillis AND createdAt < :endMillis 
        ORDER BY createdAt DESC
    """)
    fun observeByDate(startMillis: Long, endMillis: Long): Flow<List<EliteIdeaEntity>>

    @Query("SELECT DISTINCT strftime('%Y-%m-%d', createdAt / 1000, 'unixepoch') FROM elite_ideas ORDER BY createdAt DESC")
    fun getReportDates(): Flow<List<String>>

    @Query("DELETE FROM elite_ideas")
    suspend fun clearAll()

    @Query("DELETE FROM elite_ideas WHERE id = :id")
    suspend fun deleteById(id: String)
}
