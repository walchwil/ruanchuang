package com.example.help_stu_agent.ui.sparkyLink

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.example.help_stu_agent.data.repo.SparkyLinkRepository
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import java.util.UUID
import java.time.LocalDate
import java.time.format.DateTimeFormatter

private fun todayString(): String {
    return LocalDate.now().format(DateTimeFormatter.ISO_LOCAL_DATE)
}

data class SparkyLinkUiState(
    val dateA: String = todayString(),
    val dateB: String = todayString(),
    val userId: String = "",
    val forceRegen: Boolean = false,
    val saveToFile: Boolean = true,
    val mock: Boolean = false,

    val isLoading: Boolean = false,
    val posteriorInsight: String = "",
    val keyConcepts: String = "",
    val error: String? = null
)

class SparkyLinkViewModel @JvmOverloads constructor(
    application: Application,
    private val repository: SparkyLinkRepository = SparkyLinkRepository(application)
) : AndroidViewModel(application) {

    private val _uiState = MutableStateFlow(SparkyLinkUiState())
    val uiState: StateFlow<SparkyLinkUiState> = _uiState.asStateFlow()
    private var interactionVersion = 0L
    private var restoreJob: Job? = null
    private var resultWatcher: Job? = null
    private var activeGenerationId: String? = null

    fun updateDateA(value: String) {
        interactionVersion++
        resultWatcher?.cancel()
        _uiState.value = _uiState.value.copy(dateA = value)
    }

    fun updateDateB(value: String) {
        interactionVersion++
        resultWatcher?.cancel()
        _uiState.value = _uiState.value.copy(dateB = value)
    }

    fun updateUserId(value: String?) {
        val owner = value.orEmpty()
        if (_uiState.value.userId == owner) return
        interactionVersion++
        val version = interactionVersion
        restoreJob?.cancel()
        resultWatcher?.cancel()
        activeGenerationId = null
        _uiState.value = SparkyLinkUiState(userId = owner)
        if (owner.toIntOrNull()?.let { it > 0 } != true) return
        restoreJob = viewModelScope.launch {
            val result = try { repository.loadLatest() } catch (cancelled: CancellationException) { throw cancelled }
                catch (_: Exception) { null }
            if (result != null && interactionVersion == version && _uiState.value.userId == owner) {
                _uiState.value = _uiState.value.copy(dateA = result.dateA, dateB = result.dateB,
                    posteriorInsight = result.insight, keyConcepts = result.concepts)
            }
        }
    }

    fun updateForceRegen(value: Boolean) {
        _uiState.value = _uiState.value.copy(forceRegen = value)
    }

    fun updateSaveToFile(value: Boolean) {
        _uiState.value = _uiState.value.copy(saveToFile = value)
    }

    fun updateMock(value: Boolean) {
        _uiState.value = _uiState.value.copy(mock = value)
    }

    fun generateSparkLinkBrief() {
        val current = _uiState.value
        if (current.isLoading) return
        if (current.userId.toIntOrNull()?.let { it > 0 } != true) {
            _uiState.value = current.copy(error = "用户未登录")
            return
        }
        interactionVersion++
        val version = interactionVersion
        restoreJob?.cancel()
        _uiState.value = current.copy(isLoading = true, error = null)
        val request = SparkLinkBriefRequest(date_a = current.dateA, date_b = current.dateB, user_id = current.userId,
            force_regen = current.forceRegen, save_to_file = current.saveToFile, mock = current.mock,
            client_request_id = UUID.randomUUID().toString())
        activeGenerationId = request.client_request_id
        resultWatcher?.cancel()
        resultWatcher = viewModelScope.launch {
            try {
                val id = request.client_request_id!!
                repository.observeResult(id).first { entry -> entry != null && entry.userId.toString() == current.userId &&
                    entry.requestJson == null && (entry.serverSynced || entry.insight.isNotBlank() || entry.concepts.isNotBlank()) }
                val result = repository.getById(id)
                if (result != null && interactionVersion == version && _uiState.value.userId == current.userId) {
                    _uiState.value = _uiState.value.copy(isLoading = false, posteriorInsight = result.insight,
                        keyConcepts = result.concepts, error = null)
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (_: Exception) {
                // The request/response remains durable; opening this page again restores it.
            }
        }
        viewModelScope.launch {
            try {
                val response = repository.generateBrief(request)
                if (interactionVersion == version && _uiState.value.userId == current.userId) {
                    _uiState.value = _uiState.value.copy(isLoading = false, posteriorInsight = response.posterior_insight,
                        keyConcepts = response.key_concepts, error = null)
                } else if (_uiState.value.userId == current.userId && activeGenerationId == request.client_request_id) {
                    _uiState.value = _uiState.value.copy(isLoading = false)
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (e: Exception) {
                if (interactionVersion == version && _uiState.value.userId == current.userId) {
                    _uiState.value = _uiState.value.copy(isLoading = false, error = e.message ?: "请求失败")
                } else if (_uiState.value.userId == current.userId && activeGenerationId == request.client_request_id) {
                    _uiState.value = _uiState.value.copy(isLoading = false)
                }
            }
        }
    }
}
