package com.example.help_stu_agent.ui.meetingMem

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import android.util.Log
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.MeetingMinutesEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.repo.MeetingMinutesRepository
import com.example.help_stu_agent.data.repo.MeetingAudioStorage
import com.example.help_stu_agent.data.repo.MeetingAudioTask
import com.example.help_stu_agent.data.storage.sha256
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.firstOrNull
import kotlinx.coroutines.withContext
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.OneTimeWorkRequest
import androidx.work.WorkManager
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.asRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.net.URLConnection
import java.util.concurrent.TimeUnit
import androidx.core.net.toUri

class MeetingTranscribeWorker(
    appContext: Context,
    params: WorkerParameters
) : CoroutineWorker(appContext, params) {

    companion object {
        const val KEY_AUDIO_PATH = "audioPath"
        const val KEY_USER_ID = "user_id"
        const val KEY_DURATION = "duration"
        const val KEY_COURSE_NAME = "course_name"

        const val KEY_TEXT = "text"
        const val KEY_SUMMARY = "summary"
        const val KEY_POINTS = "points"
        const val KEY_TODOS = "todos"
        const val KEY_MINUTES = "minutes"
        const val KEY_TOPIC = "topic"
        const val KEY_CONCLUSIONS = "conclusions"

        const val KEY_STAGE = "stage"
        const val KEY_PROGRESS = "progress"
        const val KEY_ERROR = "error"
        const val KEY_TRACE_ID = "traceId"
        const val KEY_MEMO_ID = "memoId"

        const val TAG_MEETING_TRANSCRIBE = "tag_meeting_transcribe"

    }

    private val baseUrl = com.example.help_stu_agent.data.net.BackendEndpoints.gateway.trimEnd('/')
    private val endpoint = "/meeting_transcribe"

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        var audioPath = inputData.getString(KEY_AUDIO_PATH).orEmpty()
        val traceId = inputData.getString(KEY_TRACE_ID).orEmpty().ifBlank { id.toString() }
        val ownerId = inputData.getInt(KEY_USER_ID, -1)
        if (ownerId < 0) return@withContext Result.failure(workDataOf(KEY_ERROR to "Audio account unavailable"))
        if (UserManager(applicationContext).userIdFlow.firstOrNull() != ownerId) return@withContext Result.retry()
        val memoId = inputData.getString(KEY_MEMO_ID) ?: id.toString()
        val dao = AppDatabase.getInstance(applicationContext).meetingMinutesDao()
        // WorkManager may restart after Room saved the transcript but before its success was recorded.
        val existing = dao.getById(memoId)
        if (existing != null && existing.userId == ownerId) {
            completeMeetingAudio(applicationContext, existing, audioPath)
            return@withContext Result.success(workDataOf(KEY_MEMO_ID to memoId, KEY_TRACE_ID to traceId))
        }

        if (audioPath.isBlank()) {
            return@withContext Result.failure(
                workDataOf(
                    KEY_ERROR to "audioPath empty",
                    KEY_TRACE_ID to traceId
                )
            )
        }

        try {
            if (audioPath.startsWith("content://")) {
                val task = persistMeetingAudio(applicationContext, audioPath.toUri(), memoId, ownerId)
                audioPath = meetingAudioStorage(applicationContext).pendingFile(task.id, task.extension).absolutePath
            }
            if (!File(audioPath).isFile) return@withContext Result.failure(
                workDataOf(KEY_ERROR to "Audio input missing", KEY_TRACE_ID to traceId))
            setProgress(
                workDataOf(
                    KEY_STAGE to "Preparing",
                    KEY_PROGRESS to 0.05f,
                    KEY_TRACE_ID to traceId
                )
            )

            val responseBody = requestMeetingMinutes(audioPath, traceId, memoId, ownerId)

            val status = extractField(responseBody, "status")
            val minutesMarkdown = extractField(responseBody, "minutes")

            if (status != "success" || minutesMarkdown.isBlank()) {
                throw IOException("Transcription response incomplete")
            }

            setProgress(
                workDataOf(
                    KEY_STAGE to "Parsing",
                    KEY_PROGRESS to 0.85f,
                    KEY_TRACE_ID to traceId
                )
            )

            val parsed = parseMeetingMinutesMarkdown(minutesMarkdown)
            val pointsJson = JSONArray(parsed.points).toString()
            val todosJson = JSONArray(parsed.todos).toString()

            setProgress(
                workDataOf(
                    KEY_STAGE to "Saving",
                    KEY_PROGRESS to 0.95f,
                    KEY_TRACE_ID to traceId
                )
            )

            val saved = saveToDatabase(
                memoId = memoId,
                ownerId = ownerId,
                audioPath = audioPath,
                text = parsed.rawText,
                summary = parsed.summary,
                pointsJson = pointsJson,
                todosJson = todosJson,
                minutesMarkdown = minutesMarkdown,
                topic = parsed.topic,
                traceId = traceId
            ) ?: return@withContext Result.success(workDataOf(KEY_MEMO_ID to memoId, KEY_TRACE_ID to traceId))
            completeMeetingAudio(applicationContext, saved, audioPath)

            setProgress(
                workDataOf(
                    KEY_STAGE to "Done",
                    KEY_PROGRESS to 1f,
                    KEY_TRACE_ID to traceId
                )
            )

            return@withContext Result.success(
                workDataOf(
                    // WorkManager Data is limited to 10 KiB. Full text is already durable in Room/server.
                    KEY_MEMO_ID to memoId,
                    KEY_TRACE_ID to traceId
                )
            )
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (e: Exception) {
            Log.e(TAG_MEETING_TRANSCRIBE, "Worker exception traceId=$traceId ${e.message}", e)
            return@withContext Result.retry() // Keep the durable input and let WorkManager back off.
        }
    }

    private suspend fun requestMeetingMinutes(
        audioPath: String,
        traceId: String,
        memoId: String,
        ownerId: Int
    ): String = withContext(Dispatchers.IO) {
        setProgress(
            workDataOf(
                KEY_STAGE to "Uploading",
                KEY_PROGRESS to 0.25f,
                KEY_TRACE_ID to traceId
            )
        )

        val uploadPayload = buildUploadPayload(audioPath)
            ?: throw IllegalStateException("Cannot read audio content")

        val multipart = MultipartBody.Builder()
            .setType(MultipartBody.FORM)
            .addFormDataPart("user_id", ownerId.toString())
            .addFormDataPart("client_request_id", memoId)
            .addFormDataPart("file", uploadPayload.fileName, uploadPayload.body)
            .build()
        val expectedHash = File(audioPath).sha256()

        val client = com.example.help_stu_agent.data.net.AuthenticatedHttp.builder()
            .connectTimeout(30, TimeUnit.SECONDS)
            .writeTimeout(120, TimeUnit.SECONDS)
            .readTimeout(300, TimeUnit.SECONDS)
            .build()

        val url = baseUrl.trimEnd('/') + endpoint
        val request = Request.Builder()
            .url(url)
            .post(multipart)
            .build()

        Log.d(
            TAG_MEETING_TRANSCRIBE,
            "HTTP POST -> $url traceId=$traceId file=${uploadPayload.fileName} size=${uploadPayload.fileSize}"
        )

        setProgress(
            workDataOf(
                KEY_STAGE to "Processing",
                KEY_PROGRESS to 0.70f,
                KEY_TRACE_ID to traceId
            )
        )

        client.newCall(request).execute().use { response ->
            val responseCode = response.code
            val responseBody = response.body?.string().orEmpty()

            if (!response.isSuccessful) {
                throw IOException("Transcription HTTP $responseCode")
            }
            val receipt = JSONObject(responseBody)
            if (receipt.opt("user_id") != ownerId || receipt.optString("id") != memoId ||
                receipt.optString("audio_sha256") != expectedHash) {
                throw IOException("Transcription acknowledgement differs; original retained")
            }
            responseBody
        }
    }

    private data class UploadPayload(
        val fileName: String,
        val fileSize: Long,
        val body: RequestBody
    )

    private fun buildUploadPayload(path: String): UploadPayload? {
        val file = File(path)
        if (!file.isFile) return null
        val mimeType = guessMimeType(file.name) ?: "application/octet-stream"
        return UploadPayload(file.name, file.length(), file.asRequestBody(mimeType.toMediaType()))
    }

    private fun guessMimeType(fileName: String): String? {
        return URLConnection.guessContentTypeFromName(fileName)
    }

    private fun extractField(body: String, fieldName: String): String {
        val t = body.trim()
        if (t.isBlank()) return ""
        return runCatching {
            val jo = JSONObject(t)
            jo.optString(fieldName, "")
        }.getOrElse { "" }
    }

    private suspend fun saveToDatabase(
        memoId: String,
        ownerId: Int,
        audioPath: String,
        text: String,
        summary: String,
        pointsJson: String,
        todosJson: String,
        minutesMarkdown: String,
        topic: String,
        traceId: String
    ): MeetingMinutesEntity? {
        val db = AppDatabase.getInstance(applicationContext)
        val repository = MeetingMinutesRepository(db.meetingMinutesDao(), applicationContext)
        val audioFile = File(audioPath)
        val entity = MeetingMinutesEntity(
            id = memoId, userId = ownerId, rawText = text, summary = summary,
            pointsJson = pointsJson, todosJson = todosJson, minutesMarkdown = minutesMarkdown,
            audioFileName = audioFile.name, audioFileSize = audioFile.length(), audioLocalPath = audioPath,
            courseName = inputData.getString(KEY_COURSE_NAME).orEmpty(), topic = topic,
            duration = inputData.getLong(KEY_DURATION, 0L)
        )
        if (!repository.save(entity, requiresAudioTask = inputData.getString(KEY_MEMO_ID) != null)) return null
        Log.d(TAG_MEETING_TRANSCRIBE, "Saved transcript: id=${entity.id}, userId=$ownerId, traceId=$traceId")
        return entity // Room failures propagate; never dispose of the only input on a failed save.
    }

}

private val audioCleanupMutex = Mutex()

internal suspend fun completeMeetingAudio(context: Context, entity: MeetingMinutesEntity, originalPath: String) =
    withContext(Dispatchers.IO) { audioCleanupMutex.withLock {
        val storage = meetingAudioStorage(context)
        try {
            val source = File(originalPath)
            val completed = storage.stageCompleted(source)
            if (completed != null) {
                AppDatabase.getInstance(context).meetingMinutesDao()
                    .updateAudioLocalPath(entity.id, completed.absolutePath)
                if (storage.releaseCompletedInput(source)) storage.acknowledgeTask(entity.id)
            } else if (!source.exists()) {
                storage.acknowledgeTask(entity.id)
            }
            storage.pruneCompleted()
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (e: Exception) {
            // Transcript is durable; cleanup failure must not regenerate it.
            Log.w(MeetingTranscribeWorker.TAG_MEETING_TRANSCRIBE, "Audio cleanup deferred: ${e.message}")
        }
    } }

internal fun meetingAudioStorage(context: Context) = MeetingAudioStorage(context)

/** Copy a picker URI while its temporary permission is valid, before queuing background work. */
internal suspend fun persistMeetingAudio(context: Context, uri: Uri, taskId: String, userId: Int): MeetingAudioTask = withContext(Dispatchers.IO) {
    val resolver = context.contentResolver
    val name = resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
        val column = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
        if (column >= 0 && cursor.moveToFirst()) cursor.getString(column) else null
    }.orEmpty()
    val storage = meetingAudioStorage(context)
    val extension = name.substringAfterLast('.', "m4a").takeIf { it.matches(Regex("[A-Za-z0-9]{1,10}")) } ?: "m4a"
    val task = MeetingAudioTask(taskId, userId, extension, state = "copying")
    storage.reserve(task)
    resolver.openInputStream(uri)?.use { input ->
        storage.copyPending(input, taskId, extension)
        storage.markReady(task)
    } ?: throw IOException("Cannot read selected audio")
}

internal fun enqueueMeetingTranscription(context: Context, task: MeetingAudioTask, traceId: String = task.id): OneTimeWorkRequest {
    val request = OneTimeWorkRequestBuilder<MeetingTranscribeWorker>()
        .setInputData(workDataOf(
            MeetingTranscribeWorker.KEY_AUDIO_PATH to meetingAudioStorage(context).pendingFile(task.id, task.extension).absolutePath,
            MeetingTranscribeWorker.KEY_USER_ID to task.userId,
            MeetingTranscribeWorker.KEY_MEMO_ID to task.id,
            MeetingTranscribeWorker.KEY_DURATION to task.duration,
            MeetingTranscribeWorker.KEY_TRACE_ID to traceId
        ))
        .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
        .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS)
        .addTag("trace_$traceId")
        .build()
    WorkManager.getInstance(context).enqueueUniqueWork("meeting_transcribe_${task.id}", ExistingWorkPolicy.KEEP, request)
    return request
}

/** Replay ready jobs lost between the durable file writes and WorkManager enqueue. */
internal suspend fun recoverMeetingAudioJobs(context: Context, userId: Int) = withContext(Dispatchers.IO) {
    val storage = meetingAudioStorage(context)
    val dao = AppDatabase.getInstance(context).meetingMinutesDao()
    storage.tasks().filter { it.userId == userId }.forEach { task ->
        val audio = storage.pendingFile(task.id, task.extension)
        val saved = dao.getById(task.id)
        if (saved?.userId == userId) {
            completeMeetingAudio(context, saved, audio.absolutePath)
        } else if (audio.isFile && audio.length() > 0 && task.state in setOf("ready", "copying")) {
            enqueueMeetingTranscription(context, if (task.state == "copying") storage.markReady(task) else task)
        }
        // A killed MediaRecorder may leave an unfinalized MP4: preserve it, never auto-delete or claim it is valid.
    }
    // Old cache audio can enter the bounded cache only when a durable transcript proves it was processed.
    val legacyDir = File(context.cacheDir, "meeting_audio").canonicalFile
    dao.getAll().filter { it.userId == userId && (it.rawText.isNotBlank() || it.minutesMarkdown.isNotBlank() ||
        it.pointsJson.isNotBlank() || it.todosJson.isNotBlank() || it.summary.isNotBlank()) }.forEach { memo ->
        val file = memo.audioLocalPath?.let(::File)
        if (file != null && file.parentFile?.canonicalFile == legacyDir) {
            completeMeetingAudio(context, memo, file.absolutePath)
        }
    }
}
