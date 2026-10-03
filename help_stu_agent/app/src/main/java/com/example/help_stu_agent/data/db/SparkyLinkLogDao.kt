package com.example.help_stu_agent.data.db

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.Query
import androidx.room.OnConflictStrategy
import kotlinx.coroutines.flow.Flow

@Dao
interface SparkyLinkLogDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insert(log: SparkyLinkLogEntity): Long

    @Query("SELECT * FROM sparky_link_logs WHERE userId = :userId ORDER BY createdAt DESC, stableId DESC, id DESC")
    suspend fun getAllForUser(userId: Int): List<SparkyLinkLogEntity>

    @Query("SELECT * FROM sparky_link_logs WHERE stableId = :stableId LIMIT 1")
    suspend fun getByStableId(stableId: String): SparkyLinkLogEntity?

    @Query("SELECT * FROM sparky_link_logs WHERE stableId = :stableId LIMIT 1")
    fun observeByStableId(stableId: String): Flow<SparkyLinkLogEntity?>

    @Query("""
        DELETE FROM sparky_link_logs WHERE userId = :userId AND serverSynced = 1
        AND requestJson IS NULL AND insight = '' AND concepts = '' AND stableId NOT IN (:protectedIds)
        AND id NOT IN (SELECT id FROM sparky_link_logs WHERE userId = :userId AND serverSynced = 1
            AND requestJson IS NULL AND insight = '' AND concepts = '' ORDER BY createdAt DESC, stableId DESC, id DESC LIMIT :maxRecords)
    """)
    suspend fun pruneSyncedMetadata(userId: Int, maxRecords: Int, protectedIds: List<String>)

    @Query("SELECT DISTINCT strftime('%Y-%m-%d', createdAt / 1000, 'unixepoch') FROM sparky_link_logs WHERE userId = :userId ORDER BY createdAt DESC")
    fun getLogDates(userId: Int): Flow<List<String>>

    @Query("SELECT * FROM sparky_link_logs WHERE userId = :userId AND strftime('%Y-%m-%d', createdAt / 1000, 'unixepoch') = :date")
    suspend fun getLogsByDate(userId: Int, date: String): List<SparkyLinkLogEntity>
}
