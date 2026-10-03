package com.example.help_stu_agent.data.net

import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.Assert.*
import org.junit.Test

class AuthenticatedRequestTest {
    @Test fun ownersIncludeDuplicateQueryAndImmutableJsonOwner() {
        val request = Request.Builder().url("${BackendEndpoints.gateway}api/v1/qa/ask?user_id=1&user_id=2")
            .post("""{"userId":3,"query":"why"}""".toRequestBody("application/json".toMediaType())).build()
        assertEquals(listOf("1", "2", "3"), requestOwners(request))
    }

    @Test fun multipartOwnerIsReadWithoutReadingTheImage() {
        val body = MultipartBody.Builder().setType(MultipartBody.FORM)
            .addFormDataPart("user_id", "7")
            .addFormDataPart("file", "photo.png", byteArrayOf(1, 2, 3).toRequestBody()).build()
        assertEquals(listOf("7"), requestOwners(Request.Builder().url(BackendEndpoints.learning).post(body).build()))
    }

    @Test fun nullAndMissingOwnersRemainDistinguishable() {
        val nullOwner = Request.Builder().url(BackendEndpoints.gateway)
            .post("""{"userId":null}""".toRequestBody("application/json".toMediaType())).build()
        assertEquals(listOf("null"), requestOwners(nullOwner))
        assertEquals(emptyList<String>(), requestOwners(Request.Builder().url(BackendEndpoints.gateway).build()))
    }

    @Test fun credentialsAreRestrictedToConfiguredOrigins() {
        for (endpoint in listOf(BackendEndpoints.learning, BackendEndpoints.gateway, BackendEndpoints.openSource))
            assertTrue(BackendEndpoints.trusts(endpoint.toHttpUrl()))
        assertFalse(BackendEndpoints.trusts("https://external.example/photo.png".toHttpUrl()))
        assertFalse(BackendEndpoints.trusts(BackendEndpoints.learning.toHttpUrl().newBuilder().port(9999).build()))
    }
}
