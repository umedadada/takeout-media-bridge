package com.umeda.sd2r2.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.CloudUpload
import androidx.compose.material.icons.filled.FolderOpen
import androidx.compose.material.icons.filled.History
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import com.umeda.sd2r2.TransferProgressState
import com.umeda.sd2r2.data.R2Settings
import com.umeda.sd2r2.data.UploadRecordEntity
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun Sd2R2Screen(
    viewModel: MainViewModel,
    onPickSdFolder: () -> Unit,
) {
    var selectedTab by remember { mutableIntStateOf(0) }
    val homeState by viewModel.homeState.collectAsState()
    val transferState by viewModel.transferState.collectAsState()
    val history by viewModel.recentHistory.collectAsState()

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("SD2R2 — 一眼SD → R2 転送") },
            )
        },
        bottomBar = {
            NavigationBar {
                NavigationBarItem(
                    selected = selectedTab == 0,
                    onClick = { selectedTab = 0 },
                    icon = { Icon(Icons.Default.CloudUpload, contentDescription = null) },
                    label = { Text("転送") },
                )
                NavigationBarItem(
                    selected = selectedTab == 1,
                    onClick = { selectedTab = 1 },
                    icon = { Icon(Icons.Default.History, contentDescription = null) },
                    label = { Text("履歴") },
                )
                NavigationBarItem(
                    selected = selectedTab == 2,
                    onClick = { selectedTab = 2 },
                    icon = { Icon(Icons.Default.Settings, contentDescription = null) },
                    label = { Text("設定") },
                )
            }
        },
    ) { padding ->
        when (selectedTab) {
            0 -> TransferTab(
                modifier = Modifier.padding(padding),
                homeState = homeState,
                transferState = transferState,
                onPickSdFolder = onPickSdFolder,
                onRescan = { viewModel.scanSavedSdCard() },
                onStartUpload = { viewModel.startUpload() },
                onStopUpload = { viewModel.stopUpload() },
            )

            1 -> HistoryTab(
                modifier = Modifier.padding(padding),
                records = history,
            )

            2 -> SettingsTab(
                modifier = Modifier.padding(padding),
                initialSettings = homeState.settings,
                onSave = { viewModel.saveSettings(it) },
                onImportJson = { viewModel.importSettingsJson(it) },
            )
        }
    }
}

@Composable
private fun TransferTab(
    modifier: Modifier,
    homeState: HomeUiState,
    transferState: TransferProgressState,
    onPickSdFolder: () -> Unit,
    onRescan: () -> Unit,
    onStartUpload: () -> Unit,
    onStopUpload: () -> Unit,
) {
    Column(
        modifier = modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        if (homeState.usbHintMessage.isNotBlank()) {
            Card(
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.primaryContainer),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Text(
                    text = homeState.usbHintMessage,
                    modifier = Modifier.padding(12.dp),
                    style = MaterialTheme.typography.bodyMedium,
                )
            }
        }

        // Connection & Configuration Status Card
        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text("接続ステータス", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)
                Text(
                    text = if (homeState.settings.isConfigured) {
                        "R2 バケット: ${homeState.settings.bucket} (設定済)"
                    } else {
                        "R2 未設定 — 「設定」タブから接続情報を入力してください"
                    },
                )
                Text(
                    text = if (homeState.isWifiConnected) {
                        "ネットワーク: Wi-Fi 接続中"
                    } else if (homeState.settings.wifiOnly) {
                        "ネットワーク: モバイル回線（Wi-Fiのみ制限中）"
                    } else {
                        "ネットワーク: モバイル回線（送信許可）"
                    },
                )
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedButton(onClick = onPickSdFolder, enabled = !transferState.isRunning) {
                        Icon(Icons.Default.FolderOpen, contentDescription = null)
                        Spacer(Modifier.padding(4.dp))
                        Text("SDカードを選択")
                    }
                    OutlinedButton(onClick = onRescan, enabled = !transferState.isRunning && !homeState.isScanning) {
                        Icon(Icons.Default.Refresh, contentDescription = null)
                        Spacer(Modifier.padding(4.dp))
                        Text("再スキャン")
                    }
                }
            }
        }

        // Scan Summary & 1-Tap Start Card
        Card(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text("スキャン結果（未送信差分）", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)

                if (homeState.isScanning) {
                    LinearProgressIndicator(modifier = Modifier.fillMaxWidth())
                    Text("SDカードの DCIM をスキャンしています...")
                } else {
                    val summary = homeState.scanSummary
                    if (summary == null) {
                        Text(homeState.statusBanner.ifBlank { "SDカードを挿して「SDカードを選択」を押してください。" })
                    } else {
                        Text(
                            text = "写真: ${summary.imageCount}枚  /  動画: ${summary.videoCount}本",
                            style = MaterialTheme.typography.titleLarge,
                            fontWeight = FontWeight.Bold,
                        )
                        Text(
                            text = "合計容量: ${formatBytes(summary.totalBytes)} （送信済スキップ: ${summary.alreadyUploadedCount}件）",
                            style = MaterialTheme.typography.bodyMedium,
                        )
                        Text(
                            text = "※ SDカードは読み取り専用です（アプリから元ファイルを削除しません）",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )

                        Spacer(Modifier.height(4.dp))
                        if (!transferState.isRunning) {
                            val canStart = homeState.settings.isConfigured && summary.pendingItems.isNotEmpty()
                            Button(
                                onClick = onStartUpload,
                                enabled = canStart,
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Icon(Icons.Default.CloudUpload, contentDescription = null)
                                Spacer(Modifier.padding(4.dp))
                                Text("R2 へアップロード開始 (${summary.pendingItems.size}件)")
                            }
                        } else {
                            OutlinedButton(
                                onClick = onStopUpload,
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Text("一時停止（途中から再開可能）")
                            }
                        }
                    }
                }
            }
        }

        // Transfer Progress Card
        if (transferState.isRunning || transferState.lastMessage.isNotBlank()) {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("転送状況", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)
                    if (transferState.totalBytes > 0L) {
                        val progress = (transferState.completedBytes.toFloat() / transferState.totalBytes.toFloat()).coerceIn(0f, 1f)
                        LinearProgressIndicator(
                            progress = { progress },
                            modifier = Modifier.fillMaxWidth(),
                        )
                        Text(
                            "${transferState.completedFiles} / ${transferState.totalFiles} 件  " +
                                "(${formatBytes(transferState.completedBytes)} / ${formatBytes(transferState.totalBytes)})",
                        )
                    }
                    if (transferState.currentFilename.isNotBlank()) {
                        Text("転送中: ${transferState.currentFilename}", style = MaterialTheme.typography.bodySmall)
                    }
                    if (transferState.lastMessage.isNotBlank()) {
                        Text(transferState.lastMessage, style = MaterialTheme.typography.bodyMedium)
                    }
                }
            }
        }
    }
}

@Composable
private fun HistoryTab(
    modifier: Modifier,
    records: List<UploadRecordEntity>,
) {
    if (records.isEmpty()) {
        Column(
            modifier = modifier.fillMaxSize().padding(24.dp),
            verticalArrangement = Arrangement.Center,
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Text("まだ送信履歴はありません")
        }
        return
    }
    LazyColumn(
        modifier = modifier.fillMaxSize().padding(12.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        items(records, key = { it.id }) { rec ->
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                    ) {
                        Text(rec.filename, fontWeight = FontWeight.Bold)
                        Text(
                            text = when (rec.status) {
                                "uploaded" -> "完了"
                                "in_progress" -> "途中"
                                else -> "失敗"
                            },
                            color = if (rec.status == "uploaded") {
                                MaterialTheme.colorScheme.primary
                            } else {
                                MaterialTheme.colorScheme.error
                            },
                        )
                    }
                    Text(
                        "${rec.mediaType.uppercase()} • ${formatBytes(rec.sizeBytes)} • ${formatTime(rec.updatedAt)}",
                        style = MaterialTheme.typography.bodySmall,
                    )
                    Text(rec.r2Key, style = MaterialTheme.typography.bodySmall)
                    if (!rec.errorMessage.isNullOrBlank()) {
                        Text(
                            rec.errorMessage,
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.error,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun SettingsTab(
    modifier: Modifier,
    initialSettings: R2Settings,
    onSave: (R2Settings) -> Unit,
    onImportJson: (String) -> String,
) {
    var accountId by remember(initialSettings) { mutableStateOf(initialSettings.accountId) }
    var bucket by remember(initialSettings) { mutableStateOf(initialSettings.bucket) }
    var accessKeyId by remember(initialSettings) { mutableStateOf(initialSettings.accessKeyId) }
    var secretAccessKey by remember(initialSettings) { mutableStateOf(initialSettings.secretAccessKey) }
    var extraFolders by remember(initialSettings) { mutableStateOf(initialSettings.extraFolders) }
    var wifiOnly by remember(initialSettings) { mutableStateOf(initialSettings.wifiOnly) }
    var chargingOnly by remember(initialSettings) { mutableStateOf(initialSettings.chargingOnly) }

    var showJsonDialog by remember { mutableStateOf(false) }
    var jsonInput by remember { mutableStateOf("") }
    var feedback by remember { mutableStateOf("") }

    Column(
        modifier = modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        Text("Cloudflare R2 接続設定", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)

        OutlinedButton(
            onClick = { showJsonDialog = true },
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text("JSON を貼り付けて一括入力")
        }

        OutlinedTextField(
            value = accountId,
            onValueChange = { accountId = it },
            label = { Text("Cloudflare Account ID") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = bucket,
            onValueChange = { bucket = it },
            label = { Text("ステージングバケット名 (推奨: dslr-staging)") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = accessKeyId,
            onValueChange = { accessKeyId = it },
            label = { Text("R2 Access Key ID（dslr-staging 限定トークン）") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = secretAccessKey,
            onValueChange = { secretAccessKey = it },
            label = { Text("R2 Secret Access Key") },
            singleLine = true,
            visualTransformation = PasswordVisualTransformation(),
            modifier = Modifier.fillMaxWidth(),
        )
        OutlinedTextField(
            value = extraFolders,
            onValueChange = { extraFolders = it },
            label = { Text("スキャン対象フォルダ (カンマ区切り)") },
            singleLine = true,
            modifier = Modifier.fillMaxWidth(),
        )

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text("Wi-Fi 接続時のみアップロード")
            Switch(checked = wifiOnly, onCheckedChange = { wifiOnly = it })
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text("充電中のみアップロード")
            Switch(checked = chargingOnly, onCheckedChange = { chargingOnly = it })
        }

        Button(
            onClick = {
                onSave(
                    initialSettings.copy(
                        accountId = accountId,
                        bucket = bucket,
                        accessKeyId = accessKeyId,
                        secretAccessKey = secretAccessKey,
                        extraFolders = extraFolders,
                        wifiOnly = wifiOnly,
                        chargingOnly = chargingOnly,
                    ),
                )
                feedback = "設定を保存しました"
            },
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text("設定を保存")
        }

        if (feedback.isNotBlank()) {
            Text(feedback, color = MaterialTheme.colorScheme.primary)
        }
    }

    if (showJsonDialog) {
        AlertDialog(
            onDismissRequest = { showJsonDialog = false },
            title = { Text("R2 設定 JSON を貼り付け") },
            text = {
                OutlinedTextField(
                    value = jsonInput,
                    onValueChange = { jsonInput = it },
                    placeholder = {
                        Text("""{"account_id":"...","bucket":"dslr-staging","access_key_id":"...","secret_access_key":"..."}""")
                    },
                    minLines = 4,
                    modifier = Modifier.fillMaxWidth(),
                )
            },
            confirmButton = {
                TextButton(
                    onClick = {
                        feedback = onImportJson(jsonInput)
                        showJsonDialog = false
                        jsonInput = ""
                    },
                ) {
                    Text("インポート")
                }
            },
            dismissButton = {
                TextButton(onClick = { showJsonDialog = false }) {
                    Text("キャンセル")
                }
            },
        )
    }
}

private fun formatBytes(bytes: Long): String {
    if (bytes < 1024L) return "$bytes B"
    val kb = bytes / 1024.0
    if (kb < 1024.0) return "%.1f KB".format(kb)
    val mb = kb / 1024.0
    if (mb < 1024.0) return "%.1f MB".format(mb)
    val gb = mb / 1024.0
    return "%.2f GB".format(gb)
}

private fun formatTime(epochMillis: Long): String {
    val sdf = SimpleDateFormat("yyyy/MM/dd HH:mm", Locale.JAPAN)
    return sdf.format(Date(epochMillis))
}
