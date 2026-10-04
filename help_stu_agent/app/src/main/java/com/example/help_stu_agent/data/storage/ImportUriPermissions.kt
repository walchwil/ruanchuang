package com.example.help_stu_agent.data.storage

import android.content.Context
import android.content.Intent
import android.net.Uri
import androidx.work.WorkManager
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.ui.uploadPdf.PdfTaskStorage
import com.example.help_stu_agent.ui.uploadPdf.PdfWorkQueue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.io.File

/** Only submitted imports enter this journal; unrelated and unattributed old grants are untouched. */
internal object ImportUriPermissions {
    // ponytail: single-process coordination; use a database transaction if imports move to another process.
    private val mutex = Mutex()
    private const val KEY = "sources"
    private fun preferences(context: Context) = context.applicationContext.getSharedPreferences("import_uri_permissions", Context.MODE_PRIVATE)

    private fun remember(context: Context, sources: Collection<String>) {
        val prefs = preferences(context)
        val known = prefs.getStringSet(KEY, emptySet()).orEmpty()
        val changed = known + sources.filter { Uri.parse(it).scheme == "content" }
        if (changed != known) check(prefs.edit().putStringSet(KEY, changed).commit()) { "Cannot journal import permissions" }
    }

    /** Journal before acquiring; publish all references before another importer can release the grant. */
    suspend fun <T> reserve(context: Context, sources: Collection<String>, publish: suspend () -> T): T = mutex.withLock {
        remember(context, sources)
        sources.distinct().filter { Uri.parse(it).scheme == "content" }.forEach { source ->
            try { context.contentResolver.takePersistableUriPermission(Uri.parse(source), Intent.FLAG_GRANT_READ_URI_PERMISSION) }
            catch (_: SecurityException) { /* A provider may only offer temporary access; copying can still succeed. */ }
        }
        publish()
    }

    suspend fun releaseUnused(context: Context, knownSources: Collection<String> = emptyList()) {
        try {
            mutex.withLock {
                remember(context, knownSources)
                val prefs = preferences(context)
                val known = prefs.getStringSet(KEY, emptySet()).orEmpty().toMutableSet()
                if (known.isEmpty()) return@withLock
                // Legacy WorkInfo exposes no input URI. Preserve all grants until those requests finish.
                if (WorkManager.getInstance(context).getWorkInfosByTag(PdfWorkQueue.TAG).get()
                    .any { !it.state.isFinished && PdfWorkQueue.INDEPENDENT_TAG !in it.tags }) return@withLock
                val required = PdfTaskStorage(context).requiredSourceUris(known) +
                    AppDatabase.getInstance(context).photoLogDao().getUnsyncedInputs()
                        .filter { (it.sourceUri ?: it.localUri) in known }.filter { row ->
                        val id = row.stableId
                        val file = id?.takeIf { it.matches(Regex("[A-Za-z0-9_-]{1,64}")) }
                            ?.let { File(context.applicationContext.filesDir, "photo_pending/$it.image") }
                        !runCatching { row.sha256 != null && file != null && file.isFile &&
                            file.length() == row.byteSize && file.sha256() == row.sha256 }.getOrDefault(false)
                    }.map { it.sourceUri ?: it.localUri }
                val resolver = context.contentResolver
                val held = resolver.persistedUriPermissions.filter { it.isReadPermission }.map { it.uri.toString() }.toSet()
                known.filter { it !in required }.forEach { source ->
                    try {
                        if (source in held) resolver.releasePersistableUriPermission(Uri.parse(source), Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        known.remove(source)
                    } catch (_: SecurityException) { /* Keep the journal entry so maintenance can retry. */ }
                }
                check(prefs.edit().putStringSet(KEY, known).commit()) { "Cannot retire import permissions" }
            }
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (error: Exception) { android.util.Log.w("ImportUriPermissions", "Permission cleanup deferred; inputs retained", error) }
    }
}
