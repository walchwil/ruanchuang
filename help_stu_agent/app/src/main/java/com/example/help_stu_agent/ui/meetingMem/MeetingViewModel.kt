package com.example.help_stu_agent.ui.meetingMem

import android.content.Context
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.example.help_stu_agent.data.db.AppDatabase
import com.example.help_stu_agent.data.db.MeetingMinutesEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.repo.MeetingMinutesRepository
import com.example.help_stu_agent.data.repo.MeetingHistoryCursor
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

data class MeetingHistoryState(
    val userId: Int? = null, val items: List<MeetingMinutesEntity> = emptyList(),
    val cursor: MeetingHistoryCursor? = null, val loading: Boolean = false,
    val initialized: Boolean = false, val hasMore: Boolean = false, val generation: Long = 0
)

@OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)
class MeetingViewModel(
    private val repository: MeetingMinutesRepository,
    private val userManager: UserManager
) : ViewModel() {
    private val _history = MutableStateFlow(MeetingHistoryState())
    val history: StateFlow<MeetingHistoryState> = _history
    private var historyGeneration = 0L

    // 先显示 Room 缓存，再把服务器历史同步进 Room；服务器是长期事实来源。
    val userMeetings: StateFlow<List<MeetingMinutesEntity>> = userManager.userIdFlow
        .flatMapLatest { userId ->
            if (userId == null) flowOf(emptyList()) else combine(repository.observeByUserId(userId), _history) { local, history ->
                if (history.userId != userId || !history.initialized) local else {
                    val byId = local.associateBy { it.id }
                    // Full history pages stay in memory. Pending local edits always win over remote summaries.
                    (history.items.map { byId[it.id] ?: it } + local.filter { !it.serverSynced })
                        .distinctBy { it.id }.sortedWith(compareByDescending<MeetingMinutesEntity> { it.createdAt }.thenByDescending { it.id })
                }
            }
        }
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), emptyList())

    // 最新的会议纪要
    val latestMeeting: StateFlow<MeetingMinutesEntity?> = userMeetings
        .map { it.firstOrNull() }
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), null)

    init {
        viewModelScope.launch {
            userManager.userIdFlow.collectLatest { userId ->
                _history.value = MeetingHistoryState(userId = userId, generation = ++historyGeneration)
                if (userId != null) {
                    try {
                        repository.syncRemote(userId)
                    } catch (cancelled: CancellationException) {
                        throw cancelled
                    } catch (_: Exception) { /* Retain local rows and still try the first history page. */ }
                    fetchHistoryPage(userId, null, _history.value.generation)
                }
            }
        }
        viewModelScope.launch {
            repository.observeDeletes().collect { (userId, id) ->
                val state = _history.value
                if (state.userId == userId) _history.value = state.copy(items = state.items.filterNot { it.id == id })
            }
        }
    }

    fun loadMoreHistory() {
        val state = _history.value
        val userId = state.userId ?: return
        if (state.loading || !state.hasMore) return
        // Mark synchronously so consecutive scroll observations cannot queue the same page.
        _history.value = state.copy(loading = true)
        viewModelScope.launch { fetchHistoryPage(userId, state.cursor, state.generation) }
    }

    private suspend fun fetchHistoryPage(userId: Int, cursor: MeetingHistoryCursor?, generation: Long) {
        val state = _history.value
        if (state.userId != userId || state.generation != generation) return
        _history.value = state.copy(loading = true)
        try {
            val page = repository.loadHistoryPage(cursor)
            val latest = _history.value
            if (latest.userId != userId || latest.generation != generation) return
            _history.value = latest.copy(
                items = ((if (cursor == null) emptyList() else latest.items) + page.items).distinctBy { it.id },
                cursor = page.nextCursor, loading = false, initialized = true, hasMore = page.nextCursor != null
            )
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            val latest = _history.value
            if (latest.userId == userId && latest.generation == generation) {
                _history.value = latest.copy(loading = false, hasMore = latest.hasMore || !latest.initialized)
            }
        }
    }

    // 获取指定ID的会议纪要
    suspend fun getMeetingById(id: String): MeetingMinutesEntity? {
        return repository.getById(id)
    }

    // 搜索会议纪要
    suspend fun search(keyword: String): List<MeetingMinutesEntity> {
        return repository.search(keyword)
    }

    // 删除会议纪要
    fun deleteMeeting(id: String) {
        viewModelScope.launch {
            repository.delete(id)
        }
    }

    companion object {
        fun factory(context: Context): ViewModelProvider.Factory {
            return object : ViewModelProvider.Factory {
                override fun <T : ViewModel> create(modelClass: Class<T>): T {
                    val db = AppDatabase.getInstance(context)
                    val repository = MeetingMinutesRepository(db.meetingMinutesDao(), context)
                    val userManager = UserManager(context)
                    @Suppress("UNCHECKED_CAST")
                    return MeetingViewModel(repository, userManager) as T
                }
            }
        }
    }
}
