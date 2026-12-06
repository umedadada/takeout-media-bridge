package com.umeda.sd2r2.domain

import android.content.Context
import android.net.Uri
import androidx.documentfile.provider.DocumentFile
import com.umeda.sd2r2.data.UploadDao
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

data class ScannedMediaItem(
    val uri: Uri,
    val relativePath: String,
    val filename: String,
    val mediaType: MediaType,
    val sizeBytes: Long,
    val lastModified: Long,
    val fingerprint: String,
    val r2Key: String,
)

data class ScanSummary(
    val pendingItems: List<ScannedMediaItem>,
    val alreadyUploadedCount: Int,
) {
    val imageCount: Int get() = pendingItems.count { it.mediaType == MediaType.IMAGE }
    val videoCount: Int get() = pendingItems.count { it.mediaType == MediaType.VIDEO }
    val totalBytes: Long get() = pendingItems.sumOf { it.sizeBytes }
}

class SdCardScanner(
    private val context: Context,
    private val uploadDao: UploadDao,
) {
    suspend fun scanPendingMedia(
        treeUri: Uri,
        targetSubfolders: List<String>,
    ): ScanSummary = withContext(Dispatchers.IO) {
        val rootDoc = DocumentFile.fromTreeUri(context, treeUri)
            ?: return@withContext ScanSummary(emptyList(), 0)

        val uploadedSet = uploadDao.getUploadedFingerprints().toHashSet()
        val pending = mutableListOf<ScannedMediaItem>()
        var alreadyUploaded = 0

        val rootsToWalk = resolveScanRoots(rootDoc, targetSubfolders)
        for ((prefix, dirDoc) in rootsToWalk) {
            walkDirectory(dirDoc, prefix, uploadedSet, pending) {
                alreadyUploaded++
            }
        }

        // Upload images first (faster feedback), then videos, ordered by timestamp
        pending.sortWith(compareBy<ScannedMediaItem>({ it.mediaType.ordinal }, { it.lastModified }, { it.filename }))
        ScanSummary(pendingItems = pending, alreadyUploadedCount = alreadyUploaded)
    }

    private fun resolveScanRoots(
        rootDoc: DocumentFile,
        targetSubfolders: List<String>,
    ): List<Pair<String, DocumentFile>> {
        if (targetSubfolders.isEmpty()) {
            return listOf("" to rootDoc)
        }
        val matched = mutableListOf<Pair<String, DocumentFile>>()
        for (folderPath in targetSubfolders) {
            val segments = folderPath.split("/").filter { it.isNotBlank() }
            var current: DocumentFile? = rootDoc
            for (seg in segments) {
                current = current?.findFile(seg)
            }
            if (current != null && current.isDirectory) {
                matched.add(folderPath to current)
            }
        }
        // Fallback: if user directly picked DCIM/ itself, scan rootDoc directly
        return if (matched.isNotEmpty()) matched else listOf((rootDoc.name ?: "") to rootDoc)
    }

    private fun walkDirectory(
        dir: DocumentFile,
        currentPrefix: String,
        uploadedSet: Set<String>,
        outPending: MutableList<ScannedMediaItem>,
        onAlreadyUploaded: () -> Unit,
    ) {
        for (child in dir.listFiles()) {
            val name = child.name ?: continue
            if (name.startsWith(".")) continue
            val relPath = if (currentPrefix.isBlank()) name else "$currentPrefix/$name"

            if (child.isDirectory) {
                walkDirectory(child, relPath, uploadedSet, outPending, onAlreadyUploaded)
            } else if (child.isFile) {
                val mediaType = MediaClassifier.classify(name) ?: continue
                val size = child.length()
                if (size <= 0L) continue
                val lastMod = child.lastModified()
                val fp = MediaClassifier.fingerprint(relPath, size, lastMod)
                if (fp in uploadedSet) {
                    onAlreadyUploaded()
                    continue
                }
                val r2Key = MediaClassifier.buildR2Key(name, mediaType, lastMod)
                outPending.add(
                    ScannedMediaItem(
                        uri = child.uri,
                        relativePath = relPath,
                        filename = name,
                        mediaType = mediaType,
                        sizeBytes = size,
                        lastModified = lastMod,
                        fingerprint = fp,
                        r2Key = r2Key,
                    ),
                )
            }
        }
    }
}
