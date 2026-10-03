package com.example.help_stu_agent.ui.uploadPdf

import okio.Buffer
import org.junit.Assert.*
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.IOException
import com.example.help_stu_agent.data.net.SourceDocumentCreateRequest
import com.google.gson.Gson
import java.time.format.DateTimeParseException

class PdfUploadBodyTest {
    @Test fun treeUploadAndSourceCreationShareOriginalMetadataAndRawWorkIdentity() {
        val workId = "e9c1ccdc-3206-4e93-bf84-11d053c9fef0"
        val metadata = PdfSourceMetadata("课堂😀".repeat(30) + ".pdf", "content://documents/" + "课程".repeat(100), "2026-10-03")
        val sourceRequest = SourceDocumentCreateRequest(7, metadata.fileName, metadata.filePath, metadata.uploadDate, "Pending", workId)
        val sourceJson = Gson().toJsonTree(sourceRequest).asJsonObject
        val body = pdfUploadBody(7, workId, metadata) { ByteArrayInputStream(byteArrayOf(1, 2, 3)) }
        assertEquals(6, body.parts.size)
        val fields = body.parts.filter { it.headers!!.get("Content-Disposition")!!.contains("filename=").not() }.associate { part ->
            val header = part.headers!!.get("Content-Disposition")!!
            header.substringAfter("name=\"").substringBefore('"') to Buffer().also { part.body.writeTo(it) }.readUtf8()
        }
        assertEquals(sourceJson["user_id"].asString, fields["user_id"])
        assertEquals(sourceJson["client_request_id"].asString, fields["request_id"])
        assertEquals(sourceJson["file_name"].asString, fields["source_file_name"])
        assertEquals(sourceJson["file_path"].asString, fields["source_file_path"])
        assertEquals(sourceJson["upload_date"].asString, fields["source_upload_date"])
        assertArrayEquals(byteArrayOf(1, 2, 3), Buffer().also { body.parts[2].body.writeTo(it) }.readByteArray())
        assertThrows(DateTimeParseException::class.java) {
            pdfUploadBody(7, workId, metadata.copy(uploadDate = "2026-10-3")) { ByteArrayInputStream(byteArrayOf(1)) }
        }
    }

    @Test fun bothPdfUploadsKeepAccountAndRequestAndStreamTheExactFileOnEveryWrite() {
        val original = ByteArray(3 * 1024 * 1024) { (it % 251).toByte() }
        var opened = 0
        var closed = 0
        var largestRead = 0
        val body = pdfUploadBody(7, "stable-job") {
            opened++
            object : ByteArrayInputStream(original) {
                override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
                    largestRead = maxOf(largestRead, length)
                    assertTrue(length <= 8192)
                    return super.read(buffer, offset, length)
                }
                override fun close() { closed++; super.close() }
            }
        }
        assertEquals(-1L, body.contentLength())
        assertEquals(3, body.parts.size)
        repeat(2) {
            val owner = Buffer().also { body.parts[0].body.writeTo(it) }.readUtf8()
            val request = Buffer().also { body.parts[1].body.writeTo(it) }.readUtf8()
            assertEquals("7", owner)
            assertEquals("stable-job", request)
            assertArrayEquals(original, Buffer().also { body.parts[2].body.writeTo(it) }.readByteArray())
        }
        assertEquals(2, opened)
        assertEquals(2, closed)
        assertEquals(8192, largestRead)
        assertTrue(body.parts[2].headers!!.get("Content-Disposition")!!.contains("filename=\"upload.pdf\""))
        assertEquals("application/pdf", body.parts[2].body.contentType().toString())
    }

    @Test fun failedReadsCloseTheInputAndNeverProduceASilentEmptyUpload() {
        var closed = false
        val body = pdfUploadBody(7, "original-account") {
            object : ByteArrayInputStream(byteArrayOf(1, 2)) {
                override fun read(buffer: ByteArray, offset: Int, length: Int): Int = throw IOException("URI became unreadable")
                override fun close() { closed = true; super.close() }
            }
        }
        assertThrows(IOException::class.java) { body.parts[2].body.writeTo(Buffer()) }
        assertTrue(closed)
        val absent = pdfUploadBody(7, "missing") { throw IOException("no original") }
        assertThrows(IOException::class.java) { absent.parts[2].body.writeTo(Buffer()) }
        assertThrows(IllegalArgumentException::class.java) { pdfUploadBody(0, "unknown") { ByteArrayInputStream(byteArrayOf(1)) } }
        assertThrows(IllegalArgumentException::class.java) { pdfUploadBody(7, "../other") { ByteArrayInputStream(byteArrayOf(1)) } }
    }
}
