package com.umeda.sd2r2

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import com.umeda.sd2r2.data.AppDatabase
import com.umeda.sd2r2.data.SettingsRepository
import com.umeda.sd2r2.domain.ScannedMediaItem
import com.umeda.sd2r2.domain.SdCardScanner
import com.umeda.sd2r2.network.R2Uploader
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

data class TransferProgressState(
    val isRunning: Boolean = false,
    val totalFiles: Int = 0,
    val completedFiles: Int = 0,
    val failedFiles: Int = 0,
    val totalBytes: Long = 0L,
    val completedBytes: Long = 0L,
    val currentFilename: String = "",
    val lastMessage: String = "",
)

class Sd2R2App : Application() {

    lateinit var settingsRepo: SettingsRepository
        private set
    lateinit var database: AppDatabase
        private set
    lateinit var scanner: SdCardScanner
        private set
    lateinit var uploader: R2Uploader
        private set

    private val _transferState = MutableStateFlow(TransferProgressState())
    val transferState: StateFlow<TransferProgressState> = _transferState.asStateFlow()

    @Volatile
    var pendingQueue: List<ScannedMediaItem> = emptyList()

    fun updateTransferState(transform: (TransferProgressState) -> TransferProgressState) {
        _transferState.update(transform)
    }

    override fun onCreate() {
        super.onCreate()
        settingsRepo = SettingsRepository(this)
        database = AppDatabase.getInstance(this)
        scanner = SdCardScanner(this, database.uploadDao())
        uploader = R2Uploader(this, database.uploadDao())
        createNotificationChannels()
    }

    private fun createNotificationChannels() {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val progressChannel = NotificationChannel(
            CHANNEL_PROGRESS,
            "アップロード進捗",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "SDカードから Cloudflare R2 への転送進捗を表示します"
        }
        val doneChannel = NotificationChannel(
            CHANNEL_RESULT,
            "アップロード完了通知",
            NotificationManager.IMPORTANCE_DEFAULT,
        ).apply {
            description = "転送完了やエラーを通知します"
        }
        manager.createNotificationChannel(progressChannel)
        manager.createNotificationChannel(doneChannel)
    }

    companion object {
        const val CHANNEL_PROGRESS = "sd2r2_progress"
        const val CHANNEL_RESULT = "sd2r2_result"
    }
}
