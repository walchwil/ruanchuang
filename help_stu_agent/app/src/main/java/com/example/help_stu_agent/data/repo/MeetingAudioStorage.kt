package com.example.help_stu_agent.data.repo

import android.content.Context
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import com.google.gson.Gson
import com.google.gson.JsonObject

internal data class MeetingAudioTask(
    val id: String, val userId: Int, val extension: String = "m4a",
    val duration: Long = 0, val state: String = "recording"
)

/** Pending audio is durable input; only audio with a persisted transcript enters the disposable cache. */
internal class MeetingAudioStorage(
    private val pendingDir: File,
    private val completedDir: File,
    private val legacyCacheDir: File
) {
    constructor(context: Context) : this(
        File(context.filesDir, "meeting_audio_pending"), File(context.cacheDir, "meeting_audio_completed"),
        File(context.cacheDir, "meeting_audio")
    )

    fun reserve(task: MeetingAudioTask): File {
        require(task.userId >= 0)
        val file = pendingFile(task.id, task.extension)
        writeAtomically(File(pendingDir, "${task.id}.task")) { it.write(Gson().toJson(task).toByteArray(Charsets.UTF_8)) }
        return file
    }

    fun markReady(task: MeetingAudioTask): MeetingAudioTask = task.copy(state = "ready").also { reserve(it) }

    fun tasks(): List<MeetingAudioTask> = pendingDir.listFiles { file -> file.isFile && file.extension == "task" }
        ?.mapNotNull { file ->
            runCatching {
                val json = Gson().fromJson(file.readText(Charsets.UTF_8), JsonObject::class.java)
                require(listOf("id", "userId", "extension", "state").all { json.has(it) && !json.get(it).isJsonNull })
                Gson().fromJson(json, MeetingAudioTask::class.java)
            }
                .getOrNull()?.takeIf { it.id == file.nameWithoutExtension && it.userId >= 0 &&
                    it.id.matches(Regex("[A-Za-z0-9_-]{1,160}")) &&
                    it.extension?.matches(Regex("[A-Za-z0-9]{1,10}")) == true &&
                    it.state in setOf("recording", "copying", "ready") }
        }.orEmpty()

    fun acknowledgeTask(id: String) {
        require(id.matches(Regex("[A-Za-z0-9_-]{1,160}")))
        File(pendingDir, "$id.task").delete()
    }

    /** Explicit user deletion may discard the corresponding pending input too. */
    fun discardTask(id: String) {
        val task = tasks().firstOrNull { it.id == id } ?: return
        val file = pendingFile(task.id, task.extension)
        file.delete()
        File(pendingDir, "${file.name}.pending").delete()
        acknowledgeTask(id)
    }

    fun hasTask(id: String): Boolean = tasks().any { it.id == id }

    fun pendingFile(id: String, extension: String = "m4a"): File {
        require(id.matches(Regex("[A-Za-z0-9_-]{1,160}")))
        val suffix = extension.takeIf { it.matches(Regex("[A-Za-z0-9]{1,10}")) } ?: "m4a"
        check(pendingDir.isDirectory || pendingDir.mkdirs()) { "Cannot create pending audio directory" }
        return File(pendingDir, "$id.$suffix")
    }

    fun copyPending(input: InputStream, id: String, extension: String = "m4a"): File {
        val destination = pendingFile(id, extension)
        writeAtomically(destination) { output -> input.copyTo(output) }
        return destination
    }

    /** Copy first; caller must persist the new path before releasing the sole durable input. */
    fun stageCompleted(source: File): File? {
        if (!source.isFile || !isOwnedInput(source)) return null
        check(completedDir.isDirectory || completedDir.mkdirs()) { "Cannot create completed audio cache" }
        val destination = File(completedDir, source.name)
        source.inputStream().use { input -> writeAtomically(destination) { input.copyTo(it) } }
        return destination
    }

    fun releaseCompletedInput(source: File): Boolean =
        isOwnedInput(source) && (!source.exists() || source.delete())

    fun pruneCompleted(maxFiles: Int = 5, maxBytes: Long = 200L * 1024 * 1024) {
        // Failed staging copies are disposable too; pendingDir originals are outside this cache.
        completedDir.listFiles { it.isFile && it.name.endsWith(".pending") }?.forEach { it.delete() }
        var count = 0
        var bytes = 0L
        completedDir.listFiles { file -> file.isFile && !file.name.endsWith(".pending") }
            ?.sortedByDescending { it.lastModified() }?.forEach { file ->
                val size = file.length()
                if (count >= maxFiles || size > maxBytes - bytes) {
                    if (file.delete()) return@forEach
                }
                count++
                bytes += size
            }
    }

    private fun isOwnedInput(file: File): Boolean {
        val parent = file.canonicalFile.parentFile ?: return false
        return parent == pendingDir.canonicalFile || parent == legacyCacheDir.canonicalFile
    }

    private fun writeAtomically(destination: File, write: (FileOutputStream) -> Unit) {
        val temporary = File(requireNotNull(destination.parentFile), "${destination.name}.pending")
        FileOutputStream(temporary).use { stream ->
            write(stream)
            stream.fd.sync()
        }
        Files.move(temporary.toPath(), destination.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }
}
