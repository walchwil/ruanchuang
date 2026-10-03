package com.example.help_stu_agent.ui.treeHistory

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.ArrowForward
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.example.help_stu_agent.data.db.KnowledgeTreeEntity
import com.example.help_stu_agent.data.local.UserManager
import com.example.help_stu_agent.data.repo.KnowledgeTreeRepository
import com.example.help_stu_agent.data.repo.TreeHistoryCursor
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.math.absoluteValue

@Composable
fun KnowledgeTreeHistoryPage(
    onOpen: (String) -> Unit,
    onBack: () -> Unit
) {
    val context = LocalContext.current
    val repo = remember { KnowledgeTreeRepository(context) }
    val userManager = remember { UserManager(context) }
    val userId by userManager.userIdFlow.collectAsState(initial = null)

    val cached by remember(userId) { repo.observe(userId) }.collectAsState(initial = emptyList())
    var remoteItems by remember(userId) { mutableStateOf<List<KnowledgeTreeEntity>>(emptyList()) }
    var cursor by remember(userId) { mutableStateOf<TreeHistoryCursor?>(null) }
    var firstPageLoaded by remember(userId) { mutableStateOf(false) }
    var loading by remember(userId) { mutableStateOf(false) }
    var failed by remember(userId) { mutableStateOf(false) }
    val listState = rememberLazyListState()

    suspend fun loadPage(first: Boolean) {
        if (loading) return
        loading = true
        try {
            val page = repo.loadHistoryPage(if (first) null else cursor)
            remoteItems = ((if (first) emptyList() else remoteItems) + page.items).distinctBy { it.id }
            cursor = page.nextCursor
            firstPageLoaded = true
            failed = false
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) { failed = true }
        finally { loading = false }
    }

    LaunchedEffect(userId) {
        if (userId != null) {
            try { repo.syncRemoteSummaries(userId!!) } catch (cancelled: CancellationException) { throw cancelled } catch (_: Exception) { }
            loadPage(true)
        }
    }
    LaunchedEffect(failed, userId) {
        while (failed && userId != null) { delay(30_000); loadPage(!firstPageLoaded) }
    }
    val list = remember(cached, remoteItems, firstPageLoaded, userId) {
        val local = cached.filter { it.userId == userId || it.userId == null }
        val included = if (firstPageLoaded) local.filter { !it.serverSynced } else local
        (remoteItems.associateBy { it.id } + included.associateBy { it.id }).values.sortedWith(
            compareByDescending<KnowledgeTreeEntity> { it.createdAt }.thenByDescending { it.id.removePrefix("server_").toIntOrNull() ?: -1 }.thenByDescending { it.id })
    }
    val nearEnd by remember { derivedStateOf { listState.layoutInfo.totalItemsCount > 0 &&
        (listState.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: -1) >= listState.layoutInfo.totalItemsCount - 5 } }
    LaunchedEffect(nearEnd, cursor, firstPageLoaded) {
        if (nearEnd && firstPageLoaded && cursor != null && !failed) loadPage(false)
    }

    val fmt = remember { SimpleDateFormat("yyyy-MM-dd", Locale.getDefault()) }

    // 背景色：素雅的米白/浅灰色
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color(0xFFF7F6F2))
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        Column(
            modifier = Modifier.fillMaxSize()
        ) {
            SparkyStyleHeader(
                title = "Knowledge Tree",
                onBack = onBack
            )

            // --- 副标题说明文本 ---
            Text(
                text = "Review and expand your previously generated\nknowledge structures.",
                fontSize = 15.sp,
                color = Color(0xFF7A7A7A),
                lineHeight = 22.sp,
                modifier = Modifier.padding(horizontal = 24.dp, vertical = 8.dp)
            )

            Spacer(Modifier.height(16.dp))

            // --- 列表或加载状态 ---
            if (loading && list.isEmpty()) {
                Box(
                    modifier = Modifier.fillMaxSize(),
                    contentAlignment = Alignment.TopCenter
                ) {
                    CircularProgressIndicator(
                        modifier = Modifier.padding(top = 40.dp),
                        color = Color(0xFF00B493)
                    )
                }
            } else if (list.isEmpty()) {
                EmptyTreeHistoryState()
            } else {
                LazyColumn(
                    state = listState,
                    modifier = Modifier.fillMaxSize(),
                    contentPadding = PaddingValues(start = 24.dp, end = 24.dp, bottom = 32.dp),
                    verticalArrangement = Arrangement.spacedBy(16.dp)
                ) {
                    itemsIndexed(list, key = { _, e -> e.id }) { index, e ->
                        val accentColors = listOf(
                            Color(0xFF00B493), // 亮青色
                            Color(0xFFFF7300), // 活力橙
                            Color(0xFF2C2522), // 深咖色
                            Color(0xFF007A66)  // 深墨绿
                        )
                        val accent = accentColors[(e.id.hashCode().toLong().absoluteValue % accentColors.size).toInt()]

                        TreeHistoryCard(
                            title = e.title.ifBlank { "Knowledge Structure" },
                            subtitle = e.pdfDisplayName,
                            timeText = if (e.createdAt == Long.MIN_VALUE) "Date unavailable" else fmt.format(Date(e.createdAt)),
                            nodeCount = e.nodeCount ?: 0,
                            accent = accent,
                            isFirst = index == 0,
                            onClick = { onOpen(e.id) }
                        )
                    }
                }
            }
        }
    }
}

// 提取的 Sparky 风格通用导航栏
@Composable
fun SparkyStyleHeader(title: String, onBack: () -> Unit) {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 24.dp, vertical = 16.dp)
    ) {
        // 圆形返回按钮
        Surface(
            onClick = onBack,
            shape = CircleShape,
            color = Color.White,
            shadowElevation = 4.dp,
            modifier = Modifier.size(48.dp)
        ) {
            Box(contentAlignment = Alignment.Center) {
                Icon(
                    imageVector = Icons.AutoMirrored.Filled.ArrowBack,
                    contentDescription = "Back",
                    tint = Color(0xFF1E293B)
                )
            }
        }

        // 居中标题
        Text(
            text = title,
            fontSize = 20.sp,
            fontWeight = FontWeight.Bold,
            color = Color(0xFF0F172A),
            modifier = Modifier.align(Alignment.Center)
        )
    }
}

@Composable
private fun TreeHistoryCard(
    title: String,
    subtitle: String?,
    timeText: String,
    nodeCount: Int,
    accent: Color,
    isFirst: Boolean,
    onClick: () -> Unit
) {
    Surface(
        onClick = onClick,
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(32.dp),
        color = Color.White,
        shadowElevation = 2.dp
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(20.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            // 左侧图标框
            Box(
                modifier = Modifier
                    .size(64.dp)
                    .background(accent, RoundedCornerShape(20.dp)),
                contentAlignment = Alignment.Center
            ) {
                TreeIcon(modifier = Modifier.size(32.dp), color = Color.White)
            }

            Spacer(Modifier.width(16.dp))

            // 文本信息区
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = title,
                    fontSize = 17.sp,
                    color = Color(0xFF222222),
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )

                if (!subtitle.isNullOrBlank() && subtitle != title) {
                    Spacer(Modifier.height(4.dp))
                    Text(
                        text = subtitle,
                        fontSize = 14.sp,
                        fontFamily = FontFamily.Serif,
                        color = Color(0xFF555555),
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }

                Spacer(Modifier.height(8.dp))

                Text(
                    text = "$timeText • $nodeCount CONNECTIONS",
                    fontSize = 10.sp,
                    fontWeight = FontWeight.Bold,
                    color = Color(0xFF999999),
                    letterSpacing = 0.5.sp
                )
            }

            Spacer(Modifier.width(12.dp))

            // 右侧圆形按钮
            val btnBgColor = if (isFirst) Color(0xFF222222) else Color(0xFFF7F7F7)
            val iconTint = if (isFirst) Color.White else Color(0xFFCCCCCC)

            Surface(
                onClick = onClick,
                modifier = Modifier.size(42.dp),
                shape = CircleShape,
                color = btnBgColor
            ) {
                Box(contentAlignment = Alignment.Center) {
                    Icon(
                        imageVector = Icons.AutoMirrored.Filled.ArrowForward,
                        contentDescription = null,
                        tint = iconTint,
                        modifier = Modifier.size(20.dp)
                    )
                }
            }
        }
    }
}

@Composable
private fun EmptyTreeHistoryState() {
    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(top = 80.dp),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        Surface(
            modifier = Modifier.size(84.dp),
            shape = RoundedCornerShape(28.dp),
            color = Color.White,
            shadowElevation = 2.dp
        ) {
            Box(contentAlignment = Alignment.Center) {
                TreeIcon(modifier = Modifier.size(36.dp), color = Color(0xFF00B493))
            }
        }

        Spacer(Modifier.height(24.dp))

        Text(
            text = "No Knowledge Trees",
            fontFamily = FontFamily.Serif,
            fontSize = 20.sp,
            color = Color(0xFF222222)
        )
        Spacer(Modifier.height(8.dp))
        Text(
            text = "Once you analyze a document, your structured\nlearning connections will appear here.",
            fontSize = 14.sp,
            color = Color(0xFF888888),
            modifier = Modifier.padding(horizontal = 32.dp),
            lineHeight = 22.sp,
            textAlign = TextAlign.Center
        )
    }
}
