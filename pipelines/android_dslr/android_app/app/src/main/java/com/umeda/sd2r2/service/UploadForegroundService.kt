package com.umeda.sd2r2.service

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.BatteryManager
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.umeda.sd2r2.MainActivity
import com.umeda.sd2r2.Sd2R2App
import com.umeda.sd2r2.TransferProgressState
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch

class UploadForegroundService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var uploadJob: Job? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                uploadJob?.cancel()
                val app = application as Sd2R2App
                app.updateTransferState {
                    it.copy(isRunning = false, lastMessage = "アップロードを一時停止しました")
                }
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
                return START_NOT_STICKY
            }

            ACTION_START -> {
                if (uploadJob?.isActive == true) {
                    return START_NOT_STICKY
                }
                val fgType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
                } else {
                    0
                }
                ServiceCompat.startForeground(
                    this,
                    NOTIF_ID_PROGRESS,
                    buildProgressNotification("アップロード準備中...", 0, 100),
                    fgType,
                )
                uploadJob = scope.launch {
                    runUploadQueue()
                }
            }
        }
        return START_NOT_STICKY
    }

    private suspend fun runUploadQueue() {
        val app = application as Sd2R2App
        val settings = app.settingsRepo.load()
        val items = app.pendingQueue

        if (!settings.isConfigured) {
            finishWithError(app, "R2 の接続設定が未完了です。設定タブから入力してください。")
            return
        }
        if (items.isEmpty()) {
            finishWithError(app, "送信対象の未アップロードファイルがありません。")
            return
        }
        if (settings.wifiOnly && !isWifiConnected(this)) {
            finishWithError(app, "Wi-Fi 未接続のため開始を中止しました（設定でモバイル通信許可に変更可）。")
            return
        }
        if (settings.chargingOnly && !isCharging(this)) {
            finishWithError(app, "充電中のみ制限がONのため開始を中止しました。")
            return
        }

        val totalBytes = items.sumOf { it.sizeBytes }
        app.updateTransferState {
            TransferProgressState(
                isRunning = true,
                totalFiles = items.size,
                completedFiles = 0,
                failedFiles = 0,
                totalBytes = totalBytes,
                completedBytes = 0L,
                currentFilename = items.first().filename,
                lastMessage = "アップロード中...",
            )
        }

        var completedCount = 0
        var failedCount = 0
        var finishedBytesBeforeCurrent = 0L

        try {
            for (item in items) {
                if (settings.wifiOnly && !isWifiConnected(this)) {
                    throw IllegalStateException("Wi-Fi 接続が切れたため中断しました")
                }
                if (settings.chargingOnly && !isCharging(this)) {
                    throw IllegalStateException("充電が解除されたため中断しました")
                }

                app.updateTransferState {
                    it.copy(currentFilename = item.filename)
                }
                updateNotification(
                    "送信中 (${completedCount + 1}/${items.size}): ${item.filename}",
                    finishedBytesBeforeCurrent,
                    totalBytes,
                )

                try {
                    app.uploader.uploadItem(settings, item) { sentForItem ->
                        val aggregateBytes = finishedBytesBeforeCurrent + sentForItem
                        app.updateTransferState {
                            it.copy(completedBytes = aggregateBytes)
                        }
                        updateNotification(
                            "送信中 (${completedCount + 1}/${items.size}): ${item.filename}",
                            aggregateBytes,
                            totalBytes,
                        )
                    }
                    completedCount++
                    finishedBytesBeforeCurrent += item.sizeBytes
                    app.updateTransferState {
                        it.copy(
                            completedFiles = completedCount,
                            completedBytes = finishedBytesBeforeCurrent,
                        )
                    }
                } catch (ce: CancellationException) {
                    throw ce
                } catch (e: Exception) {
                    failedCount++
                    app.database.uploadDao().markFailed(
                        fingerprint = item.fingerprint,
                        errorMessage = e.message ?: e.javaClass.simpleName,
                    )
                    app.updateTransferState {
                        it.copy(
                            failedFiles = failedCount,
                            lastMessage = "失敗: ${item.filename} (${e.message})",
                        )
                    }
                }
            }

            val mb = finishedBytesBeforeCurrent / (1024.0 * 1024.0)
            val summary = if (failedCount == 0) {
                "完了: ${completedCount}件 (${"%.1f".format(mb)} MB) を R2 へ送信しました。SDカードを抜いてOKです。"
            } else {
                "終了: 成功 ${completedCount}件 / 失敗 ${failedCount}件（履歴から再試行できます）"
            }

            app.updateTransferState {
                it.copy(isRunning = false, currentFilename = "", lastMessage = summary)
            }
            postCompletionNotification(summary)
        } catch (_: CancellationException) {
            app.updateTransferState {
                it.copy(isRunning = false, lastMessage = "中断しました（次回途中から再開できます）")
            }
        } catch (e: Exception) {
            finishWithError(app, e.message ?: "転送エラーが発生しました")
        } finally {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
    }

    private fun finishWithError(app: Sd2R2App, message: String) {
        app.updateTransferState {
            it.copy(isRunning = false, currentFilename = "", lastMessage = message)
        }
        postCompletionNotification(message)
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun updateNotification(text: String, currentBytes: Long, totalBytes: Long) {
        val percent = if (totalBytes > 0) ((currentBytes * 100L) / totalBytes).toInt().coerceIn(0, 100) else 0
        val manager = getSystemService(NotificationManager::class.java) ?: return
        manager.notify(NOTIF_ID_PROGRESS, buildProgressNotification(text, percent, 100))
    }

    private fun buildProgressNotification(text: String, progress: Int, max: Int): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        return NotificationCompat.Builder(this, Sd2R2App.CHANNEL_PROGRESS)
            .setSmallIcon(android.R.drawable.stat_sys_upload)
            .setContentTitle("SD2R2 アップロード")
            .setContentText(text)
            .setProgress(max, progress, false)
            .setOngoing(true)
            .setContentIntent(openIntent)
            .build()
    }

    private fun postCompletionNotification(text: String) {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val notif = NotificationCompat.Builder(this, Sd2R2App.CHANNEL_RESULT)
            .setSmallIcon(android.R.drawable.stat_sys_upload_done)
            .setContentTitle("SD2R2 転送結果")
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setAutoCancel(true)
            .build()
        manager.notify(NOTIF_ID_RESULT, notif)
    }

    override fun onDestroy() {
        scope.cancel()
        super.onDestroy()
    }

    companion object {
        const val ACTION_START = "com.umeda.sd2r2.ACTION_START"
        const val ACTION_STOP = "com.umeda.sd2r2.ACTION_STOP"
        private const val NOTIF_ID_PROGRESS = 1001
        private const val NOTIF_ID_RESULT = 1002

        fun isWifiConnected(context: Context): Boolean {
            val cm = context.getSystemService(ConnectivityManager::class.java) ?: return false
            val net = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(net) ?: return false
            return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
        }

        fun isCharging(context: Context): Boolean {
            val statusIntent = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            val status = statusIntent?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
            return status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL
        }
    }
}
