package com.umeda.sd2r2.ui

import android.app.Application
import android.content.Intent
import android.net.Uri
import androidx.core.content.ContextCompat
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.umeda.sd2r2.Sd2R2App
import com.umeda.sd2r2.TransferProgressState
import com.umeda.sd2r2.data.R2Settings
import com.umeda.sd2r2.data.UploadRecordEntity
import com.umeda.sd2r2.domain.ScanSummary
import com.umeda.sd2r2.service.UploadForegroundService
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

data class HomeUiState(
    val settings: R2Settings = R2Settings(),
    val isScanning: Boolean = false,
    val scanSummary: ScanSummary? = null,
    val usbHintMessage: String = "",
    val isWifiConnected: Boolean = true,
    val statusBanner: String = "",
)

class MainViewModel(application: Application) : AndroidViewModel(application) {

    private val app = application as Sd2R2App

    private val _homeState = MutableStateFlow(
        HomeUiState(
            settings = app.settingsRepo.load(),
            isWifiConnected = UploadForegroundService.isWifiConnected(app),
        ),
    )
    val homeState: StateFlow<HomeUiState> = _homeState.asStateFlow()

    val transferState: StateFlow<TransferProgressState> = app.transferState

    val recentHistory: StateFlow<List<UploadRecordEntity>> = app.database.uploadDao()
        .observeRecentRecords()
        .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), emptyList())

    init {
        refreshNetworkStatus()
        val savedUri = _homeState.value.settings.savedTreeUri
        if (savedUri.isNotBlank()) {
            scanSavedSdCard()
        }
        viewModelScope.launch {
            var wasRunning = false
            transferState.collect { state ->
                if (wasRunning && !state.isRunning && _homeState.value.settings.savedTreeUri.isNotBlank()) {
                    scanSavedSdCard()
                }
                wasRunning = state.isRunning
            }
        }
    }

    fun refreshNetworkStatus() {
        _homeState.value = _homeState.value.copy(
            isWifiConnected = UploadForegroundService.isWifiConnected(app),
        )
    }

    fun onUsbDeviceAttached(deviceName: String?) {
        refreshNetworkStatus()
        _homeState.value = _homeState.value.copy(
            usbHintMessage = "USB ストレージを検知しました${deviceName?.let { " ($it)" } ?: ""}",
        )
        if (_homeState.value.settings.savedTreeUri.isNotBlank()) {
            scanSavedSdCard()
        }
    }

    fun onSdCardFolderPicked(treeUri: Uri) {
        val takeFlags = Intent.FLAG_GRANT_READ_URI_PERMISSION
        runCatching {
            app.contentResolver.takePersistableUriPermission(treeUri, takeFlags)
        }
        app.settingsRepo.saveTreeUri(treeUri.toString())
        val updated = app.settingsRepo.load()
        _homeState.value = _homeState.value.copy(
            settings = updated,
            statusBanner = "SDカードフォルダを記憶しました",
        )
        scanSavedSdCard()
    }

    fun scanSavedSdCard() {
        val settings = app.settingsRepo.load()
        val uriText = settings.savedTreeUri
        if (uriText.isBlank()) {
            _homeState.value = _homeState.value.copy(
                statusBanner = "まず「SDカードを選択」ボタンで SD カードを指定してください",
            )
            return
        }
        refreshNetworkStatus()
        viewModelScope.launch {
            _homeState.value = _homeState.value.copy(
                settings = settings,
                isScanning = true,
                statusBanner = "SDカードをスキャン中...",
            )
            val summary = runCatching {
                app.scanner.scanPendingMedia(Uri.parse(uriText), settings.parsedTargetFolders())
            }.getOrNull()

            if (summary == null) {
                _homeState.value = _homeState.value.copy(
                    isScanning = false,
                    scanSummary = null,
                    statusBanner = "SDカードを読み取れません。アダプター接続を確認して再選択してください。",
                )
            } else {
                app.pendingQueue = summary.pendingItems
                _homeState.value = _homeState.value.copy(
                    isScanning = false,
                    scanSummary = summary,
                    statusBanner = if (summary.pendingItems.isEmpty()) {
                        "未送信のファイルはありません（送信済: ${summary.alreadyUploadedCount}件）"
                    } else {
                        "スキャン完了：準備ができました"
                    },
                )
            }
        }
    }

    fun startUpload() {
        val summary = _homeState.value.scanSummary ?: return
        if (summary.pendingItems.isEmpty()) return
        app.pendingQueue = summary.pendingItems
        val intent = Intent(app, UploadForegroundService::class.java).apply {
            action = UploadForegroundService.ACTION_START
        }
        ContextCompat.startForegroundService(app, intent)
    }

    fun stopUpload() {
        val intent = Intent(app, UploadForegroundService::class.java).apply {
            action = UploadForegroundService.ACTION_STOP
        }
        app.startService(intent)
    }

    fun saveSettings(newSettings: R2Settings) {
        app.settingsRepo.save(newSettings)
        _homeState.value = _homeState.value.copy(
            settings = app.settingsRepo.load(),
            statusBanner = "設定を保存しました",
        )
    }

    fun importSettingsJson(jsonText: String): String {
        val result = app.settingsRepo.importFromJson(jsonText)
        return result.fold(
            onSuccess = { loaded ->
                _homeState.value = _homeState.value.copy(
                    settings = loaded,
                    statusBanner = "JSONから R2 接続設定をインポートしました",
                )
                "インポート完了 (bucket: ${loaded.bucket})"
            },
            onFailure = { err ->
                "インポート失敗: ${err.message}"
            },
        )
    }
}
