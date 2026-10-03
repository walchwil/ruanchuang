package com.example.help_stu_agent.data.db

import android.content.Context
import androidx.room.Database
import androidx.room.migration.Migration
import androidx.room.Room
import androidx.room.RoomDatabase
import androidx.sqlite.db.SupportSQLiteDatabase

@Database(
    entities = [
        KnowledgeCardEntity::class,
        KnowledgeTreeEntity::class,
        EliteIdeaEntity::class,
        MeetingMinutesEntity::class,
        PhotoLogEntity::class,
        SparkyLinkLogEntity::class
    ],
    version = 16,
    exportSchema = true
)
abstract class AppDatabase : RoomDatabase() {

    abstract fun knowledgeCardDao(): KnowledgeCardDao
    abstract fun knowledgeTreeDao(): KnowledgeTreeDao
    abstract fun eliteIdeaDao(): EliteIdeaDao
    abstract fun meetingMinutesDao(): MeetingMinutesDao
    abstract fun photoLogDao(): PhotoLogDao
    abstract fun sparkyLinkLogDao(): SparkyLinkLogDao

    companion object {
        @Volatile private var INSTANCE: AppDatabase? = null

        fun getInstance(context: Context): AppDatabase {
            return INSTANCE ?: synchronized(this) {
                val inst = Room.databaseBuilder(
                    context.applicationContext,
                    AppDatabase::class.java,
                    "help_stu_agent.db"
                )
                    // 保留旧版本的 Room/文件缓存，后续 Repository 再把正文迁移到服务器。
                    .addMigrations(MIGRATION_2_3, MIGRATION_3_4, MIGRATION_4_5, MIGRATION_5_6, MIGRATION_6_7, MIGRATION_7_8, MIGRATION_8_9, MIGRATION_9_10, MIGRATION_10_11, MIGRATION_11_12, MIGRATION_12_13, MIGRATION_13_14, MIGRATION_14_15, MIGRATION_15_16)
                    .build()
                INSTANCE = inst
                inst
            }
        }

        private val MIGRATION_2_3 = object : Migration(2, 3) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL(
                    """CREATE TABLE IF NOT EXISTS `elite_ideas` (
                        `id` TEXT NOT NULL, `category` TEXT NOT NULL, `title` TEXT NOT NULL,
                        `description` TEXT NOT NULL, `instancesJson` TEXT NOT NULL,
                        `createdAt` INTEGER NOT NULL, PRIMARY KEY(`id`)
                    )""".trimIndent()
                )
            }
        }

        private val MIGRATION_3_4 = object : Migration(3, 4) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL(
                    """CREATE TABLE IF NOT EXISTS `meeting_minutes` (
                        `id` TEXT NOT NULL, `userId` INTEGER NOT NULL, `rawText` TEXT NOT NULL,
                        `summary` TEXT NOT NULL, `pointsJson` TEXT NOT NULL, `todosJson` TEXT NOT NULL,
                        `audioFileName` TEXT NOT NULL, `audioFileSize` INTEGER NOT NULL,
                        `audioLocalPath` TEXT, `createdAt` INTEGER NOT NULL, `updatedAt` INTEGER NOT NULL,
                        `courseName` TEXT NOT NULL, `topic` TEXT NOT NULL, `duration` INTEGER NOT NULL,
                        PRIMARY KEY(`id`)
                    )""".trimIndent()
                )
                db.execSQL("CREATE INDEX IF NOT EXISTS `index_meeting_minutes_createdAt` ON `meeting_minutes` (`createdAt`)")
                db.execSQL("CREATE INDEX IF NOT EXISTS `index_meeting_minutes_userId` ON `meeting_minutes` (`userId`)")
            }
        }

        private val MIGRATION_4_5 = object : Migration(4, 5) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `meeting_minutes` ADD COLUMN `minutesMarkdown` TEXT NOT NULL DEFAULT ''")
                db.execSQL(
                    """CREATE TABLE IF NOT EXISTS `photo_logs` (
                        `id` INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, `userId` INTEGER NOT NULL,
                        `fileName` TEXT NOT NULL, `localUri` TEXT NOT NULL, `createdAt` INTEGER NOT NULL
                    )""".trimIndent()
                )
                db.execSQL(
                    """CREATE TABLE IF NOT EXISTS `sparky_link_logs` (
                        `id` INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, `userId` INTEGER NOT NULL,
                        `dateA` TEXT NOT NULL, `dateB` TEXT NOT NULL, `insight` TEXT NOT NULL,
                        `concepts` TEXT NOT NULL, `createdAt` INTEGER NOT NULL
                    )""".trimIndent()
                )
            }
        }

        private val MIGRATION_5_6 = object : Migration(5, 6) {
            override fun migrate(db: SupportSQLiteDatabase) {
                // Version 6 only consolidates the singleton access path; schema is unchanged.
            }
        }

        private val MIGRATION_6_7 = object : Migration(6, 7) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `knowledge_cards` ADD COLUMN `serverSynced` INTEGER NOT NULL DEFAULT 0")
            }
        }

        private val MIGRATION_7_8 = object : Migration(7, 8) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `meeting_minutes` ADD COLUMN `pendingDelete` INTEGER NOT NULL DEFAULT 0")
            }
        }

        private val MIGRATION_8_9 = object : Migration(8, 9) {
            override fun migrate(db: SupportSQLiteDatabase) {
                // Old rows keep unknown ownership; do not silently assign them on account switch.
                db.execSQL("ALTER TABLE `knowledge_tree` ADD COLUMN `userId` INTEGER")
                db.execSQL("ALTER TABLE `knowledge_tree` ADD COLUMN `sourceDocId` INTEGER")
                db.execSQL("ALTER TABLE `knowledge_cards` ADD COLUMN `userId` INTEGER")
            }
        }

        private val MIGRATION_9_10 = object : Migration(9, 10) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `elite_ideas` ADD COLUMN `userId` INTEGER")
                db.execSQL("ALTER TABLE `elite_ideas` ADD COLUMN `serverSynced` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("ALTER TABLE `elite_ideas` ADD COLUMN `cachedAt` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("ALTER TABLE `elite_ideas` ADD COLUMN `serverRevision` TEXT")
                db.execSQL("CREATE INDEX IF NOT EXISTS `index_elite_ideas_userId_createdAt` ON `elite_ideas` (`userId`, `createdAt`)")
            }
        }

        private val MIGRATION_15_16 = object : Migration(15, 16) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `elite_ideas` ADD COLUMN `pendingBodyPath` TEXT")
            }
        }

        private val MIGRATION_14_15 = object : Migration(14, 15) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `knowledge_tree` ADD COLUMN `serverSynced` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("ALTER TABLE `knowledge_tree` ADD COLUMN `serverRevision` TEXT")
                db.execSQL("CREATE INDEX IF NOT EXISTS `index_knowledge_tree_userId_createdAt` ON `knowledge_tree` (`userId`, `createdAt`)")
            }
        }

        private val MIGRATION_13_14 = object : Migration(13, 14) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `stableId` TEXT")
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `serverSynced` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `analysisComplete` INTEGER NOT NULL DEFAULT 1")
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `needsAnalysis` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `sourceUri` TEXT")
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `sha256` TEXT")
                db.execSQL("ALTER TABLE `photo_logs` ADD COLUMN `byteSize` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("CREATE UNIQUE INDEX IF NOT EXISTS `index_photo_logs_stableId` ON `photo_logs` (`stableId`)")
                db.execSQL("CREATE INDEX IF NOT EXISTS `index_photo_logs_userId_createdAt` ON `photo_logs` (`userId`, `createdAt`)")
            }
        }

        private val MIGRATION_12_13 = object : Migration(12, 13) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `sparky_link_logs` ADD COLUMN `stableId` TEXT")
                db.execSQL("ALTER TABLE `sparky_link_logs` ADD COLUMN `serverSynced` INTEGER NOT NULL DEFAULT 0")
                db.execSQL("ALTER TABLE `sparky_link_logs` ADD COLUMN `requestJson` TEXT")
                db.execSQL("CREATE UNIQUE INDEX IF NOT EXISTS `index_sparky_link_logs_stableId` ON `sparky_link_logs` (`stableId`)")
            }
        }

        private val MIGRATION_11_12 = object : Migration(11, 12) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL("ALTER TABLE `knowledge_cards` ADD COLUMN `serverRevision` TEXT")
            }
        }

        private val MIGRATION_10_11 = object : Migration(10, 11) {
            override fun migrate(db: SupportSQLiteDatabase) {
                // Old empty summaries are not proof of server acknowledgement; retain them until confirmed.
                db.execSQL("ALTER TABLE `meeting_minutes` ADD COLUMN `serverSynced` INTEGER NOT NULL DEFAULT 0")
            }
        }
    }
}
