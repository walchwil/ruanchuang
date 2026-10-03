package com.example.help_stu_agent.ui.eliteIdeas

import android.os.Parcelable
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.ChevronLeft
import androidx.compose.material.icons.filled.ChevronRight
import androidx.compose.material.icons.outlined.Adjust
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.rotate
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import coil.compose.AsyncImage
import com.example.help_stu_agent.data.repo.EliteIdeaRepository
import com.example.help_stu_agent.data.repo.resolveEliteIdeaImage
import com.example.help_stu_agent.data.repo.mergeEliteDaySummaries
import com.example.help_stu_agent.data.db.EliteIdeaEntity
import com.example.help_stu_agent.data.local.UserManager
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.launch
import kotlinx.coroutines.CancellationException
import kotlinx.parcelize.Parcelize
import org.json.JSONArray
import java.time.LocalDate
import java.time.YearMonth
import java.time.format.DateTimeFormatter
import java.util.Locale
import kotlin.math.ceil

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun EliteIdeasPage(
    onBack: () -> Unit,
    onOpenIdeaDetail: (RealizationInstance, Int?) -> Unit
) {
    var calendarExpanded by remember { mutableStateOf(false) }
    var currentMonth by remember { mutableStateOf(YearMonth.now()) }
    var selectedDate by remember { mutableStateOf(LocalDate.now()) }

    val context = LocalContext.current
    val repository = remember { EliteIdeaRepository(context) }
    val userManager = remember { UserManager(context) }
    val userId by userManager.userIdFlow.collectAsState(initial = null)

    key(userId, selectedDate) {
        val localEntities by remember {
            repository.observeByDate(selectedDate)
        }.collectAsState(initial = emptyList())
        var remoteRead by remember { mutableStateOf<Pair<List<EliteIdeaEntity>, Long>?>(null) }
        var historyLoading by remember { mutableStateOf(false) }
        var historyFailed by remember { mutableStateOf(false) }
        var historyRetry by remember { mutableIntStateOf(0) }
        LaunchedEffect(historyRetry) {
            if (userId == null) return@LaunchedEffect
            historyLoading = true
            historyFailed = false
            val startedAt = System.currentTimeMillis()
            try { remoteRead = repository.loadDayHistory(selectedDate) to startedAt }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { historyFailed = true }
            finally { historyLoading = false }
        }
        val pageDataList = remember(remoteRead, localEntities) {
            mergeEliteDaySummaries(remoteRead?.first, localEntities, userId, remoteRead?.second ?: 0)
        }
        val pagerState = rememberPagerState(pageCount = { pageDataList.size })
        val coroutineScope = rememberCoroutineScope()
        var previousIds by remember { mutableStateOf<List<String>>(emptyList()) }
        val currentIds = remember(pageDataList) { pageDataList.map { it.id } }
        LaunchedEffect(currentIds) {
            // Preserve the visible card when a full server read adds earlier items to a cached list.
            val anchor = previousIds.getOrNull(pagerState.currentPage)
            previousIds = currentIds
            val index = currentIds.indexOf(anchor)
            if (index >= 0 && index != pagerState.currentPage) pagerState.scrollToPage(index)
        }
        val currentPageData = pageDataList.getOrNull(pagerState.currentPage)
        var instances by remember(currentPageData?.id) { mutableStateOf<List<RealizationInstance>>(emptyList()) }
        var detailLoading by remember(currentPageData?.id) { mutableStateOf(false) }
        var detailFailed by remember(currentPageData?.id) { mutableStateOf(false) }
        var detailRetry by remember(currentPageData?.id) { mutableIntStateOf(0) }
        LaunchedEffect(currentPageData?.id, currentPageData?.serverRevision, currentPageData?.pendingBodyPath, detailRetry) {
            val selected = currentPageData ?: return@LaunchedEffect
            detailLoading = true
            detailFailed = false
            try {
                instances = withContext(Dispatchers.IO) {
                    val detail = repository.getById(selected.id, selected.serverRevision)
                    if (detail == null || detail.userId != selected.userId || detail.instancesJson.isBlank())
                        throw java.io.IOException("Elite Ideas detail is unavailable")
                    parseEliteInstances(detail.instancesJson)
                }
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { detailFailed = true }
            finally { detailLoading = false }
        }

        val backgroundColor = Color(0xFFF7F7F5)

        Scaffold(
            containerColor = backgroundColor,
            topBar = {
                Column {
                    CenterAlignedTopAppBar(
                        colors = TopAppBarDefaults.centerAlignedTopAppBarColors(containerColor = backgroundColor),
                        title = {
                            Column(
                                horizontalAlignment = Alignment.CenterHorizontally,
                                modifier = Modifier.clickable { calendarExpanded = !calendarExpanded }
                            ) {
                                Text("Elite Ideas", fontWeight = FontWeight.Bold, fontSize = 18.sp)
                                Text(
                                    text = selectedDate.format(DateTimeFormatter.ofPattern("yyyy-MM-dd")),
                                    fontSize = 12.sp,
                                    color = Color.Gray
                                )
                            }
                        },
                        navigationIcon = { IconButton(onClick = onBack) { Icon(Icons.AutoMirrored.Filled.ArrowBack, null) } }
                    )
                    AnimatedVisibility(visible = calendarExpanded) {
                        CalendarStrip(
                            month = currentMonth,
                            selectedDate = selectedDate,
                            onPrevMonth = { currentMonth = currentMonth.minusMonths(1) },
                            onNextMonth = { currentMonth = currentMonth.plusMonths(1) },
                            onSelect = {
                                selectedDate = it
                                calendarExpanded = false
                            }
                        )
                    }
                }
            }
        ) { padding ->
            if (pageDataList.isEmpty()) {
                Column(modifier = Modifier.fillMaxSize().padding(padding), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center) {
                    Text(when { historyLoading -> "正在读取该日期的 Elite Ideas…"; historyFailed -> "暂时无法读取该日期的 Elite Ideas"; else -> "该日期暂无 Elite Ideas" }, color = Color.Gray)
                    if (historyFailed) TextButton(onClick = { historyRetry++ }) { Text("重试") }
                }
                return@Scaffold
            }

            LazyColumn(
                modifier = Modifier.padding(padding).fillMaxSize(),
                contentPadding = PaddingValues(bottom = 32.dp)
            ) {
                if (historyFailed) item {
                    TextButton(onClick = { historyRetry++ }, modifier = Modifier.fillMaxWidth()) { Text("历史更新失败，点击重试") }
                }
                item {
                    Box(modifier = Modifier.fillMaxWidth().padding(top = 16.dp, bottom = 40.dp)) {
                        HorizontalPager(state = pagerState, modifier = Modifier.fillMaxWidth()) { pageIndex ->
                            if (pageIndex < pageDataList.size) {
                                val pageData = pageDataList[pageIndex]
                                EliteIdeaCard(
                                    category = pageData.category,
                                    title = pageData.title,
                                    description = pageData.description,
                                    modifier = Modifier.padding(horizontal = 24.dp)
                                )
                            }
                        }

                        Row(
                            modifier = Modifier.align(Alignment.BottomCenter).offset(y = 24.dp),
                            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(16.dp)
                        ) {
                            Surface(shape = CircleShape, shadowElevation = 4.dp, color = Color.White, modifier = Modifier.size(48.dp), onClick = { if (pagerState.currentPage > 0) coroutineScope.launch { pagerState.animateScrollToPage(pagerState.currentPage - 1) } }) {
                                Icon(Icons.Default.ChevronLeft, "Previous", tint = Color.Gray, modifier = Modifier.padding(8.dp))
                            }
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                                repeat(pageDataList.size) { index ->
                                    val isSelected = pagerState.currentPage == index
                                    Box(modifier = Modifier.height(6.dp).width(if (isSelected) 24.dp else 6.dp).clip(CircleShape).background(if (isSelected) Color(0xFF1F1F1F) else Color.White))
                                }
                            }
                            Surface(shape = CircleShape, shadowElevation = 4.dp, color = Color.White, modifier = Modifier.size(48.dp), onClick = { if (pagerState.currentPage < pagerState.pageCount - 1) coroutineScope.launch { pagerState.animateScrollToPage(pagerState.currentPage + 1) } }) {
                                Icon(Icons.Default.ChevronRight, "Next", tint = Color.Gray, modifier = Modifier.padding(8.dp))
                            }
                        }
                    }
                }

                if (currentPageData != null) {
                    item {
                        Row(modifier = Modifier.padding(horizontal = 24.dp, vertical = 16.dp), verticalAlignment = Alignment.CenterVertically) {
                            Icon(Icons.Outlined.Adjust, null, tint = Color.Gray, modifier = Modifier.size(18.dp))
                            Spacer(modifier = Modifier.width(8.dp))
                            Text("REALIZATION INSTANCES", color = Color.Gray, fontSize = 12.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.sp)
                        }
                    }

                    if (detailLoading && instances.isEmpty()) item {
                        Box(Modifier.fillMaxWidth().padding(16.dp), contentAlignment = Alignment.Center) { CircularProgressIndicator() }
                    }
                    if (detailFailed) item {
                        TextButton(onClick = { detailRetry++ }, modifier = Modifier.fillMaxWidth()) { Text("暂时无法读取实例，点击重试") }
                    }
                    items(instances) { instance ->
                        InstanceCard(instance = instance, onClick = { onOpenIdeaDetail(instance, userId) })
                    }
                }
            }
        }
    }
}

private fun parseEliteInstances(json: String): List<RealizationInstance> {
    val array = JSONArray(json)
    return (0 until array.length()).mapNotNull { index ->
        val item = array.optJSONObject(index) ?: return@mapNotNull null
        val search = item.optJSONObject("search_and_generate")?.let {
            SearchAndGenerate(it.optString("concept", ""), it.optString("expansion", ""), it.optString("zipped", ""))
        }
        RealizationInstance(
            title = item.optString("title", item.optString("name", "实例 ${index + 1}")),
            description = item.optString("description", item.optString("content", "")),
            imageUrl = item.optString("image_url", ""),
            localImagePath = item.optString("local_image_path", ""),
            searchAndGenerate = search
        )
    }
}


@Composable
private fun InstanceCard(instance: RealizationInstance, onClick: () -> Unit) {
    val imageModel = resolveEliteIdeaImage(instance.localImagePath, instance.imageUrl)

    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(160.dp)
            .padding(horizontal = 24.dp, vertical = 8.dp)
            .clip(RoundedCornerShape(24.dp))
            .clickable { onClick() }
    ) {
        if (imageModel != null) {
            AsyncImage(
                model = imageModel,
                contentDescription = instance.title,
                contentScale = ContentScale.Crop,
                modifier = Modifier.fillMaxSize()
            )
        } else {
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .background(Color(0xFFEAEAEA)),
                contentAlignment = Alignment.Center
            ) {
                Text("No Image", color = Color.Gray)
            }
        }

        Box(
            modifier = Modifier
                .fillMaxSize()
                .background(
                    androidx.compose.ui.graphics.Brush.verticalGradient(
                        colors = listOf(
                            Color.Transparent,
                            Color.Black.copy(alpha = 0.2f),
                            Color.Black.copy(alpha = 0.8f)
                        ),
                        startY = 0f,
                        endY = Float.POSITIVE_INFINITY
                    )
                )
        )

        Column(
            modifier = Modifier
                .align(Alignment.BottomStart)
                .padding(20.dp)
        ) {
            Text(
                text = instance.title,
                fontSize = 24.sp,
                fontWeight = FontWeight.ExtraBold,
                color = Color.White,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )

            if (instance.description.isNotBlank()) {
                Spacer(Modifier.height(4.dp))
                Text(
                    text = instance.description,
                    color = Color.White.copy(alpha = 0.8f),
                    fontSize = 13.sp,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
        }
    }
}
@Composable
private fun CalendarStrip( month: YearMonth, selectedDate: LocalDate, onPrevMonth: () -> Unit, onNextMonth: () -> Unit, onSelect: (LocalDate) -> Unit) {
    val titleFmt = remember { DateTimeFormatter.ofPattern("MMMM yyyy", Locale.ENGLISH) }
    val title = remember(month) { month.atDay(1).format(titleFmt) }
    val first = remember(month) { month.atDay(1) }
    val daysInMonth = remember(month) { month.lengthOfMonth() }
    val leadingBlanks = remember(month) { first.dayOfWeek.value % 7 }
    val totalCells = leadingBlanks + daysInMonth
    val rows = remember(month) { ceil(totalCells / 7f).toInt() }

    Column(modifier = Modifier.fillMaxWidth().background(MaterialTheme.colorScheme.surface).padding(horizontal = 16.dp, vertical = 14.dp)) {
        Row(modifier = Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            IconButton(onClick = onPrevMonth) { Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Prev month") }
            Text(text = title, modifier = Modifier.weight(1f), fontWeight = FontWeight.SemiBold, textAlign = TextAlign.Center, color = MaterialTheme.colorScheme.onSurface)
            IconButton(onClick = onNextMonth) { Icon(imageVector = Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Next month", modifier = Modifier.rotate(180f)) }
        }
        Spacer(Modifier.height(10.dp))
        val week = listOf("S", "M", "T", "W", "T", "F", "S")
        Row(modifier = Modifier.fillMaxWidth()) { week.forEach { w -> Text(text = w, modifier = Modifier.weight(1f), textAlign = TextAlign.Center, fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.45f)) } }
        Spacer(Modifier.height(8.dp))
        var dayCounter = 1
        repeat(rows) { r ->
            Row(modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
                repeat(7) { c ->
                    val cellIndex = r * 7 + c
                    val inMonth = cellIndex >= leadingBlanks && dayCounter <= daysInMonth
                    Box(modifier = Modifier.weight(1f).height(40.dp), contentAlignment = Alignment.Center) {
                        if (inMonth) {
                            val date = month.atDay(dayCounter)
                            val selected = date == selectedDate
                            Box(modifier = Modifier.size(34.dp).clip(CircleShape).background(if (selected) MaterialTheme.colorScheme.primary else Color.Transparent).clickable { onSelect(date) }, contentAlignment = Alignment.Center) {
                                Text(text = dayCounter.toString(), fontSize = 13.sp, color = if (selected) Color.White else MaterialTheme.colorScheme.onSurface.copy(alpha = 0.65f), fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal)
                            }
                            dayCounter++
                        } else { Spacer(Modifier.size(34.dp)) }
                    }
                }
            }
        }
    }
}

@Parcelize
data class SearchAndGenerate(
    val concept: String = "",
    val expansion: String = "",
    val zipped: String = ""
) : Parcelable

@Parcelize
data class RealizationInstance(
    val title: String,
    val description: String,
    val imageUrl: String? = null,
    val localImagePath: String = "",
    val searchAndGenerate: SearchAndGenerate? = null
) : Parcelable

data class IdeaPageData(val category: String, val title: String, val description: String, val instances: List<RealizationInstance>)
