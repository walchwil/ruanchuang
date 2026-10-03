package com.example.help_stu_agent.data.net

import com.google.gson.JsonObject
import com.google.gson.JsonArray
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import retrofit2.http.Body
import retrofit2.http.GET
import retrofit2.http.POST
import retrofit2.http.PUT
import retrofit2.http.Path
import retrofit2.http.Query

data class UserResponse(
    val id: Int,
    val email: String?,
    val name: String?,
    val gender: String?,
    val age: Int?
)

data class SourceDocumentCreateRequest(
    val user_id: Int,
    val file_name: String,
    val file_path: String,
    val upload_date: String,
    val processed_status: String,
    val client_request_id: String? = null
)

data class SourceDocumentUpdateRequest(
    val processed_status: String
)

data class SourceDocumentResponse(
    val id: Int,
    val user_id: Int,
    val file_name: String,
    val file_path: String,
    val upload_date: String,
    val processed_status: String
)

data class KnowledgeMapCreateRequest(
    val user_id: Int,
    val source_doc_id: Int? = null,
    val map_json: JsonObject,
    val created_at: String? = null,
    val client_request_id: String? = null
)

data class KnowledgeMapResponse(
    val id: Int,
    val user_id: Int?,
    val source_doc_id: Int?,
    val map_json: JsonObject?,
    val created_at: String? = null,
    val server_revision: String? = null
)

data class KnowledgeMapSummaryResponse(
    val id: Int,
    val user_id: Int?,
    val source_doc_id: Int?,
    val file_name: String?,
    val title: String?,
    val node_count: Int,
    val summary: String?,
    val created_at: String?,
    val server_revision: String? = null
)

data class KnowledgeCardSnapshot(
    val id: String,
    val user_id: Int,
    val created_at: String,
    val pdf_display_name: String? = null,
    val pdf_uri: String? = null,
    val category: String? = null,
    val color_hex: String? = null,
    val header_title: String? = null,
    val header_subtitle: String? = null,
    val footer_quote: String? = null,
    val raw_json: JsonObject? = null,
    val server_revision: String? = null,
    val request_version: Int? = null
)

data class SparkyLinkSnapshot(
    val id: String,
    val user_id: Int,
    val date_a: String,
    val date_b: String,
    val created_at: String,
    val insight: String? = null,
    val concepts: String? = null
)

data class PhotoSnapshot(
    val id: String, val user_id: Int, val created_at: String, val file_name: String,
    val mime_type: String, val sha256: String, val byte_size: Long, val analyzed: Boolean, val image_url: String
)

data class EliteIdeaSnapshot(
    val id: String,
    val user_id: Int,
    val created_at: String,
    val category: String,
    val title: String,
    val description: String,
    val instances: JsonArray? = null,
    val updated_at: String? = null,
    val history_version: Int? = null
)

data class MeetingMemoRequest(
    val id: String,
    val user_id: Int,
    val raw_text: String? = null,
    val summary: String? = null,
    val points_json: String? = null,
    val todos_json: String? = null,
    val minutes_markdown: String? = null,
    val audio_file_name: String? = null,
    val audio_file_size: Long? = null,
    val course_name: String? = null,
    val topic: String? = null,
    val duration: Long? = null,
    val created_at: String? = null,
    val updated_at: String? = null
)

data class MeetingMemoResponse(
    val id: String,
    val user_id: Int,
    val raw_text: String?,
    val summary: String?,
    val points_json: String?,
    val todos_json: String?,
    val minutes_markdown: String?,
    val audio_file_name: String?,
    val audio_file_size: Long?,
    val course_name: String?,
    val topic: String?,
    val duration: Long?,
    val created_at: String?,
    val updated_at: String?
)

data class MeetingMemoSummaryResponse(
    val id: String,
    val user_id: Int,
    val summary: String?,
    val audio_file_name: String?,
    val audio_file_size: Long?,
    val course_name: String?,
    val topic: String?,
    val duration: Long?,
    val created_at: String?,
    val updated_at: String?
)

data class AppUsageCreate(
    val user_id: Int,
    val start_time: String, // 格式: "2023-10-27T10:00:00" (ISO 8601)
    val end_time: String,   // 格式: "2023-10-27T10:30:00"
    val duration_seconds: Int
)

data class AppUsageStatsResponse(
    val data_points: List<Float>
)

interface LearningApi {
    @retrofit2.http.Multipart
    @POST("api/v1/photos")
    suspend fun savePhoto(
        @retrofit2.http.Part file: okhttp3.MultipartBody.Part,
        @retrofit2.http.Part("id") id: okhttp3.RequestBody,
        @retrofit2.http.Part("user_id") userId: okhttp3.RequestBody,
        @retrofit2.http.Part("created_at") createdAt: okhttp3.RequestBody,
        @retrofit2.http.Part("file_name") fileName: okhttp3.RequestBody
    ): PhotoSnapshot

    @GET("api/v1/photos/calendar/dates")
    suspend fun getPhotoDates(@Query("user_id") userId: Int, @Query("start_date") startDate: String,
                             @Query("end_date") endDate: String): List<String>

    @GET("api/v1/photos")
    suspend fun getPhotos(@Query("user_id") userId: Int, @Query("limit") limit: Int = 100,
        @Query("target_date") date: String? = null, @Query("before_created_at") beforeCreatedAt: String? = null,
        @Query("before_id") beforeId: String? = null): List<PhotoSnapshot>

    @POST("api/v1/sparky-links")
    suspend fun saveSparkyLink(@Body request: SparkyLinkSnapshot): SparkyLinkSnapshot

    @GET("api/v1/sparky-links/{link_id}")
    suspend fun getSparkyLink(@Path("link_id") id: String, @Query("user_id") userId: Int): SparkyLinkSnapshot

    @GET("api/v1/sparky-links")
    suspend fun getSparkyLinkSummaries(
        @Query("user_id") userId: Int,
        @Query("limit") limit: Int = 100,
        @Query("before_created_at") beforeCreatedAt: String? = null,
        @Query("before_id") beforeId: String? = null,
        @Query("date_a") dateA: String? = null,
        @Query("date_b") dateB: String? = null
    ): List<SparkyLinkSnapshot>

    @POST("api/v1/elite-ideas")
    suspend fun saveEliteIdea(@Body request: EliteIdeaSnapshot): EliteIdeaSnapshot

    @GET("api/v1/elite-ideas/{idea_id}")
    suspend fun getEliteIdea(@Path("idea_id") ideaId: String, @Query("user_id") userId: Int): EliteIdeaSnapshot

    @GET("api/v1/elite-ideas")
    suspend fun getEliteIdeaSummaries(
        @Query("user_id") userId: Int,
        @Query("skip") skip: Int = 0,
        @Query("limit") limit: Int = 100,
        @Query("start_at") startAt: String? = null,
        @Query("end_at") endAt: String? = null,
        @Query("cursor_created_at") cursorCreatedAt: String? = null,
        @Query("cursor_id") cursorId: String? = null
    ): List<EliteIdeaSnapshot>

    @POST("api/v1/knowledge-cards")
    suspend fun upsertKnowledgeCard(@Body request: KnowledgeCardSnapshot): KnowledgeCardSnapshot

    @POST("api/v1/knowledge-cards/create")
    suspend fun createKnowledgeCard(@Body request: KnowledgeCardSnapshot): KnowledgeCardSnapshot

    @GET("api/v1/knowledge-cards/{card_id}")
    suspend fun getKnowledgeCard(
        @Path("card_id") cardId: String,
        @Query("user_id") userId: Int
    ): KnowledgeCardSnapshot

    @GET("api/v1/knowledge-cards")
    suspend fun getKnowledgeCardSummaries(
        @Query("user_id") userId: Int,
        @Query("skip") skip: Int = 0,
        @Query("limit") limit: Int = 100,
        @Query("order") order: String = "desc",
        @Query("cursor_created_at") cursorCreatedAt: String? = null,
        @Query("cursor_id") cursorId: String? = null,
        @Query("start_at") startAt: String? = null,
        @Query("end_at") endAt: String? = null
    ): List<KnowledgeCardSnapshot>

    @GET("api/v1/knowledge-cards/calendar/dates")
    suspend fun getKnowledgeCardDates(
        @Query("user_id") userId: Int,
        @Query("start_date") startDate: String,
        @Query("end_date") endDate: String
    ): List<String>

    @POST("api/v1/source-documents")
    suspend fun createSourceDocument(
        @Body request: SourceDocumentCreateRequest
    ): SourceDocumentResponse

    @PUT("api/v1/source-documents/{doc_id}")
    suspend fun updateSourceDocumentStatus(
        @Path("doc_id") docId: Int,
        @Body request: SourceDocumentUpdateRequest,
        @Query("user_id") userId: Int? = null
    ): SourceDocumentResponse

    @POST("api/v1/app-usage")
    suspend fun recordAppUsage(@Body usage: AppUsageCreate)

    @GET("api/v1/app-usage/stats/{user_id}")
    suspend fun getUsageStats(@Path("user_id") userId: Int): AppUsageStatsResponse

    @GET("api/v1/users/{user_id}")
    suspend fun getUserInfo(@Path("user_id") userId: Int): UserResponse

    @POST("api/v1/knowledge-maps")
    suspend fun createKnowledgeMap(
        @Body request: KnowledgeMapCreateRequest
    ): KnowledgeMapResponse

    @GET("api/v1/knowledge-maps/summary")
    suspend fun getKnowledgeMapSummaries(
        @Query("user_id") userId: Int,
        @Query("skip") skip: Int = 0,
        @Query("limit") limit: Int = 20,
        @Query("before_created_at") beforeCreatedAt: String? = null,
        @Query("before_id") beforeId: Int? = null
    ): List<KnowledgeMapSummaryResponse>

    @GET("api/v1/knowledge-map-requests/{request_id}")
    suspend fun getKnowledgeMapRequest(
        @Path("request_id") requestId: String,
        @Query("user_id") userId: Int
    ): KnowledgeMapResponse

    @GET("api/v1/knowledge-maps/{map_id}")
    suspend fun getKnowledgeMap(
        @Path("map_id") mapId: Int,
        @Query("user_id") userId: Int? = null
    ): KnowledgeMapResponse

    @POST("api/v1/meeting-memos")
    suspend fun upsertMeetingMemo(@Body request: MeetingMemoRequest): MeetingMemoResponse

    @GET("api/v1/meeting-memos")
    suspend fun getMeetingMemos(
        @Query("user_id") userId: Int,
        @Query("skip") skip: Int = 0,
        @Query("limit") limit: Int = 50,
        @Query("before_created_at") beforeCreatedAt: String? = null,
        @Query("before_id") beforeId: String? = null,
        @Query("start_at") startAt: String? = null,
        @Query("end_at") endAt: String? = null,
        @Query("keyword") keyword: String? = null
    ): List<MeetingMemoSummaryResponse>

    @GET("api/v1/meeting-memos/{memo_id}")
    suspend fun getMeetingMemo(
        @Path("memo_id") memoId: String,
        @Query("user_id") userId: Int? = null
    ): MeetingMemoResponse

    @retrofit2.http.DELETE("api/v1/meeting-memos/{memo_id}")
    suspend fun deleteMeetingMemo(
        @Path("memo_id") memoId: String,
        @Query("user_id") userId: Int? = null
    )
}

interface BriefingApi {
    @GET("get_daily_briefing")
    suspend fun getDailyBriefing(
        @Query("user_id") userId: Int,
        @Query("target_date") targetDate: String
    ): JsonObject
}


object PdfRetrofitClient {
    val BASE_URL = com.example.help_stu_agent.data.net.BackendEndpoints.learning

    val api: LearningApi by lazy {
        Retrofit.Builder()
            .client(com.example.help_stu_agent.data.net.AuthenticatedHttp.client)
            .baseUrl(BASE_URL)
            .addConverterFactory(GsonConverterFactory.create())
            .build()
            .create(LearningApi::class.java)
    }
}

object BriefingRetrofitClient {
    private val BASE_URL = com.example.help_stu_agent.data.net.BackendEndpoints.gateway

    val api: BriefingApi by lazy {
        Retrofit.Builder()
            .client(com.example.help_stu_agent.data.net.AuthenticatedHttp.client)
            .baseUrl(BASE_URL)
            .addConverterFactory(GsonConverterFactory.create())
            .build()
            .create(BriefingApi::class.java)
    }
}
