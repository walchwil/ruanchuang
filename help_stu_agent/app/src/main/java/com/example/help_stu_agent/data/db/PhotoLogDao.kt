package com.example.help_stu_agent.data.db

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.Query
import androidx.room.OnConflictStrategy
import kotlinx.coroutines.flow.Flow

@Dao
interface PhotoLogDao {
    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insert(log: PhotoLogEntity): Long

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insertAll(logs: List<PhotoLogEntity>): List<Long>

    @Query("SELECT * FROM photo_logs WHERE stableId = :stableId LIMIT 1")
    suspend fun getByStableId(stableId: String): PhotoLogEntity?

    @Query("SELECT * FROM photo_logs WHERE userId = :userId ORDER BY createdAt DESC, stableId DESC, id DESC")
    fun observeForUser(userId: Int): Flow<List<PhotoLogEntity>>

    @Query("SELECT * FROM photo_logs WHERE userId = :userId AND serverSynced = 0 ORDER BY createdAt, id")
    suspend fun getPending(userId: Int): List<PhotoLogEntity>

    // Permission references span all accounts, including legacy imports.
    @Query("SELECT * FROM photo_logs WHERE serverSynced = 0")
    suspend fun getUnsyncedInputs(): List<PhotoLogEntity>

    @Query("SELECT * FROM photo_logs WHERE userId = :userId ORDER BY createdAt DESC, stableId DESC, id DESC LIMIT :limit")
    suspend fun getRecent(userId: Int, limit: Int = 200): List<PhotoLogEntity>

    @Query("DELETE FROM photo_logs WHERE userId = :userId AND serverSynced = 1 AND stableId IS NOT NULL AND id NOT IN (SELECT id FROM photo_logs WHERE userId = :userId AND serverSynced = 1 ORDER BY createdAt DESC, stableId DESC, id DESC LIMIT :maxRecords)")
    suspend fun pruneSyncedMetadata(userId: Int, maxRecords: Int = 200)

    @Query("SELECT DISTINCT strftime('%Y-%m-%d', createdAt / 1000, 'unixepoch') FROM photo_logs WHERE userId = :userId AND analysisComplete = 1 ORDER BY createdAt DESC")
    fun getUploadedDates(userId: Int): Flow<List<String>>

    @Query("SELECT * FROM photo_logs WHERE userId = :userId AND analysisComplete = 1 AND strftime('%Y-%m-%d', createdAt / 1000, 'unixepoch') = :date ORDER BY createdAt DESC, stableId DESC, id DESC")
    suspend fun getPhotosByDate(userId: Int, date: String): List<PhotoLogEntity>
}
