package com.example.help_stu_agent

import android.content.Intent
import android.net.Uri
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.Constraints
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.PhotoLogEntity
import com.example.help_stu_agent.data.repo.PhotoInput
import com.example.help_stu_agent.data.repo.PhotoRepository
import com.example.help_stu_agent.data.storage.ImportUriPermissions
import com.example.help_stu_agent.ui.uploadPdf.PdfTask
import com.example.help_stu_agent.ui.uploadPdf.PdfProcessWorker
import com.example.help_stu_agent.ui.uploadPdf.PdfTaskStorage
import com.example.help_stu_agent.ui.uploadPdf.PdfWorkQueue
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.io.File
import java.io.IOException

@RunWith(AndroidJUnit4::class)
class ImportUriPermissionRuntimeTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val resolver get() = context.contentResolver
    private fun uri(document: String) = "content://com.example.help_stu_agent.test.imports/$document"
    private fun held(source: String) = resolver.persistedUriPermissions.any { it.isReadPermission && it.uri.toString() == source }

    private fun grant(document: String): String {
        val source = uri(document)
        context.startActivity(Intent().setClassName(instrumentation.context.packageName, ImportGrantFixtureActivity::class.java.name)
            .putExtra("document", document).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        val until = System.nanoTime() + 10_000_000_000L
        while (true) {
            try { resolver.takePersistableUriPermission(Uri.parse(source), Intent.FLAG_GRANT_READ_URI_PERMISSION); break }
            catch (error: SecurityException) {
                if (System.nanoTime() >= until) throw error
                Thread.sleep(50)
            }
        }
        assertTrue(held(source))
        resolver.openInputStream(Uri.parse(source))!!.use { assertTrue(it.readBytes().isNotEmpty()) }
        return source
    }

    @Test fun sharedPdfAndPhotoAcrossAccountsKeepGrantUntilEveryCopyIsVerified() = runBlocking {
        val source = grant("shared")
        val unrelated = grant("unrelated")
        val dao = AppDatabase.getInstance(context).photoLogDao()
        val photoId = "grant-photo"
        dao.insert(PhotoLogEntity(userId = 802, fileName = "lesson.pdf", localUri = source,
            stableId = photoId, sourceUri = source, analysisComplete = false, needsAnalysis = true))
        val tasks = PdfWorkQueue.enqueueBatch(context, listOf(source to "lesson.pdf", source to "lesson-2.pdf"), 801, "grant-selection")
        val storage = PdfTaskStorage(context)
        assertEquals(2, tasks.size)
        tasks.forEach { assertNotNull(storage.read(it.toString())!!.sha256) }
        assertTrue("Uncopied photo from another account still needs this grant", held(source))
        PhotoRepository(context).prepare(listOf(PhotoInput(photoId, source, "lesson.pdf")), 802)
        assertNotNull(dao.getByStableId(photoId)!!.sha256)
        assertFalse("All three committed copies release the shared read grant", held(source))
        assertTrue("Unattributed grant is untouched", held(unrelated))
        tasks.forEach { storage.ensureInput(it.toString(), 801) { throw AssertionError("Must use private copy") } }
    }

    @Test fun failedCopiesCorruptionAndCancellationRespectRemainingReferences() = runBlocking {
        val source = grant("failed")
        val storage = PdfTaskStorage(context)
        ImportUriPermissions.reserve(context, listOf(source)) {
            storage.reserve(listOf(PdfTask("grant-first", 801, source, "first.pdf", "2026-10-04"),
                PdfTask("grant-second", 802, source, "second.pdf", "2026-10-04")))
        }
        storage.ensureInput("grant-first", 801) { resolver.openInputStream(Uri.parse(it)) }
        try { storage.ensureInput("grant-second", 802) { throw IOException("Provider offline") }; fail("Copy should fail") }
        catch (_: IOException) { }
        ImportUriPermissions.releaseUnused(context)
        assertTrue(held(source))
        storage.ensureInput("grant-second", 802) { resolver.openInputStream(Uri.parse(it)) }
        val privateFile = File(context.filesDir, "pdf_pending/grant-second.pdf")
        val bytes = privateFile.readBytes()
        privateFile.writeText("corrupt")
        ImportUriPermissions.releaseUnused(context)
        assertTrue("Corrupt copy cannot authorize release", held(source))
        privateFile.writeBytes(bytes)
        val damaged = File(context.filesDir, "pdf_pending/unknown.task.pending")
        damaged.writeText("{")
        ImportUriPermissions.releaseUnused(context)
        assertTrue("Unreadable task cannot authorize release", held(source))
        damaged.delete()
        val manager = WorkManager.getInstance(context)
        val legacy = OneTimeWorkRequestBuilder<PdfProcessWorker>().addTag(PdfWorkQueue.TAG)
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()).build()
        manager.enqueue(legacy).result.get()
        ImportUriPermissions.releaseUnused(context)
        assertTrue("Unknown legacy input cannot authorize release", held(source))
        manager.cancelWorkById(legacy.id).result.get()
        privateFile.delete()
        PdfWorkQueue.cancelForAccount(context, 801)
        assertTrue("Cancelling one owner preserves another owner's missing input", held(source))
        PdfWorkQueue.cancelForAccount(context, 802)
        assertFalse(held(source))
    }

    @Test fun journalSurvivesProcessDeathBeforeIntentPublication() = runBlocking {
        val source = uri("interrupted")
        when (InstrumentationRegistry.getArguments().getString("phase")) {
            "prime" -> {
                grant("interrupted")
                try { ImportUriPermissions.reserve(context, listOf(source)) { throw IOException("Exit before publication") }; fail() }
                catch (_: IOException) { }
                assertTrue(held(source))
            }
            "recover" -> {
                assertTrue("OS persisted grant survives force-stop", held(source))
                assertTrue(context.getSharedPreferences("import_uri_permissions", 0).getStringSet("sources", emptySet())!!.contains(source))
                ImportUriPermissions.releaseUnused(context)
                assertFalse("Journal retries cleanup in the new process", held(source))
            }
            else -> error("Use the phase-aware acceptance script")
        }
    }
}
