package com.example.help_stu_agent.data.repo

import android.content.Context
import com.google.gson.Gson
import com.google.gson.JsonParser
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.util.UUID

internal data class CardReflectionTask(
    val userId: Int, val cardId: String, val requestId: String,
    val originalJson: String, val reflection: String, val targetDate: String,
    val createdAt: Long, val version: Int = 1
)

internal fun validateReflectionReply(task: CardReflectionTask, body: String): com.example.help_stu_agent.data.net.KnowledgeCardSnapshot {
    val receipt = JsonParser().parse(body).asJsonObject.getAsJsonObject("reflection_receipt")
        ?: throw java.io.IOException("Server has not acknowledged reflection recovery")
    require(receipt.get("version")?.asInt == 1 && receipt.get("user_id")?.asInt == task.userId &&
        receipt.get("card_id")?.asString == task.cardId && receipt.get("client_request_id")?.asString == task.requestId &&
        receipt.get("user_reflect")?.asString == task.reflection && receipt.get("original_json") == JsonParser().parse(task.originalJson))
    require(receipt.get("superseded")?.isJsonPrimitive == true && receipt.get("superseded").asJsonPrimitive.isBoolean)
    require(receipt.get("applied_revision")?.asString?.matches(Regex("[a-f0-9]{32}")) == true)
    for (key in listOf("input_sha256", "result_sha256", "original_sha256")) {
        require(receipt.get(key)?.asString?.matches(Regex("[a-f0-9]{64}")) == true)
    }
    val card = Gson().fromJson(receipt.get("card"), com.example.help_stu_agent.data.net.KnowledgeCardSnapshot::class.java)
    require(card.id == task.cardId && card.user_id == task.userId && card.raw_json != null && !card.server_revision.isNullOrBlank())
    if (!receipt.get("superseded").asBoolean) require(card.server_revision == receipt.get("applied_revision")?.asString)
    return card
}

/** Reflection drafts are facts in filesDir, never disposable card cache. */
internal class CardReflectionStorage(private val directory: File) {
    constructor(context: Context) : this(File(context.applicationContext.filesDir, "card_reflections_pending"))
    private val gson = Gson()
    private fun key(owner: Int, id: String): String {
        require(owner > 0 && id.matches(Regex("[A-Za-z0-9_-]{1,64}")))
        return MessageDigest.getInstance("SHA-256").digest("$owner|$id".toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }
    }
    private fun file(task: CardReflectionTask) = File(directory, "${key(task.userId, task.requestId)}.task")
    private fun parse(source: File): CardReflectionTask = gson.fromJson(source.readText(Charsets.UTF_8), CardReflectionTask::class.java).also {
        require(it.version == 1 && it.cardId.matches(Regex("[A-Za-z0-9_-]{1,64}")) && it.reflection.isNotBlank() && it.createdAt > 0)
        require(JsonParser().parse(it.originalJson).isJsonObject)
        require(source.name.removeSuffix(".pending") == file(it).name)
    }
    fun read(owner: Int, id: String): CardReflectionTask? = synchronized(lock) {
        val target = File(directory, "${key(owner, id)}.task")
        val previous = target.takeIf { it.exists() }?.let(::parse)
        val pending = File(directory, target.name + ".pending")
        if (pending.exists()) {
            val candidate = runCatching { parse(pending) }.getOrNull()
            if (candidate != null && (previous == null || candidate == previous)) {
                Files.move(pending.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
                return@synchronized candidate
            }
            if (previous == null) throw java.io.IOException("Reflection original needs repair")
            Files.move(pending.toPath(), File(directory, pending.name + ".damaged-" + UUID.randomUUID()).toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        previous
    }
    fun tasks(owner: Int): List<CardReflectionTask> = synchronized(lock) {
        directory.listFiles { f -> f.isFile && (f.name.endsWith(".task") || f.name.endsWith(".task.pending")) }
            ?.map { it.name.removeSuffix(".pending") }?.distinct()?.mapNotNull { name ->
                runCatching {
                    val target = File(directory, name)
                    val task = parse(target.takeIf { it.exists() } ?: File(directory, "$name.pending"))
                    read(task.userId, task.requestId)
                }.getOrNull()
            }?.filter { it.userId == owner }?.sortedBy { it.createdAt }.orEmpty()
    }
    fun reserve(owner: Int, cardId: String, originalJson: String, reflection: String, targetDate: String): CardReflectionTask = synchronized(lock) {
        require(owner > 0 && cardId.matches(Regex("[A-Za-z0-9_-]{1,64}")) && reflection.isNotBlank())
        require(JsonParser().parse(originalJson).isJsonObject)
        tasks(owner).firstOrNull { it.cardId == cardId && it.reflection == reflection && it.targetDate == targetDate }?.let { return@synchronized it }
        val task = CardReflectionTask(owner, cardId, UUID.randomUUID().toString(), originalJson, reflection, targetDate, System.currentTimeMillis())
        check(directory.isDirectory || directory.mkdirs())
        val target = file(task)
        val pending = File(directory, target.name + ".pending")
        FileOutputStream(pending).use { it.write(gson.toJson(task).toByteArray(Charsets.UTF_8)); it.fd.sync() }
        Files.move(pending.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE)
        task
    }
    fun complete(task: CardReflectionTask) = synchronized(lock) {
        val current = read(task.userId, task.requestId) ?: return@synchronized
        require(current == task)
        check(file(task).delete())
    }
    companion object { private val lock = Any() }
}
