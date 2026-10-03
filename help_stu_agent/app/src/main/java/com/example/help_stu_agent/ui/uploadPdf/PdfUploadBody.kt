package com.example.help_stu_agent.ui.uploadPdf

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.RequestBody
import okio.BufferedSink
import okio.source
import java.io.InputStream
import java.time.LocalDate

internal data class PdfSourceMetadata(val fileName: String, val filePath: String, val uploadDate: String)

/** Reopen the original for every HTTP write; never retain the whole PDF in the upload heap. */
internal fun pdfUploadBody(userId: Int, requestId: String, source: PdfSourceMetadata? = null, openPdf: () -> InputStream): MultipartBody {
    require(userId > 0 && requestId.matches(Regex("[A-Za-z0-9_-]{1,64}")))
    val pdf = object : RequestBody() {
        override fun contentType() = "application/pdf".toMediaType()
        override fun writeTo(sink: BufferedSink) {
            openPdf().source().use { sink.writeAll(it) }
        }
    }
    val builder = MultipartBody.Builder().setType(MultipartBody.FORM)
        .addFormDataPart("user_id", userId.toString())
        .addFormDataPart("request_id", requestId)
        .addFormDataPart("file", "upload.pdf", pdf)
    if (source != null) {
        require(LocalDate.parse(source.uploadDate).toString() == source.uploadDate)
        builder.addFormDataPart("source_file_name", source.fileName)
            .addFormDataPart("source_file_path", source.filePath)
            .addFormDataPart("source_upload_date", source.uploadDate)
    }
    return builder.build()
}
